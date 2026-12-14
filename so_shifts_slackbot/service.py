"""Long-running service: run the daily sync at a fixed local time, forever.

On the Base Test Stand the bot runs as one pod that stays up (a Kubernetes
Deployment), not as a CronJob. This module is that pod's main process:

    shifts-slackbot-service [--dry-run] [-v]

It runs two jobs a day, at local times in ``SYNC_TIMEZONE`` (default
America/Santiago):

- ``SYNC_TIME`` (default 08:00): the daily sync of every group for that date.
- ``TAILGATE_TIME`` (default 13:00, after the morning tailgate): move
  @morning-tailgate-shift to the person on the next meeting day, and post the
  reminder when that meeting is tomorrow (``cli --next-tailgate``).

With ``SYNC_ON_START`` (default on) it also syncs once at start-up, so a pod
restarted after 08:00 does not leave the groups stale until tomorrow. After
``TAILGATE_TIME`` the start-up run also moves the tailgate group ahead again,
without a reminder: a restart must not post it twice.

Memory
------
Each sync runs in a new child process (``python -m so_shifts_slackbot.cli
--date …``) that exits when it is done. The Slack and Google clients, their
SSL contexts and HTTP connection pools all live in that child, and the OS
frees them every day. This process only sleeps and starts children; it
imports only the standard library and python-dotenv (plus the Slack client if it ever has to
post an alert itself), so its memory stays flat however long it runs. The
evening-tailgate bot, one long-lived Slack process, grew about 0.4 MiB/h
(RSO-1006); this design rules out that kind of growth.

After every run the log shows this process's resident memory and the
largest child's peak, so a leak would be visible in the pod log.
"""

from __future__ import annotations

import argparse
import logging
import os
import resource
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

logger = logging.getLogger("so_shifts_slackbot.service")

# Longest single sleep. The wait is re-checked against the clock this often,
# so a clock change or a suspended node only delays the run by this much.
_MAX_SLEEP_SECONDS = 300.0

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ServiceSettings:
    sync_time: time
    tz: ZoneInfo
    sync_on_start: bool
    timeout_seconds: float
    tailgate_time: time = time(13, 0)

    @classmethod
    def from_env(cls) -> ServiceSettings:
        """Read SYNC_TIME, TAILGATE_TIME, SYNC_TIMEZONE, SYNC_ON_START and SYNC_TIMEOUT_SECONDS.

        Raises ValueError with a readable message for a bad value.
        """
        sync_time = _parse_time("SYNC_TIME", "08:00")
        tailgate_time = _parse_time("TAILGATE_TIME", "13:00")

        raw_tz = os.environ.get("SYNC_TIMEZONE", "America/Santiago").strip()
        try:
            tz = ZoneInfo(raw_tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"SYNC_TIMEZONE is not a known time zone: {raw_tz!r}") from None

        raw_start = os.environ.get("SYNC_ON_START", "true").strip().lower()
        if raw_start not in _TRUE | _FALSE:
            raise ValueError(f"SYNC_ON_START must be true or false, got {raw_start!r}")

        raw_timeout = os.environ.get("SYNC_TIMEOUT_SECONDS", "600").strip()
        try:
            timeout = float(raw_timeout)
        except ValueError:
            timeout = 0.0
        if timeout <= 0:
            raise ValueError(f"SYNC_TIMEOUT_SECONDS must be a positive number, got {raw_timeout!r}")

        return cls(
            sync_time=sync_time,
            tz=tz,
            sync_on_start=raw_start in _TRUE,
            timeout_seconds=timeout,
            tailgate_time=tailgate_time,
        )


def _parse_time(var: str, default: str) -> time:
    raw = os.environ.get(var, default).strip()
    try:
        hour, minute = (int(part) for part in raw.split(":"))
        return time(hour, minute)
    except ValueError:
        raise ValueError(f"{var} must be HH:MM (24 h), got {raw!r}") from None


def next_run(now: datetime, at: time, tz: ZoneInfo) -> datetime:
    """Return the next ``at`` local time in ``tz`` strictly after ``now`` (aware).

    Compared in UTC: Python compares and subtracts two datetimes that share a
    tzinfo as wall-clock times, which is wrong across a DST change.
    """
    now_utc = now.astimezone(UTC)
    day = now.astimezone(tz).date()
    while True:
        candidate = datetime.combine(day, at, tzinfo=tz)
        if candidate.astimezone(UTC) > now_utc:
            return candidate
        day += timedelta(days=1)


def _now() -> datetime:
    """The current time (aware, UTC). A function so tests can set the clock."""
    return datetime.now(UTC)


def local_today(tz: ZoneInfo, now: datetime | None = None) -> date:
    """Today's date in ``tz``. The container clock is UTC, so date.today() is not it."""
    return (now or datetime.now(UTC)).astimezone(tz).date()


def memory_report() -> str:
    """One line: this process's resident memory and the largest child's peak."""
    current = _current_rss_kib()
    child_peak = _peak_kib(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    own = f"{current / 1024:.1f} MiB" if current is not None else "n/a"
    return f"service RSS {own}, largest sync peak {child_peak / 1024:.1f} MiB"


def _current_rss_kib() -> int | None:
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return None  # not Linux


def _peak_kib(ru_maxrss: int) -> float:
    # ru_maxrss is KiB on Linux and bytes on macOS.
    return ru_maxrss / 1024 if sys.platform == "darwin" else float(ru_maxrss)


def sync_command(
    day: date,
    *,
    dry_run: bool = False,
    verbose: bool = False,
    extra: tuple[str, ...] = (),
) -> list[str]:
    cmd = [sys.executable, "-m", "so_shifts_slackbot.cli", "--date", day.isoformat(), *extra]
    if dry_run:
        cmd.append("--dry-run")
    if verbose:
        cmd.append("-v")
    return cmd


def run_sync(
    day: date,
    *,
    timeout_seconds: float,
    dry_run: bool = False,
    verbose: bool = False,
    stopping: threading.Event | None = None,
    extra: tuple[str, ...] = (),
    label: str = "Shift sync",
) -> int | None:
    """Run one sync in a child process. Returns its exit code, or None on timeout.

    The child posts its own alerts for everything it can see (bad sheet,
    Slack errors, crashes). This only alerts for what the child cannot report:
    it was killed (e.g. out of memory), hung past the timeout, or could not
    start.
    """
    cmd = sync_command(day, dry_run=dry_run, verbose=verbose, extra=extra)
    logger.info("Starting %s for %s", label.lower(), day)
    try:
        completed = subprocess.run(cmd, timeout=timeout_seconds, check=False)
    except subprocess.TimeoutExpired:
        message = (
            f"{label} timed out after {timeout_seconds:.0f} s and was stopped; "
            f"the Slack groups may be only partly updated."
        )
        logger.error(message)
        if not dry_run:
            _alert(day, message)
        return None
    except OSError as exc:
        message = f"{label} could not start: {type(exc).__name__}: {exc}"
        logger.error(message)
        if not dry_run:
            _alert(day, message)
        return None

    code = completed.returncode
    if code < 0 and not (stopping and stopping.is_set()):
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = str(-code)
        message = (
            f"{label} was killed by {name}"
            + (" (out of memory?)" if -code == signal.SIGKILL else "")
            + "; the Slack groups may be only partly updated."
        )
        logger.error(message)
        if not dry_run:
            _alert(day, message)
    elif code != 0:
        logger.warning("%s for %s exited with code %d (it posts its own alert)", label, day, code)
    else:
        logger.info("%s for %s finished", label, day)
    logger.info("Memory: %s", memory_report())
    return code


def _alert(day: date, message: str) -> None:
    # Imported here so the service process only loads slack_sdk when it
    # actually has to post something itself.
    from so_shifts_slackbot.cli import alert_from_env

    alert_from_env(message, day)


def wait_until(target: datetime, stop: threading.Event) -> bool:
    """Sleep until ``target``. Returns False if ``stop`` was set first."""
    target_utc = target.astimezone(UTC)
    while not stop.is_set():
        remaining = (target_utc - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return True
        stop.wait(min(remaining, _MAX_SLEEP_SECONDS))
    return False


def serve(
    settings: ServiceSettings,
    stop: threading.Event,
    *,
    dry_run: bool = False,
    verbose: bool = False,
) -> None:
    def sync(day: date) -> None:
        run_sync(
            day,
            timeout_seconds=settings.timeout_seconds,
            dry_run=dry_run,
            verbose=verbose,
            stopping=stop,
        )

    def tailgate(day: date, *, remind: bool = True) -> None:
        run_sync(
            day,
            timeout_seconds=settings.timeout_seconds,
            dry_run=dry_run,
            verbose=verbose,
            stopping=stop,
            extra=("--next-tailgate",) if remind else ("--next-tailgate", "--no-reminder"),
            label="Tailgate update",
        )

    if settings.sync_on_start:
        now = _now().astimezone(settings.tz)
        sync(now.date())
        # The daily sync just put today's tailgate person back in the group;
        # after TAILGATE_TIME the group should already hold the next one.
        if now.time() >= settings.tailgate_time and not stop.is_set():
            tailgate(now.date(), remind=False)

    jobs = [(settings.sync_time, sync), (settings.tailgate_time, tailgate)]
    while not stop.is_set():
        now = _now()
        runs = [(next_run(now, at, settings.tz), job) for at, job in jobs]
        target = min(when for when, _ in runs)
        logger.info("Next run at %s", target.isoformat(timespec="minutes"))
        if not wait_until(target, stop):
            break
        for when, job in runs:
            if when == target and not stop.is_set():
                job(target.date())


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="shifts-slackbot-service",
        description=(
            "Stay running and sync the shift Slack groups every day at SYNC_TIME "
            "(default 08:00), and move the tailgate group ahead at TAILGATE_TIME "
            "(default 13:00), in SYNC_TIMEZONE (default America/Santiago)."
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to every sync: resolve and log, but never update Slack groups.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging in each sync.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        settings = ServiceSettings.from_env()
    except ValueError as exc:
        logger.error("%s", exc)
        if not args.dry_run:
            _alert(date.today(), f"Shift sync service configuration error: {exc}")
        sys.exit(1)

    stop = threading.Event()

    def _on_signal(signum: int, _frame: object) -> None:
        logger.info("Received %s, stopping after the current sync", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    logger.info(
        "Shift sync service started: daily sync at %s, tailgate update at %s %s%s%s",
        settings.sync_time.strftime("%H:%M"),
        settings.tailgate_time.strftime("%H:%M"),
        settings.tz.key,
        ", syncing now first" if settings.sync_on_start else "",
        " (dry run)" if args.dry_run else "",
    )
    serve(settings, stop, dry_run=args.dry_run, verbose=args.verbose)
    logger.info("Shift sync service stopped")


if __name__ == "__main__":
    main()
