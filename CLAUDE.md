# CLAUDE.md

Rules and project facts for this repo (a private Cantonese voice OS).

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

---

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.
- For exploratory questions ("what could we do about X?"), respond in 2–3 sentences with a recommendation and the main tradeoff. Don't implement until the user agrees.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it — don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan before starting:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

## 5. Safety & Security

**Never introduce vulnerabilities. Never take irreversible actions silently.**

Code safety:
- Never introduce SQL injection, command injection, XSS, path traversal, or hardcoded secrets.
- Validate only at system boundaries (user input, external APIs). Trust internal code.
- Never commit `.env`, credentials, or API keys. Warn the user if they try to.

Destructive action guard — pause and confirm before any action that is:
- Hard to reverse: `git reset --hard`, force-push, dropping tables, deleting files.
- Visible to others: pushing code, opening/closing PRs, sending messages.
- Affecting shared state: CI/CD changes, infrastructure modifications, shared config.

One user approval does not authorize the same action in all future contexts. Confirm each time unless the user has explicitly pre-authorized it in this file.

## 6. Dependency & File Discipline

**Don't add weight without a reason.**

- Don't add a new package if the standard library or an already-imported dependency covers it.
- When adding a dependency, name it and state why the existing stack doesn't cover it.
- Prefer editing existing files over creating new ones.
- Never create documentation files (`.md`, `README`) or test scaffolding unless explicitly asked.
- Don't create planning or analysis documents — work from conversation context.

## 7. Git Discipline

**Commits are intentional. Branches are sacred.**

- Never commit unless the user explicitly asks.
- Never amend a published commit — create a new one instead.
- Never skip hooks (`--no-verify`) or bypass signing unless the user explicitly instructs it.
- Never force-push to `main`/`master` — warn the user if they request it.
- Commit messages: one line, imperative mood, explain *why* not *what*.

## 8. Response Style

**Terse and precise. No filler.**

- No emoji unless the user asks for them.
- No trailing summaries of what you just did — the user can read the diff.
- One sentence per update while working. Silent is not acceptable; verbose is.
- When referencing code, include `file_path:line_number` so the user can navigate directly.
- End-of-turn: one or two sentences — what changed and what's next. Nothing else.

---

## 9. Project Memory

- Memory lives in `C:\Users\timlo\.claude\projects\D--ai-voice-ecosystem\memory\` (index: `MEMORY.md`). Read it before assessing or explaining architecture, pipeline, scheduling or data flow.
- Trust source code for how things behave; trust memory for why they were decided and what happened. Check a remembered file, flag or number still exists before relying on it.
- Update memory when architecture, scheduling, file locations or non-obvious decisions change.
- At the end of a session, append to `SESSIONS.md` (gitignored, written by hand): `## YYYY-MM-DD`, then what was done, what changed, what's next.
- Don't read generated output (HTML, reports, caches) for project context.

---

## 10. Project-Specific Context

`iPhone / Slack → Vercel gateway → Cloudflare Tunnel → Win11 ASR → command router` (live since 2026-07-12)

**Before changing or debugging a component, load skill `voice-os-internals`** (full design notes and incident history). Also: `stock-reports` for stock jobs, `ops-watch-jobs` for watch jobs and key rotation.

### Working here

- Run scripts with `asr\.venv\Scripts\python.exe -X utf8` (system Python lacks packages).
- Tests (CI runs these on every push to `main`): `python tests/pure_logic.py`; `npm run typecheck` in `gateway/` and `dashboard/`; `python ops/generate_homepage.py` must leave no diff.
- Restart VoiceASR by POSTing `{"text": "重啟語音系統"}` (UTF-8) to `localhost:9000/command`, then wait for `/health`. Never an elevated `Restart-Service`.
- Test a phrase live by POSTing it to the same endpoint. This is not a dry run: every command is logged and mirrored to Notion, health phrases (體重, 開始食, 做完運動…) write the real health log, and 提我 sets a real alert. Don't test those live without asking.
- Scheduled tasks run from this working tree, so saved changes to `ops/` are live before any commit.
- Committing `asr/router.py`, `ops/macros.json` or `ops/generate_homepage.py` makes the pre-commit hook `git add` all of `CLAUDE.md`, unstaged edits included.
- Before `git -C D:\ai\thecolab-skills pull`, compare the wired commands old vs new in a scratch worktree: the pull changes live third-party code.
- This repo is public: no secrets, addresses, plates or personal details.
- On a fresh clone: `git config core.hooksPath ops/githooks`.

### Components

| Part | Where |
|---|---|
| iPhone Shortcut | `iphone-shortcut.md` |
| Gateway, Slack bridge, web chat | `gateway/api/` (ESM); Vercel deploys from `main` |
| Tunnel | service `Cloudflared`; config in `C:\ProgramData\cloudflared\` (edit that copy) |
| ASR service | service `VoiceASR` (NSSM), `asr/server.py`, Cantonese Whisper fine-tune |
| Router | `asr/router.py` |
| Health, Recall, web search, home replies | `asr/health.py`, `recall.py`, `websearch.py`, `home.py` |
| Owner-edited config | `ops/macros.json`, `ops/workflows.json`, `ops/recall_items.json` |
| Scheduled jobs and monitoring | `ops/*.py`, most registered by `ops/register_*.ps1` (elevated); older tasks have no script |
| History | `asr/logs/history.jsonl`; byte cursors on it must be shifted by `prune_logs.py` |
| Home page | generated by `ops/generate_homepage.py` |
| Dashboard | `dashboard/`, published by `ops/deploy_dashboard.py` (a git push does not deploy it) |

### Command router

- Exact normalized-phrase allowlist; a few features match by prefix or regex first. A command marked `destructive` needs 確認 within 60 s; none is today, and `RESTART_ASR` runs at once.
- New command: one `COMMANDS` entry (traditional, simplified and English phrases, `destructive`, `run`), plus a line in `DESCRIPTIONS` and `CATEGORIES` in `ops/generate_homepage.py`. Mine `asr/logs/service.log` for misheard forms.
- Whisper's prompt is nearly full (~223 tokens): mark new commands `no_bias`.
- **Current commands** (auto-synced, do not edit between the markers) — <!-- COMMANDS:BEGIN -->`HOME_ALERTS` (有冇警報)、`WATER_OUTAGE` (有冇停水)、`MOTORWAY_CHECK` (條橋有冇事)、`STADIUM_EVENTS` (球場活動)、`HOME_WARNINGS` (警告)、`SCHOOL_HOLIDAYS` (幾時放假)、`SYSTEM_STATUS` (系統狀態)、`LIST_COMMANDS` (有咩指令)、`WEATHER_TODAY` (今日天氣)、`WEATHER_COMPARE` (同琴日比)、`FUEL_PRICES` (油價)、`TIDE_TIMES` (潮汐)、`BIN_DAY` (幾時收垃圾)、`MILK_PRICES` (牛奶價錢)、`MORTGAGE_RATES` (按揭利率)、`EARTHQUAKES` (地震)、`NEWS_HEADLINES` (新聞)、`JACKET_CHECK` (帶唔帶遮)、`MORNING_BRIEFING` (早晨)、`QUOTE_OF_DAY` (今日金句)、`MOVIE_QUOTE` (電影金句)、`SCHEDULE_TODAY` (今日行程)、`CREATE_REMINDER` (提我)、`GENERATE_IMAGE` (畫)、`STOCK_ANALYSIS` (分析股票)、`POLYMARKET_ODDS` (預測市場)、`PINE_INDICATOR` (pine indicator)、`PINE_STRATEGY` (pine strategy)、`RECALL` (記唔記得)、`WEB_SEARCH` (上網搵)、`FAST_START` (開始食)、`FAST_STOP` (食完)、`FAST_STATUS` (斷食狀態)、`LOG_WEIGHT` (體重)、`LOG_WORKOUT` (做完運動)、`RESTART_ASR` (重啟語音系統)、`MACRO_LEAVING_HOME` (出門模式)、`MACRO_HOUSE_CHECK` (屋企資訊)、`MACRO_WIND_DOWN` (瞓覺前)<!-- COMMANDS:END -->

### Don't break

- LLM output is spoken only, never routed into `COMMANDS`.
- Web search text is untrusted: keep `_drop_injected()` and `unsafe()`.
- The web chat (`WEB_COMMANDS`) gets no personal or destructive commands and no chat fallback.
- Macros and workflows never run destructive commands.
- Workflow `briefing-prewarm` (09:55) must stay just ahead of the iPhone's 10:00 briefing automation: move both together.
- Integrations that write to an outside service hand off through a marker file and ask for 確認 (`SECURITY.md` § External integrations).
- Private feeds and tokens stay in user-context tasks that write a sanitized cache under `asr/cache`; the ASR service holds only the Workers AI and Tavily keys.
- What leaves the machine: chat (Cloudflare), web-search text (Tavily, Cloudflare), commands and health data (Notion), alerts including health and reminders (ntfy, some to Discord), Slack replies, and filtered service logs (Grafana Cloud). Recall's search and wording stay local. Changing this needs the owner's approval and a `SECURITY.md` update.

### Environment variables

| Where | Names |
|---|---|
| Vercel (`gateway/.env` holds a local copy of most; `ops/heartbeat.ps1` reads it) | `VOICE_GATEWAY_KEY`, `ASR_URL` (`https://voice.fittertrack.com/inference`), `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET` (token `voice-gateway`, expires ~2027-07), `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN`, `SLACK_ALLOWED_USERS` (empty = nobody) |
| Repo-root `.env` | `CF_ACCOUNT_ID`, `CF_AI_TOKEN`, `TAVILY_API_KEY`, `GOOGLE_ICAL_URL`, `DISCORD_WEBHOOK_URL`, `HOME_LATLON`, `GRAFANA_*` |
| VoiceASR service | `HF_HOME` (`D:\ai\huggingface`), `ASR_MODEL`, `BIN_ADDRESS`; optional `ASR_LANGUAGE`, `ASR_PORT`, `TIDE_PORT`, `OLLAMA_URL`, `OLLAMA_MODEL` (`gemma3:4b`), `OLLAMA_CHAT_MODEL` (`qwen3:8b`) |

Set service variables in `AppEnvironmentExtra` with elevated `Set-ItemProperty`, not `nssm set` (it mangles values with spaces).

### Security

- `/api/voice`: `Authorization` key (timing-safe) plus `X-Timestamp` within ±5 min. `/api/slack`: Slack signature plus the user allowlist. `/api/webchat`: public, held by its command allowlist and rate limits. The tunnel is locked by a Cloudflare Access service token; the ASR service is never exposed directly.
- Suspected attack or leak: follow `INCIDENT.md` (first draft, untested).
- Hardening checklist and latency figures: `SECURITY.md`.

#### Rotating `VOICE_GATEWAY_KEY`

At once if the phone is lost or the key may have leaked; otherwise yearly. Steps: skill `ops-watch-jobs`.

---

## 11. Quality Standard

Sections 1–8 win where they conflict, except that limitations are always reported, even past §8's length limit.

- A first working version is a draft: run it, look at the actual output, fix the biggest weaknesses, then stop.
- Get the whole flow working end to end before polishing any part. No placeholders.
- For voice features, test the live service with the phrases a person would actually say, not only unit tests.
- Never rely on a prompt to make a model ignore untrusted text; filter in code and test with planted instructions.
- For new features or large changes, have a fresh agent review the work and fix the serious findings.
- Never claim a test passed unless it ran. Report known limitations and what couldn't be verified.
