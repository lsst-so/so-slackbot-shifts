"""Google Sheets adapter — read the Summary tab and roster tabs.

This is the only module that imports gspread. All parsing functions are pure
(take plain grids, return plain objects) so they are unit-testable without auth.

Auth: OAuth user credentials. Containers and CI pass the token in
GSPREAD_TOKEN_JSON; on a workstation, gspread.oauth() authorizes once in a
browser and caches the token at ~/.config/gspread/.

The spreadsheet is chosen per year with Settings.sheet_id_for(target_date.year):
one Unified Summit Shifts Schedule file per year.

Cells are fetched with UNFORMATTED_VALUE so date cells come back as integer
serials, converted by _to_date() via the Google Sheets origin (1899-12-30).
"""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta
from typing import Any

import gspread
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.oauth2.credentials import Credentials
from gspread.auth import DEFAULT_AUTHORIZED_USER_FILENAME
from gspread.exceptions import (
    APIError,
    GSpreadException,
    SpreadsheetNotFound,
    WorksheetNotFound,
)
from gspread.utils import ValueRenderOption

from so_shifts_slackbot.config import TAILGATE_GROUP, RosterLayout, Settings, SummaryLayout
from so_shifts_slackbot.models import ShiftAssignment

logger = logging.getLogger(__name__)

_SHEETS_ORIGIN = date(1899, 12, 30)


class SheetReadError(RuntimeError):
    """The shifts spreadsheet for a year could not be opened or read."""


def describe_read_error(exc: BaseException, year: int) -> str:
    """Turn a gspread / Google auth exception into a short, actionable message.

    The message names the year but not the spreadsheet id, because it is
    posted to Slack.
    """
    where = f"the {year} shifts spreadsheet"
    if isinstance(exc, SpreadsheetNotFound):
        return (
            f"Could not find {where} — check its id in SHIFT_SHEET_IDS, "
            f"and that the bot's Google account can open it."
        )
    if isinstance(exc, PermissionError):
        return (
            f"Permission denied opening {where} — share it with the bot's Google account."
        )
    if isinstance(exc, WorksheetNotFound):
        return f"A tab is missing in {where} ({exc}) — was it renamed?"
    if isinstance(exc, DefaultCredentialsError):
        return (
            f"No Google token to read {where} — set GSPREAD_TOKEN_JSON to the "
            f"contents of authorized_user.json."
        )
    if isinstance(exc, GoogleAuthError):
        return (
            f"Google sign-in failed while reading {where} ({exc}) — the OAuth token "
            f"may be expired or revoked; re-authorize and update GSPREAD_TOKEN_JSON."
        )
    if isinstance(exc, APIError):
        return f"Google Sheets API error reading {where}: {exc}"
    return f"Could not read {where}: {type(exc).__name__}: {exc}"
# Nobody on shift: "-" or blank. "X" marks a day with no meeting/shift (e.g.
# no morning tailgate on a holiday). The group keeps its last members.
_EMPTY = {"-", "", "x", "X"}
_ERROR = {"!"}


def _normalize_name(name: str) -> str:
    """Flip 'Surname, Given' to 'Given Surname' for consistent name format."""
    if "," in name:
        surname, given = name.split(",", 1)
        return f"{given.strip()} {surname.strip()}"
    return name


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _stringify(value: Any) -> str:
    return "" if value is None else str(value)


def _to_date(value: str) -> date | None:
    """Convert a stringified Sheets cell to a date.

    Handles integer serials (stored as "46196" or "46196.0"), ISO strings,
    and a few common formatted strings.
    """
    value = value.strip()
    if not value:
        return None
    try:
        return _SHEETS_ORIGIN + timedelta(days=int(float(value)))
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def fetch_grid(worksheet: gspread.Worksheet) -> list[list[str]]:
    """Fetch a worksheet as a stringified grid with UNFORMATTED_VALUE."""
    raw = worksheet.get_all_values(value_render_option=ValueRenderOption.unformatted)
    return [[_stringify(cell) for cell in row] for row in raw]


# ---------------------------------------------------------------------------
# Pure parsing — no gspread, testable with fixture grids
# ---------------------------------------------------------------------------

def parse_roster(grid: list[list[str]], layout: RosterLayout) -> dict[str, str]:
    """Build {initials: full_name} from a two-rows-per-person roster grid.

    Reads every ``layout.row_stride`` rows starting at ``layout.start_row``,
    taking the name from ``layout.name_col`` and initials from
    ``layout.initials_col``. Stops at the first blank name cell.
    """
    result: dict[str, str] = {}
    row = layout.start_row
    while row < len(grid):
        name = grid[row][layout.name_col].strip() if layout.name_col < len(grid[row]) else ""
        if not name:
            break
        initials = grid[row][layout.initials_col].strip() if layout.initials_col < len(grid[row]) else ""
        if initials:
            result[initials] = _normalize_name(name)
        row += layout.row_stride
    return result


def parse_date_row(
    grid: list[list[str]],
    date_row: int,
    col_start: int,
) -> dict[int, date]:
    """Return {col_index: date} for every parseable date in the date header row."""
    if date_row >= len(grid):
        return {}
    result: dict[int, date] = {}
    for col, cell in enumerate(grid[date_row]):
        if col < col_start:
            continue
        d = _to_date(cell)
        if d is not None:
            result[col] = d
    return result


def parse_summary_grid(
    summary: list[list[str]],
    rosters: dict[str, dict[str, str]],
    target_date: date,
    layout: SummaryLayout,
) -> tuple[list[ShiftAssignment], list[str]]:
    """Extract shift assignments for ``target_date`` from the raw Summary grid.

    ``rosters`` maps each Slack group handle to the ``{initials: full name}``
    roster used to resolve its role rows.

    Returns ``(assignments, warnings)``. Warnings are non-fatal issues such as
    unknown initials or data errors (``!``) in the sheet. The caller decides
    whether to log or surface them.
    """
    col_by_date = {d: col for col, d in parse_date_row(summary, layout.date_row, layout.date_col_start).items()}

    if target_date not in col_by_date:
        return [], []

    col = col_by_date[target_date]
    assignments: list[ShiftAssignment] = []
    warnings: list[str] = []

    for row_idx, (role_label, group_handle) in layout.role_rows.items():
        if row_idx >= len(summary):
            continue
        row = summary[row_idx]
        if col >= len(row):
            continue

        cell = row[col].strip()

        if cell in _EMPTY:
            continue

        if cell in _ERROR:
            warnings.append(
                f"sheet error on {target_date}, row {row_idx + 1} ({role_label}): "
                f"'!' indicates multiple assignees in a single-person role"
            )
            continue

        full_name = rosters.get(group_handle, {}).get(cell)
        if full_name is None:
            warnings.append(
                f"unknown initials '{cell}' on {target_date}, row {row_idx + 1} ({role_label}): "
                f"not found in roster"
            )
            continue

        assignments.append(ShiftAssignment(
            date=target_date,
            role=role_label,
            group_handle=group_handle,
            assignees=(full_name,),
        ))

    return assignments, warnings


def find_next_tailgate(
    summary: list[list[str]],
    roster: dict[str, str],
    *,
    after: date,
    until: date,
    layout: SummaryLayout,
    row: int,
) -> tuple[date | None, ShiftAssignment | None, list[str]]:
    """Find the first morning tailgate after ``after``, up to ``until`` (inclusive).

    A day with ``-``, blank or ``x`` in the tailgate row has no meeting
    (weekends, holidays) and is skipped. Only dates of the grid's own year
    should be passed in the range: the caller limits ``after``/``until``.

    Returns ``(meeting_date, assignment, warnings)``. ``meeting_date`` is None
    if there is no meeting in the range. ``assignment`` is None, with a
    warning, if that day's cell cannot be resolved (``!``, unknown initials):
    the search stops there rather than skipping to a later person.
    """
    single_row = SummaryLayout(
        date_row=layout.date_row,
        date_col_start=layout.date_col_start,
        role_rows={row: layout.role_rows[row]},
    )
    days = sorted(
        (d, col)
        for col, d in parse_date_row(summary, layout.date_row, layout.date_col_start).items()
        if after < d <= until
    )
    for day, col in days:
        cells = summary[row] if row < len(summary) else []
        cell = cells[col].strip() if col < len(cells) else ""
        if cell in _EMPTY:
            continue
        assignments, warnings = parse_summary_grid(
            summary, {TAILGATE_GROUP: roster}, day, single_row,
        )
        return day, (assignments[0] if assignments else None), warnings
    return None, None, []


# ---------------------------------------------------------------------------
# Network entry points
# ---------------------------------------------------------------------------

def authorize(settings: Settings) -> gspread.Client:
    """Return a gspread client for the configured Google account.

    Uses ``GSPREAD_TOKEN_JSON`` when set (containers, CI). Otherwise uses the
    cached token file, or opens the one-time browser sign-in, but only from an
    interactive terminal: unattended, a missing token is an auth error so the
    run fails with a clear alert instead of waiting on a browser.
    """
    if settings.google_token:
        creds = Credentials.from_authorized_user_info(settings.google_token)
        return gspread.authorize(creds)
    interactive = sys.stdin is not None and sys.stdin.isatty()
    if not interactive and not DEFAULT_AUTHORIZED_USER_FILENAME.exists():
        raise DefaultCredentialsError("no GSPREAD_TOKEN_JSON and no cached token file")
    return gspread.oauth()


def _roster_tabs(settings: Settings) -> list[str]:
    """Roster tabs needed for the Summary role rows, in first-use order."""
    handles = [handle for _, handle in settings.summary_layout.role_rows.values()]
    tabs = [settings.roster_tab_by_group[h] for h in handles if h in settings.roster_tab_by_group]
    return list(dict.fromkeys(tabs))


def _read_tabs(
    settings: Settings,
    client: gspread.Client | None,
    year: int,
    roster_tabs: list[str],
) -> tuple[list[list[str]], dict[str, list[list[str]]]]:
    """Read the Summary tab and ``roster_tabs`` of the ``year`` spreadsheet.

    Raises ``SheetNotConfiguredError`` or ``SheetReadError`` (see fetch_summary).
    """
    sheet_id = settings.sheet_id_for(year)
    logger.debug("Using the %d shifts spreadsheet (%s)", year, sheet_id)
    try:
        client = client or authorize(settings)
        spreadsheet = client.open_by_key(sheet_id)
        summary_grid = fetch_grid(spreadsheet.worksheet(settings.summary_tab_name))
        roster_grids = {tab: fetch_grid(spreadsheet.worksheet(tab)) for tab in roster_tabs}
    except (GSpreadException, PermissionError, GoogleAuthError) as exc:
        raise SheetReadError(describe_read_error(exc, year)) from exc
    return summary_grid, roster_grids


def _check_date_row(settings: Settings, summary_grid: list[list[str]], day: date) -> None:
    """Raise SheetReadError if ``day`` is not in the Summary date row (layout changed?)."""
    layout = settings.summary_layout
    dates_in_sheet = parse_date_row(summary_grid, layout.date_row, layout.date_col_start).values()
    if day not in dates_in_sheet:
        raise SheetReadError(
            f"{day} is not in the date row (row {layout.date_row + 1}) of the "
            f"Summary tab in the {day.year} shifts spreadsheet — were columns "
            f"added, removed, or is the date row empty?"
        )


def fetch_summary(
    settings: Settings,
    *,
    client: gspread.Client | None = None,
    target_date: date | None = None,
) -> tuple[list[ShiftAssignment], list[str]]:
    """Read the Summary tab and the roster tabs (OS, SupSci, Tailgate) for ``target_date``.

    Returns ``(assignments, warnings)``. Warnings are non-fatal sheet issues
    (unknown initials, ``!`` cells) that the caller should surface in Slack.
    The spreadsheet is the one configured for ``target_date.year``.

    Raises ``SheetNotConfiguredError`` (a ``ValueError``) if no spreadsheet is
    configured for that year, and ``SheetReadError`` if it cannot be opened or
    read (not found, no permission, missing tab, expired Google token) or if
    ``target_date`` is not in the Summary tab's date row.
    """
    target_date = target_date or date.today()
    summary_grid, roster_grids = _read_tabs(
        settings, client, target_date.year, _roster_tabs(settings),
    )
    _check_date_row(settings, summary_grid, target_date)

    roster_by_tab = {
        tab: parse_roster(grid, settings.roster_layouts[tab]) for tab, grid in roster_grids.items()
    }
    rosters = {
        handle: roster_by_tab[tab] for handle, tab in settings.roster_tab_by_group.items()
        if tab in roster_by_tab
    }

    assignments, warnings = parse_summary_grid(
        summary_grid, rosters, target_date, settings.summary_layout,
    )
    for w in warnings:
        logger.warning(w)

    return assignments, warnings


def fetch_next_tailgate(
    settings: Settings,
    *,
    after: date,
    client: gspread.Client | None = None,
) -> tuple[date | None, ShiftAssignment | None, list[str]]:
    """Find the next morning tailgate after ``after`` in the spreadsheets.

    Looks up to ``settings.tailgate_lookahead_days`` ahead. Each date is read
    from its own year's spreadsheet, so near New Year the next year's file is
    opened too (only if no meeting is left in the current one).

    Returns ``(meeting_date, assignment, warnings)`` as find_next_tailgate.
    Raises ``SheetNotConfiguredError`` / ``SheetReadError`` like fetch_summary.
    """
    until = after + timedelta(days=settings.tailgate_lookahead_days)
    row = settings.tailgate_row()
    roster_tab = settings.roster_tab_by_group[TAILGATE_GROUP]
    tomorrow = after + timedelta(days=1)
    client = client or _authorize_wrapped(settings, tomorrow.year)

    for year in range(tomorrow.year, until.year + 1):
        summary_grid, roster_grids = _read_tabs(settings, client, year, [roster_tab])
        if year == tomorrow.year:
            _check_date_row(settings, summary_grid, tomorrow)
        roster = parse_roster(roster_grids[roster_tab], settings.roster_layouts[roster_tab])
        meeting, assignment, warnings = find_next_tailgate(
            summary_grid, roster,
            after=max(after, date(year, 1, 1) - timedelta(days=1)),
            until=min(until, date(year, 12, 31)),
            layout=settings.summary_layout,
            row=row,
        )
        if meeting is not None:
            for w in warnings:
                logger.warning(w)
            return meeting, assignment, warnings
    return None, None, []


def _authorize_wrapped(settings: Settings, year: int) -> gspread.Client:
    try:
        return authorize(settings)
    except GoogleAuthError as exc:
        raise SheetReadError(describe_read_error(exc, year)) from exc
