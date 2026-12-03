# Meeting Task Tracker (MTT)

> A local-first web tool that turns meeting transcripts into structured, traceable tasks.
> Paste text or upload audio -> LLM extraction -> **three-gate anti-hallucination validation** -> human confirmation -> SQLite -> task lifecycle -> overdue calculation -> meeting review.

[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)]()
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)]()

---

## Overview

This is not a "chat with your meeting transcript" demo. The core design question was:

> An LLM will confidently invent an owner name or silently convert "next Friday" into a wrong date. How do you make that failure impossible rather than unlikely?

The answer in this repo is: **never let the LLM produce facts that can be verified.** The model only does language understanding and naming. Every hard fact (person, date) must be traceable to a substring of the input, and that check is programmatic, not a prompt request.

```
Meeting transcript
   |
   v
[ASR]  optional, local offline
   |
   v
[LLM extraction]  DeepSeek, response_format=json_object, temperature=0
   |                model outputs ONLY: names as-written, deadline_expr as-written
   v
[Gate 1] structure      required keys, type checks
[Gate 2] person         every owner must appear in the raw text (normalized substring)
[Gate 3] deadline expr  every deadline_expr must appear in the raw text
   |
   v
[Local resolution]  time_parser: relative expression -> absolute date,
   |                  anchored to the meeting date, fully deterministic
   |  person_matcher: raw name -> member table (alias-aware)
   v
[Human confirmation panel]  nothing enters the DB without a human pass
   |
   v
[SQLite]  tasks + audit_log + reminder receipts
   |
   v
[Reminders]  WeCom bot / WeCom app / SMTP / in-app inbox, idempotent
```

---

## Problem

Meeting notes rot. Action items get dropped, owners get guessed, and "by next Wednesday" becomes "2026-03-11" because someone (or something) guessed.

Generic LLM summarization makes this worse, not better: it produces fluent, plausible, unverified content. Every existing fix I evaluated either (a) trusted the model, or (b) made the model output so little that the feature stopped being useful.

## Goals

1. **No fabricated facts.** Owner and deadline must be provably grounded in the input text.
2. **Deterministic where it matters.** Date arithmetic and person resolution never touch the LLM.
3. **Runs with zero setup.** No API key -> deterministic rule-based mock extraction, full flow still works.
4. **Failures leave traces.** Every pipeline stage writes to `audit_log`. Silent no-ops are the enemy.
5. **Degrade, don't crash.** Transcription has a 3-level fallback chain; notification always has in-app fallback.

## Features

| Area | Detail |
|---|---|
| Input | Paste text, or upload audio (local `faster-whisper`, or any OpenAI-compatible ASR endpoint) |
| Extraction | `meeting / tasks / decisions / risks / pending_confirmations`, schema `meeting_extract_v2` |
| Validation | 3 programmatic gates (structure / person grounding / deadline grounding), violations are **recorded, not silently dropped** |
| Time | Relative expressions resolved against meeting time; unresolvable expressions are kept as-is and flagged |
| People | Alias-aware matcher against a member table; unmatched names stay empty and go to "pending" |
| Review | Human confirmation panel; only confirmed items are persisted |
| Tasks | Status lifecycle, priority, progress, delay reason, comments, soft delete |
| Minutes | Auto-generated meeting minutes (Markdown), editable |
| Reminders | 4 channels, token-bucket rate limiting, task-level idempotency via receipts |
| Audit | 15 stages logged; queryable in UI |
| Delivery | Local web app, optional pywebview desktop shell, Windows scheduled-task daemon |

---

## Architecture

```
                    ┌─────────────────────────────┐
                    │  web/  (zero-dependency JS)  │
                    └──────────────┬──────────────┘
                                   │ HTTP / JSON
                    ┌──────────────▼──────────────┐
                    │app.py  ·  45 routes        │
                    │  meetings / tasks / audio   │
                    │  settings / reminders /     │
                    │  receipts / export / health │
                    └──────────────┬──────────────┘
                                   │
        ┌──────────────┬───────────┼────────────┬──────────────┐
        ▼              ▼           ▼            ▼              ▼
  core/asr.py   core/extractor  time_parser  person_matcher  notify.py
  17 KB        core/llm_client  10 KB        4 KB           25 KB
  local Whisper DeepSeek/MOCK    deterministic deterministic  WeCom/SMTP
        │              │                                        │
        └──────────────┴───────────────┬────────────────────────┘
                                       ▼
                            ┌─────────────────────┐
                            │core/validator.py    │  ← the actual point
                            │ 3 gates, all code   │
                            └──────────┬──────────┘
                                       ▼
                            ┌─────────────────────┐
                            │db.py · SQLite12tables│
                            └─────────────────────┘
```

### Why the validator is the centre of this repo

Everything else is plumbing. The part worth reading is `core/validator.py`.

The prompt tells the model to only emit names and time expressions as they appear in the source. But a prompt is a request, not a guarantee. So after extraction, every claim is re-checked against the raw text in code:

- `owner` not found in the normalized transcript -> cleared, task flagged for confirmation
- `deadline_expr` not found in the raw text -> dropped, issue recorded
- unknown enum values -> mapped to safe defaults rather than guessed

And the discipline is written into the code comments, not just the docs:

> Iron rule: if it wasn't said, it is empty + flagged. `source_text` must be a substring of the original. A soft-check violation gets logged as an issue — never silently swallowed.

---

## Tech Stack

| Layer | Choice | Note |
|---|---|---|
| Language | Python 3.10+ (dev baseline 3.13.12) | `from __future__ import annotations`, union type hints |
| Web | Flask | bound to `127.0.0.1` only |
| Storage | SQLite (stdlib `sqlite3`) | 12 tables, schema versioning + migration |
| LLM | DeepSeek (OpenAI-compatible) | `response_format=json_object`, `temperature=0` |
| ASR | `faster-whisper` (local) or OpenAI-compatible endpoint | optional; text-only flow unaffected |
| Normalization | `opencc-python-reimplemented` | Whisper defaults to Traditional Chinese, which breaks name matching; a built-in high-frequency char table is the fallback |
| Serving | `waitress` | |
| Frontend | vanilla HTML/CSS/JS | no framework, no CDN, zero build step |
| Desktop | `pywebview` (optional) | same functionality, separate window |
| Tests | `unittest` + golden regression + Playwright probes | |

---

## Project Structure

```
meeting-task-tracker/
├── app.py                    # Flask entry: pages + all API routes
├── config.py                 # .env loading + automatic MOCK_MODE decision
├── db.py                     # schema (SCHEMA_VERSION=1), migration, member seed
├── requirements.txt          # runtime / ASR / optional / dev, each with "what breaks if missing"
├── .env.example              # config template
├── schemas/
│   └── meeting_extract_v2.json    # LLM output contract
├── core/
│   ├── prompts.py            # SYSTEM_PROMPT, versioned (PROMPT_VER) for auditability
│   ├── llm_client.py         # chat_json(real) / mock_extract(rules) / extract_json
│   ├── validator.py          # 3 anti-hallucination gates
│   ├── time_parser.py        # relative -> absolute, anchored to meeting time
│   ├── person_matcher.py     # raw name -> member table (alias-aware)
│   ├── extractor.py          # orchestration + confirmation panel payload
│   ├── minutes.py            # meeting minutes generation
│   ├── asr.py                # transcription + 3-level fallback
│   ├── notify.py             # 4 channels, rate limit, idempotency
│   ├── receipt.py            # task delivery receipts
│   ├── audit.py              # every stage writes audit_log
│   └── textnorm.py           # normalization shared by validator/matcher
├── scripts/
│   ├── daily_reminder.py     # reminder scan (--commit idempotent)
│   ├── audit_deps.py         # finds "used in code but missing from requirements"
│   └── verify_*.py           # per-version real-machine verification
├── web/                      # templates + static, zero dependencies
├── tests/                    # unit + e2e + golden regression S01-S10
└── data/tracker.db           # auto-created at runtime
```

---

## Installation

Requires Windows 10/11 (the launch scripts are `.bat`; the core Python code itself is cross-platform).

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Optional desktop shell:

```bat
.venv\Scripts\python.exe -m pip install pywebview
```

`requirements.txt` is sectioned, and every section states what capability it buys and what breaks if you skip it. After changing dependencies, run the audit:

```bat
.venv\Scripts\python.exe scripts\audit_deps.py
```

## Configuration

```bash
cp .env.example .env
```

```ini
# LLM (OpenAI-compatible)
DEEPSEEK_API_KEY=
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-chat

# Leave empty: falls back to API key if present, otherwise to MOCK mode
MOCK_MODE=

HOST=127.0.0.1
PORT=8765

# Local offline transcription: tiny/base/small/medium/large-v3
ASR_MODEL=small
# Or an OpenAI-compatible /transcriptions endpoint
ASR_API_URL=
ASR_API_KEY=

LLM_TIMEOUT=180
LLM_MAX_TOKENS=16384
```

> **On `LLM_MAX_TOKENS`:** too low and the server truncates long-meeting JSON into invalid JSON, which surfaces as "parse failed" rather than a timeout — a very misleading failure mode. Measured on a 2930-character Chinese transcript: 4096 -> 2/2 failed, 8192 -> 1/2, 16384 -> 2/2 passed. It is also adjustable from the web UI without editing this file.

Notification channels are configured from the web UI (stored in DB, effective immediately): WeCom group robot webhook / WeCom app message (`corp_id` + `secret` + `agent_id`) / SMTP.

## Usage

```bat
start.bat              # browser
desktop.bat            # desktop window (needs pywebview)
mtt_service.bat        # background service
```

Zero-config demo path: leave `DEEPSEEK_API_KEY` empty. The extraction switches to deterministic rule mode and the **entire flow still works** — useful for demos and for CI.

---

## Evaluation

Three layers, all runnable:

1. **Golden regression** — `tests/samples/golden/S01..S10.txt` paired with `golden_expected/S01..S10.json`. Any change to prompt, parsing, or validation that shifts an output will fail here.
2. **Unit + e2e** — `tests/run_all.py` as a single entry point, exit code 0/1.
3. **UI probes** — Playwright scripts for screenshots and DOM assertions across desktop and mobile viewports.
4. **Module-isolated runner** — `python scripts/run_tests.py`. Each test module runs in its own subprocess with a timeout, so one slow module cannot take down the suite and you still see which ones passed.

`tests/verify_full_v8.py` is a live-service end-to-end check: it hits a running instance on `127.0.0.1:8765` and cleans up after itself. It needs a longer audio sample than the one committed here — generate one with `python scripts/make_test_audio.py --out tests/samples/verify_meeting.wav`, or point the script at any recording you are willing to test with.

Two model-corruption tests skip themselves when the OS or an endpoint-security layer makes freshly written temp files unreadable. They are testing model-file validation, not permissions, so a blocked read is not a failure of the code under test. The skip reason says so explicitly rather than passing quietly.

Auditability by design: `audit_log` records the stage, prompt version, model, input hash, status and reason for every extraction. This is what makes "why did this task appear" answerable after the fact.

---

## Limitations

Honest list, not marketing:

- **Single-machine, single-user by design.** No multi-tenant auth; bound to loopback.
- **WeCom / SMTP channels are implemented and idempotent, but not verified in production delivery.** In this repo's own database, all recorded deliveries went through the in-app `inbox` channel; the WeCom channel rows exist with empty config and `enabled=0`.
- **Chinese-focused.** `opencc` handles Simplified/Traditional drift, but entity matching is tuned for Chinese names.
- **No streaming.** Extraction is a single blocking request; long meetings rely on the token ceiling above.
- **Local Whisper needs disk.** `small` is roughly 500 MB on first use.

---

## Future Improvements

- [ ] Verify WeCom delivery end-to-end with a real bot and record the evidence
- [ ] Retrieval over historical meetings (currently meetings are independent)
- [ ] Streaming extraction with partial confirmation
- [ ] Multi-user with proper auth if the single-machine assumption is ever dropped
- [ ] English name matching (currently CN-oriented heuristics)

---

## Privacy & Data Source

- **All data is local.** SQLite file on your machine. The app makes network calls only to the configured LLM endpoint and, optionally, the ASR endpoint.
- **Transcripts are not shipped anywhere else** by this repo.
- **Demo data in this repo is synthetic**; the real working database is excluded via `.gitignore`.
- Binding to localhost is deliberate: this is a personal tool, not a service.

## License

MIT
