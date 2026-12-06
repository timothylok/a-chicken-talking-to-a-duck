"""Cloudflare tunnel drop alerts, pushed to ntfy and Discord.

Runs every 5 minutes via the "VoiceOS Tunnel Watch" scheduled task as the
logged-in user. Reads new lines of logs/cloudflared.log (byte cursor in
asr/logs/tunnel_watch.json) and pushes once per run when any carry level
"error" -- e.g. "no recent network activity" when the box's network stalls,
which makes Cloudflare answer 530 to the gateway until cloudflared
re-registers (2026-12-07: 10:00 and 10:28 drops reached the phone as a 502,
and the 15-min heartbeat could not see a 20 s gap). Level "warn" lines
(the routine "Application error 0x0 (remote)" edge rotations) are ignored.

The cursor starts at the end of the file on the first run (no alert for old
history) and resets if the log shrinks. A failed push holds the cursor so the
errors are reported on the next run, same rule as pricewatch/polywatch.

--dry prints what would be sent without sending or saving the cursor.
"""

import datetime as dt
import json
import logging
import os
import sys
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLOUDFLARED_LOG = os.path.join(ROOT, "logs", "cloudflared.log")
STATE = os.path.join(ROOT, "asr", "logs", "tunnel_watch.json")
LOG_PATH = os.path.join(ROOT, "asr", "logs", f"tunnel_watch-{dt.date.today():%Y-%m-%d}.log")
sys.path.insert(0, os.path.join(ROOT, "ops"))

from notify import notify, notify_discord, run_job  # noqa: E402

NZ_TZ = ZoneInfo("Pacific/Auckland")

os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
logging.basicConfig(
    filename=LOG_PATH, level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8",
)
log = logging.getLogger("tunnel_watch")


def _load_offset() -> "int | None":
    try:
        with open(STATE, encoding="utf-8") as f:
            return int(json.load(f)["offset"])
    except (OSError, KeyError, ValueError):
        return None


def _save_offset(offset: int) -> None:
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"offset": offset}, f)


def _new_errors(offset: int) -> "tuple[list[dict], int]":
    with open(CLOUDFLARED_LOG, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = offset + data.rfind(b"\n") + 1  # stop at the last complete line
    errors = []
    for line in data[: end - offset].splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        # "context canceled" is just the service stopping; the multi-line DNS
        # advice cloudflared prints on a lookup failure has no "error" field.
        if entry.get("level") == "error" and entry.get("error") not in (None, "", "context canceled"):
            errors.append(entry)
    return errors, end


def main() -> int:
    dry = "--dry" in sys.argv
    size = os.path.getsize(CLOUDFLARED_LOG)
    offset = _load_offset()
    if offset is None or offset > size:  # first run, or the log was rotated
        if not dry:
            _save_offset(size)
        log.info("cursor set to %d (size %d)", size, size)
        return 0

    errors, new_offset = _new_errors(offset)
    if not errors:
        if not dry:
            _save_offset(new_offset)
        return 0

    when = dt.datetime.fromisoformat(errors[0]["time"].replace("Z", "+00:00")).astimezone(NZ_TZ)
    reason = errors[0].get("error") or errors[0].get("message", "")
    title = "Cloudflare 隧道斷線"
    message = f"{when:%H:%M:%S} 起 {len(errors)} 個錯誤：{reason}。Gateway 會自動重試，如果持續請睇 logs/cloudflared.log"
    log.info("%d error(s) since offset %d: %s", len(errors), offset, message)
    if dry:
        print(title, message, sep="\n")
        return 0

    sent = notify(title, message, 4)
    sent = notify_discord(title, message) or sent
    if sent:
        _save_offset(new_offset)
    else:
        log.error("push not sent -- holding cursor")
    return 0


if __name__ == "__main__":
    sys.exit(run_job("tunnel_watch", main, timeout=60))
