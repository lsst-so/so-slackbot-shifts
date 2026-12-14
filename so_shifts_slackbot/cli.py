"""CLI entrypoint for the Shifts Slack bot.

Usage:
    shifts-slackbot [--date YYYY-MM-DD] [--dry-run] [--sheet-only]
    shifts-slackbot --next-tailgate [--date YYYY-MM-DD] [--no-reminder] [--dry-run] [--sheet-only]

Reads the Summary tab of the Unified Shift Schedule for the given date
(default: today) and updates the configured Slack user groups.

With --next-tailgate it only moves @morning-tailgate-shift to the person on
the next morning tailgate after the date, and, if that meeting is the next
day, posts a reminder in TAILGATE_REMINDER_CHANNEL that mentions the group.

Required environment variables:
    SHIFT_SHEET_IDS   — JSON map of year → Google Sheets spreadsheet id,
                        e.g. {"2026": "<id>", "2027": "<id>"}
    SLACK_BOT_TOKEN   — Slack bot token (xoxb-...)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import traceback
from datetime import date, timedelta

from dotenv import load_dotenv

from so_shifts_slackbot.config import TAILGATE_GROUP, Settings, SheetNotConfiguredError
from so_shifts_slackbot.io.sheets import SheetReadError, fetch_next_tailgate, fetch_summary
from so_shifts_slackbot.io.slack import (
    make_client,
    post_failure,
    post_result,
    post_tailgate_reminder,
    sync,
    tailgate_reminder_text,
)
from so_shifts_slackbot.models import SyncResult


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="shifts-slackbot",
        description="Sync today's shift assignments from the spreadsheet to Slack user groups.",
    )
    p.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        help="Date to sync (default: today).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve Slack users and print what would change, but do not update any groups.",
    )
    p.add_argument(
        "--sheet-only",
        action="store_true",
        help="Read and print sheet assignments only — skip all Slack API calls.",
    )
    p.add_argument(
        "--next-tailgate",
        action="store_true",
        help=(
            f"Only move @{TAILGATE_GROUP} to the person on the next morning tailgate "
            f"after --date, and post the reminder if that meeting is the next day."
        ),
    )
    p.add_argument(
        "--no-reminder",
        action="store_true",
        help="With --next-tailgate: move the group but never post the reminder.",
    )
    p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    args = _parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    try:
        settings = Settings.from_env()
        settings.validate()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if not args.dry_run and not args.sheet_only:
            _alert_config_error(f"Shift sync configuration error: {exc}")
        sys.exit(1)

    if not settings.sheet_ids:
        logging.getLogger(__name__).warning(
            "SHIFT_SHEET_ID is deprecated — set SHIFT_SHEET_IDS to a JSON map of "
            "year → sheet id instead."
        )

    target_date: date | None = None
    if args.date:
        try:
            target_date = date.fromisoformat(args.date)
        except ValueError:
            print(f"error: invalid date {args.date!r} — use YYYY-MM-DD", file=sys.stderr)
            sys.exit(1)

    effective_date = target_date or date.today()
    # Only alert the channel on real runs — not on --dry-run or --sheet-only.
    alert_channel = (
        settings.slack_status_channel
        if settings.slack_status_channel and not args.dry_run and not args.sheet_only
        else ""
    )

    run = _run_next_tailgate if args.next_tailgate else _run
    try:
        run(args, settings, effective_date, alert_channel)
    except Exception as exc:  # last resort: anything we did not plan for
        traceback.print_exc()
        message = _scrub(f"Shift sync crashed: {type(exc).__name__}: {exc}", settings)
        if alert_channel:
            try:
                post_failure(make_client(settings), alert_channel, effective_date, message)
            except Exception:  # Slack itself may be the problem
                logging.getLogger(__name__).exception("Could not post the crash alert")
        sys.exit(1)


def _alert_config_error(message: str) -> None:
    """Best-effort alert when the settings themselves are broken."""
    alert_from_env(message, date.today())


def alert_from_env(message: str, target_date: date) -> None:
    """Best-effort failure alert that does not need valid Settings.

    Uses SLACK_BOT_TOKEN and SLACK_STATUS_CHANNEL straight from the
    environment. Also used by the long-running service for failures the
    sync process could not report itself (killed, timed out).
    """
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    channel = os.environ.get("SLACK_STATUS_CHANNEL", "")
    if not token or not channel:
        return
    try:
        post_failure(make_client(Settings(slack_bot_token=token)), channel, target_date, message)
    except Exception:
        logging.getLogger(__name__).exception("Could not post the failure alert")


def _scrub(message: str, settings: Settings) -> str:
    """Remove spreadsheet ids from a message before it is posted to Slack."""
    for sheet_id in [*settings.sheet_ids.values(), settings.sheet_id]:
        if sheet_id:
            message = message.replace(sheet_id, "<sheet id>")
    return message


def _run(
    args: argparse.Namespace,
    settings: Settings,
    effective_date: date,
    alert_channel: str,
) -> None:
    print(f"Reading Summary tab for {effective_date} …")
    try:
        assignments, sheet_warnings = fetch_summary(settings, target_date=effective_date)
    except (SheetNotConfiguredError, SheetReadError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if alert_channel:
            post_failure(make_client(settings), alert_channel, effective_date, str(exc))
        sys.exit(1)

    # Early warning: next year's spreadsheet is due soon but not configured.
    warnings = list(sheet_warnings)
    missing_year = settings.missing_upcoming_year(effective_date)
    if missing_year is not None:
        warnings.append(
            f"No shifts spreadsheet configured for {missing_year} yet — "
            f"add it to SHIFT_SHEET_IDS before Jan 1."
        )
    for w in warnings:
        print(f"warning: {w}")

    if not assignments:
        print("No assignments found for that date.")
        # Still report sheet problems (e.g. every assignee had unknown initials).
        if warnings and alert_channel:
            post_result(
                make_client(settings), alert_channel,
                SyncResult(date=effective_date, skipped=warnings),
            )
        sys.exit(0)

    print("\nAssignments read from sheet:")
    for a in assignments:
        names = ", ".join(a.assignees) or "(none)"
        print(f"  [{a.group_handle}] {a.role}: {names}")

    if args.sheet_only:
        return

    result = sync(settings, assignments, dry_run=args.dry_run)
    result.date = effective_date
    sync_warnings = list(result.skipped)
    result.skipped = warnings + sync_warnings

    print("\nSlack group updates:")
    if result.updates:
        for u in result.updates:
            names = ", ".join(u.display_names)
            tag = "[dry-run] " if args.dry_run else ""
            print(f"  {tag}@{u.group_handle} → {names}")
    else:
        print("  (none)")

    for w in sync_warnings:
        print(f"warning: {w}")
    for e in result.errors:
        print(f"error: {e}", file=sys.stderr)

    if alert_channel:
        post_result(make_client(settings), alert_channel, result)

    if result.errors:
        sys.exit(1)


def _run_next_tailgate(
    args: argparse.Namespace,
    settings: Settings,
    today: date,
    alert_channel: str,
) -> None:
    """Move the tailgate group to the next meeting's person; remind the day before."""
    print(f"Looking for the next morning tailgate after {today} …")
    try:
        meeting, assignment, warnings = fetch_next_tailgate(settings, after=today)
    except (SheetNotConfiguredError, SheetReadError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if alert_channel:
            post_failure(make_client(settings), alert_channel, today, str(exc))
        sys.exit(1)

    tomorrow = today + timedelta(days=1)
    if meeting is None:
        warnings.append(
            f"No morning tailgate found in the {settings.tailgate_lookahead_days} days "
            f"after {today}; @{TAILGATE_GROUP} left as it is."
        )
    elif assignment is None and meeting == tomorrow:
        warnings.append(f"No tailgate reminder posted for {meeting}: see the warning above.")
    for w in warnings:
        print(f"warning: {w}")

    if assignment is None:
        if warnings and alert_channel:
            post_result(
                make_client(settings), alert_channel,
                SyncResult(date=meeting or today, skipped=warnings),
            )
        sys.exit(0)

    print(f"Next morning tailgate: {meeting} — {', '.join(assignment.assignees)}")
    remind = meeting == tomorrow and not args.no_reminder
    if args.sheet_only:
        print("Reminder: " + ("would be posted" if remind else "not due"))
        return

    result = sync(settings, [assignment], dry_run=args.dry_run)
    result.date = meeting
    sync_warnings = list(result.skipped)
    result.skipped = warnings + sync_warnings

    for u in result.updates:
        tag = "[dry-run] " if args.dry_run else ""
        print(f"  {tag}@{u.group_handle} → {', '.join(u.display_names)}")
    for w in sync_warnings:
        print(f"warning: {w}")
    for e in result.errors:
        print(f"error: {e}", file=sys.stderr)

    if remind:
        _remind(args, settings, result, meeting)

    if alert_channel:
        post_result(make_client(settings), alert_channel, result)

    if result.errors:
        sys.exit(1)


def _remind(
    args: argparse.Namespace,
    settings: Settings,
    result: SyncResult,
    meeting: date,
) -> None:
    """Post the reminder the day before the meeting, if the group was updated."""
    channel = settings.tailgate_reminder_channel
    if not channel:
        print("TAILGATE_REMINDER_CHANNEL is not set: no reminder posted.")
        return
    if result.errors or not result.updates:
        # The group still holds the previous person: mentioning it would
        # remind the wrong one.
        result.skipped.append(
            f"No tailgate reminder posted for {meeting}: @{TAILGATE_GROUP} was not updated."
        )
        return
    group_id = result.updates[0].group_id
    if args.dry_run:
        print(f"[dry-run] reminder in {channel}: {tailgate_reminder_text(group_id, meeting)}")
        return
    error = post_tailgate_reminder(make_client(settings), channel, group_id, meeting)
    if error:
        result.errors.append(error)
    else:
        result.notes.append(f":bell: Reminder posted in {channel}")


if __name__ == "__main__":
    main()
