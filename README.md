# Flow Veo3 Pipeline

**A browser-automation + LLM media-generation pipeline.**

This is a sanitized engineering demo extracted from a production system. It drives a
browser-based generative video tool end to end — no public API — turning a product
input into a finished, ready-to-publish short video: an LLM classifies the input,
an LLM writes an image prompt, an image model renders a first frame, a video model
animates it, an LLM-authored voice-over is muxed in, and the result is post-processed
and delivered over Telegram + Google Drive.

The interesting engineering is not the media itself — it is running an interactive,
UI-only web tool reliably and unattended: driving it through the Chrome DevTools
Protocol, surviving its UI changes, imitating human input closely enough to stay
functional, capturing rich diagnostics on every failure, and orchestrating all of it
behind a durable job queue.

> **Scope note.** This repo is a curated subset of the original system, published to
> showcase architecture and technique. A few peripheral data-source modules
> (analytics scraper, sheet loader) are referenced by imports but omitted on purpose;
> the pipeline is not meant to run turnkey here. All credentials, client identifiers,
> and personal data have been removed — configuration is entirely environment-driven.

---

## Architecture

```
                Telegram bot (bot.py)
                        │  /generate  → enqueue
                        ▼
                 SQLite job queue (db.py, db/schema.sql)
                        │  step = pending
                        ▼
   Worker loop (worker.py)  ──►  Orchestrator (orchestrator.py)
   - shard-aware polling          per-job state machine:
   - rate/health gating             classify → image_gen → veo3_prompt
   - starts/stops services                    → video_gen → upload
                        │
        ┌───────────────┴───────────────┐
        ▼                               ▼
  Direct CDP path                 Extension-bridge path (USE_EXTENSION=1)
  flow.py drives the tool         flow_ext_bridge/bridge.py hands jobs to a
  over Chrome DevTools            Chrome extension running in a real browser,
  Protocol (Playwright)          receives generated assets back over HTTP/WS
        │                               │
        └───────────────┬───────────────┘
                        ▼
        Post-processing (clean_video.py, clean_image.py, overvoice.py)
                        ▼
        Delivery: Google Drive upload (drive.py) + Telegram media group (bot.py)
```

Each job is a row in the queue with an explicit `step`. The orchestrator advances one
step at a time and persists progress, so a crash or restart resumes exactly where it
left off rather than redoing paid generations.

---

## Highlighted modules

### Browser automation over CDP — `flow.py`
The core: automates a UI-only web tool through the Chrome DevTools Protocol with
Playwright. Handles login and session reuse, project creation (UI and internal-API
paths), model/duration/quality selection, attaching a first-frame image, submitting a
job, polling for completion, and downloading the result at full quality. Built to be
resilient to the tool's frequent UI churn (multiple selector strategies, keyboard vs.
click submit paths, fallback flows), and to validate output (perceptual dHash check
that the rendered video actually used the supplied first frame).

### Failure-capture framework — `flow_debug.py`
A `@debug_step("name")` decorator wraps every fragile UI operation. On any exception it
dumps a full forensic snapshot — screenshot, serialized DOM, current URL, and console
logs — into a timestamped directory. This turns "it broke somewhere in the browser"
into a concrete artifact you can open and diagnose, which is what makes long-running,
unattended UI automation debuggable at all.

### Human-behavior input layer — `human_input.py`, `human_motion.py`, `behavior_disperse.py`
Typing, clicking, scrolling and cursor movement modeled on human timing and motion
(variable delays, Bézier-like cursor paths, occasional corrections) instead of instant
programmatic events, plus a dispersion layer that spaces and varies activity so the
automation reads as organic rather than a robotic burst.

### Anti-fraud recovery & session hygiene — `antifraud_recovery.py`, `browser_health.py`, `flowlock.py`
Detects flagged/"unusual activity" states and runs a graded recovery (cooldowns,
optional proxy rotation, re-login to reset risk score). `browser_health.py` watches the
browser process and escalates when stuck. `flowlock.py` is a cross-process instance lock
so two workers never drive the same account/profile concurrently.

### Job queue, worker & orchestrator — `db.py`, `worker.py`, `orchestrator.py`
SQLite-backed durable queue (`processed` = everything ever touched, `queue` = live work).
The worker is shard-aware (`WORKER_NSHARDS`/`WORKER_SHARD`) for horizontal scaling, gates
work on rate limits and health signals, and can start/stop backing services. The
orchestrator is the per-job state machine with idempotent, resumable steps.

### Browser-extension bridge — `flow_ext_bridge/bridge.py`
An alternative execution path for cases where driving the tool from a real user browser
is preferable to headless CDP. An `aiohttp` server exposes HTTP + WebSocket endpoints; a
companion Chrome extension pulls pending jobs, performs the generation in the user's own
browser session, and uploads the resulting assets back. Token-authenticated, with the
worker blocking on the async result.

### Prompt engineering — `image_prompt.py`, `veo3_prompt.py`, `classifier.py`
`classifier.py` routes inputs through a model pool with automatic key rotation and
fallback (OpenRouter → Anthropic). `image_prompt.py` builds the first-frame image prompt;
`veo3_prompt.py` builds the video prompt with a structured, validated voice-over
(required-phrase and length checks so speech fits the clip duration).

### Media post-processing — `overvoice.py`, `clean_video.py`, `clean_image.py`
Optional ElevenLabs voice-over muxing, watermark/artifact cleanup, metadata scrubbing,
and light "uniqueization" transforms on the final video and stills.

---

## Setup

Requirements: Python 3.12, a Chromium/Chrome install, and Playwright.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install playwright aiogram aiohttp requests pillow
playwright install chromium

cp .env.example .env      # then fill in real values
```

Initialize the database schema:

```bash
python3 -c "from src import db; db.init_db()"
```

Run the components (each reads configuration from `.env`):

```bash
python3 -m src.bot        # Telegram interface: accepts /generate, enqueues jobs
python3 -m src.worker     # worker loop: pulls jobs, runs the orchestrator
python3 -m src.flow_ext_bridge.bridge   # optional: extension bridge (USE_EXTENSION=1)
```

---

## Configuration

All configuration is environment-driven — there are **no secrets in the source tree**.
See `.env.example` for the full, documented list of variables. Key groups:

| Group | Examples |
|---|---|
| LLM providers | `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY(S)`, `GEMINI_API_KEY(S)` |
| Telegram | `BOT_TOKEN`, `BOT_USERNAME` |
| Google | `FILTERS_SHEET_ID`, `DRIVE_*_ID`, `DRIVE_TOKEN_PATH` |
| Browser | `FLOW_PROJECT_URL`, `FLOW_PROFILE`, `FLOW_USER_DATA_DIR`, `FLOW_PROXY_SOCKS5`, `FLOW_CDP_URL` |
| Generation | `FLOW_VIDEO_MODEL`, `FLOW_VIDEO_DURATION`, `FLOW_VIDEO_QUALITY`, `FLOW_IMAGE_*` |
| Pacing / limits | `FLOW_DAILY_CAP`, `FLOW_HOURLY_CAP`, `FLOW_BETWEEN_VIDEOS_*` |
| Extension bridge | `USE_EXTENSION`, `EXT_BRIDGE_*` |
| Worker | `WORKER_NSHARDS`, `WORKER_SHARD`, `IDLE_STOP_SECONDS` |

Config keys are read via `os.getenv` with safe defaults in `src/config.py`.

---

## Design notes

- **Resumable by construction.** Steps are idempotent and persisted; paid generations
  are never repeated on restart, and transient generation errors get a bounded retry.
- **Fail loud, fail with evidence.** Every UI step self-documents on failure via the
  `@debug_step` snapshot framework.
- **Two execution paths.** Headless CDP for scale; a real-browser extension bridge for
  fidelity — selectable per deployment with a single env flag.
- **Defensive against UI drift.** Multiple selector/interaction strategies and output
  validation (dHash first-frame match) instead of brittle single-path scripting.

---

*Published as a portfolio artifact. Sanitized of all credentials and identifiers;
configuration is entirely environment-driven.*
