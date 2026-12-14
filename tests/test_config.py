"""Tests for per-year spreadsheet configuration (pure — no network)."""

from datetime import date

import pytest

from so_shifts_slackbot.config import (
    Settings,
    SheetNotConfiguredError,
    parse_sheet_ids,
)

_IDS = '{"2026": "sheet-2026", "2027": "sheet-2027"}'


# ---------------------------------------------------------------------------
# parse_sheet_ids
# ---------------------------------------------------------------------------

def test_parse_sheet_ids_maps_years_to_ids():
    assert parse_sheet_ids(_IDS) == {2026: "sheet-2026", 2027: "sheet-2027"}


def test_parse_sheet_ids_strips_whitespace():
    assert parse_sheet_ids('{"2026": "  sheet-2026  "}') == {2026: "sheet-2026"}


@pytest.mark.parametrize("raw", [
    "not json",
    '["sheet-2026"]',
    '{"twenty-six": "sheet-2026"}',
    '{"2026": ""}',
    '{"2026": 123}',
])
def test_parse_sheet_ids_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        parse_sheet_ids(raw)


# ---------------------------------------------------------------------------
# Settings.from_env / sheet_id_for
# ---------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    for var in ("SHIFT_SHEET_IDS", "SHIFT_SHEET_ID", "SLACK_BOT_TOKEN", "GSPREAD_TOKEN_JSON",
                "SLACK_GROUP_SUPSCI", "SLACK_GROUP_DAY", "SLACK_GROUP_NIGHT",
                "SLACK_GROUP_TAILGATE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    return monkeypatch


def test_sheet_id_for_picks_the_file_for_the_year(env):
    env.setenv("SHIFT_SHEET_IDS", _IDS)
    s = Settings.from_env()
    s.validate()
    assert s.sheet_id_for(2026) == "sheet-2026"
    assert s.sheet_id_for(2027) == "sheet-2027"


def test_year_boundary_reads_each_date_from_its_own_file(env):
    # Dec 31 and Jan 1 appear in both yearly files; each must come from its own year.
    env.setenv("SHIFT_SHEET_IDS", _IDS)
    s = Settings.from_env()
    assert s.sheet_id_for(date(2026, 12, 31).year) == "sheet-2026"
    assert s.sheet_id_for(date(2027, 1, 1).year) == "sheet-2027"


def test_missing_year_raises_clear_error(env):
    env.setenv("SHIFT_SHEET_IDS", _IDS)
    s = Settings.from_env()
    with pytest.raises(SheetNotConfiguredError, match="2028"):
        s.sheet_id_for(2028)


def test_sheet_ids_take_precedence_over_deprecated_single_id(env):
    env.setenv("SHIFT_SHEET_IDS", _IDS)
    env.setenv("SHIFT_SHEET_ID", "old-sheet")
    s = Settings.from_env()
    assert s.sheet_id_for(2027) == "sheet-2027"
    with pytest.raises(SheetNotConfiguredError):
        s.sheet_id_for(2028)


def test_deprecated_single_id_still_works_for_any_year(env):
    env.setenv("SHIFT_SHEET_ID", "old-sheet")
    s = Settings.from_env()
    s.validate()
    assert s.sheet_id_for(2026) == "old-sheet"
    assert s.sheet_id_for(2030) == "old-sheet"


def test_validate_requires_a_sheet_id(env):
    s = Settings.from_env()
    with pytest.raises(ValueError, match="SHIFT_SHEET_IDS"):
        s.validate()


def test_from_env_rejects_malformed_sheet_ids(env):
    env.setenv("SHIFT_SHEET_IDS", "{oops")
    with pytest.raises(ValueError, match="SHIFT_SHEET_IDS"):
        Settings.from_env()


def test_tailgate_group_override_from_env(env):
    env.setenv("SHIFT_SHEET_IDS", _IDS)
    env.setenv("SLACK_GROUP_TAILGATE", "dev-morning-tailgate")
    s = Settings.from_env()
    assert s.slack_group_overrides == {"morning-tailgate-shift": "dev-morning-tailgate"}
