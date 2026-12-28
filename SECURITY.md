# Security — credential isolation

Why and how the voice OS separates the internet-facing ASR service from the
credentials the automations use. Companion to the hardening checklist in
CLAUDE.md.

## Threat model

The VoiceASR service is the one process on the Win11 box that continuously
consumes input from the internet: audio bytes arrive through the Cloudflare
tunnel and are fed into ffmpeg/faster-whisper decoders, plus JSON text into
the command router. Decoders are the classic soft spot — a memory-safety bug
in audio parsing is the realistic way an attacker who obtained the gateway
key (or Cloudflare Access token) turns "can send requests" into "can run code
on the box". The router's exact-match allowlist protects against *prompt*
injection, but not against a bug in the parsing layer beneath it.

Until 2026-07-16 the service ran as `LocalSystem`: a compromise of the
service was a compromise of the entire machine, making credential placement
moot.

## Measure 1 — run the service as a low-privilege account

VoiceASR runs as the virtual service account `NT SERVICE\VoiceASR` (no
password to manage; identity exists only for this service). A compromise of
the service is then contained to what that account can touch:

| Path | Access | Why |
|---|---|---|
| `D:\ai\voice-ecosystem` | read/execute | code, venv, data files |
| `D:\ai\voice-ecosystem\asr\logs` | modify | service.log, history.jsonl |
| `D:\ai\voice-ecosystem\asr\cache` | modify | grocer parquet cache (`GROCER_NZ_CACHE`), temp (`TMP`/`TEMP`) |
| `D:\ai\thecolab-skills` | read/execute | NZ data skill CLIs |
| `D:\ai\huggingface` | modify | model cache (revision checks write lock files) |
| `ops/notion.json`, `ops/ntfy.json`, `gateway/.env` | **explicit deny** | secrets — see Measure 2 |

Supporting changes (all applied by `ops/harden_voiceasr.ps1`):

- `nssm.exe` copied to `C:\Program Files\nssm\` — the WinGet install lives
  inside the user profile, unreadable to a service account.
- `SeServiceLogonRight` granted to the virtual account via secedit (`sc.exe`
  does not grant it automatically).
- `TMP`/`TEMP` and `GROCER_NZ_CACHE` pointed at `asr\cache` — the virtual
  account has no usable home directory, so anything that writes to `~` or
  the system temp must be redirected explicitly.

Cloudflared ran as `LocalSystem` until 2026-12-23; it now runs as
`NT AUTHORITY\LocalService` with its config and credentials copied to
`C:\ProgramData\cloudflared\` (the originals under `C:\Users\timlo\.cloudflared`
are left in place) and Modify only on `logs\cloudflared.log`. The ImagePath
and ObjectName were set in the service registry key, because `sc.exe config`
failed silently here. Upgrade or reconfigure it elevated.

## Measure 2 — keep agent credentials out of the service's reach

Design rule: **the ASR service holds as few credentials as possible.** Anything
that needs a secret runs in a separate process under the user account, consuming
data the service wrote. The exceptions are two API keys it reads from `.env`, for
Cloudflare Workers AI and Tavily web search (both described under § External
integrations).

Current inventory:

| Credential | Where it lives | Who reads it |
|---|---|---|
| Notion API key | `ops/notion.json` (gitignored, deny-ACLed) | "VoiceOS Notion Sync" task, runs as user |
| ntfy topic | `ops/ntfy.json` (gitignored, deny-ACLed) | heartbeat / milk-watch / reminder-alerts tasks, run as user |
| Gateway key + CF Access token | `gateway/.env` (gitignored, deny-ACLed) + Vercel env | Vercel only; local copy for reference |
| Slack signing secret + bot token | `gateway/.env` (same file as above) + Vercel env | Vercel only; never on the Win11 box |
| VoiceASR service env | registry `AppEnvironmentExtra` | model path, fuel location, property ID — nothing sensitive |

The deny ACEs make the separation enforcement, not convention: even with
read access to the repo, the service account cannot open the three secret
files.

**Future commands that need secrets** (e.g. a Vercel deploy hook URL) must use a hand-off pattern instead of putting the
credential in the service env: the router writes a "requested" marker file
under `asr\logs`, and a scheduled task running as the user watches for the
marker and performs the privileged action. Costs up to a minute of latency;
buys a service that never holds a secret.

## External integrations (the "plugin" pattern, added 2026-07-17)

Every integration with an authenticated external service follows one of two
shapes. (Google Calendar was the reference implementation for reads; removed
2026-07-29 — no paid Google Workspace license, so OAuth setup was never
completable. No reads integration is currently live; follow the shape below
when the next one is built.)

**Reads — synced sanitized cache:**
a user-context scheduled task holds the credentials, pulls from the provider
on a cadence, sanitizes the response to the minimum fields the reply needs,
and atomically writes a cache file under `asr\cache`. Commands only ever
read the file. A compromised service sees only pre-minimized data; a dead
task or revoked grant shows up as staleness, which the command reports in
friendly Cantonese.

Home watch (`ops/home_watch.py`, 2026-12-28) follows the same shape without credentials: the home point (`HOME_LATLON`, gitignored `.env`) is matched against alert areas and outages on this machine and is not sent to any source, and the VoiceASR service only reads the cache.

**Exception — Cloudflare Workers AI** (owner decision, 2026-10-01): the
service may hold a Workers AI token (`CF_AI_TOKEN`) for LLM calls that carry
no personal data (e.g. public news headlines, public market data). Reasoning:
no personal data is sent, and against local Ollama on the 4 GB GTX 1650 it is
several times faster (benchmarked 2026-10-01) at negligible cost (10,000 free
neurons/day). Reminders and anything else personal stay on local Ollama.

**Amendment — chat fallback (owner decision, 2026-11-09):** unmatched speech
(the chat fallback in `asr/router.py`) is answered by Workers AI first, because
the local 4-8B models stated wrong facts (Japan 37M, Singapore 580k). The request
carries the system prompt, the last 8 chat turns of the last 2 h, and the new
utterance — chat only: command entries, health data, reminders and Recall stay
local. Local Ollama is the fallback when Cloudflare is unreachable or the day's
neuron ledger passes 8,500. The service reads only `CF_ACCOUNT_ID` / `CF_AI_TOKEN`
from the repo-root `.env`; it does not read the other keys there.

**Amendment — web search (owner request, 2026-12-28):** 上網搵… sends the words
after the prefix to Tavily, and those words plus the results to Workers AI (local
Ollama if that fails). Only an explicit prefix triggers it; history, health and
reminders are never included. The service reads `TAVILY_API_KEY` from `.env`. Results
are untrusted: in testing Llama 3.3 repeated a planted "call this number to verify
your bank account" despite the prompt, so `asr/websearch.py` drops AI-directed
sentences before the model sees them and withholds replies containing phone numbers,
links or bank/password requests. Both are pattern filters, not a guarantee; false
facts on a page can still be read out. The reply is only spoken, never routed into
`COMMANDS`, and the public web chat cannot reach it.

**Writes — marker-file hand-off** (as above), plus an idempotency key in the
marker and the existing spoken-確認 flow for anything destructive. Not yet
exercised; build it when the first write integration lands.

Rules for every integration, no exceptions:

- Narrowest OAuth scope that works (calendar: `calendar.events.readonly`,
  not `calendar`).
- Credentials in `ops/<provider>.json` — gitignored **and** deny-ACLed to
  the service account (add the file to `ops/harden_voiceasr.ps1`).
- Silent no-op when unconfigured; its own log under `asr\logs`.
- Sanitized data only in service-readable files (titles/times, never
  attendees, bodies, or IDs).
- Errors map to spoken Cantonese, never leaked internals; staleness beats
  silence.
- No LLM ever selects or parameterizes an integration call — commands are
  exact-phrase allowlist entries like everything else.

**Workflow rules** (`ops/workflows.json` + "VoiceOS Workflows" task) follow
the same discipline: the config is owner-edited only (the service account is
read-only on the code tree), actions are limited to ntfy pushes, allowlisted
**non-destructive** commands (destructive IDs are refused so a workflow can
never arm the spoken-確認 window), and plain webhooks; every firing is
logged to `asr\logs\workflows.log`, and workflow-run commands are tagged
`source: "workflow"` in history. Workflow-triggered history entries are
ignored as triggers (no feedback loops).

## Slack bridge surface (added 2026-07-17)

`gateway/api/slack.ts` is a second inbound path, but it terminates at Vercel —
nothing new reaches the Win11 box directly:

- Every request must carry a valid Slack HMAC-SHA256 signature
  (timing-safe compare, ±5 min replay bound); unsigned/forged traffic gets 401.
- Only `app_mention` events are processed (the app is deliberately not
  subscribed to channel messages); other bots' messages are ignored.
- The extracted text is forwarded through the **existing** `/api/voice`
  path with the gateway key, so auth, rate limiting, idempotency, and
  Cloudflare Access all apply unchanged — the router's exact-match allowlist
  and confirmation flow are the same as for voice.
- Slack delivery retries are acked and ignored (no double execution);
  each forwarded command carries the Slack event timestamp so distinct
  requests are never falsely deduplicated.
- Per-channel throttle (2026-07-18): max 3 command executions per channel
  per minute, so a mention burst can't queue slow commands into silent
  reply drops or tie up the ASR box; over-limit mentions get an immediate
  "too fast" reply. Reply posting retries once (429 `Retry-After`
  honoured) — feedback is never dropped silently.
- The bot token's scopes are `chat:write` + `app_mentions:read` +
  `files:write` (image uploads for GENERATE_IMAGE); a leaked token can post
  messages and files, not read history or join channels.
- GENERATE_IMAGE (2026-07-19) keeps credential isolation: the image is
  generated locally (CPU, offline HF model) and returned as base64 in the
  command response; the bridge does the Slack upload — the local box still
  never holds a Slack token. The prompt is free text but only ever a
  subprocess argument (arg list, no shell) and file content, never a
  command. Slack-source only, enforced in the router.
- Command history entries record their channel (`source`: voice/text/slack)
  for auditability in `history.jsonl`, `service.log`, and the Notion mirror.

## Residual risks / open items

- ~~`Authenticated Users` Modify on the `D:\ai` tree~~ **Closed 2026-07-16**
  via `ops/tighten_acls.ps1`: inheritance broken on `D:\ai\voice-ecosystem`
  and `D:\ai\thecolab-skills`, blanket Modify removed, `timlo` granted
  explicit Full Control. The service account is now read-only on code
  (write only to `asr\logs` and `asr\cache`). Side effect: the service can
  no longer write `__pycache__`, so Python skips bytecode caching at startup.
- ~~Cloudflared on `LocalSystem`~~ **Closed 2026-12-23**: runs as
  `LocalService`, see Measure 1.
- Ollama listens on localhost with no auth; a compromised service account
  can use it (reply-only — it cannot trigger commands).

## Cyberattack hardening pass (2026-12-23)

Scenario: a targeted attack on the public Vercel gateway and this PC.

Vercel edge (project `a-chicken-talking-to-a-duck`, Hobby plan):

- Custom WAF rules, limit 3 per project (2 live, 1 free; they cannot be merged,
  one action per rule): `webchat-flood-limit` (rate limit `/api/webchat`
  30 per 60 s per IP, 5 min) and `block-scanner-paths` (deny `/.env`, `/.git`,
  `/wp-` prefixes). Managed with the `vercel firewall` CLI; the Vercel MCP
  cannot read this project's firewall.
- `/api/webchat`: 10/min per IP plus a global 30/min cap, command timeout 55 s,
  `maxDuration` 60; client IP from `x-real-ip` / `x-vercel-forwarded-for`.
- `vercel.json` headers on `/api/*` and the public pages: HSTS, nosniff,
  no-referrer, Permissions-Policy (`microphone=(self)` for `chat.html`),
  no-store; CSP and `X-Frame-Options: DENY` on the pages. `/dashboard` is
  deliberately excluded.
- All 7 env vars are Production-only and `sensitive`. Preview deployments sit
  behind SSO protection. Never `vercel env rm <name> preview`: it deletes the
  whole variable (patch targets through the API instead).

This PC:

- RDP rules (TCP/UDP-In) limited to `LocalSubnet,100.64.0.0/10` (Tailscale).
- Postgres `listen_addresses = 'localhost'` (backup `postgresql.conf.bak-20261223`).
- Cloudflared on `LocalService` (Measure 1) and upgraded to 2026.12.2.

Secrets and detection:

- `ops/secret_scan.py`, run first by `ops/githooks/pre-commit`: blocks staged
  secret patterns and sensitive filenames (`.env.example` allowed); prints
  only a 6-character prefix; opt-out marker `secret-scan: ignore`. The repo is
  public. A scan of all 327 commits found no secrets.
- "VoiceOS Gateway Watch" (`ops/gateway_watch.py`, every 5 min) polls
  production request logs and pushes ntfy + Discord on any 5xx or 10 or more
  4xx in a window (status codes and counts only; firewall denies never reach
  the function so they are not counted). A crash does not change the Task
  Scheduler result; it shows as a Discord message and in the day's log.
- A Cloudflare API token (`cfut_`) had been pasted into
  `.claude/settings.local.json` allow entries; the entries were removed. The
  token itself was not revoked (owner recognised it).

A first-draft incident runbook is in `INCIDENT.md` (untested, no drill yet).

Not done: rotating `VOICE_GATEWAY_KEY`, the Slack tokens and the Cloudflare
Access service token; BitLocker, Defender ASR rules,
auto-update and scheduled-task script ACL checks. Other listeners seen and
left as they were: Jellyfin 8096, node 3000, Toolkit 19999/30002, Dropbox
17500 (firewall rule allows any address), SMB 445.

## File handling (audited 2026-07-16)

The request path never turns client input into a path or command:

- Client filenames are never read — the ASR server takes `upload.read()`
  bytes; the gateway forwards the raw body without parsing the multipart.
- Audio decodes in-memory (`io.BytesIO` → faster-whisper's embedded PyAV);
  there is no ffmpeg command line and no shell anywhere in the request path.
- The only subprocesses (`_run_skill` skill CLIs) use argument lists (never
  `shell=True`) built from owner-set env vars or `int()`-validated IDs.
- Validation at both hops: content-type allowlist, 4 MB gateway / 16 MB local
  size caps before decode, 120 s duration cap before GPU inference,
  undecodable audio → 400. Residual risk is a decoder-library parsing bug,
  contained by the service-account isolation above.
- The only file written from request data is `history.jsonl` (JSON-encoded,
  fixed path).

## Transcript retention

Decided 2026-07-16, enforced by `ops/prune_logs.py` via the daily
"VoiceOS Log Prune" scheduled task (03:32, runs as the user):

| Data | Where | Retention |
|---|---|---|
| Chat transcripts (`command == null`) | `asr/logs/history.jsonl` | **30 days** |
| Command entries | `asr/logs/history.jsonl` | forever (mirrored to Notion) |
| Rotated service logs (all transcripts) | `asr/logs/service-*.log` | **90 days** (phrase-mining window) |
| Notion 語音歷史 DB | Notion cloud | forever — commands only, chat is never copied to Notion (it does go to Cloudflare Workers AI) |

The pruner rewrites `history.jsonl` atomically and only within the region the
Notion sync's byte-offset cursor has already passed, shifting the cursor by
the bytes removed — nothing is double-synced or lost. If the service appends
mid-prune, the run aborts and retries the next day.

**Recall (記唔記得, since 2026-10-12)** searches this file and answers with the
local Ollama model only — never Workers AI, since history is personal data (the
chat fallback sends its last 8 turns to Workers AI, per the 2026-11-09 amendment
above; Recall never does). A
recall reply can quote chat turns, so it is recorded with `command == null`
(status `recall`): that keeps it out of the Notion mirror and under the 30-day
chat retention above, with no change to either script.

## Log header audit (2026-09-09)

Closes the last open item on the hardening checklist: *are `Authorization`
headers or audio bodies reaching Vercel, Cloudflare, or local logs?* Answer:
no, on every surface that could be inspected.

**Code paths.** The gateway has 8 `console.error` calls (all in
`gateway/api/slack.ts`); every one logs a Slack API error code or an HTTP
status, none logs a header, body, or env value. `gateway/api/voice.ts` reads
`authorization` (line 65) and sets `CF-Access-Client-Id/Secret` (lines 123-124)
but never logs either. No logging call in `asr/*.py` touches a header or token.

**Vercel.** Runtime-log retention on this plan is 1 hour, so a retrospective
audit is not possible by construction — the evidence has to be generated. A
probe request was sent to production carrying a canary value in the
`Authorization` header (wrong key, so it 401s at `keyMatches` and writes
nothing to `history.jsonl` or Notion). The only line Vercel recorded was:

    POST /api/voice 0 [info/serverless]  dep=dpl_7zxJNDbeSd287azYpU9eU3FmZkrM

No headers, no body. Full-text searches for the canary value and for `Bearer`
over the same window returned nothing. Vercel records request metadata
(method, path, status, duration, deployment), not request headers.

**Cloudflare.** `logs/cloudflared.log` covers the whole life of the system
(2026-07-11 → 2026-09-08, ~2 MB) at `level=info` with zero `DBG` lines. Zero
matches for `authorization`, `bearer`, `cf-access`, `client-secret`, `token=`
or `key=`. Note that raising cloudflared's log level to `debug` would change
this — leave it at info.

**Local.** `asr/logs/service.log`, the rest of `asr/logs/`, and the 16 MB
`logs/ollama.log` are all clean on the same patterns. Audio capture
(`ASR_CAPTURE_DIR`, `asr/server.py:97`) is opt-in, is **not** set in the live
`VoiceASR` service environment, and no capture directory or audio file exists
on disk.

**Limit of this audit.** Cloudflare Access's own dashboard-side authentication
log could not be inspected from here. It records the service token's *client
ID* on each auth event by design; the client *secret* is never logged. Transcripts
in `history.jsonl` are deliberate and governed by § Transcript retention — they
are not a finding.

## Latency benchmark (2026-09-09)

Closes the last hardening item. Measured per hop so the budget is attributable,
not just a single end-to-end number. Test clips were **synthesised locally**
(Windows SAPI -> ffmpeg AAC/m4a mono 44.1 kHz, matching what iOS sends) at 2.0 s
and 7.2 s, since the real captured clips were deleted in 2026-07-16 per the
retention rules. Content is English, which is irrelevant to timing — Whisper
cost tracks audio duration, not language — but it does mean these numbers
measure the *pipeline*, not Cantonese accuracy (that is `ops/asr_bench.py`'s
job). Each clip carried unique metadata so the gateway's 60 s body-hash dedupe
could not 409 the repeats.

| Hop | 2.0 s clip | 7.2 s clip |
|---|---|---|
| A. ASR direct (`localhost:9000`) | 1.25-1.48 s | 1.49-2.77 s |
| B. + Cloudflare tunnel | 1.18-1.51 s | 1.67-1.78 s |
| C. + Vercel gateway (full path) | 1.93 s warm, 2.79-3.52 s cold | 2.45-3.30 s |
| Router only (matched command) | 0.21 s | — |
| Chat fallback (Ollama, unmatched) | 16.9-32.3 s | — |

**The tunnel is free.** Hop B is indistinguishable from hop A — TLS handshake is
~0.04 s on a reused connection and ASR compute dominates. Cloudflare is not
where latency goes, so don't optimise it.

**Verdict: the <3 s target holds for the normal case and not the edges.** A warm
matched voice command is ~1.93 s of transcription plus ~0.21 s of routing,
about **2.1 s end-to-end**. Two things break it: a cold Vercel function adds
roughly 0.9-1.6 s (first two runs were 2.79 s and 3.52 s before settling), and a
7 s utterance costs ~3.3 s. Both are tolerable; neither is worth engineering
away for a personal system.

**The real outlier is the chat fallback**, and measuring it found a fault, not
just a slow path: uncapped generation meant an open-ended question could run 420
tokens / 31.3 s on a *warm* model and blow the old 30 s timeout, so a good answer
came back as "chat engine unavailable" (one real occurrence in `service.log`
2026-09-09). Capping the reply at 160 tokens with a last-complete-sentence trim,
and raising the timeout to 60 s for the cold-reload case, put the worst of five
test prompts at **14.5 s**. That is still 5x the <3 s target because it is local
LLM generation, which the target only ever covered for command routing. A first
cold ASR request also costs ~2.5 s against ~1.3 s warm.

## Hardening checklist (2026-07-11 design review)

Moved here from `CLAUDE.md` on 2026-08-27: all 17 items are closed as of
2026-09-09, so this is a record rather than live guidance.

### Hardening checklist

Findings from the 2026-07-11 design review, in priority order. Check items off as they are implemented.

#### Critical — do before anything goes live

- [x] **Lock the tunnel with Cloudflare Access service tokens.** *(Done 2026-07-11: app `voice-asr`, service token `voice-gateway`.)* The tunnel hostname is public and bypasses the Vercel gateway key entirely. Gateway sends `CF-Access-Client-Id`/`CF-Access-Client-Secret` headers; Cloudflare rejects all other traffic at the edge so the Win11 box never sees unauthenticated requests.
- [x] **Command allowlist, not fuzzy matching.** *(Done 2026-07-11: `asr/router.py`, exact normalized-phrase match only.)* Destructive commands (deploys, writes) match only exact allowlisted phrases. If an LLM router is added, it may only output a command ID from a fixed enum — never free-form actions (prompt-injection guard).
- [x] **Confirmation step for destructive commands.** *(Done 2026-07-11: destructive commands return `needs_confirmation`; 確認/confirm within 60 s executes, 取消/cancel clears.)* Echo the transcription back and require confirm before executing (also guards against Cantonese misrecognition).
- [x] **Upload limits at the gateway.** *(Done 2026-07-14: 4 MB body cap, content-type validation, and per-instance rate limit (10/min) in `gateway/api/voice.ts`; audio duration capped at 120 s in `asr/server.py`.)* Max file size, max audio duration, content-type validation, rate limiting. ASR inference is compute-heavy — unlimited uploads = trivial DoS of the Win11 box. Note Vercel's ~4.5 MB body limit: enforce compressed audio (AAC/Opus) client-side.

#### High — do before daily use

- [x] **Key hygiene.** *(Done 2026-07-15: timing-safe compare was already in `gateway/api/voice.ts`; added required `X-Timestamp` header (ISO 8601, ±5 min) to bound replay; rotation procedure documented under Security model. Shortcut must send the new header — see `iphone-shortcut.md` step 2.)* Never share the iOS Shortcut containing the key via iCloud.
- [x] **Isolate ASR from agent credentials.** *(Done 2026-07-16: VoiceASR runs as virtual account `NT SERVICE\VoiceASR` via `ops/harden_voiceasr.ps1`; deny ACEs on `ops/notion.json`, `ops/ntfy.json`, `gateway/.env`; grocer cache + TMP redirected to `asr/cache`. See SECURITY.md — incl. the Authenticated Users residual risk.)* ASR service runs under a low-privilege account/container; agent credentials (Notion, Vercel hooks, quant jobs) live in a separate process the ASR service cannot read.
- [x] **File handling safety.** *(Audited 2026-07-16 — satisfied by design, no changes needed: client filenames never read (server uses `upload.read()` only; gateway forwards raw bytes); decoding is in-memory BytesIO→PyAV, no ffmpeg CLI, no shell; `_run_skill` subprocesses use arg lists with owner-set/int-validated values; size+content-type validated at both hops, duration capped before inference. See SECURITY.md.)* Never use client-supplied filenames in paths or shell commands (path traversal / command injection via ffmpeg); validate audio before decoding.
- [x] **Keep secrets and audio out of logs.** *(First pass 2026-07-16: benchmark audio capture removed and deleted; transcript retention decided and enforced — chat 30 d, rotated logs 90 d, commands forever, via "VoiceOS Log Prune" daily task + `ops/prune_logs.py`. Closed 2026-09-09 by the Vercel/Cloudflare header audit — see § Log header audit below.)* Authorization headers and audio bodies must not appear in Vercel, Cloudflare, or local logs; decide deliberately where transcripts are stored and for how long.

#### Reliability / usability

- [x] **Run cloudflared and the ASR server as auto-restarting Windows services**; disable sleep/hibernate on the Win11 box. *(Done 2026-07-11: services `Cloudflared` and `VoiceASR` (NSSM), both auto-start; AC sleep/hibernate disabled.)*
- [x] **Health check + external uptime ping** so silent failure (sleep, Windows Update reboot, dead tunnel) gets noticed. *(Done 2026-07-12: `ops/heartbeat.ps1` via "VoiceOS Heartbeat" scheduled task every 10 min → healthchecks.io, 30-min period; /fail ping with reason on detected failure.)*
- [x] **User feedback channel.** Push or spoken confirmation of success/failure — never silent execution. *(Done 2026-07-12: shortcut speaks the router's `reply`, with an error branch for failures.)*
- [x] **Idempotency keys at the gateway** so double-taps/retries don't run a command twice. *(Done 2026-07-15: SHA-256 body dedupe in `gateway/api/voice.ts` — identical bytes within 60 s get 409; per-instance best-effort like the rate limit. Catches network retries; two separate recordings are two commands by design.)*
- [x] **Benchmark latency on real hardware.** *(Done 2026-09-09 — see § Latency benchmark below. Warm matched command ~2.1 s end-to-end, inside the <3 s target; cold Vercel start and long utterances exceed it. The "before locking model size" framing was already moot: the model was locked 2026-07-15 on routing accuracy.)*
- [x] **Validate Cantonese accuracy early.** *(Done 2026-07-15: capture mode + `ops/asr_bench.py` benchmark on 12 real phone clips; switched production to the `JackyHoCL/whisper-small-cantonese-yue-english-ct2` fine-tune — 100% vs 58% command routing, 3× faster. faster-whisper decodes iOS `audio/mp4` directly, no conversion needed. SenseVoice not needed unless the fine-tune regresses in daily use.)*
