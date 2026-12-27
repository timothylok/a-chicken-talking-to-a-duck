"""Home alert watch: official emergency alerts and Watercare outages near home
push a ntfy alert when new, motorway closures are cached for the voice command,
and school breaks/term starts get one reminder a week ahead. Once a day it also
fetches single-day stadium events (one traffic heads-up from 08:00 on the day)
and official recalls for the owner's list in ops/recall_items.json.

Scheduled task "VoiceOS Home Watch" (every 30 min, runs as the user -- register
with ops/register_home_watch.ps1). Writes asr/cache/home_watch.json, which
asr/home.py reads. TheColab skills: nz-emergency-alerts, nz-utility-outages,
nzta-highway-info, auckland-eden-park, auckland-stadiums, nz-vehicle-recalls,
nz-product-recalls. HOME_LATLON="lat,lon" in the repo-root .env overrides the
default suburb point. `--dry` prints and changes nothing.
"""

import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "asr"), os.path.join(ROOT, "ops")]
import home  # noqa: E402
from notify import notify, report_failure, run_job  # noqa: E402

SKILLS = "D:/ai/thecolab-skills/skills"
STATE = os.path.join(ROOT, "asr", "logs", "home_watch_state.json")
DEFAULT_LATLON = "-36.7817,174.7220"  # Glenfield Mall
WATER_RADIUS_KM = "2"
# State highway stretches between the North Shore and the city.
ROAD_PLACES = ("harbour bridge", "curran", "fanshawe", "stafford", "onewa", "esmonde",
               "northcote", "tristram", "upper harbour", "constellation", "greville")
DOWN_AFTER = dt.timedelta(hours=3)
DAILY_DOWN_AFTER = dt.timedelta(hours=27)  # a day old is normal for a daily fetch
RECALL_ITEMS = os.path.join(ROOT, "ops", "recall_items.json")
EVENT_SKILLS = ("auckland-eden-park", "auckland-stadiums")
EVENT_DAYS = 14
EVENT_PUSH_HOUR = 8

log = logging.getLogger("home_watch")


def _home() -> tuple[float, float]:
    value = os.environ.get("HOME_LATLON", "")
    if not value:
        try:
            with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
                for line in f:
                    key, _, raw = line.strip().partition("=")
                    if key == "HOME_LATLON":
                        value = raw.strip().strip('"')
        except OSError:
            pass
    lat, lon = (value or DEFAULT_LATLON).split(",")
    return float(lat), float(lon)


def _skill(name: str, *args: str) -> dict:
    out = subprocess.run(
        [sys.executable, f"{SKILLS}/{name}/scripts/cli.py", *args, "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if out.returncode != 0:
        raise RuntimeError(f"{name} exited {out.returncode}: {(out.stderr or out.stdout).strip()[-200:]}")
    return json.loads(out.stdout)


# Each fetcher returns (items, complete). Incomplete means "do not treat a
# missing item as gone".
def fetch_alerts(now: dt.datetime) -> tuple[list, bool]:
    lat, lon = _home()
    reply = _skill("nz-emergency-alerts", "near", "--lat", str(lat), "--lon", str(lon))
    # Every civil defence message pushes. MetService reissues a warning under a
    # new id each update, so those are matched on what they say.
    items = [{"key": a["id"] if a.get("feed") == "nema" else
              f"{a.get('event')}|{a.get('severity')}|{a.get('headline')}|{str(a.get('onset') or a.get('sent'))[:10]}",
              "event": a.get("event"), "headline": a.get("headline"), "expires": a.get("expires")}
             for a in reply["data"]]
    return items, not any("unavailable" in w for w in reply.get("warnings", []))


def fetch_water(now: dt.datetime) -> tuple[list, bool]:
    lat, lon = _home()
    reply = _skill("nz-utility-outages", "near", "--near", f"{lon},{lat}", "--radius", WATER_RADIUS_KM)
    # "unknown" is planned work past its estimated end: maybe still off. A
    # rescheduled job gets a new key, so it pushes again.
    items = [{"key": f"{r['id']}|{r.get('start')}" if r.get("source_status") == "planned" else r["id"],
              "area": r.get("area"), "status": r.get("status"), "start": r.get("start")}
             for r in reply["results"]]
    return items, True


def road_items(events: list, now: dt.datetime) -> list:
    items = []
    for e in events:
        location = str(e.get("location") or "")
        if e.get("impact") not in ("Road Closed", "Delays") or e.get("status") != "Active":
            continue
        if not any(place in location.lower() for place in ROAD_PLACES):
            continue
        # Long-planned works are listed weeks ahead; only what bites today matters.
        start, end = e.get("start_at"), e.get("end_at")
        if start and dt.datetime.fromisoformat(start) > now + dt.timedelta(hours=12):
            continue
        if e.get("planned") and end and dt.datetime.fromisoformat(end) < now:
            continue
        items.append({"key": str(e["id"]), "location": location, "impact": e["impact"], "start": start})
    # Closures first, the bridge before ramps.
    return sorted(items, key=lambda i: (i["impact"] != "Road Closed", "bridge" not in i["location"].lower()))


def fetch_road(now: dt.datetime) -> tuple[list, bool]:
    reply = _skill("nzta-highway-info", "events", "--region", "Auckland", "--limit", "100")
    # "truncated" is set by the region filter too, so judge by the limit instead.
    return road_items(reply["data"], now), reply["returned"] < 100


# name, fetcher, push title (None = cached for the voice command only)
SOURCES = (
    ("alerts", fetch_alerts, "緊急警報", home.alert_line),
    ("water", fetch_water, "停水通知", home.water_line),
    ("road", fetch_road, None, home.road_line),
)


def report_down(name, previous, state, now, detail, dry, after=DOWN_AFTER) -> None:
    """Discord, at most once a day, once a source has had no full check for `after`."""
    since = dt.datetime.fromisoformat(previous["at"] or state.setdefault("first_run", now.isoformat()))
    today = now.date().isoformat()
    if dry or now - since <= after or state.get(f"down:{name}") == today:
        return
    if report_failure(f"Home watch ({name})", detail):
        state[f"down:{name}"] = today


def check_source(name, fetch, title, line, cache, state, now, send, dry=False) -> None:
    previous = cache.get(name, {"at": None, "items": []})
    try:
        items, complete = fetch(now)
    except Exception as exc:
        log.warning("%s: check failed: %s", name, exc)
        report_down(name, previous, state, now, str(exc), dry)
        return
    if not complete:
        have = {i["key"] for i in items}
        items += [i for i in home.unexpired(previous["items"]) if i["key"] not in have]
        report_down(name, previous, state, now, "one of its feeds is not answering", dry)
    cache[name] = {"at": now.isoformat() if complete else previous["at"], "items": items}
    log.info("%s: %d item(s)%s", name, len(items), "" if complete else " (partial)")
    if title is None:
        return
    seen = set(state.get(name, []))
    fresh = [i for i in items if i["key"] not in seen]
    sent = not fresh or send(title, "\n".join(line(i) for i in fresh[:5]), priority=4)
    if not sent:
        log.warning("%s: ntfy failed, will retry next run", name)
    state[name] = [i["key"] for i in items if sent or i["key"] in seen]


def _clean(text, limit: int = 80) -> str:
    """Website text: one line, capped."""
    return " ".join(str(text).split())[:limit]


def fetch_events(skill: str, today: dt.date) -> list:
    """Single-day events only: a range can cover a whole season."""
    items = []
    for r in _skill(skill)["results"]:
        start, end = r.get("start_date") or r.get("start"), r.get("end_date") or r.get("end")
        if not start or start != end or not 0 <= (dt.date.fromisoformat(start) - today).days <= EVENT_DAYS:
            continue
        words = [w for w in re.findall(r"\w+", r["title"].casefold()) if w not in ("v", "vs")]
        items.append({"key": f"{start}|{' '.join(words)}", "title": _clean(r["title"]),
                      "venue": _clean(r.get("venue") or "Eden Park"), "date": start, "source": skill})
    return items


def refresh_events(cache, state, now, dry=False) -> None:
    """Fetch each listing once a day; "at" is the older of the two fetches."""
    previous = cache.get("events", {"fetched": {}, "items": []})
    fetched, items = dict(previous["fetched"]), previous["items"]
    for skill in EVENT_SKILLS:
        if (fetched.get(skill) or "")[:10] == now.date().isoformat():
            continue
        try:
            fresh = fetch_events(skill, now.date())
        except Exception as exc:
            log.warning("%s: check failed: %s", skill, exc)
            report_down(skill, {"at": fetched.get(skill)}, state, now, str(exc), dry, DAILY_DOWN_AFTER)
            continue
        items = [i for i in items if i["source"] != skill] + fresh
        fetched[skill] = now.isoformat()
        log.info("%s: %d event(s)", skill, len(fresh))
    unique = {i["key"]: i for i in items if i["date"] >= now.date().isoformat()}
    cache["events"] = {"at": min(fetched.values()) if len(fetched) == len(EVENT_SKILLS) else None,
                       "fetched": fetched, "items": sorted(unique.values(), key=lambda i: i["date"])}


def push_events(cache, state, now, send) -> None:
    if now.hour < EVENT_PUSH_HOUR:
        return
    today = [i for i in cache["events"]["items"] if i["date"] == now.date().isoformat()]
    done = [i["key"] for i in today if i["key"] in state.get("events", [])]
    for item in today:
        if item["key"] in done:
            continue
        if send("球場活動", f"今日{home.event_line(item)}，附近可能塞車，出門預多啲時間"):
            done.append(item["key"])
        else:
            log.warning("events: ntfy failed, will retry next run")
    state["events"] = done


def year_listed(year, years) -> bool:
    """False only when the notice's plain year range clearly leaves this year out."""
    found = re.fullmatch(r"(?:Model|Various) years? (\d{4})(?:-(\d{4}))?", years or "")
    return not (year and found) or int(found[1]) <= int(year) <= int(found[2] or found[1])


def vehicle_recalls(item: dict) -> dict:
    """{campaign number: description}"""
    try:
        reply = _skill("nz-vehicle-recalls", "--make", item["make"], "--model", item["model"])
    except RuntimeError as exc:
        # An unknown make still fails: it is a typo in the list, not a clean result.
        if "No published Models match" in str(exc):
            return {}
        raise
    return {r["CampaignNumber"]: f"{r['CampaignNumber']}（{r['Years'] or '年份不明'}）{_clean(r['Statement'] or '')}"
            for r in reply["results"] if year_listed(item.get("year"), r["Years"])}


def product_recalls(words: str) -> dict:
    """{notice URL: title}"""
    # --limit only sets how many notices get a detail fetch; the rest come as titles.
    reply = _skill("nz-product-recalls", "search", words, "--limit", "1")
    coverage = reply["query"]["coverage"]
    if not coverage["all_pages_read"]:
        raise RuntimeError(f"only {coverage['listed']} of {coverage['site_total']} notices read; "
                           "retry, or use a narrower search")
    return {r["source_url"]: _clean(r["title"]) for r in reply["data"] + coverage["not_returned"]}


def check_recalls(watch: dict, state, now, send, save, dry=False) -> None:
    jobs = [(_clean(f"{v['make']} {v['model']} {v.get('year') or ''}"), "車款", vehicle_recalls, v)
            for v in watch["vehicles"]]
    jobs += [(_clean(p), "產品", product_recalls, p) for p in watch["products"]]
    known = state.setdefault("recalls", {})
    failed = []
    for name, kind, fetch, item in jobs:
        key = f"{kind}|{name.casefold()}"
        previous = known.get(key, {"at": None, "seen": []})
        if (previous["at"] or "")[:10] == now.date().isoformat():
            continue
        try:
            found = fetch(item)
        except Exception as exc:
            log.warning("recall %s: check failed: %s", name, exc)
            failed.append((previous["at"], f"{name}: {exc}"))
            continue
        fresh = [k for k in found if k not in previous["seen"]]
        log.info("recall %s: %d notice(s), %d new", name, len(found), len(fresh))
        note = f"只係{kind}名吻合，唔代表你嗰{'架' if kind == '車款' else '件'}受影響，請睇官方公告核對"
        if previous["at"] is None:
            text = (f"{name}：開始留意，現有{len(found)}個召回公告。{note}" if found
                    else f"{name}：開始留意，暫時搵唔到召回公告")
            sent = send("召回留意", text)
        elif fresh:
            lines = [found[k] for k in fresh[:5]]
            if len(fresh) > 5:
                lines.append(f"仲有{len(fresh) - 5}個")
            sent = send("新召回公告", "\n".join([f"{name}：", *lines, note]), priority=4)
        else:
            sent = True
        if sent:
            # Seen notices are kept for good: one that drops off the list and returns is not new.
            known[key] = {"at": now.isoformat(), "seen": previous["seen"] + fresh}
            save()  # a slow later item must not undo this one and repeat its push
        else:
            log.warning("recall %s: ntfy failed, will retry next run", name)
    if failed:
        # The item that has waited longest decides; never checked counts from first_run.
        oldest = min((at for at, _ in failed), key=lambda at: at or "")
        report_down("recalls", {"at": oldest}, state, now, "\n".join(d for _, d in failed), dry, DAILY_DOWN_AFTER)


def school_reminder(events: list, today: dt.date) -> "tuple[str, str] | None":
    """(key, message) for a break or term start 1-7 days away."""
    for event in events:
        away = (dt.date.fromisoformat(event["start"]) - today).days
        if not 0 < away <= 7:
            continue
        day = home._day(event["start"])
        if event["kind"] == "break":
            text = f"學校假期{day}開始，放到{home._day(event['end'])}"
        elif event["kind"] == "summer":
            text = f"暑假最遲{day}開始"
        else:
            text = f"新學年最早{day}開學，最遲{home._day(event['latest'])}，睇下學校通知"
        return event["start"], text
    return None


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def main() -> None:
    dry = "--dry" in sys.argv
    now = dt.datetime.now(home.NZ_TZ)
    cache, state = _load(home.CACHE), _load(STATE)

    def send(title, message, priority=3):
        if dry:
            print(f"[dry] {title}: {message}")
            return True
        log.info("alert %s: %s", title, message)
        return notify(title, message, priority=priority)

    def save():
        if not dry:
            _save(STATE, state)

    for name, fetch, title, line in SOURCES:
        check_source(name, fetch, title, line, cache, state, now, send, dry)
        if not dry:
            _save(STATE, state)  # before anything else can fail, or a sent alert repeats
    if not dry:
        _save(home.CACHE, cache)

    refresh_events(cache, state, now, dry)
    if not dry:
        _save(home.CACHE, cache)
    push_events(cache, state, now, send)
    save()

    due = school_reminder(home.load_events(), now.date())
    if due and state.get("school") != due[0] and send("學校假期", due[1]):
        state["school"] = due[0]
    save()

    with open(RECALL_ITEMS, encoding="utf-8") as f:
        check_recalls(json.load(f), state, now, send, save, dry)

    if dry:
        print(json.dumps(cache, ensure_ascii=False, indent=1))
        return
    _save(STATE, state)


if __name__ == "__main__":
    logging.basicConfig(
        filename=os.path.join(ROOT, "asr", "logs", f"home_watch-{dt.date.today().isoformat()}.log"),
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
    run_job("home_watch", main, timeout=600)
