"""Tests for the long-running service (scheduling, child runs, alerts)."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from so_shifts_slackbot import service
from so_shifts_slackbot.service import ServiceSettings, local_today, next_run, sync_command

SCL = ZoneInfo("America/Santiago")
EIGHT = time(8, 0)
ONE_PM = time(13, 0)


# --- settings -----------------------------------------------------------------

def _clear(monkeypatch):
    for var in ("SYNC_TIME", "TAILGATE_TIME", "SYNC_TIMEZONE", "SYNC_ON_START",
                "SYNC_TIMEOUT_SECONDS"):
        monkeypatch.delenv(var, raising=False)


def test_settings_defaults(monkeypatch):
    _clear(monkeypatch)
    s = ServiceSettings.from_env()
    assert s.sync_time == EIGHT
    assert s.tailgate_time == ONE_PM
    assert s.tz.key == "America/Santiago"
    assert s.sync_on_start is True
    assert s.timeout_seconds == 600


def test_settings_from_env(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("SYNC_TIME", "07:30")
    monkeypatch.setenv("SYNC_TIMEZONE", "UTC")
    monkeypatch.setenv("SYNC_ON_START", "false")
    monkeypatch.setenv("SYNC_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("TAILGATE_TIME", "14:15")
    s = ServiceSettings.from_env()
    assert (s.sync_time, s.tz.key, s.sync_on_start, s.timeout_seconds, s.tailgate_time) == (
        time(7, 30), "UTC", False, 120, time(14, 15),
    )


@pytest.mark.parametrize(
    ("var", "value", "match"),
    [
        ("SYNC_TIME", "8am", "SYNC_TIME"),
        ("SYNC_TIME", "25:00", "SYNC_TIME"),
        ("TAILGATE_TIME", "1pm", "TAILGATE_TIME"),
        ("SYNC_TIMEZONE", "Mars/Olympus", "SYNC_TIMEZONE"),
        ("SYNC_ON_START", "maybe", "SYNC_ON_START"),
        ("SYNC_TIMEOUT_SECONDS", "0", "SYNC_TIMEOUT_SECONDS"),
        ("SYNC_TIMEOUT_SECONDS", "ten", "SYNC_TIMEOUT_SECONDS"),
    ],
)
def test_settings_rejects_bad_values(monkeypatch, var, value, match):
    _clear(monkeypatch)
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError, match=match):
        ServiceSettings.from_env()


# --- scheduling ---------------------------------------------------------------

def test_next_run_later_today():
    now = datetime(2026, 12, 9, 7, 59, tzinfo=SCL)
    assert next_run(now, EIGHT, SCL) == datetime(2026, 12, 9, 8, 0, tzinfo=SCL)


def test_next_run_at_or_after_time_is_tomorrow():
    for now in (
        datetime(2026, 12, 9, 8, 0, tzinfo=SCL),
        datetime(2026, 12, 9, 15, 0, tzinfo=SCL),
    ):
        assert next_run(now, EIGHT, SCL) == datetime(2026, 12, 10, 8, 0, tzinfo=SCL)


def test_next_run_from_utc_clock():
    # 02:00 UTC on Dec 10 is still Dec 9 evening in Santiago (UTC-3 in summer).
    now = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    target = next_run(now, EIGHT, SCL)
    assert target.date() == date(2026, 12, 10)
    assert target.astimezone(UTC) == datetime(2026, 12, 10, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now_utc", "expected_utc"),
    [
        # Chile winter time ends on Sat 2026-09-05 at 24:00 (clocks jump to 01:00).
        # Saturday evening: the next 08:00 is Sunday, already UTC-3.
        (datetime(2026, 9, 5, 23, 0, tzinfo=UTC),
         datetime(2026, 9, 6, 11, 0, tzinfo=UTC)),
        # Chile summer time ends on Sat 2026-04-04 at 24:00 (clocks go back to 23:00).
        # Saturday evening: the next 08:00 is Sunday, already UTC-4.
        (datetime(2026, 4, 4, 23, 0, tzinfo=UTC),
         datetime(2026, 4, 5, 12, 0, tzinfo=UTC)),
    ],
)
def test_next_run_across_dst_change(now_utc, expected_utc):
    target = next_run(now_utc, EIGHT, SCL)
    assert target.astimezone(UTC) == expected_utc
    assert target.astimezone(SCL).time() == EIGHT


def test_local_today_uses_the_time_zone_not_utc():
    late_evening = datetime(2026, 12, 10, 1, 30, tzinfo=UTC)  # Dec 9, 22:30 in Chile
    assert local_today(SCL, late_evening) == date(2026, 12, 9)


def test_wait_until_returns_false_when_stopped():
    stop = threading.Event()
    stop.set()
    far = datetime(2099, 1, 1, tzinfo=UTC)
    assert service.wait_until(far, stop) is False


def test_wait_until_past_target_returns_true():
    assert service.wait_until(datetime(2000, 1, 1, tzinfo=UTC), threading.Event())


# --- child process ------------------------------------------------------------

def test_sync_command():
    day = date(2026, 12, 9)
    assert sync_command(day) == [
        sys.executable, "-m", "so_shifts_slackbot.cli", "--date", "2026-12-09",
    ]
    assert sync_command(day, dry_run=True, verbose=True)[-2:] == ["--dry-run", "-v"]
    assert sync_command(day, extra=("--next-tailgate",))[-1] == "--next-tailgate"


@pytest.fixture
def alerts(monkeypatch):
    sent: list[tuple[date, str]] = []
    monkeypatch.setattr(service, "_alert", lambda day, msg: sent.append((day, msg)))
    return sent


def _fake_run(monkeypatch, *, returncode=0, raises=None):
    calls = []

    def fake(cmd, timeout, check):
        calls.append((cmd, timeout))
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode)

    monkeypatch.setattr(service.subprocess, "run", fake)
    return calls


DAY = date(2026, 12, 9)


def test_run_sync_success_does_not_alert(monkeypatch, alerts):
    calls = _fake_run(monkeypatch, returncode=0)
    assert service.run_sync(DAY, timeout_seconds=600) == 0
    assert calls[0][1] == 600
    assert "--date" in calls[0][0]
    assert alerts == []


def test_run_sync_failure_leaves_alert_to_child(monkeypatch, alerts):
    _fake_run(monkeypatch, returncode=1)
    assert service.run_sync(DAY, timeout_seconds=600) == 1
    assert alerts == []


def test_run_sync_timeout_alerts(monkeypatch, alerts):
    _fake_run(monkeypatch, raises=subprocess.TimeoutExpired(["x"], 600))
    assert service.run_sync(DAY, timeout_seconds=600) is None
    assert len(alerts) == 1
    assert alerts[0][0] == DAY
    assert "timed out after 600 s" in alerts[0][1]


def test_run_sync_killed_alerts(monkeypatch, alerts):
    _fake_run(monkeypatch, returncode=-signal.SIGKILL)
    service.run_sync(DAY, timeout_seconds=600)
    assert len(alerts) == 1
    assert "killed by SIGKILL (out of memory?)" in alerts[0][1]


def test_run_sync_killed_while_stopping_does_not_alert(monkeypatch, alerts):
    _fake_run(monkeypatch, returncode=-signal.SIGTERM)
    stopping = threading.Event()
    stopping.set()
    service.run_sync(DAY, timeout_seconds=600, stopping=stopping)
    assert alerts == []


def test_run_sync_label_names_the_job(monkeypatch, alerts):
    _fake_run(monkeypatch, raises=subprocess.TimeoutExpired(["x"], 600))
    service.run_sync(DAY, timeout_seconds=600, label="Tailgate update")
    assert alerts[0][1].startswith("Tailgate update timed out")


def test_run_sync_cannot_start_alerts(monkeypatch, alerts):
    _fake_run(monkeypatch, raises=FileNotFoundError("python"))
    assert service.run_sync(DAY, timeout_seconds=600) is None
    assert "could not start" in alerts[0][1]


def test_run_sync_dry_run_never_alerts(monkeypatch, alerts):
    _fake_run(monkeypatch, raises=subprocess.TimeoutExpired(["x"], 600))
    service.run_sync(DAY, timeout_seconds=600, dry_run=True)
    assert alerts == []


def test_run_sync_real_child_process(monkeypatch, alerts):
    """A real child process: the exit code comes back and memory is reported."""
    monkeypatch.setattr(
        service, "sync_command",
        lambda day, **kw: [sys.executable, "-c", "import sys; sys.exit(3)"],
    )
    assert service.run_sync(DAY, timeout_seconds=30) == 3
    assert "largest sync peak" in service.memory_report()


# --- main loop ----------------------------------------------------------------

def _settings(sync_on_start=True):
    return ServiceSettings(
        sync_time=EIGHT, tz=SCL, sync_on_start=sync_on_start, timeout_seconds=600,
        tailgate_time=ONE_PM,
    )


def _local(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=SCL)


@pytest.fixture
def jobs(monkeypatch):
    """Record (date, extra args) of every child run instead of running it."""
    runs: list[tuple[date, tuple[str, ...]]] = []
    monkeypatch.setattr(
        service, "run_sync",
        lambda day, *, extra=(), **kw: runs.append((day, tuple(extra))),
    )
    return runs


def _run_serve(monkeypatch, settings, start, wakes):
    """Serve from ``start`` (local); wake ``wakes`` times, then stop. Returns targets."""
    clock = [start]
    targets: list[datetime] = []
    monkeypatch.setattr(service, "_now", lambda: clock[0].astimezone(UTC))

    def fake_wait(target, stop_event):
        if len(targets) == wakes:
            stop_event.set()
            return False
        targets.append(target)
        clock[0] = target
        return True

    monkeypatch.setattr(service, "wait_until", fake_wait)
    service.serve(settings, threading.Event())
    return [t.astimezone(SCL) for t in targets]


TAILGATE = ("--next-tailgate",)
TAILGATE_QUIET = ("--next-tailgate", "--no-reminder")


def test_serve_morning_start_syncs_then_runs_both_jobs(monkeypatch, jobs):
    targets = _run_serve(monkeypatch, _settings(), _local(7, 0), wakes=3)
    assert [t.time() for t in targets] == [EIGHT, ONE_PM, EIGHT]
    assert jobs == [
        (DAY, ()),                         # start-up sync
        (DAY, ()),                         # 08:00
        (DAY, TAILGATE),                   # 13:00, with the reminder
        (date(2026, 12, 10), ()),          # 08:00 next day
    ]


def test_serve_afternoon_start_moves_tailgate_without_reminder(monkeypatch, jobs):
    targets = _run_serve(monkeypatch, _settings(), _local(15, 30), wakes=1)
    assert jobs[:2] == [(DAY, ()), (DAY, TAILGATE_QUIET)]
    assert targets[0] == _local(8, 0, date(2026, 12, 10))


def test_serve_start_just_before_tailgate_time(monkeypatch, jobs):
    _run_serve(monkeypatch, _settings(), _local(12, 59), wakes=1)
    assert jobs == [(DAY, ()), (DAY, TAILGATE)]


def test_serve_without_sync_on_start(monkeypatch, jobs):
    _run_serve(monkeypatch, _settings(sync_on_start=False), _local(15, 0), wakes=1)
    assert jobs == [(date(2026, 12, 10), ())]  # only the scheduled run


def test_serve_same_time_runs_sync_then_tailgate(monkeypatch, jobs):
    settings = ServiceSettings(
        sync_time=EIGHT, tz=SCL, sync_on_start=False, timeout_seconds=600,
        tailgate_time=EIGHT,
    )
    _run_serve(monkeypatch, settings, _local(7, 0), wakes=1)
    assert jobs == [(DAY, ()), (DAY, TAILGATE)]


def test_main_bad_config_alerts_and_exits(monkeypatch, alerts):
    _clear(monkeypatch)
    monkeypatch.setattr(service, "load_dotenv", lambda: None, raising=False)
    monkeypatch.setenv("SYNC_TIME", "noon")
    with pytest.raises(SystemExit) as exc:
        service.main([])
    assert exc.value.code == 1
    assert "SYNC_TIME" in alerts[0][1]
