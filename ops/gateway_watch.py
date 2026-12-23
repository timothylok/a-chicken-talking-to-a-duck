"""Vercel gateway reject / error burst alerts, pushed to ntfy and Discord.

Runs every 5 minutes via the "VoiceOS Gateway Watch" scheduled task as the
logged-in user (the Vercel CLI login lives in that profile). Pulls the last few
minutes of production request logs with `vercel logs --json` and pushes when:
  - any request answered 5xx (the phone/Slack/web chat failed), or
  - 4xx replies reach BURST_4XX in one window (a key-guessing or flood attempt;
    one stray 401 from a stale Shortcut is normal and stays quiet).
Only counts and status codes are read -- never bodies, audio or transcripts.
Hobby plans have no log drains, hence polling. Edge-level firewall denies
(403/429 from the Vercel firewall rules) never reach the function, so they do
not appear here.

State (asr/logs/gateway_watch.json): last run time + ids already counted, so the
overlapping --since window never double-counts. A failed push holds the state.
First run only records "now" (no alert for old history).

--dry prints what would be sent without sending or saving state.
"""

import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY_DIR = os.path.join(ROOT, "gateway")  # linked Vercel project (.vercel)
STATE = os.path.join(ROOT, "asr", "logs", "gateway_watch.json")
LOG_PATH = os.path.join(ROOT, "asr", "logs", f"gateway_watch-{dt.date.today():%Y-%m-%d}.log")
sys.path.insert(0, os.path.join(ROOT, "ops"))

from notify import notify, notify_discord, run_job  # noqa: E402

NZ_TZ = ZoneInfo("Pacific/Auckland")
SCOPE = "timothyloks-projects"
BURST_4XX = 10
OVERLAP_MIN = 3  # re-read a little before the last run: log ingestion lags
MAX_SEEN = 3000

os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
logging.basicConfig(
    filename=LOG_PATH, level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8",
)
log = logging.getLogger("gateway_watch")


def _load() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(last_run: dt.datetime, seen: "list[str]") -> None:
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"last_run": last_run.isoformat(), "seen": seen[-MAX_SEEN:]}, f)


def _vercel() -> str:
    # A scheduled task's PATH may lack npm's global bin.
    return shutil.which("vercel") or os.path.expandvars(r"%APPDATA%\npm\vercel.cmd")


def _fetch(since: dt.datetime) -> "list[dict]":
    cmd = [_vercel(), "logs", "--scope", SCOPE, "--environment", "production", "--no-follow",
           "--no-branch", "--json", "--limit", "1000", "--since", since.strftime("%Y-%m-%dT%H:%M:%SZ")]
    for attempt in (1, 2):
        proc = subprocess.run(cmd, cwd=GATEWAY_DIR, capture_output=True, text=True, encoding="utf-8",
                              timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode == 0 or attempt == 2:
            break
        time.sleep(8)  # the CLI login file is shared with interactive runs; a refresh race clears itself
    if proc.returncode != 0:
        raise RuntimeError(f"vercel logs exit {proc.returncode}: {proc.stderr.strip()[:200]}")
    entries = []
    for line in proc.stdout.splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def main() -> int:
    dry = "--dry" in sys.argv
    now = dt.datetime.now(dt.timezone.utc)
    state = _load()
    if not state.get("last_run"):
        if not dry:
            _save(now, [])
        log.info("first run: state initialised")
        return 0

    since = dt.datetime.fromisoformat(state["last_run"]) - dt.timedelta(minutes=OVERLAP_MIN)
    seen = list(state.get("seen", []))
    seen_set = set(seen)
    fresh = [e for e in _fetch(since) if e.get("id") and e["id"] not in seen_set]
    codes = Counter(e.get("responseStatusCode") for e in fresh if e.get("responseStatusCode"))
    n5xx = sum(n for c, n in codes.items() if c >= 500)
    n4xx = sum(n for c, n in codes.items() if 400 <= c < 500)
    new_seen = seen + [e["id"] for e in fresh]

    if n5xx == 0 and n4xx < BURST_4XX:
        if not dry:
            _save(now, new_seen)
        return 0

    summary = "、".join(f"{c}×{n}" for c, n in sorted(codes.items()) if c >= 400)
    if n5xx:
        title, prio = "Gateway 出錯", 4
        message = f"呢五分鐘有 {n5xx} 個 5xx 錯誤（{summary}）。電話或者 Slack 可能用唔到，睇 Vercel runtime logs"
    else:
        title, prio = "Gateway 被大量拒絕", 3
        message = f"呢五分鐘有 {n4xx} 個 4xx 拒絕（{summary}），可能有人試 key 或者洗版。睇 Vercel runtime logs 同 firewall"
    log.info("alert: %s", message)
    if dry:
        print(title, message, sep="\n")
        return 0

    sent = notify(title, message, prio)
    sent = notify_discord(title, message) or sent
    if sent:
        _save(now, new_seen)
    else:
        log.error("push not sent -- holding state")
    return 0


if __name__ == "__main__":
    sys.exit(run_job("gateway_watch", main, timeout=90))
