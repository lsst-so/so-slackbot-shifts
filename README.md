# so-slackbot-shifts

Reads the Unified Shift Schedule spreadsheet (`Summary` tab) and updates Slack user groups
with the current shift assignments:

- `@summit-sup-sci` — Support Scientist on shift
- `@os-day-shift` — Operations Specialist day shift
- `@os-night-shift` — Operations Specialist night shift
- `@morning-tailgate-shift` — person on the morning tailgate rotation

The morning tailgate group can also run a day ahead: after each meeting it
moves to the person on the next meeting day, and the day before a meeting the
bot posts a reminder that mentions the group (see [Morning tailgate](#morning-tailgate)).

Optionally posts a one-line run summary to a Slack channel, with warnings and errors in a thread.

## Setup

1. Copy `.env.example` to `.env` and fill in the required values (see below).
2. Install: `uv sync`
3. Authorize Google Sheets (one-time browser flow): `uv run shifts-slackbot --sheet-only`

## Usage

```
shifts-slackbot [--date YYYY-MM-DD] [--dry-run] [--sheet-only] [-v]
shifts-slackbot --next-tailgate [--no-reminder] [--date YYYY-MM-DD] [--dry-run] [--sheet-only] [-v]
```

| Flag | Effect |
|---|---|
| *(none)* | Live sync — reads sheet, updates Slack groups, posts summary if channel is set |
| `--dry-run` | Resolves names and plans updates but does not write to Slack |
| `--sheet-only` | Reads and prints assignments only — no Slack API calls |
| `--date YYYY-MM-DD` | Use a specific date instead of today |
| `--next-tailgate` | Only move `@morning-tailgate-shift` to the next meeting day's person, and post the reminder if that meeting is tomorrow |
| `--no-reminder` | With `--next-tailgate`: move the group, never post the reminder |
| `-v` | Enable debug logging |

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `SHIFT_SHEET_IDS` | Yes | JSON map of year → spreadsheet id, e.g. `{"2026": "<id>", "2027": "<id>"}`. See [Adding a new year](#adding-a-new-year) |
| `SLACK_BOT_TOKEN` | Yes | Bot token (`xoxb-…`) |
| `GSPREAD_TOKEN_JSON` | In a container | Contents of the Google `authorized_user.json`. Not needed on a workstation that has the cached token file. See [Google Sheets auth](#google-sheets-auth) |
| `SLACK_STATUS_CHANNEL` | No | Channel to post run summary and failure alerts to (e.g. `#shifts-bot`) |
| `TAILGATE_REMINDER_CHANNEL` | No | Channel for the morning tailgate reminder (`#rso-tailgate-coordination` in production). Empty: no reminder |
| `SHEET_LOOKAHEAD_DAYS` | No | Days ahead to check that next year's spreadsheet is configured (default `30`, `0` disables) |
| `SLACK_GROUP_SUPSCI` | No | Override the `summit-sup-sci` group handle (e.g. for testing) |
| `SLACK_GROUP_DAY` | No | Override the `os-day-shift` group handle |
| `SLACK_GROUP_NIGHT` | No | Override the `os-night-shift` group handle |
| `SLACK_GROUP_TAILGATE` | No | Override the `morning-tailgate-shift` group handle |

`SHIFT_SHEET_ID` (a single spreadsheet id) is deprecated. It is still accepted
for every year when `SHIFT_SHEET_IDS` is not set.

## Adding a new year

The Unified Summit Shifts Schedule has one spreadsheet per year. Each file also
shows the previous December and the next January, but those columns are copies
from the neighbouring year's file, so the bot always reads a date from the file
for that date's year.

To add a year (e.g. 2028):

1. Make sure the Google account behind the OAuth token can open the new file.
2. Add an entry to `SHIFT_SHEET_IDS` — locally in `.env`, and in the
   deployment's `SHIFT_SHEET_IDS` secret (BTS, and the GitHub secret while the
   Actions workflow is still in use):
   `{"2026": "<id>", "2027": "<id>", "2028": "<new id>"}`.
3. Check it: `uv run shifts-slackbot --sheet-only --date 2028-01-05`.

No code change is needed. If a date's year has no entry, the bot exits with an
error naming the missing year.

## Failure alerts

When `SLACK_STATUS_CHANNEL` is set, a live run posts a `:x:` message to that
channel, with the reason in a thread, if it cannot read the spreadsheet:

- no spreadsheet configured for the date's year,
- spreadsheet not found or not shared with the bot's Google account,
- a tab (`Summary`, `OS`, `SupSci`, `Tailgate`) is missing or renamed,
- the Google OAuth token is expired or revoked,
- the date is not in the `Summary` tab's date row (row 2),
- the settings are invalid (e.g. `SHIFT_SHEET_IDS` is not valid JSON) —
  posted as "Shift sync configuration error",
- anything else unexpected (network errors, a bug) — posted as
  "Shift sync crashed".

The bot then exits without touching any Slack group. Alerts never include the
spreadsheet id. `--dry-run` and `--sheet-only` print the error but do not post.

Sheet problems that do not stop the run — initials not found in the `OS`,
`SupSci` or `Tailgate` roster, or a `!` cell — are listed as warnings in the run summary's
thread, including on days with no assignments.

Within `SHEET_LOOKAHEAD_DAYS` (default 30) of the new year, every run also adds
a warning to the run summary if next year's spreadsheet is not in
`SHIFT_SHEET_IDS` yet.

## Slack bot scopes

The bot token needs: `usergroups:read`, `usergroups:write`, `users:read`, `chat:write`.

- `usergroups:write` requires a paid Slack workspace.
- `chat:write` is only needed if `SLACK_STATUS_CHANNEL` or `TAILGATE_REMINDER_CHANNEL` is set. The bot must be invited to those channels.

## Google Sheets auth

The bot uses a Google OAuth user token. On a workstation it is cached at
`~/.config/gspread/authorized_user.json` after the one-time browser sign-in. If
`so-shifts-supsci` has already been authorized on the same machine, no re-auth is
needed.

In a container there is no browser and no token file: set
`GSPREAD_TOKEN_JSON` to the contents of `authorized_user.json`. It takes
precedence over the file. A run with neither, outside an interactive terminal,
fails with a "No Google token" alert instead of waiting for a browser.

## Morning tailgate

Every day at 13:00 Chile time (`TAILGATE_TIME`), after the morning tailgate,
the service runs `shifts-slackbot --next-tailgate --date <today>`. When
running it by hand, pass the Chile date: the default, `date.today()`, is the
machine's date (UTC in CI and containers).

1. It finds the next meeting day after that date in the `Summary` tab's
   tailgate row. Days marked `-`, `x` or blank have no meeting (weekends,
   holidays) and are skipped; near New Year the next year's file is read.
2. It sets `@morning-tailgate-shift` to that day's person. So on Friday
   afternoon the group already holds Monday's person.
3. If that meeting is the next day, it posts a reminder in
   `TAILGATE_REMINDER_CHANNEL` that mentions the group. The reminder goes out
   on the calendar day before, weekends and holidays included (on Sunday for
   a Monday meeting).

If the next meeting's cell is `!` or unknown initials, or the group cannot be
updated, the group keeps its last person, no reminder is posted (it would
mention the wrong person), and a warning goes to the status channel.

The daily sync still sets the group to the day's person on meeting days, the
same person the afternoon run set the day before, so a missed afternoon run is
fixed before the meeting. A service that starts after 13:00 moves the group
ahead again but does not post the reminder, so a restart never posts it twice.

The bot must be a member of the reminder channel (`/invite @<bot>`), or the
reminder fails with `not_in_channel` and an alert is posted.

## Scheduling

`shifts-slackbot` syncs once and exits. `shifts-slackbot-service` stays
running and syncs every day at 08:00 Chile time (`SYNC_TIME`,
`SYNC_TIMEZONE`), plus once at start-up. At 13:00 (`TAILGATE_TIME`) it moves
the morning tailgate group ahead and posts the reminder (previous section).
Each sync runs in a short-lived child
process, so the service's memory does not grow over time.

The service is deployed as a Kubernetes Deployment on the Base Test Stand from
the image `ghcr.io/lsst-so/so-slackbot-shifts`: see
[docs/deployment.md](docs/deployment.md). Until that is live, the GitHub Actions
workflow runs it daily ([docs/github-actions.md](docs/github-actions.md)).

To run the image locally:

```bash
docker build -t shifts-slackbot .
docker run --rm --env-file .env \
  -e GSPREAD_TOKEN_JSON="$(cat ~/.config/gspread/authorized_user.json)" \
  shifts-slackbot shifts-slackbot --sheet-only
```

Without a command the container starts the service.

`.env` must be in Docker's format for this: one line per variable, no quotes.
