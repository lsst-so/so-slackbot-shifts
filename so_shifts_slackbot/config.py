"""Settings for the Slack bot — loaded from environment variables.

All policy and layout constants live here; nothing is hard-coded elsewhere.
Load with ``Settings.from_env()`` at startup.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, timedelta

# Slack group for the morning tailgate rotation. Besides the daily sync, it is
# moved ahead to the next meeting day's person every afternoon (RSO-1247).
TAILGATE_GROUP = "morning-tailgate-shift"


@dataclass
class SummaryLayout:
    """Physical layout of the Summary tab (all indices 0-based)."""

    date_row: int = 1        # sheet row 2 — holds full date serials
    date_col_start: int = 3  # column D — first date column

    # {0-based row index: (human role label, slack group handle)}
    role_rows: dict[int, tuple[str, str]] = field(default_factory=lambda: {
        4:  ("Morning Tailgate",         TAILGATE_GROUP),  # Summit Tailgate Attendance
        7:  ("OS Night Shift Manager",   "os-night-shift"),
        8:  ("OS Late Shift",            "os-night-shift"),
        9:  ("OS Day Shift Manager",     "os-day-shift"),
        10: ("OS Day Shift",             "os-day-shift"),
        11: ("OS Day Shift (Remote)",    "os-day-shift"),
        15: ("Summit Support Scientist", "summit-sup-sci"),
    })


@dataclass
class RosterLayout:
    """Layout of a name↔initials roster within a tab (all indices 0-based)."""

    start_row: int           # first data row
    name_col: int = 0        # column A
    initials_col: int = 1    # column B
    row_stride: int = 2      # rows per person (vertically merged pairs)


class SheetNotConfiguredError(ValueError):
    """No spreadsheet id is configured for the requested year."""


def parse_sheet_ids(raw: str) -> dict[int, str]:
    """Parse ``SHIFT_SHEET_IDS`` — a JSON object of ``{"<year>": "<sheet id>"}``.

    Raises ``ValueError`` with a readable message on malformed input.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"SHIFT_SHEET_IDS is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError('SHIFT_SHEET_IDS must be a JSON object, e.g. {"2026": "<sheet id>"}.')
    result: dict[int, str] = {}
    for key, value in parsed.items():
        try:
            year = int(key)
        except (TypeError, ValueError):
            raise ValueError(f"SHIFT_SHEET_IDS key {key!r} is not a year.") from None
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"SHIFT_SHEET_IDS[{key!r}] must be a non-empty sheet id string.")
        result[year] = value.strip()
    return result


# Fields an OAuth "authorized user" token must have to be refreshed.
_GOOGLE_TOKEN_FIELDS = ("client_id", "client_secret", "refresh_token")


def parse_google_token(raw: str) -> dict[str, object]:
    """Parse ``GSPREAD_TOKEN_JSON`` — the contents of gspread's ``authorized_user.json``.

    Raises ``ValueError`` with a readable message on malformed input. The
    message never includes the token itself, since it may be posted to Slack.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"GSPREAD_TOKEN_JSON is not valid JSON (line {exc.lineno}, column {exc.colno})."
        ) from None
    if not isinstance(parsed, dict):
        raise ValueError("GSPREAD_TOKEN_JSON must be a JSON object (authorized_user.json).")
    missing = [f for f in _GOOGLE_TOKEN_FIELDS if not parsed.get(f)]
    if missing:
        raise ValueError(f"GSPREAD_TOKEN_JSON is missing {', '.join(missing)}.")
    return parsed


@dataclass
class Settings:
    # One Unified Summit Shifts Schedule spreadsheet per year: {year: sheet id}.
    # Each yearly file also shows the previous December and the next January,
    # but those columns are copies from the neighbouring file, so a date is
    # always read from the file for its own year (see sheet_id_for).
    sheet_ids: dict[int, str] = field(default_factory=dict)

    # Deprecated single-spreadsheet setting (SHIFT_SHEET_ID). Used for every
    # year only when SHIFT_SHEET_IDS is not set.
    sheet_id: str = ""

    # Warn in the status channel when a date this many days ahead falls in a
    # year with no spreadsheet configured (e.g. from early December when next
    # year's file is missing). Set via SHEET_LOOKAHEAD_DAYS; 0 disables it.
    sheet_lookahead_days: int = 30

    slack_bot_token: str = ""

    # Google OAuth user token (the contents of authorized_user.json), from
    # GSPREAD_TOKEN_JSON. Used by containers and CI, where there is no browser
    # and no token file. Empty → fall back to ~/.config/gspread/.
    google_token: dict[str, object] = field(default_factory=dict, repr=False)

    summary_tab_name: str = "Summary"

    summary_layout: SummaryLayout = field(default_factory=SummaryLayout)

    # Slack user groups whose members are eligible to be on shift.
    # Used to scope user lookup to a small pool instead of the whole workspace.
    user_pool_groups: tuple[str, ...] = (
        "summit-sci", "os-team", "rso-morning-tailgate-rotation",
    )

    # Optional handle remapping: {canonical_handle: actual_handle}.
    # Set via SLACK_GROUP_SUPSCI / SLACK_GROUP_DAY / SLACK_GROUP_NIGHT /
    # SLACK_GROUP_TAILGATE in .env.
    # Useful for pointing at test groups without touching defaults.
    slack_group_overrides: dict[str, str] = field(default_factory=dict)

    # Channel to post a run summary to (e.g. "C12345678" or "#shifts-bot").
    # Leave empty to skip posting.
    slack_status_channel: str = ""

    # Channel for the morning tailgate reminder, posted the day before each
    # meeting (e.g. "#rso-tailgate-coordination"). Set via
    # TAILGATE_REMINDER_CHANNEL; empty → the tag still moves, no reminder.
    tailgate_reminder_channel: str = ""

    # How far ahead to look for the next morning tailgate (covers the
    # end-of-year break).
    tailgate_lookahead_days: int = 31

    # Map sheet roster names → Slack display/real names when they differ.
    # Keys and values are compared case-insensitively. Load from NAME_ALIASES
    # env var as JSON, e.g. '{"Sheet Name": "Slack Name"}'.
    # Never hard-code names here — keep them in .env (gitignored).
    name_aliases: dict[str, str] = field(default_factory=dict)

    # Tab holding the name ↔ initials roster for each Slack group's role rows.
    roster_tab_by_group: dict[str, str] = field(default_factory=lambda: {
        "os-night-shift":         "OS",
        "os-day-shift":           "OS",
        "summit-sup-sci":         "SupSci",
        TAILGATE_GROUP:           "Tailgate",
    })

    # Roster position in each tab (0-based start rows):
    # OS names A12:A, SupSci A7:A, Tailgate A5:A; initials in column B.
    roster_layouts: dict[str, RosterLayout] = field(default_factory=lambda: {
        "OS":       RosterLayout(start_row=11),
        "SupSci":   RosterLayout(start_row=6),
        "Tailgate": RosterLayout(start_row=4),
    })

    @classmethod
    def from_env(cls) -> Settings:
        s = cls()
        raw_sheet_ids = os.environ.get("SHIFT_SHEET_IDS", "").strip()
        if raw_sheet_ids:
            s.sheet_ids = parse_sheet_ids(raw_sheet_ids)
        s.sheet_id = os.environ.get("SHIFT_SHEET_ID", "").strip()
        raw_lookahead = os.environ.get("SHEET_LOOKAHEAD_DAYS", "").strip()
        if raw_lookahead:
            try:
                s.sheet_lookahead_days = int(raw_lookahead)
            except ValueError:
                raise ValueError(
                    f"SHEET_LOOKAHEAD_DAYS must be a whole number of days, got {raw_lookahead!r}."
                ) from None
        s.slack_bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
        raw_google_token = os.environ.get("GSPREAD_TOKEN_JSON", "").strip()
        if raw_google_token:
            s.google_token = parse_google_token(raw_google_token)
        overrides = {
            "summit-sup-sci": os.environ.get("SLACK_GROUP_SUPSCI", ""),
            "os-day-shift":   os.environ.get("SLACK_GROUP_DAY", ""),
            "os-night-shift": os.environ.get("SLACK_GROUP_NIGHT", ""),
            TAILGATE_GROUP:   os.environ.get("SLACK_GROUP_TAILGATE", ""),
        }
        s.slack_group_overrides = {k: v for k, v in overrides.items() if v}
        s.slack_status_channel = os.environ.get("SLACK_STATUS_CHANNEL", "")
        s.tailgate_reminder_channel = os.environ.get("TAILGATE_REMINDER_CHANNEL", "").strip()
        raw_aliases = os.environ.get("NAME_ALIASES", "")
        if raw_aliases:
            parsed = json.loads(raw_aliases)
            s.name_aliases = {k.lower(): v.lower() for k, v in parsed.items()}
        return s

    def sheet_id_for(self, year: int) -> str:
        """Return the spreadsheet id for ``year``.

        Raises ``SheetNotConfiguredError`` if ``SHIFT_SHEET_IDS`` has no entry
        for that year (and the deprecated ``SHIFT_SHEET_ID`` is not set).
        """
        if self.sheet_ids:
            try:
                return self.sheet_ids[year]
            except KeyError:
                configured = ", ".join(str(y) for y in sorted(self.sheet_ids))
                raise SheetNotConfiguredError(
                    f"No shifts spreadsheet configured for {year} "
                    f"(SHIFT_SHEET_IDS has: {configured}). "
                    f'Add an entry like "{year}": "<sheet id>".'
                ) from None
        if self.sheet_id:
            return self.sheet_id
        raise SheetNotConfiguredError("SHIFT_SHEET_IDS is required.")

    def missing_upcoming_year(self, today: date) -> int | None:
        """Return the next year that is due soon but has no spreadsheet, else None.

        "Due soon" means ``today + sheet_lookahead_days`` falls in that year.
        Only applies to ``SHIFT_SHEET_IDS``; the deprecated single
        ``SHIFT_SHEET_ID`` covers every year.
        """
        if not self.sheet_ids or self.sheet_lookahead_days <= 0:
            return None
        ahead = today + timedelta(days=self.sheet_lookahead_days)
        for year in range(today.year + 1, ahead.year + 1):
            if year not in self.sheet_ids:
                return year
        return None

    def tailgate_row(self) -> int:
        """0-based Summary row of the morning tailgate rotation."""
        for row, (_, handle) in self.summary_layout.role_rows.items():
            if handle == TAILGATE_GROUP:
                return row
        raise ValueError(f"No Summary row is mapped to @{TAILGATE_GROUP}.")

    def validate(self) -> None:
        if not self.sheet_ids and not self.sheet_id:
            raise ValueError("SHIFT_SHEET_IDS is required.")
        if not self.slack_bot_token:
            raise ValueError("SLACK_BOT_TOKEN is required.")
