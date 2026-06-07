# barrage.cv-worker

A standalone command-line job-application bot for **LinkedIn** (Easy Apply) and
**Pracuj.pl**. It searches for jobs matching your filters, fills out the
application forms using an LLM (answering questions from your profile/resume),
uploads your CV, and submits — including messy **external application forms**,
which it handles with a screenshot + vision loop.

This is the automation engine extracted from a larger SaaS, repackaged to run
locally from a single `config.yaml`. **No web app, no database server, no
queue** — just Python, a browser, and an LLM endpoint of your choice.

---

## What it does

- **LinkedIn Easy Apply** — logs in, searches by keyword/location/experience/work-type, scores each job for relevance with the LLM, fills multi-step Easy Apply forms, and submits.
- **Pracuj.pl** — Poland's biggest job board. Uses an anti-detection browser to pass Cloudflare, handles one-click apply, native questionnaires (`kwestionariusz`), and external recruiter forms. Includes smart filter degradation (drops over-restrictive filters when a search returns nothing).
- **AI form answers** — questions are answered from your profile + a structured skills inventory + your resume text. It won't invent experience you don't have.
- **External / unknown forms** — when an application redirects to a company's own ATS, a vision agent screenshots the page, identifies fields, and fills them step by step.
- **Local history** — every application is recorded in a local SQLite file so the same job is never applied to twice, and daily limits are enforced.

---

## How it works

```
config.yaml  ─┐
.env (LLM)   ─┤
              ▼
           run.py  ──►  app/db.py        (local config + SQLite, replaces Postgres)
                        app/queue.py     (console output, replaces Redis)
                        app/apply.py            ── LinkedIn engine
                        app/pracuj_cli_runner.py ── Pracuj engine
                        app/*  (search, form-filling, vision, LLM client …)
```

The browser-automation modules are unchanged from the production system. Only
the data layer was swapped: the database/queue became a local config file + a
SQLite history, and the LLM endpoint became fully configurable.

---

## Requirements

- **Python 3.10+** (developed on 3.12)
- A browser engine per platform (installed once, see below):
  - LinkedIn → Playwright Chromium
  - Pracuj.pl → Camoufox (an anti-detection Firefox)
- An **OpenAI-compatible LLM endpoint** + API key (see *Connecting an LLM*)

---

## Install

```bash
git clone https://github.com/Dimerin1/barrage.cv-worker.git
cd barrage.cv-worker

python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate

pip install -r requirements.txt

# Download the browser engines (once):
playwright install chromium      # only if you'll use LinkedIn
python -m camoufox fetch         # only if you'll use Pracuj.pl
```

Then create your two config files:

```bash
cp .env.example .env                  # LLM endpoint + machine settings
cp config.example.yaml config.yaml    # your profile, credentials, searches
```

Fill them in (both are heavily commented). `config.yaml` and `.env` are
git-ignored — they hold your password and key.

---

## Connecting an LLM

The worker needs an LLM for two jobs: **answering form questions / scoring job
relevance** (text), and **filling external forms from screenshots** (vision).
Every call is a standard **OpenAI-compatible `chat/completions`** request, so
you can point it at almost any provider with four environment variables in
`.env`:

| Variable | Meaning |
|---|---|
| `LLM_BASE_URL` | Root URL of the endpoint, **without** the `/v1` suffix |
| `LLM_API_KEY` | Your key for that endpoint |
| `LLM_MODEL` | Model id for text reasoning / form answers / relevance |
| `LLM_VISION_MODEL` | (optional) Vision-capable model for screenshot form-filling; defaults to `LLM_MODEL` |

> **What this was originally built on:** the SaaS routed these calls through a
> local **CLIProxy** gateway (an OpenAI-compatible proxy in front of Claude),
> using `claude-sonnet-4`. All the prompts were tuned for Claude. So if you want
> the closest behavior, use Claude via a provider that exposes it over the
> OpenAI API — OpenRouter is the easiest.

### Option A — OpenRouter (Claude models, recommended)

Closest to how the prompts were tuned, and a single key gives you Claude + GPT +
others. Sign up at openrouter.ai, create a key, then in `.env`:

```ini
LLM_BASE_URL=https://openrouter.ai/api
LLM_API_KEY=sk-or-...
LLM_MODEL=anthropic/claude-sonnet-4
LLM_VISION_MODEL=anthropic/claude-sonnet-4
```

### Option B — OpenAI

```ini
LLM_BASE_URL=https://api.openai.com
LLM_API_KEY=sk-...
LLM_MODEL=gpt-4o
LLM_VISION_MODEL=gpt-4o
```

(`gpt-4o` is vision-capable, so it works for external forms too. A cheaper combo:
`LLM_MODEL=gpt-4o-mini` for text + `LLM_VISION_MODEL=gpt-4o` for vision.)

### Option C — any OpenAI-compatible gateway (local or self-hosted)

Anything that speaks the OpenAI API works: **LM Studio**, **vLLM**,
**LiteLLM**, **Ollama** (`/v1`), or your own proxy. Point `LLM_BASE_URL` at its
root and set the model id it serves:

```ini
LLM_BASE_URL=http://localhost:1234     # e.g. LM Studio
LLM_API_KEY=not-needed
LLM_MODEL=your-local-model
```

### Using Anthropic Claude directly?

Anthropic's native API (`api.anthropic.com`) is **not** OpenAI-compatible (it
uses `/v1/messages` + `x-api-key`), so you can't point `LLM_BASE_URL` at it
directly. To use Claude, either go through **OpenRouter** (Option A) or run a
small translation proxy like **LiteLLM** in front of your Anthropic key and
point `LLM_BASE_URL` at that.

> **Note on vision:** filling *external* application forms needs a
> vision-capable model. Plain LinkedIn Easy Apply and Pracuj native forms work
> with a text-only model; only the screenshot-based external-form fallback needs
> vision. Pick a `LLM_VISION_MODEL` that supports image input if you want that.

---

## Usage

```bash
# List the searches you defined in config.yaml
python run.py list

# Run a search by name (or by its [index] from `list`)
python run.py linkedin --search "Backend Developer (LinkedIn)"
python run.py pracuj   --search 1

# Useful flags
python run.py linkedin --search 0 --max 10     # cap this run at 10 applications
python run.py pracuj   --search 1 --headed     # watch the browser (default: headless)
python run.py --config /path/to/other.yaml linkedin --search 0
python run.py linkedin --search 0 -v           # verbose worker logs
```

- **LinkedIn 2FA:** if LinkedIn emails you a verification code, the worker pauses
  and prompts you to type it in the terminal.
- **Stop a run:** press `Ctrl-C` once to stop gracefully after the current job
  (twice to force-quit).
- **Progress** prints to the console; each application shows as `[+] APPLIED`,
  `[-] SKIPPED`, or `[x] FAILED`.

---

## Where your data lives

Everything stays on your machine, under `.easyapply/` (override with
`EASYAPPLY_DATA_DIR`):

- `.easyapply/history.db` — SQLite log of every application (used for dedupe + daily counts)
- `.easyapply/profiles/` — persistent browser profiles (keeps you logged in between runs)

---

## Notes & limitations

- **Daily limits.** LinkedIn caps Easy Apply at ~50/day; the worker tracks this and stops cleanly. Set your own per-platform cap with `settings.daily_limit`.
- **Proxies are optional.** Leave the `proxy` block empty to connect directly. For heavy LinkedIn use, a stable residential/ISP proxy reduces the chance of account checkpoints.
- **CAPTCHAs are optional.** Camoufox passes most of Pracuj's Cloudflare checks automatically. For sites that throw a solvable CAPTCHA you can add a `TWOCAPTCHA_API_KEY`; otherwise those forms are simply skipped.
- **Pracuj.pl is Polish.** Questionnaires are answered in Polish; your `spoken_languages` drive the "what's your English level?" answers.
- **External forms are best-effort.** The vision agent handles many recruiter ATSs, but exotic multi-page portals or hard file-upload widgets can still fail — those get marked `FAILED` and skipped.

---

## Project layout

```
run.py                     CLI entrypoint
config.example.yaml        profile + credentials + searches (copy to config.yaml)
.env.example               LLM endpoint + machine settings (copy to .env)
requirements.txt
app/
  config.py                machine settings (local data dirs, headless, proxy)
  local_config.py          loads config.yaml
  db.py                    local data layer (config + SQLite) — replaces Postgres
  queue.py                 console progress / Ctrl-C cancel — replaces Redis
  llm.py                   central LLM endpoint config
  crypto.py                credential handling (plaintext by default)
  apply.py / search.py / form_engine.py / linkedin_auth.py / browser.py   LinkedIn
  pracuj_cli_runner.py / pracuj_*.py / camoufox_browser.py                 Pracuj.pl
  claude_form_agent.py / action_executor.py / multi_step_handler.py
  dom_extractor.py / vision_*.py / field_mapper.py                         external forms
  ai_answerer.py           shared LLM Q&A
```

---

## Disclaimer

For personal and educational use. Automating LinkedIn and Pracuj.pl may conflict
with their Terms of Service; you are responsible for how you use this and for any
consequences to your accounts. No warranty.
