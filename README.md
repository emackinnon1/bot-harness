# Account-Centered Operations

The dashboard at `http://127.0.0.1:8080` now starts with an account overview.
Sign in using `DASHBOARD_TOKEN`; the token is not embedded in HTML. Private reads
and mutations require authentication. Browser sessions use a one-hour HttpOnly,
SameSite cookie and CSRF checks. Bearer authentication remains available for
scripts; query-string tokens are retained only for legacy compatibility.

Select an account for its queue, behaviors, activity, snapshots, and durable jobs.
Forms inherit the selected account. Polling updates the view without reloading
the page or replacing open forms. Failed refreshes retain the last successful
metrics and show their age and expandable error details.

`bot-harness worker` (also `bot-harness daemon`) owns browser/API execution.
Dashboard and CLI registration submit encrypted credentials and a durable job
transactionally; restarting the dashboard does not lose pending work. Jobs are
claimed atomically with renewable leases and account exclusivity. Interrupted or
expired mutations become `outcome_unknown` and are not automatically replayed.
Queue edits and cancellations update pending jobs; successful recurrence creation
is transactional and skips missed intervals rather than bursting catch-up posts.
Worker and CLI browser sessions share exclusive profile locks.
If an account's browser profile is busy, its status job returns to `pending`
with a waiting detail and retries after 30 seconds, preserving the previous
status snapshot. The worker never interrupts the session holding the lock.
Do not delete profile lock files to force access; close the owning session
when it is safe to do so.

With accessibility capture disabled (the default), browser planning sends the
screenshot to `GROUNDING_MODEL`, which must support image input. The planner
describes visible controls, distinguishing text inside an input from a separate
label above it. For empty inputs and text editors it can target the placeholder
text rather than the field border; the grounding model supplies click coordinates.
Visual planning still uses `/v1/chat/completions`. Grounding uses
`/v1/responses` with `reasoning.effort` set per request by
`GROUNDING_REASONING_EFFORT` (default `low`; also `medium`, `high`, or `xhigh`).
The server and grounding model must support this API and effort setting.
Grounding sends the screenshot as `input_image` and validates only completed
answer text, never reasoning output. Incomplete responses, refusals, and
malformed coordinates fail explicitly. Responses are sent with `store: false`.
Grounding requires confidence of at least 0.7 and coordinates inside the viewport.
Set `GROUNDING_COORDINATE_MODE=normalized` for a model verified to return
0–1000 coordinates (such as the tested Muse Glimmer 1.5 setup). The worker
scales each axis to the screenshot's CSS-pixel viewport before checking bounds.
The default is `pixels`; the worker does not guess which scale the model used.
Invalid visual actions fail explicitly without being counted as executed.
For diagnosis, set `CAPTURE_LOW_CONFIDENCE_GROUNDING=true` and recreate the daemon.
Each low-confidence result (score from 0 up to but not including 0.7) replaces
`data/last-low-confidence-grounding.png` with the exact frame sent to grounding.
The file is owner-only and is not served by the dashboard. It may show account
or draft content. Turn the setting off and delete the local file when finished.
Typing into a form does not count as published content for duplicate detection.
Duplicate hashes are checked and recorded only for posts, comments, and replies;
form typing still passes content filtering, rate limits, and posting-hour checks.
This path uses neither DOM control extraction nor CDP accessibility. When
element references are available, text planning still uses `PLANNER_MODEL`.
AI HTTP failures include the model, each attempted response format, and the
server's response body (limited to 1,000 characters per attempt) in logs and
job details. A queued brief that fails to generate shows `AI content generation
failed` with the planner model and retry details; no publishing is attempted.
`CONTENT_GENERATION_READ_TIMEOUT_SECONDS` defaults to 300 seconds per attempt
for AI-written queue briefs and behavior content. With the existing three
attempts, repeated read timeouts can take about 15 minutes.
`VISUAL_PLANNING_READ_TIMEOUT_SECONDS` also defaults to 300 seconds per
attempt and applies only to screenshot-based planning, including when a
queue item already has exact text. Text-only planning and visual grounding
retain their 120-second read timeout.
For HTTP 400, inspect that message to distinguish image-input,
context-length, and structured-output errors rather than increasing retries.
Timeouts and parsing errors retry the same response format. Only HTTP 400
advances the fallback: planning tries `json_schema`, `json_object`, then `text`;
grounding tries `json_schema`, then `text`. Text responses still require valid
JSON matching the requested schema. Errors include exception types so an empty
timeout message is not lost.

Registration remains best-effort: planner completion is not proof of a verified
account. It leaves the account in `needs_relogin` and the job unverified until
the signed-in identity is checked manually. The dashboard handoff signal is
durable, but interactive access to the worker browser is not configured by this
change; do not treat the signal button as completing a CAPTCHA or login.

Before upgrading an existing database, stop all writers, including host CLI runs:

```sh
docker compose stop dashboard daemon
uv run bot-harness migrate --database data/harness.db
```

The command creates a SQLite-consistent private backup under `data/backups`,
applies migrations, checks integrity and foreign keys, and compares all existing
columns and rows, including encrypted credentials. Unmatched legacy records are
attached to disabled placeholder accounts, never silently assigned to default.
On validation failure the command restores the backup. Keep both the backup and
the existing encryption master key. After success, restart updated services with
`make up`; `make migrate` provides the container equivalent.

Account-ID columns and legacy string APIs remain transitional. Full table
constraint rebuilds, account-scoped behavior names, persona/instance metadata,
historical JSONL import, and automatic verified registration are follow-up work.

# Bot Harness

Dockerized Python agent that drives local AI models (via an OpenAI-compatible
HTTP endpoint on a separate LAN machine) to post, comment, and interact across
Reddit, Bluesky/Mastodon, and Instagram/TikTok.

- **Browser**: Patchright driving headed Chromium under Xvfb, persistent
  per-account profiles, x86_64 desktop persona (no ARM/Pi/headless markers).
- **Perception**: hybrid — screenshot + accessibility tree fused into one
  observation for the planner.
- **Guardrails**: rate limits, allowlists, content filters, posting hours,
  duplicate detection, kill switch (`data/KILL`), JSONL audit log. Dry-run by
  default.
- **API-first** where possible: Bluesky (AT Protocol) and Mastodon use official
  APIs; Reddit/Instagram/TikTok use the browser harness.
- **Daemon**: runs autonomous behaviors and the scheduled queue on a jittered
  schedule, plus periodic account-status refreshes.
- **Accounts registry**: encrypted credential storage for a fleet of accounts
  per platform, with email provisioning and an automated registration wizard.

## Quick start

```bash
cp .env.example .env   # set AI_BASE_URL / models, DASHBOARD_TOKEN
make up                # builds the linux/arm64 image; starts dashboard + daemon
```

The image is pinned to `linux/arm64` (Raspberry Pi 5). On an Apple Silicon Mac
the build is native; on the Pi it runs unmodified. Its Python dependencies are
installed with uv from `uv.lock`. If Patchright's bundled
Chromium download fails on the Pi, install Debian's `chromium` package and set
`BROWSER_EXECUTABLE_PATH=/usr/bin/chromium`.

Useful targets: `make help`, `make test`, `make dry-run`, `make run LIVE=1`,
`make status`, `make kill`, `make pause` / `make resume`.

To tear down the stack completely, including orphaned project containers:

```bash
make teardown          # docker compose down --remove-orphans
```

This stops active jobs and removes the project's containers and networks.
It preserves images and `./data` (accounts, queued jobs, and browser profiles).
Use `make up` to start the stack again.

## Manual login (browser platforms)

For a headless worker, run this in the repository on the worker machine:

```bash
make login PLATFORM=reddit ACCOUNT=gobblesprang
```

This builds a separate viewer image and opens the existing saved profile. It
runs no AI actions and submits no posts. If another session holds the profile
lock, wait for that session to finish; never delete the lock file.
Chromium is explicitly launched in headed mode on the virtual display so the
viewer can show the browser, rather than a connected but black desktop.

From another terminal on your Mac, forward the viewer through SSH:

```bash
ssh -N -o ExitOnForwardFailure=yes -L 6080:127.0.0.1:6080 <user>@<worker-host>
```

Open `http://localhost:6080/vnc.html`, click Connect, and sign in manually.
Complete any verification yourself and check the signed-in username. Press
Enter in the worker's `make login` terminal when finished; this closes the
browser, saves the profile, and removes the temporary container. Close the
SSH tunnel too. The viewer has no password and is bound to the worker's
loopback address; local users can access it while running. Never expose its
port to the LAN or Internet.

With a desktop on the worker, `uv run bot-harness login --platform reddit
--account gobblesprang` opens the same profile directly. Use the same profile
directory and browser executable as the worker; do not move profiles between
machines. Neither command automatically certifies login success or changes
the account's status. After confirming login, submit a new queue item; a
previously failed item is not automatically retried.

Then enable the platform in `config/<platform>.yaml` and use dry-run first:

```bash
bot-harness dry-run --platform reddit --account default \
  --url https://www.reddit.com/r/technology/ --goal "Browse and summarize top posts"
```

## Dashboard

Runs as a separate `dashboard` compose service (so a dashboard crash can't
affect the agent loop), sharing only the `./data` volume. Views over the audit
log and SQLite: kill-switch/pause state, per-platform policies and hourly
usage, scheduler next-run times, recent audit decisions, behaviors, queue,
account status, and the accounts registry.

```bash
# Set DASHBOARD_TOKEN in .env first — controls are disabled without one.
openssl rand -hex 32   # copy the output to DASHBOARD_TOKEN in .env
make up
open http://127.0.0.1:8080   # localhost only by default; change the port
                             # mapping in docker-compose.yml for LAN access
```

Controls (pause/resume scheduler, force dry-run on/off, kill switch) require
`Authorization: Bearer <DASHBOARD_TOKEN>` and only set flag files
(`data/PAUSED`, `data/DRY_RUN_OVERRIDE`, `data/KILL`) — they never drive the
browser. The scheduler re-checks the pause flag every 5s; the dry-run override
takes effect on the next guardrail check.

Behaviors, queue items, and accounts are managed from the dashboard via modal
forms (add/edit/delete), with the CLI equivalents (`bot-harness behavior`,
`bot-harness queue`, `bot-harness account`) for scripting.

## Accounts & registration

Credentials live in an encrypted SQLite registry (Fernet, keyed by
`HARNESS_MASTER_KEY` in `.env`). This is separate from `DASHBOARD_TOKEN`.
Generate the key once from the repository directory:

```bash
docker compose run --rm -v "$PWD/.env:/app/.env" harness bot-harness secrets init
```

Losing the master key makes all stored credentials unrecoverable — back it up.

### Add an existing account

Dashboard: **Accounts → "+ Add existing account"** (password/token/TOTP fields
are write-only; blank on edit keeps the existing value). Or via CLI:

```bash
bot-harness account add --platform reddit --account gardener \
  --username gardener1 --email you+reddit-gardener@gmail.com --password '...'
```

### Create a new account (registration wizard)

**Dashboard (recommended):**

1. `make up` and open http://127.0.0.1:8080
2. Click **"+ Create new account"** in the Accounts section
3. Pick platform + account slug, click **Start registration**
4. The browser agent drives sign-up; if it hits a CAPTCHA/verification step,
   the status shows `awaiting_handoff` and an **"I've completed the
   verification step"** button appears — complete it manually, click the button,
   and the loop resumes
5. On success, credentials are saved encrypted to the registry

**CLI:**

```bash
docker compose run --rm harness bot-harness register \
  --platform reddit --account gardener --username myname
```

Email provisioning is plus-addressing by default (`you+reddit-gardener@gmail.com`
from `EMAIL_BASE_ADDRESS`); set `EMAIL_MODE=catchall` + `EMAIL_DOMAIN` to use a
catch-all domain instead. Verification codes are fetched from your mailbox via
IMAP (use an app password, not your main password) when configured.

## Autonomous behaviors & scheduled queue

Behaviors are prompt-driven autonomous runs on a jittered interval:

```bash
bot-harness behavior add --name gardening --platform reddit \
  --target u/gardener1 \
  --prompt "You are a funny and witty gardening hobbyist..." --interval 240
bot-harness behavior enable --name gardening
```

Reddit behaviors require an explicit `--target u/<username>` or
`--target r/<subreddit>`. The worker opens that destination's submit page and
stops if the browser leaves the matching composer route; a prompt cannot switch
the behavior to a different profile or subreddit. Other browser platforms keep
using optional Start URLs.

Queue items post exact text or AI-generated briefs at scheduled times, with
optional recurrence:

```bash
bot-harness queue add --platform bluesky --kind post \
  --text "Hello world" --in-minutes 60
bot-harness queue add --platform reddit --kind comment \
  --brief "funny reply about tomatoes" --recur-every 6h --recur-until 7d
bot-harness queue add --platform reddit --account gardener --kind post \
  --title "My title" --text "My body" --target u/gardener1
```

For Reddit text posts, set `--target u/<username>` to publish to that user's
profile, or `--target r/<subreddit>` to publish to a subreddit. The `--account`
value selects the saved browser profile (account slug), not the destination.
The Reddit queue editor includes an optional post title (up to 300 characters),
separate from the body or AI brief. A supplied title is used verbatim and kept
on recurring posts; leaving it blank lets the browser agent choose a title.
The brief toggle is sent explicitly to the queue API, which rejects conflicting
text/brief inputs. API callers must send `use_brief=true` with a non-empty
`brief` and empty `text` for generation; exact mode requires non-empty `text`
and empty `brief`. The browser planner chooses which title/body field to fill,
but the application supplies the exact queued text for typing.
The title field appears only for Reddit items with Kind set to `post`. After
deploying dashboard changes, rebuild the dashboard container, not just restart
it (`docker compose up -d --build dashboard`). Dashboard asset URLs are
content-versioned so browsers fetch updated editor code after a deployment.
`r/all` and `r/popular` are feeds, not posting destinations. The worker opens
the target's composer even if the browser was previously on another page.
The saved browser profile must be signed in on the worker machine; saved
registry credentials or a login in your regular desktop browser are not a
browser session. Composer redirects to Reddit login produce an explicit
login-required error instead of spending the action budget waiting.
Targeted posts require planner completion at a matching post permalink;
unverified outcomes are not automatically retried. Other adapters reject
unsupported post targets rather than silently ignoring them.

Queue status `claimed` means the worker is executing the item, not that a
post has been published. Check the account's Jobs table for the durable job's
status and error. Only `done` marks successful queue completion; inspect the
destination before retrying an `outcome_unknown` item to avoid duplicates.

The daemon executes due items and behaviors, honoring pause/kill flags,
guardrails, and daily limits. Failed recurring items are not rescheduled —
they surface as `failed` for review.

Posting windows use each account's browser-persona `timezone_id`, resolved
through the same `Settings.persona_for(account)` lookup as browser launch.
The start hour is inclusive and the end hour exclusive; daylight saving time
is handled automatically. Worker/container clocks and log timestamps can
remain in UTC. Blocked-job details show the persona-local time and timezone.
An unmatched account slug uses the first configured persona (or the built-in
persona when none are configured), just as its browser fingerprint does.

## Safety

Automation may violate platform Terms of Service. Guardrails reduce risk but do
not guarantee it. No CAPTCHA solving is implemented or planned — registration
and login flows hand off to you at verification steps. Use your own accounts
only; no proxies in v1.

## Known limitations

- **WebGL reports SwiftShader (software rendering).** The Pi has no GPU, so
  Chromium renders via SwiftShader and `WEBGL_debug_renderer_info` exposes a
  software renderer string. A real GPU or a more convincing ANGLE backend
  would be needed to hide that — and datacenter/software renderers are
  themselves a fingerprint signal. Verify with
  `bot-harness fingerprint --platform reddit --account <account>`.
- **Per-account personas share one exit IP per VPS.** One WireGuard server
  means one public IP across all its peers; distinct exit IPs per account
  require additional VPS instances.
- **CDP accessibility tree is opt-in** (`AX_TREE_ENABLED`). Enabling it
  reintroduces protocol-level exposure that the stealth design avoids;
  screenshot-only perception is the default.
