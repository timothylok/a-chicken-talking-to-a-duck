# CLAUDE.md

Behavioral guidelines to reduce common LLM coding mistakes. Copy this file into any new project and fill in the project-specific sections marked with `[FILL IN]`.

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

**Read memory first. Keep it current. Don't let it go stale.**

### Where memory lives

This project's memory file is at:
```
C:\Users\timlo\.claude\projects\D--ai-voice-ecosystem\memory\
```

The memory index is at:
```
C:\Users\timlo\.claude\projects\D--ai-voice-ecosystem\memory\MEMORY.md
```

### When to read memory

When asked to assess, explain, or verify anything about this project — architecture, pipeline behaviour, scheduling, data flow — **read the memory file first**. Only go to source files if memory is silent or ambiguous.

### When to update memory

At the end of any session where significant changes were made, update the memory file when:
- Architecture changes
- New phases or milestones complete
- Pipeline or scheduler changes
- New canonical file locations are established
- Key decisions are made that aren't obvious from the code

### Project-specific session log

At the end of each session, manually append an entry to `D:\ai\voice-ecosystem\SESSIONS.md`:

```
## YYYY-MM-DD
- What was done
- What changed
- What's next
```

No script — this is a manual step. There is no automation that writes entries.

### Source of truth hierarchy

```
Memory file  >  Source code  >  Generated artifacts (HTML, reports, cached output)
```

Never read generated artifacts (HTML, compiled output, cached reports) for project context — they are human-readable outputs, not authoritative state.

---

## 10. Project-Specific Context

### Overview

A private, Cantonese-capable voice OS:

```
iPhone → Vercel API → Cloudflare Tunnel → Win11 ASR → Private agents
```

### Stack (as built — live since 2026-07-12)

- **iPhone client** — iOS Shortcut (recipe: `iphone-shortcut.md`): Record Audio → POST → speak the `reply` (error branch speaks failures).
- **Vercel API gateway** — `gateway/api/voice.ts` (ESM, `"type": "module"` required). `POST /api/voice` returns transcription; `?mode=command` routes to the command router and passes its response through. Command mode also accepts a JSON `{"text": "早晨"}` body (skips ASR) — used by the iPhone morning-briefing automation (`iphone-shortcut.md`). Every 502 logs one `upstream 502` line to Vercel runtime logs (reason — unreachable/timeout with error name + cause code, upstream status with content-type + `cf-ray`, or invalid response — plus elapsed ms; never audio, transcript or body), added 2026-10-06 after an unexplained 502 left nothing to trace.
- **Slack bridge** — `gateway/api/slack.ts`: @mention the bot → Slack-signature-verified event → text forwarded to `/api/voice?mode=command` (same auth/rate-limit/dedupe path as the phone) → router's Cantonese reply posted back to the channel. Only Slack user IDs in `SLACK_ALLOWED_USERS` (Vercel env, comma-separated) may run commands — fails closed, other mentions are logged and ignored (2026-10-14; the 確認 window is global, so any workspace member could otherwise confirm `RESTART_ASR`). Mentions only (scopes `app_mentions:read` + `chat:write` + `files:write` for GENERATE_IMAGE uploads; deliberately not `message.channels`); Slack retries (`X-Slack-Retry-Num`) are acked and ignored to avoid double-execution; slow commands run post-ack via `waitUntil` (`@vercel/functions`, `maxDuration` 300). Per-channel throttle: max 3 command executions/min, over-limit mentions get an immediate 指令太密 reply; `chat.postMessage` retries once (429 `Retry-After` honoured) — a 2026-07-18 burst test showed replies dropping silently when briefings queued behind Ollama past the old 60 s function lifetime. Same allowlist router — no LLM action routing. `GENERATE_IMAGE` (畫/draw/image prefix, Slack-source only) comes back as base64 in `data` and the bridge uploads the PNG (external upload flow, `files.upload` is sunset); generation is local CPU diffusion (`asr/image_gen.py`, `Lykon/dreamshaper-8-lcm` at 4 steps, `guidance_scale=1.0`, **`LCMScheduler` set explicitly** — the repo loads as a plain SD pipeline on PNDM, which turns LCM weights into etched noise; NSFW safety checker deliberately off, with an all-black-frame guard so a failed generation errors instead of posting a black square) so the box never holds a Slack token.
- **Cloudflare Tunnel** — Windows service `Cloudflared` (cloudflared 2026.12.2 via winget MSI (2026-12-07; upgraded 2026-12-23; runs as `NT AUTHORITY\LocalService` with config + credentials in `C:\ProgramData\cloudflared\`, so edit that copy, not `~\.cloudflared`) (eMudhra cert-trust fix needs ≥2026.10.2); upgrade elevated: stop service → `winget upgrade --id Cloudflare.cloudflared` → start service), tunnel `voice-asr`, hostname voice.fittertrack.com, locked by Cloudflare Access service token (only the gateway can pass).
- **Local ASR service** — Windows service `VoiceASR` (NSSM): FastAPI + faster-whisper on CUDA, `language=zh`, `initial_prompt` built from command vocabulary for phrase accuracy. Model: `JackyHoCL/whisper-small-cantonese-yue-english-ct2` (Cantonese+English fine-tune; beat stock `medium` 100% vs 58% command routing on real captured clips, 2026-07-15 — see `ops/asr_bench.py`). Python 3.12 at `C:\Program Files\Python312` (Store Python unusable by services).
- **Command router** — `asr/router.py`: exact normalized-phrase allowlist; destructive commands need 確認 within 60 s. Unmatched speech goes to the chat fallback (plain spoken-Cantonese assistant, Workers AI first with local Ollama as fallback — see Components § Chat fallback; reply-only — chat can never trigger commands). One deliberate exception to exact matching: utterances starting with 提我/提醒我/remind me route to `CREATE_REMINDER` — Ollama extracts `{title, due}` as data only (validated in code: schema, date parse, future-bounded), the router returns a `reminder` payload, and the **iPhone Shortcut** creates the iOS Reminder locally (Apple has no server-side Reminders API). That reminder carries no alert (iOS Shortcuts rejects dynamic alert times), so scheduled task "VoiceOS Reminder Alerts" (`ops/reminder_alerts.py`, every minute, runs as the user — same credential isolation as Notion sync) watches `history.jsonl` and pushes an ntfy notification when each reminder falls due (>24 h overdue = dropped, not alerted late).
- **Monitoring** — scheduled task "VoiceOS Heartbeat" (`ops/heartbeat.ps1`, every 15 min since 2026-10-06 — was hourly, which let a sub-hour outage like the 11-min one on 2026-09-07 pass unseen; a failure pings `/fail` at once, so the interval is the detection delay) → healthchecks.io; logs at `asr/logs/service.log` and `logs/cloudflared.log`. Tunnel drops (added 2026-12-07 after two 530s reached the phone as a 502, invisible to the 15-min heartbeat): the gateway retries a Cloudflare 530 up to twice, 3 s apart (`TUNNEL_RETRIES` in `gateway/api/voice.ts`; a 530 never reached the box, so resending can't double-run a command), and scheduled task "VoiceOS Tunnel Watch" (`ops/tunnel_watch.py`, every 5 min, runs as the user — register with `ops/register_tunnel_watch.ps1`, elevated) scans new `cloudflared.log` lines (byte cursor `asr/logs/tunnel_watch.json`) and pushes ntfy + Discord when real error lines appear (`context canceled` from a service stop is ignored). Gateway errors (added 2026-12-23): scheduled task "VoiceOS Gateway Watch" (`ops/gateway_watch.py`, every 5 min, runs as the user for the Vercel CLI login — register with `ops/register_gateway_watch.ps1`, elevated) reads production request logs via `vercel logs --json` and pushes ntfy + Discord on any 5xx or ≥10 4xx in a window (counts and status codes only; Vercel firewall denies never reach the function so they aren't counted).
- **Conversation history** — every `/command` interaction (chat included) appends a JSON line to `asr/logs/history.jsonl` (NZ timestamp, transcript, channel `source` — voice/text/slack, command, Cantonese reply, structured `data`); `service.log` command lines carry the same tag (`command [slack]: ...`). Command runners may return `(reply, data)` — the dict is stored for later comparisons (e.g. today-vs-yesterday temperature), never spoken. Scheduled task "VoiceOS Notion Sync" (`ops/notion_sync.py`, every 5 min, runs as the user so the Notion key stays out of the VoiceASR service env) mirrors **command entries only** to a Notion database — chat transcripts never leave the machine. Config `ops/notion.json` (gitignored — holds `api_key`, `database_id`); `--setup <parent_page_id>` creates the database. Unconfigured runs are no-ops.
- **Calendar agenda** — `SCHEDULE_TODAY` (今日行程) speaks today's Google Calendar events. Scheduled task "VoiceOS Calendar Sync" (`ops/calendar_sync.py`, every 15 min, runs as the user) fetches the calendar's **secret iCal URL** (`GOOGLE_ICAL_URL` in the gitignored repo-root `.env`), expands recurrences for today+tomorrow with `icalendar` + `recurring-ical-events`, and writes `asr/cache/calendar.json` (event titles + times only) — the command only reads that file, so the ASR service never holds the feed URL. iCal, not OAuth: sidesteps the Google-Workspace-license blocker that killed the original `TODAY_AGENDA`. Reply is stale-guarded at >30 min; not in `WEB_COMMANDS` (personal). Register the task with `ops/register_calendar_sync.ps1` (elevated). Fetch failure keeps the last good cache.
- **Stock automation** — six report tiers (Category 1 fundamentals → 6 Mag 7 risk dashboard), the `dashboard/` Next.js frontend, and the `STOCK_ANALYSIS`/`PINE_INDICATOR`/`PINE_STRATEGY` commands. The 11:10 run also writes the AI bubble gauges (`ops/ai_bubble.py` → `/dashboard/bubble`, zero LLM, 2026-10-20; ntfy when the 0–100 composite moves ≥5 points in a day; the valuation gauge includes cost of capital — 10y Treasury yield and Mag 7 equity risk premium, 2026-10-22). SPCX is no longer excluded from the SEC-based report tiers (`EXCLUDE_NO_SEC_FILINGS` is empty since 2026-10-22; its earnings extractor handles dot-leader, `$ (x)` statements). Architecture, model choices and gotchas: skill `stock-reports` (`.claude/skills/stock-reports/SKILL.md`).
- **Public home page** — https://a-chicken-talking-to-a-duck.vercel.app/ (`gateway/public/index.html`, Cantonese: purpose + command table). Generated by `ops/generate_homepage.py`; the pre-commit hook (`git config core.hooksPath ops/githooks` — rerun on a fresh clone) regenerates it and this file's command list whenever `asr/router.py` is committed. New commands need a description line in the script's `DESCRIPTIONS` dict.
- **NZ data skills** — TheColab connectors (see memory: thecolab-nz-skills) power FUEL_PRICES, TIDE_TIMES, BIN_DAY, MILK_PRICES, MORTGAGE_RATES, EARTHQUAKES and NEWS_HEADLINES via subprocess. 102 were vetted 2026-07; the 2026-12-27 pull (36585a3) was only checked for the wired ones.
- **Home watch** — `ops/home_watch.py` (scheduled task "VoiceOS Home Watch", every 30 min; details in skill `ops-watch-jobs`) powers 有冇警報, 有冇停水, 條橋有冇事 via `asr/home.py` reading `asr/cache/home_watch.json`; 幾時放假 reads the hand-checked `ops/school_terms.json` (dates end 2028). It also feeds 球場活動 (single-day stadium events, heads-up push on the day), a recall watch over the owner-edited `ops/recall_items.json` (public repo: make/model/year and product words only), and `home.briefing_line()`, which 早晨 speaks only when something is wrong or on today. Commands marked `no_bias` stay out of the full Whisper prompt.
- **Web search** — `上網搵 / 上網查 / web search` + question (`asr/websearch.py`, since 2026-12-28): Tavily (free tier 1,000 searches/month, `TAVILY_API_KEY` in the repo-root `.env`; without it the reply says it isn't set up) then Workers AI phrases 1-3 sentences, local Ollama as fallback. Never web chat. Logged as `command: null, status: "search"` (not in Notion, not replayed into chat). Llama 3.3 obeyed instructions planted in a result despite the prompt, so code is the guard: `_drop_injected()` cuts them before the model and `unsafe()` withholds replies with phone numbers, links or bank/password talk — keep both.
- **PriceSpy product watch** — details in skill `ops-watch-jobs` (`ops/pricewatch.py`).
- **Fuel watch** — details in skill `ops-watch-jobs` (`ops/fuelwatch.py`).
- **Polymarket watch** — details in skill `ops-watch-jobs` (`ops/polywatch.py`).
- **US pre-market watch** — details in skill `ops-watch-jobs` (`ops/premarket_watch.py`).
- **AI digest** — details in skill `ops-watch-jobs` (`ops/ai_digest.py`).
- **Workflow rules** — `ops/workflows.json` (IF→THEN, owner-edited, committed — no secrets) evaluated every minute by scheduled task "VoiceOS Workflows" (`ops/workflows.py`, runs as the user). Triggers: `schedule` (once/day at HH:MM with late catch-up) and `history` (new history.jsonl entries, byte cursor). Optional `if` runs a command for its reply/`data` (workflow-sourced `/command` responses keep `data`) and tests `reply_contains`/`data_contains`/`data_gte`/`data_lte` (`{today}`/`{tomorrow}` render as "17 July"). A schedule rule whose condition command or action fails retries on the next minute's run, up to 5 attempts, before it's marked done for the day (since 2026-10-06 — the first briefing-prewarm hit a VoiceASR restart). Actions: ntfy / non-destructive allowlisted commands (destructive refused — a workflow must never arm the 確認 window) / webhook. Built 2026-07-17 as the free from-scratch IFTTT alternative; phone-context triggers (location etc.) belong to iOS Shortcuts automations calling the gateway text path instead. Rule `briefing-prewarm` (09:55) runs 早晨 so the iPhone's 10:00 background briefing automation hits `_morning_briefing`'s 10-min reply cache — iOS timed the shortcut out on the ~20 s fresh build (2026-10-06); move both times together.
- **Voice macros** — `ops/macros.json` (owner-edited, committed — no secrets, same trust model as `ops/workflows.json` above rather than a dynamic plugin system) loaded once at `asr/router.py` import time by `_load_macros()`: each entry chains several existing non-destructive `COMMANDS` into one new trigger phrase, registered as a synthetic `MACRO_<ID>` entry in `COMMANDS` itself, so it gets the confirm/logging/Whisper-vocab/`LIST_COMMANDS` pipeline for free — a JSON-configurable generalization of how `MORNING_BRIEFING` hand-chains its four sections. Per-macro validation at load time skips (logs, never crashes) a macro whose `commands` reference a destructive command, one of the 5 documentation-only stub IDs (`CREATE_REMINDER`/`GENERATE_IMAGE`/`STOCK_ANALYSIS`/`PINE_INDICATOR`/`PINE_STRATEGY` — their real dispatch is intercepted by regex before the `COMMANDS` loop, so their registered `run` is just a usage-hint string), `RESTART_ASR` (not `destructive`, but its `os._exit(0)` timer assumes "reply first, then exit" is atomic — chaining slower steps after it risks killing the process mid-macro), another macro, or a phrase colliding with an existing command/macro. A macro's `pause_english` flag is inherited (`all(...)`) from its chained commands rather than left at the default, so chaining `EARTHQUAKES`/`NEWS_HEADLINES` doesn't reintroduce the English-place-name-mangling bug those flags exist to prevent. Never added to `WEB_COMMANDS` — voice/Slack/text only. Ships with an empty scaffold (`{"macros": []}`); building the mechanism was scoped ahead of any real macro so it could be verified end-to-end with a throwaway example first.
- **Recall** — `記唔記得 / 搵返 / recall` + topic or date (琴日, 上個禮拜, 9月3號, N日前) searches `asr/logs/history.jsonl` (voice/Slack/text history only; whole-file scan, no index — the file is a few hundred KB). Retrieval is deterministic in `asr/recall.py` (character bigrams + English words, skipping briefings/command lists/restarts/earlier recalls); local Ollama (`OLLAMA_CHAT_MODEL`, plain non-persona prompt) phrases 2-3 Cantonese sentences from the hits, reply-only; zero hits returns 搵唔到 without an LLM call. Logged as `command: null, status: "recall"` so quoted chat stays out of Notion and ages out at 30 days. Never web. Chosen 2026-10-12 over the OpenHuman "second brain" blueprint (hosted memory backend, Composio OAuth, no documented API, LLM intent routing would bypass the router guard).
- **Health tracking** — 16/8 fasting, daily weight (89 kg → 80 kg target) and workouts (5/week, yes/no). Voice/Slack/text only, never web. `asr/health.py` (stdlib; the router calls `health.handle()` before the `COMMANDS` loop, deterministic regex parsing — no LLM) is the only writer of `asr/logs/health.json`: you state the exact start (`十二點半開始食`), it computes the 8 h stop (`食完` records the real end; forgotten ones assume 8 h) and the 16 h fast, flagging an early start as non-compliant. A fast is only reported when the previous meal ended ≤24 h earlier (a skipped day means unlogged meals, not an 88 h fast — reply, briefing and Notion row stay silent/blank); a timed `食咗` whose time is >12 h after the latest window's start (open or closed) is a new start, not a stop (2026-10-22/27); `做運動` counts as a workout since Whisper drops the 完. `FAST_START`/`FAST_STOP`/`FAST_STATUS`/`LOG_WEIGHT`/`LOG_WORKOUT` in `COMMANDS` are listing stubs. Scheduled tasks (register with `ops/register_health.ps1`, elevated, both as the user): "VoiceOS Health Alerts" (`ops/health_alerts.py`, every minute) → ntfy + Discord at start+8 h (`食完喇，由而家開始斷食到聽日…`; dropped if >2 h late), a Mon–Fri 10:00 prompt for whatever of weight/workout is unlogged, a Thu–Sun behind-pace workout nudge, a Sunday 20:00 weekly summary; "VoiceOS Health Sync" (`ops/health_sync.py`, every 5 min) → one Notion row per day (`health_database_id` in `ops/notion.json`, one-way mirror, hash-gated so quiet days cost nothing; `Window ≤8h` / `Fast ≥16h` are Yes/No/blank selects — blank = unknown — not checkboxes). Unlike the history consumers it reads `health.json` whole, so there is no byte cursor to keep in step with `prune_logs.py`. Health data deliberately goes to Notion (owner-approved 2026-10-11), unlike chat transcripts. The 早晨 briefing speaks one health line (`health.briefing_line()`: this morning's fast length and latest weight vs target; silent when nothing is logged).
- **External integrations (OAuth)** — follow the pattern in SECURITY.md § External integrations: reads = user-context sync task → sanitized cache under `asr/cache` → command reads the file; writes = marker-file hand-off + 確認. The ASR service never holds OAuth provider tokens; its one permitted token (since 2026-10-01) is Cloudflare Workers AI, for LLM calls carrying no personal data (plus, since 2026-11-09, chat-fallback turns — owner-approved) — see SECURITY.md. (Google Calendar OAuth was the reference implementation; removed 2026-07-29 — no paid Google Workspace license, so OAuth setup was never completable. No token-based integration is currently live; the Calendar agenda read below uses a secret iCal URL, not OAuth, and follows the same sync-task → sanitized-cache → command-reads-file shape.)

### Components

#### Command router + agents

- **Command router** — `asr/router.py`, `POST /command` on the ASR service. Adding a command = one entry in `COMMANDS`: phrases (include traditional + simplified + English variants; mine `asr/logs/service.log` for real misheard forms), `destructive` flag, `run` callable. The Whisper `initial_prompt` rebuilds from `COMMANDS` at startup, so new phrases automatically improve recognition.
- **Current commands** (auto-synced from `COMMANDS` by the pre-commit hook — do not edit between the markers) — <!-- COMMANDS:BEGIN -->`HOME_ALERTS` (有冇警報)、`WATER_OUTAGE` (有冇停水)、`MOTORWAY_CHECK` (條橋有冇事)、`STADIUM_EVENTS` (球場活動)、`HOME_WARNINGS` (警告)、`SCHOOL_HOLIDAYS` (幾時放假)、`SYSTEM_STATUS` (系統狀態)、`LIST_COMMANDS` (有咩指令)、`WEATHER_TODAY` (今日天氣)、`WEATHER_COMPARE` (同琴日比)、`FUEL_PRICES` (油價)、`TIDE_TIMES` (潮汐)、`BIN_DAY` (幾時收垃圾)、`MILK_PRICES` (牛奶價錢)、`MORTGAGE_RATES` (按揭利率)、`EARTHQUAKES` (地震)、`NEWS_HEADLINES` (新聞)、`JACKET_CHECK` (帶唔帶遮)、`MORNING_BRIEFING` (早晨)、`QUOTE_OF_DAY` (今日金句)、`MOVIE_QUOTE` (電影金句)、`SCHEDULE_TODAY` (今日行程)、`CREATE_REMINDER` (提我)、`GENERATE_IMAGE` (畫)、`STOCK_ANALYSIS` (分析股票)、`POLYMARKET_ODDS` (預測市場)、`PINE_INDICATOR` (pine indicator)、`PINE_STRATEGY` (pine strategy)、`RECALL` (記唔記得)、`WEB_SEARCH` (上網搵)、`FAST_START` (開始食)、`FAST_STOP` (食完)、`FAST_STATUS` (斷食狀態)、`LOG_WEIGHT` (體重)、`LOG_WORKOUT` (做完運動)、`RESTART_ASR` (重啟語音系統)、`MACRO_LEAVING_HOME` (出門模式)、`MACRO_HOUSE_CHECK` (屋企資訊)、`MACRO_WIND_DOWN` (瞓覺前)<!-- COMMANDS:END -->
- **NZ data commands** run the vetted TheColab skill CLIs (clone at `D:\ai\thecolab-skills`, junctioned into `.claude/skills`, gitignored; update with `git -C D:\ai\thecolab-skills pull`, after comparing the wired commands old vs new in a scratch worktree) as subprocesses. Bus times was removed 2026-12-28: `at-transport` now requires an Auckland Transport API key. Grocer calls share a lock (`_run_grocer`) because concurrent `--refresh` runs fail on Windows. Location values must be disambiguated — bare suburb names have fuzzy-matched Sydney (fuel) and Papakura (bins).
- **Replies** pass `_pause_english()` (Chinese comma between adjacent English words for iOS TTS pauses); executed replies are logged to `service.log` (UTF-8 — PowerShell 5.1 needs `Get-Content -Encoding UTF8`).
- **Chat fallback** — unmatched speech → a plain spoken-Cantonese phone assistant (the Stephen Chow persona was removed 2026-11-09). Answered by Cloudflare Workers AI (`llama-3.3-70b-instruct-fp8-fast`, 1-3 s, shares the 10k-neuron/day ledger and stops at 8,500) first, because 4-8B local models stated wrong facts; any failure falls back to local Ollama (`OLLAMA_CHAT_MODEL`, default `qwen3:8b`, `think: false`). The prompt carries today's NZ date and tells the model its input is speech-to-text. History replay: last 8 chat turns / 2 h, skipping give-up replies (`唔知`, `對唔住`…) so a 4B model can't copy them. Chat turns go to Cloudflare (SECURITY.md amendment 2026-11-09); commands, health, reminders and Recall stay local. Reply-only by design: LLM output is never routed back into `COMMANDS` (prompt-injection guard). Whisper's `INITIAL_PROMPT` is full (219 of ~223 tokens) — adding vocabulary means removing some.
- **Planned agents** — Notion updates, MCP pipelines, quant analysis jobs (`RUN_DEMARK_SCAN`).

This layer is the automation brain.

### Environment variables

Gateway (Vercel env; local copy in `gateway/.env`, gitignored):
- `VOICE_GATEWAY_KEY` — shared secret required in the `Authorization` header to hit `/api/voice`
- `ASR_URL` — `https://voice.fittertrack.com/inference`
- `CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET` — Cloudflare Access service token (`voice-gateway`, expires ~2027-07)
- `SLACK_SIGNING_SECRET` / `SLACK_BOT_TOKEN` — Slack bridge: request-signature verification and `chat.postMessage`
- `SLACK_ALLOWED_USERS` — Slack member IDs permitted to run commands (empty = nobody)

ASR service (AppEnvironmentExtra REG_MULTI_SZ under the service's Parameters key — write it with elevated `Set-ItemProperty`, not `nssm set`, whose quoting mangles values with spaces; currently set: HF_HOME, FUEL_LOCATION, BIN_ADDRESS, ASR_MODEL):
- `HF_HOME` — model cache (`D:\ai\huggingface`)
- `FUEL_LOCATION` — no longer read (`FUEL_PRICES` moved to the Gaspy national average 2026-10-19 after petrolmate's NZ station data went empty); harmless to leave set
- `BIN_ADDRESS` — Auckland Council property ID (numeric — keeps the street address out of git and the spoken reply)
- `TIDE_PORT` — optional override; default `auckland`
- `HOME_LATLON` — repo-root `.env`, read by `ops/home_watch.py` only; `lat,lon`, default a Glenfield suburb point
- `ASR_MODEL` / `ASR_LANGUAGE` / `ASR_PORT` — default `medium` / `yue`(→`zh`) / `9000`
- `OLLAMA_URL` / `OLLAMA_MODEL` / `OLLAMA_CHAT_MODEL` — local Ollama, default `http://localhost:11434` / `gemma3:4b` (reminder extraction, translation) / `qwen3:8b` (chat fallback and Recall)

### Security model

- **Gateway key** — only clients with `VOICE_GATEWAY_KEY` can hit `/api/voice` (timing-safe compare; requests also need a fresh `X-Timestamp` header, ISO 8601 within ±5 min, to bound replay).
- **Tunnel** — only Cloudflare → the ASR service; no direct public access to the Win11 machine.
- **Local ASR + agents** — never exposed directly; only reachable via the tunnel.

#### Incident response

Suspected attack or leak: follow `INCIDENT.md` (first draft 2026-12-24, scenarios A-F, untested).

#### Rotating `VOICE_GATEWAY_KEY`

Rotate immediately if the phone is lost or the key may have leaked; otherwise yearly. Steps: skill `ops-watch-jobs`.

### Hardening checklist

All 17 findings from the 2026-07-11 design review are closed — the full checklist
with its dated implementation notes lives in `SECURITY.md` § Hardening checklist.

Measured latency (2026-09-09, `SECURITY.md` § Latency benchmark): a warm matched
voice command is ~2.1 s end-to-end (~1.9 s ASR + ~0.2 s router), inside the <3 s
target. The Cloudflare tunnel adds nothing measurable. Cold Vercel starts (~3.5 s)
and 7 s utterances (~3.3 s) exceed it; the chat fallback is 1-3 s on Workers AI
(since 2026-11-09); the local fallback is ~10-15 s because it is local LLM generation,
which the <3 s target never covered — it was 17-32 s *and intermittently timing out*
until the 2026-09-09 reply cap.

---

## 11. Lessons Learned

Generalized patterns from past mistakes — apply these proactively.

| Lesson | Pattern | How to avoid |
|--------|---------|--------------|
| Memory before files | Inspected source before checking memory; found contradictory state | Always read memory file first for context on established architecture |
| Stop hooks don't write entries | Assumed automation handled session log; log went stale | Manually add log entries before running any regeneration script |
| Confirmation scope | User approved an action once; assumed blanket approval | Re-confirm destructive or shared-state actions each session unless pre-authorized in this file |
| Speculative error handling | Added validation for states that can't occur internally | Only validate at true system boundaries; trust internal invariants |
| Silent interpretation | Picked one of two interpretations and implemented without asking | Surface ambiguity before touching code |

---

**These guidelines are working if:** diffs contain fewer unnecessary changes, rewrites due to overcomplication decrease, and clarifying questions arrive before mistakes rather than after.

---

## 12. Quality Standard

Sections 1–8 win where they conflict.

- A first working version is a draft: run it, look at the actual output, fix the biggest weaknesses, then stop.
- Get the whole flow working end to end before polishing any part. No placeholders.
- For voice features, test the live service with the phrases a person would actually say, not only unit tests.
- Never rely on a prompt to make a model ignore untrusted text; filter in code and test with planted instructions.
- For new features or large changes, have a fresh agent review the work and fix the serious findings.
- Never claim a test passed unless it ran. Report known limitations and what couldn't be verified.
