"""Tests for moving the tailgate group ahead and the day-before reminder (RSO-1247)."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest

from so_shifts_slackbot import cli
from so_shifts_slackbot.config import TAILGATE_GROUP, Settings, SheetNotConfiguredError
from so_shifts_slackbot.io import sheets
from so_shifts_slackbot.io.sheets import SheetReadError, fetch_next_tailgate, find_next_tailgate
from so_shifts_slackbot.io.slack import tailgate_reminder_text
from so_shifts_slackbot.models import GroupUpdate, ShiftAssignment, SyncResult

ROW = 4  # Summary row of the morning tailgate
ROSTER = {"PV": "Paulina Venegas", "DS": "Dana Smith"}


def _serial(d: date) -> str:
    return str((d - date(1899, 12, 30)).days)


def _summary(cells: dict[date, str]) -> list[list[str]]:
    """A Summary grid: dates in row 2 from column D, tailgate cells in row 5."""
    days = sorted(cells)
    grid = [[""] * (3 + len(days)) for _ in range(16)]
    for i, d in enumerate(days):
        grid[1][3 + i] = _serial(d)
        grid[ROW][3 + i] = cells[d]
    return grid


def _roster_grid(roster: dict[str, str]) -> list[list[str]]:
    grid = [["", ""] for _ in range(4)]
    for initials, name in roster.items():
        grid += [[name, initials], ["", ""]]
    return grid


def _find(cells, after, days=31):
    return find_next_tailgate(
        _summary(cells), ROSTER,
        after=after, until=after + timedelta(days=days),
        layout=Settings().summary_layout, row=ROW,
    )


# Mon 14 Dec 2026 … Mon 21 Dec 2026
MON, TUE, FRI, SAT, SUN, NEXT_MON = (
    date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 18),
    date(2026, 12, 19), date(2026, 12, 20), date(2026, 12, 21),
)


# ---------------------------------------------------------------------------
# find_next_tailgate (pure)
# ---------------------------------------------------------------------------

def test_next_meeting_is_tomorrow():
    meeting, assignment, warnings = _find({MON: "PV", TUE: "DS"}, after=MON)
    assert meeting == TUE
    assert assignment == ShiftAssignment(TUE, "Morning Tailgate", TAILGATE_GROUP, ("Dana Smith",))
    assert warnings == []


@pytest.mark.parametrize("empty", ["-", "", "x", "X"])
def test_days_without_a_meeting_are_skipped(empty):
    cells = {FRI: "PV", SAT: empty, SUN: "-", NEXT_MON: "DS"}
    meeting, assignment, _ = _find(cells, after=FRI)
    assert meeting == NEXT_MON
    assert assignment.assignees == ("Dana Smith",)


def test_error_cell_stops_the_search_with_a_warning():
    meeting, assignment, warnings = _find({TUE: "!", FRI: "DS"}, after=MON)
    assert (meeting, assignment) == (TUE, None)
    assert "'!'" in warnings[0]


def test_unknown_initials_stop_the_search_with_a_warning():
    meeting, assignment, warnings = _find({TUE: "ZZ", FRI: "DS"}, after=MON)
    assert (meeting, assignment) == (TUE, None)
    assert "unknown initials 'ZZ'" in warnings[0]


def test_no_meeting_in_range():
    assert _find({TUE: "-", FRI: "DS"}, after=MON, days=3) == (None, None, [])


def test_the_day_itself_is_not_next():
    meeting, _, _ = _find({MON: "PV", TUE: "DS"}, after=date(2026, 12, 13))
    assert meeting == MON


# ---------------------------------------------------------------------------
# fetch_next_tailgate (fake spreadsheets)
# ---------------------------------------------------------------------------

def _settings(**kwargs) -> Settings:
    s = Settings(sheet_ids={2026: "sheet-2026", 2027: "sheet-2027"}, slack_bot_token="xoxb-test")
    for k, v in kwargs.items():
        setattr(s, k, v)
    return s


def _fake_client(monkeypatch, summaries: dict[str, list[list[str]]]):
    """Each sheet id gets its own Summary grid and the same Tailgate roster."""
    def fetch(ws):
        sheet_id, tab = ws.title
        return summaries[sheet_id] if tab == "Summary" else _roster_grid(ROSTER)

    monkeypatch.setattr(sheets, "fetch_grid", fetch)
    client = MagicMock()

    def open_by_key(sheet_id):
        spreadsheet = MagicMock()
        spreadsheet.worksheet.side_effect = lambda tab: MagicMock(title=(sheet_id, tab))
        return spreadsheet

    client.open_by_key.side_effect = open_by_key
    return client


def _opened(client):
    return [c.args[0] for c in client.open_by_key.call_args_list]


def test_fetch_finds_the_meeting_in_this_year(monkeypatch):
    client = _fake_client(monkeypatch, {"sheet-2026": _summary({MON: "PV", TUE: "DS"})})
    meeting, assignment, _ = fetch_next_tailgate(_settings(), after=MON, client=client)
    assert meeting == TUE
    assert assignment.assignees == ("Dana Smith",)
    assert _opened(client) == ["sheet-2026"]  # next year's file is not needed


def test_fetch_crosses_new_year_and_ignores_copied_january_columns(monkeypatch):
    dec30, dec31, jan4 = date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4)
    client = _fake_client(monkeypatch, {
        # The 2026 file also shows next January, but those columns are copies:
        # only the 2027 file counts for 2027 dates.
        "sheet-2026": _summary({dec30: "DS", dec31: "-", jan4: "PV"}),
        "sheet-2027": _summary({dec31: "-", date(2027, 1, 1): "-", jan4: "DS"}),
    })
    meeting, assignment, _ = fetch_next_tailgate(_settings(), after=dec30, client=client)
    assert meeting == jan4
    assert assignment.assignees == ("Dana Smith",)
    assert _opened(client) == ["sheet-2026", "sheet-2027"]


def test_fetch_on_new_years_eve_reads_only_next_year(monkeypatch):
    dec31, jan1 = date(2026, 12, 31), date(2027, 1, 1)
    client = _fake_client(monkeypatch, {"sheet-2027": _summary({dec31: "-", jan1: "PV"})})
    meeting, _, _ = fetch_next_tailgate(_settings(), after=dec31, client=client)
    assert meeting == jan1
    assert _opened(client) == ["sheet-2027"]


def test_fetch_needs_next_years_file_when_this_year_has_no_meeting_left(monkeypatch):
    dec30 = date(2026, 12, 30)
    summary = _summary({dec30: "DS", date(2026, 12, 31): "-"})
    client = _fake_client(monkeypatch, {"sheet-2026": summary})
    settings = _settings(sheet_ids={2026: "sheet-2026"})
    with pytest.raises(SheetNotConfiguredError, match="2027"):
        fetch_next_tailgate(settings, after=dec30, client=client)


def test_fetch_raises_when_tomorrow_is_not_in_the_date_row(monkeypatch):
    client = _fake_client(monkeypatch, {"sheet-2026": _summary({MON: "PV", FRI: "DS"})})
    with pytest.raises(SheetReadError, match="2026-12-15 is not in the date row"):
        fetch_next_tailgate(_settings(), after=MON, client=client)


def test_fetch_none_within_lookahead(monkeypatch):
    client = _fake_client(monkeypatch, {"sheet-2026": _summary({TUE: "-", NEXT_MON: "DS"})})
    settings = _settings(tailgate_lookahead_days=3)
    assert fetch_next_tailgate(settings, after=MON, client=client) == (None, None, [])


# ---------------------------------------------------------------------------
# Reminder text
# ---------------------------------------------------------------------------

def test_reminder_mentions_the_group_and_the_day():
    text = tailgate_reminder_text("S0123", TUE)
    assert "<!subteam^S0123>" in text
    assert "tomorrow, Tuesday 15 December" in text


# ---------------------------------------------------------------------------
# CLI --next-tailgate
# ---------------------------------------------------------------------------

def _assignment(day: date) -> ShiftAssignment:
    return ShiftAssignment(day, "Morning Tailgate", TAILGATE_GROUP, ("Dana Smith",))


UPDATE = GroupUpdate(TAILGATE_GROUP, "S0123", ("U1",), ("Dana Smith",))


@pytest.fixture
def slack(monkeypatch):
    """Fake the sheet and Slack; record what the CLI does."""
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    for var in ("SHIFT_SHEET_ID", "NAME_ALIASES", "GSPREAD_TOKEN_JSON", "SLACK_GROUP_TAILGATE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SHIFT_SHEET_IDS", '{"2026": "sheet-2026", "2027": "sheet-2027"}')
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_STATUS_CHANNEL", "#shifts-bot")
    monkeypatch.setenv("TAILGATE_REMINDER_CHANNEL", "#rso-tailgate-coordination")

    state = MagicMock()
    state.next = (TUE, _assignment(TUE), [])
    state.sync_result = lambda: SyncResult(date=date.today(), updates=[UPDATE])
    state.reminder_error = None
    state.synced, state.reminders, state.summaries, state.failures = [], [], [], []

    monkeypatch.setattr(cli, "make_client", lambda settings: "client")
    monkeypatch.setattr(cli, "fetch_next_tailgate", lambda settings, *, after: (
        state.next[0], state.next[1], list(state.next[2]),
    ))

    def fake_sync(settings, assignments, dry_run):
        state.synced.append((assignments, dry_run))
        return state.sync_result()

    monkeypatch.setattr(cli, "sync", fake_sync)

    def fake_remind(client, channel, group_id, meeting):
        state.reminders.append((channel, group_id, meeting))
        return state.reminder_error

    monkeypatch.setattr(cli, "post_tailgate_reminder", fake_remind)
    monkeypatch.setattr(cli, "post_result", lambda c, ch, result: state.summaries.append(result))
    monkeypatch.setattr(cli, "post_failure", lambda c, ch, d, msg: state.failures.append(msg))
    return state


def _main(*args):
    cli.main(["--next-tailgate", *args])


def test_cli_moves_the_group_and_reminds_the_day_before(slack):
    _main("--date", MON.isoformat())
    assignments, dry_run = slack.synced[0]
    assert [a.assignees for a in assignments] == [("Dana Smith",)]
    assert dry_run is False
    assert slack.reminders == [("#rso-tailgate-coordination", "S0123", TUE)]
    summary = slack.summaries[0]
    assert summary.date == TUE
    assert summary.notes == [":bell: Reminder posted in #rso-tailgate-coordination"]


def test_cli_moves_the_group_but_does_not_remind_two_days_ahead(slack):
    # Friday after the meeting: the group moves to Monday's person already,
    # the reminder waits until Sunday (the calendar day before).
    slack.next = (NEXT_MON, _assignment(NEXT_MON), [])
    _main("--date", FRI.isoformat())
    assert len(slack.synced) == 1
    assert slack.reminders == []


def test_cli_reminds_on_sunday_for_monday(slack):
    slack.next = (NEXT_MON, _assignment(NEXT_MON), [])
    _main("--date", SUN.isoformat())
    assert slack.reminders == [("#rso-tailgate-coordination", "S0123", NEXT_MON)]


def test_cli_no_reminder_flag(slack):
    _main("--date", MON.isoformat(), "--no-reminder")
    assert len(slack.synced) == 1
    assert slack.reminders == []


def test_cli_no_reminder_channel_configured(slack, monkeypatch):
    monkeypatch.delenv("TAILGATE_REMINDER_CHANNEL")
    _main("--date", MON.isoformat())
    assert slack.reminders == []
    assert slack.summaries[0].skipped == []


def test_cli_no_reminder_when_the_group_was_not_updated(slack):
    slack.sync_result = lambda: SyncResult(
        date=date.today(), skipped=["@morning-tailgate-shift: no members resolved"],
    )
    _main("--date", MON.isoformat())
    assert slack.reminders == []
    assert any("No tailgate reminder posted" in w for w in slack.summaries[0].skipped)


def test_cli_reminder_failure_is_an_error(slack):
    slack.reminder_error = "Could not post the tailgate reminder in #x: not_in_channel"
    with pytest.raises(SystemExit) as exit_info:
        _main("--date", MON.isoformat())
    assert exit_info.value.code == 1
    assert slack.summaries[0].errors == [slack.reminder_error]


def test_cli_dry_run_does_not_post_the_reminder(slack, capsys):
    _main("--date", MON.isoformat(), "--dry-run")
    assert slack.synced[0][1] is True
    assert slack.reminders == []
    assert slack.summaries == []  # no status post on test runs
    assert "<!subteam^S0123>" in capsys.readouterr().out


def test_cli_sheet_only_touches_nothing(slack, capsys):
    _main("--date", MON.isoformat(), "--sheet-only")
    assert slack.synced == [] and slack.reminders == []
    assert "would be posted" in capsys.readouterr().out


def test_cli_bad_cell_tomorrow_warns_and_keeps_the_group(slack):
    slack.next = (TUE, None, ["sheet error on 2026-12-15, row 5 (Morning Tailgate)"])
    with pytest.raises(SystemExit) as exit_info:
        _main("--date", MON.isoformat())
    assert exit_info.value.code == 0
    assert slack.synced == [] and slack.reminders == []
    skipped = slack.summaries[0].skipped
    assert skipped[0].startswith("sheet error")
    assert "No tailgate reminder posted for 2026-12-15" in skipped[1]


def test_cli_no_meeting_found_warns(slack):
    slack.next = (None, None, [])
    with pytest.raises(SystemExit):
        _main("--date", MON.isoformat())
    assert slack.synced == []
    warning = slack.summaries[0].skipped[0]
    assert "No morning tailgate found in the 31 days after 2026-12-14" in warning


def test_cli_sheet_read_error_alerts(slack, monkeypatch):
    def boom(settings, *, after):
        raise SheetReadError("Permission denied opening the 2026 shifts spreadsheet")
    monkeypatch.setattr(cli, "fetch_next_tailgate", boom)
    with pytest.raises(SystemExit) as exit_info:
        _main("--date", MON.isoformat())
    assert exit_info.value.code == 1
    assert "Permission denied" in slack.failures[0]
    assert slack.synced == []
