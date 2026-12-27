"""Spoken replies for the home alert watch, stadium events and school holidays.

Reads only local files: asr/cache/home_watch.json (written by ops/home_watch.py,
runs as the user) and ops/school_terms.json. No network, so the home location
never reaches the VoiceASR service.
"""

import datetime as dt
import json
import os
import re
import zoneinfo

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(_ROOT, "asr", "cache", "home_watch.json")
TERMS = os.path.join(_ROOT, "ops", "school_terms.json")
NZ_TZ = zoneinfo.ZoneInfo("Pacific/Auckland")
STALE = dt.timedelta(minutes=90)
EVENTS_STALE = dt.timedelta(hours=36)  # event listings are fetched once a day

_HAZARDS = (("rain", "大雨"), ("wind", "強風"), ("thunder", "雷暴"), ("snow", "落雪"),
            ("tsunami", "海嘯"), ("fire", "火警"), ("flood", "水浸"))
_IMPACTS = {"Road Closed": "封閉", "Delays": "有延誤"}


def parse_time(value: str) -> dt.datetime:
    """NZ time. The feeds mix UTC and local offsets."""
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(NZ_TZ)


def _day(value: str) -> str:
    d = dt.date.fromisoformat(value) if len(value) == 10 else parse_time(value)
    return f"{d.month}月{d.day}號"


def _clock(value: str) -> str:
    t = parse_time(value)
    part = "半夜" if t.hour < 6 else "朝早" if t.hour < 12 else "下晝" if t.hour < 18 else "夜晚"
    minute = f"{t.minute}分" if t.minute else ""
    return f"{part}{t.hour % 12 or 12}點{minute}"


def unexpired(items: list) -> list:
    now = dt.datetime.now(NZ_TZ)
    return [i for i in items if not i.get("expires") or parse_time(i["expires"]) > now]


def _section(name: str, any_age: bool = False, limit: dt.timedelta = STALE) -> "list | None":
    """Items from the last good check, or None when missing or stale."""
    try:
        with open(CACHE, encoding="utf-8") as f:
            section = json.load(f)[name]
        if any_age:
            return section["items"]
        age = dt.datetime.now(NZ_TZ) - dt.datetime.fromisoformat(section["at"])
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return section["items"] if age <= limit else None


def alert_line(item: dict) -> str:
    text = f"{item.get('event') or ''} {item.get('headline') or ''}".lower()
    hazard = next((yue for word, yue in _HAZARDS if word in text), None)
    level = "警告" if "warning" in text else "戒備" if "watch" in text else None
    # Anything else ("Evacuate now: flooding") is read as issued, never softened.
    if not hazard or not level:
        return item.get("headline") or item.get("event") or "緊急警報"
    return f"{hazard}{level}"


def water_line(item: dict) -> str:
    where = item.get("area") or "附近"
    if item.get("status") == "planned":
        return f"{_day(item['start'])}{where}預計停水" if item.get("start") else f"{where}預計停水"
    if item.get("status") == "unknown":
        return f"{where}計劃停水過咗預計時間，可能未完"
    return f"{where}而家停緊水"


# The Cantonese voice mangles English, so only the place name stays in English.
_ROAD_WORDS = (("auckland harbour bridge", "海港大橋"), ("harbour bridge", "海港大橋"),
               ("on-ramp", "入口"), ("off-ramp", "出口"), ("northbound", "北行"), ("southbound", "南行"),
               ("eastbound", "東行"), ("westbound", "西行"))


def _road_name(location: str) -> str:
    text = re.sub(r"^SH ?\d+[A-Z]? ", "", location.strip(), flags=re.IGNORECASE)
    found = []
    for english, yue in _ROAD_WORDS:
        text, n = re.subn(re.escape(english), "", text, flags=re.IGNORECASE)
        if n:
            found.append(yue)
    name = re.sub(r"\b(street|road|avenue|drive)\b", "", text, flags=re.IGNORECASE)
    name = " ".join(name.replace(",", " ").split())
    direction = "".join(w for w in found if w.endswith("行"))
    return name + direction + "".join(w for w in found if not w.endswith("行"))


def road_line(item: dict) -> str:
    where = _road_name(item.get("location") or "")
    start = item.get("start")
    later = f"{_clock(start)}起" if start and parse_time(start) > dt.datetime.now(NZ_TZ) else ""
    return f"{where}{later}{_IMPACTS.get(item.get('impact'), '有事')}"


def alerts_reply() -> str:
    # A known, unexpired alert is worth saying even when one feed has gone quiet.
    known = unexpired(_section("alerts", any_age=True) or [])
    if known:
        return "而家有：" + "，".join(alert_line(i) for i in known[:3])
    if _section("alerts") is None:
        return "警報資料未更新，請睇官方消息"
    return "暫時冇屋企附近嘅官方警報"


def water_reply() -> str:
    items = _section("water")
    if items is None:
        return "停水資料未更新，請睇Watercare網站"
    if not items:
        return "Watercare暫時冇公佈屋企附近停水"
    return "。".join(water_line(i) for i in items[:3])


def road_reply() -> str:
    items = _section("road")
    if items is None:
        return "公路資料未更新"
    if not items:
        return "條橋同一號公路暫時冇封路或者延誤"
    return "公路消息：" + "，".join(road_line(i) for i in items[:3])


def road_brief() -> str:
    """For the leaving-home macro: silent unless something is wrong."""
    return road_reply() if _section("road") else ""


def event_line(item: dict) -> str:
    """Place and title, without a time: the listings never publish one."""
    venue = item["venue"].replace("Eden Park", "伊甸園球場")
    title = re.sub(r"\s+20\d\d(/\d\d)?\s+Season$", "", item["title"], flags=re.IGNORECASE)
    title = re.sub(r"\s+vs?\.?\s+", "對", title, flags=re.IGNORECASE)
    return f"{venue}有{title}"


def _events(days: int) -> "list | None":
    items = _section("events", limit=EVENTS_STALE)
    if items is None:
        return None
    today = dt.datetime.now(NZ_TZ).date()
    return [i for i in items if 0 <= (dt.date.fromisoformat(i["date"]) - today).days <= days]


def events_reply() -> tuple:
    items = _events(7)
    if items is None:
        return "球場活動資料未更新", None
    if not items:
        return "今日同未來七日，球場暫時冇公佈單日活動", {"events": []}
    today = dt.datetime.now(NZ_TZ).date().isoformat()
    parts = [("今日" if i["date"] == today else _day(i["date"])) + event_line(i) for i in items[:4]]
    if items[0]["date"] != today:
        parts.insert(0, "今日冇球場活動")
    if len(items) > 4:
        parts.append(f"仲有{len(items) - 4}個活動")
    return "。".join(parts), {"events": [{k: i[k] for k in ("title", "venue", "date")} for i in items]}


def briefing_line() -> str:
    """For the morning briefing: only what affects today, silent when stale."""
    now = dt.datetime.now(NZ_TZ)
    parts = [alert_line(i) for i in unexpired(_section("alerts") or [])[:2]]
    water = [i for i in _section("water") or [] if i.get("status") != "planned"
             or (i.get("start") and parse_time(i["start"]).date() <= now.date())]
    parts += [water_line(i) for i in water[:1]]
    closed = [i for i in _section("road") or [] if i.get("impact") == "Road Closed"]
    if closed:
        parts.append("公路消息：" + "，".join(road_line(i) for i in closed[:2]))
    parts += [f"今日{event_line(i)}，附近可能塞車" for i in (_events(0) or [])[:1]]
    return "。".join(parts)


def warnings_reply() -> str:
    """The briefing's warnings on their own; unlike there, missing data is said aloud."""
    line = briefing_line()
    missing = any(_section(name) is None for name in ("alerts", "water", "road"))
    if missing:
        return (line + "。" if line else "") + "部分警報資料未更新"
    return line or "而家冇警報、停水或者封路要留意"


def load_events() -> list:
    with open(TERMS, encoding="utf-8") as f:
        return json.load(f)["events"]


def school_reply(today: "dt.date | None" = None) -> str:
    today = today or dt.datetime.now(NZ_TZ).date()
    events = load_events()
    for i, event in enumerate(events):
        start = dt.date.fromisoformat(event["start"])
        if event["kind"] == "break":
            if start <= today <= dt.date.fromisoformat(event["end"]):
                return f"而家放緊學校假，放到{_day(event['end'])}"
            if today < start:
                return f"下次學校假係{_day(event['start'])}至{_day(event['end'])}，仲有{(start - today).days}日"
        elif event["kind"] == "summer":
            # Summer runs until the next term 1 opens, which differs by school.
            following = events[i + 1] if i + 1 < len(events) else None
            if today < start:
                return f"暑假最遲{_day(event['start'])}開始，仲有最多{(start - today).days}日"
            if following and today < dt.date.fromisoformat(following["start"]):
                return (f"而家放緊暑假，{_day(following['start'])}至{_day(following['latest'])}之間開學，"
                        "每間學校唔同")
    return "學校假期資料要更新喇"
