"""Tests for the Google token setting and unattended auth (no network)."""

import json
from datetime import date
from unittest.mock import MagicMock

import pytest

from so_shifts_slackbot import cli
from so_shifts_slackbot.config import Settings, parse_google_token
from so_shifts_slackbot.io import sheets
from so_shifts_slackbot.io.sheets import SheetReadError, fetch_summary

_TOKEN = {
    "client_id": "id.apps.googleusercontent.com",
    "client_secret": "s3cret-value",
    "refresh_token": "1//refresh-value",
    "token_uri": "https://oauth2.googleapis.com/token",
    "scopes": ["https://www.googleapis.com/auth/spreadsheets"],
}


# ---------------------------------------------------------------------------
# parse_google_token / Settings.from_env
# ---------------------------------------------------------------------------

def test_parse_google_token_accepts_authorized_user_json():
    assert parse_google_token(json.dumps(_TOKEN)) == _TOKEN


@pytest.mark.parametrize("raw, match", [
    ('{"client_id": "x", "client_secret": "s3cret-value"', "not valid JSON"),
    ('["1//refresh-value"]', "JSON object"),
    (json.dumps({**_TOKEN, "refresh_token": ""}), "missing refresh_token"),
])
def test_parse_google_token_rejects_bad_input_without_echoing_it(raw, match):
    with pytest.raises(ValueError, match=match) as exc_info:
        parse_google_token(raw)
    message = str(exc_info.value)
    assert "s3cret-value" not in message  # may be posted to Slack
    assert "refresh-value" not in message


@pytest.fixture
def env(monkeypatch):
    for var in ("SHIFT_SHEET_ID", "NAME_ALIASES", "SHEET_LOOKAHEAD_DAYS", "GSPREAD_TOKEN_JSON"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SHIFT_SHEET_IDS", '{"2026": "sheet-2026"}')
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    return monkeypatch


def test_from_env_reads_google_token(env):
    env.setenv("GSPREAD_TOKEN_JSON", json.dumps(_TOKEN))
    s = Settings.from_env()
    assert s.google_token == _TOKEN
    assert "s3cret-value" not in repr(s)


def test_from_env_without_google_token(env):
    assert Settings.from_env().google_token == {}


def test_cli_alerts_on_malformed_google_token_without_leaking_it(env, monkeypatch):
    env.setenv("GSPREAD_TOKEN_JSON", '{"client_secret": "s3cret-value", ')
    env.setenv("SLACK_STATUS_CHANNEL", "#shifts-bot")
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "make_client", lambda settings: "client")
    posted = []
    monkeypatch.setattr(cli, "post_failure", lambda client, ch, d, msg: posted.append(msg))
    with pytest.raises(SystemExit):
        cli.main([])
    assert len(posted) == 1
    assert "GSPREAD_TOKEN_JSON" in posted[0]
    assert "s3cret-value" not in posted[0]


# ---------------------------------------------------------------------------
# authorize
# ---------------------------------------------------------------------------

def _settings(**kwargs) -> Settings:
    return Settings(sheet_ids={2026: "sheet-2026"}, slack_bot_token="xoxb-test", **kwargs)


def test_authorize_uses_token_from_env_and_skips_browser(monkeypatch):
    gspread_authorize = MagicMock()
    monkeypatch.setattr(sheets.gspread, "authorize", gspread_authorize)
    monkeypatch.setattr(sheets.gspread, "oauth", MagicMock(side_effect=AssertionError("browser")))
    assert sheets.authorize(_settings(google_token=dict(_TOKEN))) is gspread_authorize.return_value
    (creds,), _ = gspread_authorize.call_args
    assert creds.refresh_token == "1//refresh-value"


def test_unattended_run_without_token_fails_clearly(monkeypatch, tmp_path):
    monkeypatch.setattr(sheets, "DEFAULT_AUTHORIZED_USER_FILENAME", tmp_path / "missing.json")
    monkeypatch.setattr(sheets.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sheets.gspread, "oauth", MagicMock(side_effect=AssertionError("browser")))
    with pytest.raises(SheetReadError, match="GSPREAD_TOKEN_JSON"):
        fetch_summary(_settings(), target_date=date(2026, 6, 1))


def test_cached_token_file_is_still_used_locally(monkeypatch, tmp_path):
    token_file = tmp_path / "authorized_user.json"
    token_file.write_text(json.dumps(_TOKEN))
    monkeypatch.setattr(sheets, "DEFAULT_AUTHORIZED_USER_FILENAME", token_file)
    monkeypatch.setattr(sheets.sys.stdin, "isatty", lambda: False, raising=False)
    client = MagicMock()
    monkeypatch.setattr(sheets.gspread, "oauth", lambda: client)
    assert sheets.authorize(_settings()) is client
