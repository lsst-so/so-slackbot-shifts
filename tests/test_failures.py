"""Tests for spreadsheet failure handling and Slack alerts (no network)."""

from datetime import date
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError
from gspread.exceptions import SpreadsheetNotFound, WorksheetNotFound

from so_shifts_slackbot import cli
from so_shifts_slackbot.config import Settings
from so_shifts_slackbot.io.sheets import SheetReadError, describe_read_error, fetch_summary

_IDS = {2026: "sheet-2026", 2027: "sheet-2027"}


def _settings(**kwargs) -> Settings:
    s = Settings(sheet_ids=dict(_IDS), slack_bot_token="xoxb-test")
    for k, v in kwargs.items():
        setattr(s, k, v)
    return s


# ---------------------------------------------------------------------------
# missing_upcoming_year
# ---------------------------------------------------------------------------

def test_no_warning_when_next_year_is_configured():
    assert _settings().missing_upcoming_year(date(2026, 12, 15)) is None


def test_warns_in_december_when_next_year_is_missing():
    s = _settings()
    assert s.missing_upcoming_year(date(2027, 12, 2)) == 2028


def test_no_warning_before_the_lookahead_window():
    s = _settings()
    assert s.missing_upcoming_year(date(2027, 11, 1)) is None


def test_lookahead_zero_disables_the_warning():
    s = _settings(sheet_lookahead_days=0)
    assert s.missing_upcoming_year(date(2027, 12, 30)) is None


def test_no_warning_with_deprecated_single_sheet_id():
    s = Settings(sheet_id="old", slack_bot_token="x")
    assert s.missing_upcoming_year(date(2027, 12, 30)) is None


def test_lookahead_days_from_env(monkeypatch):
    monkeypatch.setenv("SHIFT_SHEET_IDS", '{"2026": "a"}')
    monkeypatch.setenv("SHEET_LOOKAHEAD_DAYS", "10")
    assert Settings.from_env().sheet_lookahead_days == 10
    monkeypatch.setenv("SHEET_LOOKAHEAD_DAYS", "ten")
    with pytest.raises(ValueError, match="SHEET_LOOKAHEAD_DAYS"):
        Settings.from_env()


# ---------------------------------------------------------------------------
# describe_read_error / fetch_summary
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("exc, expected", [
    (SpreadsheetNotFound(), "Could not find the 2027 shifts spreadsheet"),
    (PermissionError(), "Permission denied"),
    (WorksheetNotFound("Summary"), "A tab is missing"),
    (RefreshError("invalid_grant"), "OAuth token"),
])
def test_describe_read_error(exc, expected):
    msg = describe_read_error(exc, 2027)
    assert expected in msg
    assert "sheet-2027" not in msg  # never leak the sheet id into Slack


@pytest.mark.parametrize("exc", [
    SpreadsheetNotFound(),
    PermissionError(),
    RefreshError("invalid_grant"),
])
def test_fetch_summary_wraps_open_errors(exc):
    client = MagicMock()
    client.open_by_key.side_effect = exc
    with pytest.raises(SheetReadError):
        fetch_summary(_settings(), client=client, target_date=date(2027, 1, 5))
    client.open_by_key.assert_called_once_with("sheet-2027")


def test_fetch_summary_wraps_missing_tab():
    client = MagicMock()
    client.open_by_key.return_value.worksheet.side_effect = WorksheetNotFound("Summary")
    with pytest.raises(SheetReadError, match="tab is missing"):
        fetch_summary(_settings(), client=client, target_date=date(2026, 6, 1))


# ---------------------------------------------------------------------------
# CLI: alert the channel on failure
# ---------------------------------------------------------------------------

@pytest.fixture
def run_env(monkeypatch):
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    for var in ("SHIFT_SHEET_ID", "NAME_ALIASES", "SHEET_LOOKAHEAD_DAYS", "GSPREAD_TOKEN_JSON"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SHIFT_SHEET_IDS", '{"2026": "sheet-2026", "2027": "sheet-2027"}')
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_STATUS_CHANNEL", "#shifts-bot")
    posted = []
    monkeypatch.setattr(cli, "make_client", lambda settings: "client")
    monkeypatch.setattr(
        cli, "post_failure",
        lambda client, channel, d, msg: posted.append((channel, d, msg)),
    )
    return posted


def test_cli_posts_alert_when_year_is_not_configured(run_env):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--date", "2028-01-03"])
    assert exit_info.value.code == 1
    assert run_env == [("#shifts-bot", date(2028, 1, 3), run_env[0][2])]
    assert "2028" in run_env[0][2]


def test_cli_posts_alert_when_sheet_cannot_be_read(run_env, monkeypatch):
    def boom(settings, *, target_date):
        raise SheetReadError("Permission denied opening the 2027 shifts spreadsheet")
    monkeypatch.setattr(cli, "fetch_summary", boom)
    with pytest.raises(SystemExit):
        cli.main(["--date", "2027-01-05"])
    assert len(run_env) == 1
    assert "Permission denied" in run_env[0][2]


@pytest.mark.parametrize("flag", ["--dry-run", "--sheet-only"])
def test_cli_does_not_alert_on_test_runs(run_env, flag):
    with pytest.raises(SystemExit):
        cli.main(["--date", "2028-01-03", flag])
    assert run_env == []


def test_cli_does_not_touch_slack_groups_after_a_failed_read(run_env, monkeypatch):
    def boom(settings, *, target_date):
        raise SheetReadError("x")
    sync = MagicMock()
    monkeypatch.setattr(cli, "fetch_summary", boom)
    monkeypatch.setattr(cli, "sync", sync)
    with pytest.raises(SystemExit):
        cli.main(["--date", "2027-01-05"])
    sync.assert_not_called()


# ---------------------------------------------------------------------------
# Date missing from the date row
# ---------------------------------------------------------------------------

def _serial(d: date) -> str:
    return str((d - date(1899, 12, 30)).days)


def _fake_open(monkeypatch, summary_grid):
    from so_shifts_slackbot.io import sheets
    grids = {"Summary": summary_grid, "OS": [], "SupSci": [], "Tailgate": []}
    monkeypatch.setattr(sheets, "fetch_grid", lambda ws: grids[ws.title])
    client = MagicMock()
    client.open_by_key.return_value.worksheet.side_effect = lambda name: MagicMock(title=name)
    return client


def test_fetch_summary_raises_when_date_not_in_sheet(monkeypatch):
    summary = [[], ["", "", "", _serial(date(2027, 1, 1)), _serial(date(2027, 1, 2))]]
    client = _fake_open(monkeypatch, summary)
    with pytest.raises(SheetReadError, match="2027-01-05 is not in the date row"):
        fetch_summary(_settings(), client=client, target_date=date(2027, 1, 5))


def test_fetch_summary_reads_each_roster_tab_once(monkeypatch):
    d = date(2027, 1, 5)
    summary = [[""] * 4 for _ in range(16)]
    summary[1][3] = _serial(d)
    client = _fake_open(monkeypatch, summary)
    fetch_summary(_settings(), client=client, target_date=d)
    opened = [c.args[0] for c in client.open_by_key.return_value.worksheet.call_args_list]
    assert opened == ["Summary", "Tailgate", "OS", "SupSci"]


def test_fetch_summary_returns_sheet_warnings(monkeypatch):
    d = date(2027, 1, 5)
    summary = [[""] * 4 for _ in range(16)]
    summary[1][3] = _serial(d)
    summary[15][3] = "ZZ"  # SupSci row with initials not in the roster
    client = _fake_open(monkeypatch, summary)
    assignments, warnings = fetch_summary(_settings(), client=client, target_date=d)
    assert assignments == []
    assert any("unknown initials 'ZZ'" in w for w in warnings)


# ---------------------------------------------------------------------------
# CLI: sheet warnings, crashes and configuration errors reach Slack
# ---------------------------------------------------------------------------

@pytest.fixture
def summaries(monkeypatch):
    posted = []
    monkeypatch.setattr(
        cli, "post_result",
        lambda client, channel, result: posted.append((channel, result)),
    )
    return posted


def test_cli_posts_sheet_warnings_even_with_no_assignments(run_env, summaries, monkeypatch):
    monkeypatch.setattr(
        cli, "fetch_summary",
        lambda settings, *, target_date: ([], ["unknown initials 'ZZ'"]),
    )
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--date", "2027-01-05"])
    assert exit_info.value.code == 0
    assert len(summaries) == 1
    assert summaries[0][1].skipped == ["unknown initials 'ZZ'"]


def test_cli_adds_sheet_warnings_to_the_run_summary(run_env, summaries, monkeypatch):
    from so_shifts_slackbot.models import ShiftAssignment, SyncResult
    a = ShiftAssignment(date(2027, 1, 5), "Summit Support Scientist", "summit-sup-sci", ("A B",))
    monkeypatch.setattr(
        cli, "fetch_summary", lambda settings, *, target_date: ([a], ["'!' in row 8"])
    )
    monkeypatch.setattr(
        cli, "sync",
        lambda settings, assignments, dry_run: SyncResult(
            date=date.today(), skipped=["slack warn"]
        ),
    )
    cli.main(["--date", "2027-01-05"])
    result = summaries[0][1]
    assert result.skipped == ["'!' in row 8", "slack warn"]
    assert result.date == date(2027, 1, 5)


def test_cli_posts_crash_alert_without_sheet_id(run_env, monkeypatch):
    def crash(settings, *, target_date):
        raise ConnectionError("failed to reach https://sheets.googleapis.com/v4/spreadsheets/sheet-2027")
    monkeypatch.setattr(cli, "fetch_summary", crash)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--date", "2027-01-05"])
    assert exit_info.value.code == 1
    message = run_env[0][2]
    assert message.startswith("Shift sync crashed: ConnectionError")
    assert "sheet-2027" not in message and "<sheet id>" in message


def test_cli_posts_config_error_alert(run_env, monkeypatch):
    monkeypatch.setenv("SHIFT_SHEET_IDS", """'{"2026": "sheet-2026"}'""")  # quoted, as in .env
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--date", "2026-12-04"])
    assert exit_info.value.code == 1
    assert run_env[0][2].startswith(
        "Shift sync configuration error: SHIFT_SHEET_IDS is not valid JSON"
    )


def test_cli_no_config_alert_on_dry_run(run_env, monkeypatch):
    monkeypatch.setenv("SHIFT_SHEET_IDS", "{oops")
    with pytest.raises(SystemExit):
        cli.main(["--date", "2026-12-04", "--dry-run"])
    assert run_env == []
