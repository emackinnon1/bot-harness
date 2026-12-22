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

## Quick start

```bash
cp .env.example .env   # set AI_BASE_URL / models, platform credentials
docker compose up --build
```

The image is pinned to `linux/arm64` (Raspberry Pi 5). On an Apple Silicon Mac
the build is native; on the Pi it runs unmodified. If Patchright's bundled
Chromium download fails on the Pi, install Debian's `chromium` package and set
`BROWSER_EXECUTABLE_PATH=/usr/bin/chromium`.

## Manual login (browser platforms)

Log in once, interactively, into a persistent profile — no passwords are stored
in this codebase:

```bash
docker compose run --rm harness bot-harness run --platform reddit \
  --account default --goal "Log in manually, then stop" --live
```

Then enable the platform in `config/<platform>.yaml` and use dry-run first:

```bash
bot-harness dry-run --platform reddit --account default \
  --url https://www.reddit.com/r/technology/ --goal "Browse and summarize top posts"
```

## Safety

Automation may violate platform Terms of Service. Guardrails reduce risk but do
not guarantee it. No CAPTCHA solving is implemented or planned. Use your own
accounts only; no proxies or multi-account fleets in v1.

## Dashboard

Runs as a separate `dashboard` compose service (so a dashboard crash can't
affect the agent loop), sharing only the `./data` volume. Read-only views over
the audit log and SQLite: kill-switch/pause state, per-platform policies and
hourly usage, scheduler next-run times, recent audit decisions.

```bash
# Set DASHBOARD_TOKEN in .env first — controls are disabled without one.
docker compose up -d dashboard
open http://127.0.0.1:8080   # localhost only by default; change the port
                             # mapping in docker-compose.yml for LAN access
```

Controls (pause/resume scheduler, force dry-run on/off, kill switch) require
`Authorization: Bearer <DASHBOARD_TOKEN>` and only set flag files
(`data/PAUSED`, `data/DRY_RUN_OVERRIDE`, `data/KILL`) — they never drive the
browser. The scheduler re-checks the pause flag every 5s; the dry-run override
takes effect on the next guardrail check.
