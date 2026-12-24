# Incident runbook (first draft, 2026-12-24)

For a suspected attack on the public gateway or on the Win11 box. No secret values belong in this file: the repo is public.

Steps marked **(untested)** have never been run for real. Update this file after the first drill or incident.

Path: iPhone / Slack / web chat -> Vercel gateway -> Cloudflare Tunnel (Access-protected) -> Win11 `VoiceASR` -> router.

## 0. First five minutes

1. **Write down the time and what you saw** (alert text, Discord message, odd phone behaviour). Keep it for the timeline.
2. **Pick the scenario below.** If unsure, treat it as a leaked key (B).
3. **Contain before you investigate** if the box is involved (scenario C or D): stop the tunnel first, then look.
4. **Do not delete logs.** Copy them first (section H).

What the alerts mean:

| Alert | Source | Meaning |
|---|---|---|
| "呢五分鐘有 N 個 4xx 拒絕" | Gateway Watch | 10 or more rejected requests in a window: key guessing or flooding. Go to A. |
| `gateway_watch failed` | Gateway Watch | Watcher itself broke (often a Vercel CLI login problem), not an attack. Check the log of that day and the day before. |
| 5xx alert | Gateway Watch | Gateway or tunnel failing. Check `/health` of the tunnel (section G). |
| Tunnel Watch error | `ops/tunnel_watch.py` | `cloudflared` errors. A 530 means the tunnel is down. |
| Heartbeat `/fail` | healthchecks.io | ASR or the box is unhealthy. |

Firewall denies and rate limits never reach the function, so a flood the firewall absorbed will not trigger the 4xx alert.

## A. Flood or scanning on the public gateway

Symptoms: a 4xx or 5xx burst, a bill or usage spike, slow responses.

1. Look at the traffic: from `gateway/`, run `vercel logs --json --environment production --no-follow --limit 200 --scope timothyloks-projects` (status codes, paths, no bodies).
2. Existing rules: `vercel firewall rules list --scope timothyloks-projects`. `webchat-flood-limit` and `block-scanner-paths` are live. The Hobby plan allows 3 custom rules, so one slot is free for a targeted block (for example a path or IP). Adds are drafts until `vercel firewall publish`.
3. Escalate: `vercel firewall attack-mode enable --scope timothyloks-projects`. **This challenges everyone, including your phone and Slack, so voice commands will fail while it is on.** Turn it off with `disable` once the flood ends. **(untested)**
4. Last resort: pause the project (Vercel dashboard, or the Vercel MCP `pause_project`). The whole public side goes dark. Unpause when clear. **(untested)**
5. The public web chat (`/api/webchat`) is the only unauthenticated path that reaches the box. If it is the target, redeploy without it or pause the project.

## B. Gateway key may have leaked (phone lost, key seen somewhere)

Rotate `VOICE_GATEWAY_KEY` now. Steps are in `.claude/skills/ops-watch-jobs/SKILL.md` (Rotating `VOICE_GATEWAY_KEY`). In short: generate a new key, set it in Vercel Production and in `gateway/.env`, redeploy, paste it into the iPhone Shortcut, then confirm the old key gets 401. Do these together with the phone in hand.

Also: a lost phone means the Shortcut and any Slack session on it are exposed. Sign the phone out of Slack and rotate the key.

## C. Cloudflare Access token or the tunnel is suspected

The Access service token (`voice-gateway`) is the only thing letting the gateway through to `voice.fittertrack.com`.

1. Stop exposure at once: elevated PowerShell, `Stop-Service Cloudflared`. The box is then unreachable from the internet and the phone will fail until it is restarted. The gateway returns 502/530.
2. Revoke or rotate the service token in Cloudflare Zero Trust (Access, Service Auth), then update `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` in Vercel Production, redeploy, and `Start-Service Cloudflared`.
3. If the tunnel credentials may be exposed (`C:\ProgramData\cloudflared\` or the old `~\.cloudflared`), delete and recreate the tunnel in Cloudflare and replace the credentials file. Cloudflared now runs as `LocalService`.
4. Healthy state: an unauthenticated request to the tunnel hostname returns 401 from Access. 530 means the tunnel is down.

## D. The box itself may be compromised

1. **Disconnect first.** `Stop-Service Cloudflared` (elevated), then consider turning Tailscale and Wi-Fi off. Do not shut down yet if you need memory evidence; otherwise power off.
2. Assume everything the user account can read is exposed: `.env` (repo root), `gateway/.env`, `ops/notion.json`, `ops/ntfy.json`, `.claude/settings.local.json`, browser sessions, the Vercel CLI login (`%APPDATA%\com.vercel.cli`). The VoiceASR service account itself holds no credentials (SECURITY.md Measure 2), except the Workers AI token.
3. Rotate from a clean device, in this order:
   1. Vercel: sign out other sessions, revoke access tokens, rotate `VOICE_GATEWAY_KEY`, `CF_ACCESS_CLIENT_*`, `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN`.
   2. Cloudflare: API tokens (including any `cfut_` token), Workers AI token, Access service token.
   3. Slack app credentials; set `SLACK_ALLOWED_USERS` to empty to fail closed while rotating.
   4. GitHub: SSH key and tokens; check recent pushes to `main` (a push auto-deploys the gateway).
   5. Notion API key, ntfy topic, Discord webhook, healthchecks.io URL, Grafana tokens, Google iCal secret URL.
4. Check `main` history for commits you did not make before trusting a redeploy.
5. Restore from a clean install if you cannot explain the compromise. Back up `asr/logs/` and `ops/*.json` only after scanning them.

## E. A secret was committed or pasted somewhere public

1. Treat it as leaked even if removed: the repo is public and clones are permanent.
2. Rotate that secret first, then clean the history if needed.
3. `ops/secret_scan.py` runs in the pre-commit hook (`git config core.hooksPath ops/githooks`; rerun on a fresh clone). It blocks staged secrets but not already-committed ones.
4. History scan: grep all commits for the same patterns (2026-12-23: 327 commits, no hits).

## F. Slack bridge misuse

Only IDs in `SLACK_ALLOWED_USERS` can run commands, and destructive commands need 確認 within 60 s (a global window). If misuse is suspected: empty `SLACK_ALLOWED_USERS` in Vercel, redeploy, rotate the signing secret and bot token.

## G. Quick checks

- Tunnel up: request the tunnel hostname without credentials; 401 is healthy, 530 is down.
- ASR: `http://localhost:9000/health` on the box.
- Services: `Get-Service VoiceASR, Cloudflared`.
- Restart ASR without elevation: POST `重啟語音系統` to `http://localhost:9000/command` (UTF-8 body file; Git Bash mangles inline CJK).
- Scheduled watchers: `Get-ScheduledTaskInfo 'VoiceOS Gateway Watch'`. A 0 result does not prove success; read the day's log.

## H. Evidence to keep (copy before changing anything)

- Vercel runtime logs: `vercel logs --json ...` (retention is short on Hobby, so export early).
- `asr/logs/service.log`, `asr/logs/history.jsonl`, `logs/cloudflared.log`, `asr/logs/gateway_watch-*.log`.
- Windows Security event log (logons, service changes), plus the scheduled-task list.
- Screenshots of the alerts, with times.

## I. Recovery and follow-up

1. Bring services back one at a time: ASR, then Cloudflared, then confirm 401 at the edge, then one phone voice command.
2. Turn Attack Mode off and unpause the project if you used them.
3. Write the timeline in `SESSIONS.md`: what was seen, what was done, what changed.
4. Fix the cause, then add or tighten a rule, alert or check so it is caught earlier.
5. Update this runbook, and `SECURITY.md` if the model changed.

## Known gaps

- No drill has been run. The Attack Mode, pause, token revocation and rebuild steps are from documentation, not practice.
- Rotation of `VOICE_GATEWAY_KEY`, the Slack tokens and the Access service token has not been done since this pass began.
- BitLocker, Defender ASR rules, auto-updates and scheduled-task script ACLs have not been checked.
- Vercel Hobby has no log drain, so log history is short.
- Contact points for Cloudflare, Vercel and Slack support are not listed here.
