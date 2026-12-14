# Deploying on the Base Test Stand (BTS)

The bot runs on the BTS as a long-running service: a Kubernetes
**Deployment** with one pod, in the same Phalanx setup as
`so-evening-tailgate`. The pod stays up and syncs the Slack groups every day at
08:00 Chile time, and moves the morning tailgate group ahead (with the
day-before reminder) at 13:00. It replaces the GitHub Actions daily sync
(`.github/workflows/daily-sync.yml`), which stays live until this is deployed.

A CronJob was the first plan. A service that stays up is simpler to run on
Phalanx (Tiago's advice), so the image now runs `shifts-slackbot-service`.

## Image

`.github/workflows/docker.yaml` builds the `Dockerfile` on every pull request
and pushes to **`ghcr.io/lsst-so/so-slackbot-shifts`** on every push to `main`
(tags `latest`, `main`, `sha-<short sha>`) and on `v*` version tags
(`X.Y.Z`, `X.Y`). Pin a version tag or a `sha-` tag in the deployment.

The first push creates the package on GHCR. Make it readable by the BTS, either
public or with an image pull secret.

The image's default command is `shifts-slackbot-service`. The one-shot CLI is
in the image too, for checks:
`docker run … ghcr.io/lsst-so/so-slackbot-shifts shifts-slackbot --sheet-only`,
or `kubectl exec deploy/so-slackbot-shifts -- shifts-slackbot --dry-run` in
the running pod. The image needs no volume and writes nothing to disk.

## How the service runs

- **Daily sync** at `SYNC_TIME` in `SYNC_TIMEZONE` (default 08:00
  `America/Santiago`). The time zone keeps it at 08:00 local time across
  Chile's DST changes. The date synced is the Chile date, not the container's
  UTC date.
- **Morning tailgate** at `TAILGATE_TIME` (default 13:00, after the meeting):
  `@morning-tailgate-shift` moves to the person on the next meeting day, and
  a reminder is posted in `TAILGATE_REMINDER_CHANNEL` when that meeting is
  tomorrow. See the README's "Morning tailgate" section.
- **Sync at start-up** (`SYNC_ON_START`, default on). A pod that restarts or is
  upgraded after 08:00 updates the groups straight away instead of leaving them
  stale until the next morning. Syncing twice in one day is harmless: it sets
  the same members. Each start-up therefore posts one extra summary to the
  status channel, which also confirms that a deployment works. After 13:00
  the start-up run also moves the tailgate group ahead, without a reminder.
- **Each sync is a child process** (`python -m so_shifts_slackbot.cli`) that
  exits when it is done. A sync that runs longer than `SYNC_TIMEOUT_SECONDS`
  (default 600, the same 10-minute cap as the Actions workflow) is stopped and
  an alert is posted.
- **Stopping.** On SIGTERM the service finishes the sync in progress, if any,
  and exits. A sync usually takes a few seconds, well inside the default
  30-second grace period.

## Memory

The evening-tailgate bot grew about 0.4 MiB/h in production (RSO-1006). Most
of that came from slack_sdk building a new SSL context, which reloads the CA
bundle, on every connection. This bot avoids that in two ways:

1. **Nothing long-lived holds the clients.** The Slack and Google clients, their
   SSL contexts and HTTP connection pools exist only in the daily child
   process, and the OS frees them when it exits. The service process itself
   only sleeps and starts children. It does not load slack_sdk or gspread
   unless it has to post an alert itself.
2. **One shared SSL context** for every Slack client within a sync (the same
   fix as RSO-1006).

After every sync the pod log has a line like:

```
INFO so_shifts_slackbot.service: Memory: service RSS 21.0 MiB, largest sync peak 53.8 MiB
```

(Numbers from a local run of the image; the container used about 17 MiB
between syncs.) The service RSS should stay the same from day to day. In a local soak test of 300
back-to-back syncs, about ten months of daily runs, it did not grow. The pod's memory in
Grafana should be flat between syncs, with a short peak during each sync.

## Configuration

All settings are environment variables (see `.env.example` for details).

**Secrets** (Vault):

| Variable | Contents |
|---|---|
| `SLACK_BOT_TOKEN` | Slack bot token (`xoxb-…`) |
| `GSPREAD_TOKEN_JSON` | Full contents of the Google `authorized_user.json` (OAuth user token; holds a refresh token) |
| `SHIFT_SHEET_IDS` | JSON map of year → spreadsheet id, e.g. `{"2026": "<id>", "2027": "<id>"}`. Kept secret like the Actions secret; add an entry each new year |
| `NAME_ALIASES` | JSON map of sheet names → Slack names. Contains personal names. Optional |

The service reads its environment once, at start-up. After changing a secret
(for example a new year in `SHIFT_SHEET_IDS`), restart the pod.

**Plain values:**

| Variable | Value |
|---|---|
| `SLACK_STATUS_CHANNEL` | The bot's status channel (run summary + failure alerts) |
| `TAILGATE_REMINDER_CHANNEL` | `#rso-tailgate-coordination` (invite the bot to it). Empty: no reminder |
| `SYNC_TIME` | Optional, default `08:00` (24 h, local time) |
| `TAILGATE_TIME` | Optional, default `13:00` (24 h, local time) |
| `SYNC_TIMEZONE` | Optional, default `America/Santiago` |
| `SYNC_ON_START` | Optional, default `true` |
| `SYNC_TIMEOUT_SECONDS` | Optional, default `600` |
| `SHEET_LOOKAHEAD_DAYS` | Optional, default `30` |
| `SLACK_GROUP_SUPSCI`, `SLACK_GROUP_DAY`, `SLACK_GROUP_NIGHT`, `SLACK_GROUP_TAILGATE` | Only for testing: point at test groups instead of the real ones |

## Example manifest

A plain Kubernetes version, to turn into the Phalanx chart:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: so-slackbot-shifts
spec:
  replicas: 1                # never more: two pods would sync twice
  strategy:
    type: Recreate           # stop the old pod before the new one starts
  selector:
    matchLabels: {app: so-slackbot-shifts}
  template:
    metadata:
      labels: {app: so-slackbot-shifts}
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
      containers:
        - name: shifts-slackbot
          image: ghcr.io/lsst-so/so-slackbot-shifts:<tag>
          envFrom:
            - secretRef:
                name: so-slackbot-shifts  # the four secrets above
          env:
            - name: SLACK_STATUS_CHANNEL
              value: "<status channel>"
            - name: TAILGATE_REMINDER_CHANNEL
              value: "#rso-tailgate-coordination"
          resources:
            requests: {cpu: 10m, memory: 64Mi}
            limits: {memory: 256Mi}
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
```

The memory limit covers the peak of one sync. If a sync is ever killed for
going over it, the service posts "Shift sync was killed by SIGKILL (out of
memory?)" and keeps running.

## Cut-over

1. **Test run.** Deploy with `SLACK_GROUP_SUPSCI` / `SLACK_GROUP_DAY` /
   `SLACK_GROUP_NIGHT` / `SLACK_GROUP_TAILGATE` set to the test groups. The
   start-up sync runs at once: check the pod log and the summary in the status channel.
   Point `TAILGATE_REMINDER_CHANNEL` at a test channel too, so the 13:00
   reminder does not reach #rso-tailgate-coordination yet.
2. **Go live.** Remove the four group overrides and set
   `TAILGATE_REMINDER_CHANNEL` to `#rso-tailgate-coordination` (invite the bot
   first). The pod restarts and syncs the real groups.
3. **Retire the GitHub Actions daily sync** (`daily-sync.yml`) the same day.
   Until then both run, and the status channel gets two summaries a day.
4. **A day later,** check the `Memory:` log lines and the pod's memory in
   Grafana.

## Failure alerts

A failed sync posts ":x: Shift sync failed … — see thread" to
`SLACK_STATUS_CHANNEL` and leaves the groups untouched (see the README). The
service adds alerts for what a sync cannot report itself: it timed out, was
killed, or could not start. A bad `SYNC_*` setting is posted as "Shift sync
service configuration error" and the pod exits, so Kubernetes shows it in
`CrashLoopBackOff`.

If the service process itself crashes, Kubernetes restarts the pod, and the
start-up sync covers that day. Nothing alerts if the pod is down for a long
time (for example, the BTS is offline); watch the daily summary in the
status channel.
