"""Command router: maps transcribed phrases to allowlisted commands.

Hardening rules (CLAUDE.md checklist): destructive commands match only exact
allowlisted phrases after normalization, and require a confirmation phrase
within CONFIRM_TTL_SECONDS before executing.
"""

import base64
import concurrent.futures
import datetime as dt
import json
import logging
import logging.handlers
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zoneinfo

import health
import home
import recall
import websearch

log = logging.getLogger("router")

# STOCK_ANALYSIS gets its own log file instead of mixing into service.log.
_STOCK_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "stock.log")
os.makedirs(os.path.dirname(_STOCK_LOG_PATH), exist_ok=True)
stock_log = logging.getLogger("router.stock")
stock_log.propagate = False
stock_log.setLevel(logging.INFO)
# Long-lived service process: rolls over at midnight into stock-YYYY-MM-DD.log,
# matching the per-day files the scheduled ops/ scripts write.
_stock_handler = logging.handlers.TimedRotatingFileHandler(_STOCK_LOG_PATH, when="midnight", encoding="utf-8")
_stock_handler.namer = lambda name: name.replace("stock.log.", "stock-") + ".log"
_stock_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
stock_log.addHandler(_stock_handler)

CONFIRM_TTL_SECONDS = 60
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
# gemma3:4b produces the most natural spoken Cantonese of the local models
# (qwen2.5:7b mixes in English words; qwen3:8b answers in written Chinese).
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma3:4b")
# Chat fallback only (_ollama_fallback). Tried gemma4:e2b here 2026-07-28:
# it reliably drops the parenthetical stage-directions gemma3:4b leaks
# despite the persona rule below, but at 7.2 GB it doesn't fit in VRAM
# alongside the resident faster-whisper model on this box's 4 GB GTX 1650
# (971 MB free observed) — real voice calls fell back to CPU and blew the
# 30 s timeout ("chat engine unavailable" in production). Defaulted back
# to gemma3:4b; only worth revisiting on hardware with more VRAM headroom.
# 2026-11-09: switched to qwen3:8b for the plain-assistant chat -- gemma3:4b
# gave wrong facts (Japan "14万") and copied its own bad replies back; qwen3:8b
# answered correctly in a 10-prompt benchmark at ~6 s vs ~4.6 s median. If chat
# times out or the GPU thrashes, set OLLAMA_CHAT_MODEL=gemma3:4b to revert.
OLLAMA_CHAT_MODEL = os.environ.get("OLLAMA_CHAT_MODEL", "qwen3:8b")
# Cap the chat reply's length. Uncapped, an open question ("點解香港人咁鍾意飲奶茶
# 呀，同我講吓歷史") ran 420 tokens / 31.3 s on a *warm* model and blew the 30 s
# timeout below, turning a good answer into "chat engine unavailable"
# (reproduced 2026-09-09; one real occurrence in service.log). ~160 tokens is
# 2-4 spoken sentences, which is as much as anyone wants read aloud anyway, and
# bounds generation to about 10 s at the ~17 tok/s this box manages.
OLLAMA_CHAT_MAX_TOKENS = int(os.environ.get("OLLAMA_CHAT_MAX_TOKENS", "160"))
# Cold path: OLLAMA_MAX_LOADED_MODELS=1 (needed on a 4 GB card) means any other
# model -- a stock report's qwen3:8b, the reminder extractor -- evicts this one,
# so the next chat pays a 13.7 s reload plus ~7 s of uncached prompt eval on top
# of generation. Measured 27 s cold end to end, which left no headroom at 30 s.
OLLAMA_CHAT_TIMEOUT = int(os.environ.get("OLLAMA_CHAT_TIMEOUT", "60"))
OLLAMA_SYSTEM_PROMPT = (
    "你係一個喺電話度用語音傾偈嘅助手。用自然、口語嘅廣東話回答，唔好用書面語或者普通話。"
    "盡量俾出具體答案，唔好輕易講唔知；真係完全唔識先講唔知，唔好作嘢。你可以參考之前嘅對話。直接答問題，唔好加「喂」「哎呀」呢類開場白。"
    "「奧克蘭」除非另外講明，都係指紐西蘭嘅 Auckland，唔係美國嘅 Oakland。"
    "用戶嘅說話係語音轉文字，可能有同音錯字，尤其係國家同城市名（例如「黑爛」係「奧克蘭」）。"
    "請按上文同常理估計佢真正想問乜；如果真係聽唔明，就簡短叫佢再講一次，唔好作答案。"
    "你冇即時資料：新聞、天氣、價錢、今日發生嘅事你都唔知，唔好作；遇到呢類問題就簡短答你冇即時資料，叫佢講「新聞」或者「今日天氣」。"
    "回覆會由電話語音一字一字讀出嚟，所以唔准用括號、符號、列表或者表情；最多三句，簡短直接，答完即停。"
)
# The last sentence is operational: replies are spoken by iOS TTS, so symbols
# get read aloud, and long replies run past the chat timeout and the phone's
# patience (gemma3:4b unconstrained: 600+ chars, 38-50 s on this GPU).

# Populated by server.py at startup.
status_info = {"model": "?", "device": "?", "started": time.time()}


def warm_ollama() -> None:
    # Preload both models (an empty messages array makes Ollama load the
    # model and return) so the first chat, stock narrative, headline
    # translation, or reminder extraction after a reboot doesn't burn its
    # 30 s timeout on weight loading. gemma4:e2b's cold load alone measured
    # ~49 s (2026-07-28 benchmark) — comfortably past that timeout.
    for model in {OLLAMA_MODEL, OLLAMA_CHAT_MODEL}:
        payload = json.dumps(
            {"model": model, "messages": [], "stream": False, "keep_alive": "24h"}
        ).encode()
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=300):
                pass
            log.info("ollama model %s warmed", model)
        except Exception as exc:
            log.warning("ollama warm-up failed for %s (will load lazily): %s", model, exc)


def _system_status() -> str:
    hours = (time.time() - status_info["started"]) / 3600
    return (
        f"系統正常，模型 {status_info['model']}，"
        f"設備 {status_info['device']}，已運行 {hours:.1f} 小時"
    )


def _list_commands(lang: str | None = None) -> str:
    # lang is only ever passed by the web-chat path (see _execute): that
    # listing is filtered to WEB_COMMANDS and bilingual. Voice/Slack/text
    # keep the original unfiltered, all-command Cantonese listing.
    if lang is not None:
        ids = [cid for cid in COMMANDS if cid in WEB_COMMANDS]
        if lang == "en":
            # QUOTE_OF_DAY/MOVIE_QUOTE decline outright in English (see
            # _quote_of_day/_movie_quote) — don't advertise a command that
            # only ever refuses.
            ids = [cid for cid in ids if cid not in EN_UNAVAILABLE_COMMANDS]
        labels = [WEB_LABELS[cid][lang] for cid in ids]
        if lang == "en":
            return "Available commands: " + ", ".join(labels)
        return "可用指令：" + "、".join(labels)
    return "可用指令：" + "、".join(spec["phrases"][0] for spec in COMMANDS.values())


def _restart_service() -> str:
    # The router runs inside the VoiceASR service, so it cannot stop/start
    # itself via the SCM. Instead: reply first, then exit — NSSM's default
    # AppExit action relaunches the app. Daemon thread so tests don't die.
    timer = threading.Timer(2.0, os._exit, [0])
    timer.daemon = True
    timer.start()
    log.warning("restart requested via voice command; exiting in 2 s")
    return "語音系統重啟中，約三十秒後恢復"


# TheColab gaspy-nz skill: Gaspy's public crowd-sourced national averages,
# keyless. Replaced the petrolmate station search 2026-10-19 when its API began
# returning zero NZ stations; Gaspy's own nearby search needs a login, so this is
# a national average, not Glenfield.
FUEL_CLI = "D:/ai/thecolab-skills/skills/gaspy-nz/scripts/cli.py"


def _fuel_prices(lang: str = "yue") -> tuple[str, dict] | str:
    by_fuel = {p["fuel"]: p for p in _run_skill(FUEL_CLI, "prices", "--json", timeout=20)["prices"]}
    prices = {f: round(by_fuel[f]["average"] / 100, 2) for f in ("91", "95", "diesel") if f in by_fuel}
    if not prices:
        return "攞唔到油價資料" if lang != "en" else "Couldn't fetch fuel price data."
    if lang == "en":
        names = {"91": "91", "95": "95", "diesel": "diesel"}
        reply = "NZ average fuel prices: " + ", ".join(f"{names[f]} ${v:.2f}/L" for f, v in prices.items())
    else:
        names = {"91": "91汽油", "95": "95汽油", "diesel": "柴油"}
        reply = "全國平均油價：" + "，".join(f"{names[f]}每公升{v:.2f}蚊" for f, v in prices.items())
    return reply, {"scope": "national", "prices": prices}


NZ_TZ = zoneinfo.ZoneInfo("Pacific/Auckland")


# TheColab nz-tides-surf skill: LINZ tide predictions, keyless.
TIDES_CLI = "D:/ai/thecolab-skills/skills/nz-tides-surf/scripts/cli.py"
TIDE_PORT = os.environ.get("TIDE_PORT", "auckland")


def _speak_time(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    period = "朝早" if 6 <= h < 12 else "晏晝" if 12 <= h < 18 else "夜晚" if h >= 18 else "半夜"
    h12 = h % 12 or 12
    return f"{period}{h12}點{m:02d}分" if m else f"{period}{h12}點"


def _tide_times(lang: str = "yue") -> tuple[str, dict] | str:
    data = _run_skill(TIDES_CLI, "next-tide", TIDE_PORT, "--json", timeout=20)
    events = data["events"][:2]
    if not events:
        return "攞唔到潮汐資料" if lang != "en" else "Couldn't fetch tide data."
    structured = {
        "port": data["resolved_port"],
        "events": [
            {"type": e["type"], "time": e["time_local"], "height_m": e["height_m"]}
            for e in events
        ],
    }
    if lang == "en":
        names_en = {"high": "high tide", "low": "low tide"}
        parts = [
            f"{names_en.get(e['type'], e['type'])} {e['time_local']}, {e['height_m']}m"
            for e in events
        ]
        return f"{data['resolved_port']} tides: " + ", ".join(parts), structured
    names = {"high": "潮漲", "low": "潮退"}
    parts = [
        f"{names.get(e['type'], e['type'])}{_speak_time(e['time_local'])}，{e['height_m']}米"
        for e in events
    ]
    return f"{data['resolved_port']}潮汐：" + "，".join(parts), structured


# TheColab auckland-bin-schedule skill. Collection days are per-property, so
# BIN_ADDRESS must be a real street address (or numeric property ID) — set it
# in the service env, not here: a bare suburb fuzzy-matches the wrong area
# (e.g. "glenfield auckland" resolves to Glenfield Road, Papakura).
BINS_CLI = "D:/ai/thecolab-skills/skills/auckland-bin-schedule/scripts/cli.py"
BIN_ADDRESS = os.environ.get("BIN_ADDRESS", "")

_WEEKDAYS_YUE = {
    "Monday": "禮拜一", "Tuesday": "禮拜二", "Wednesday": "禮拜三",
    "Thursday": "禮拜四", "Friday": "禮拜五", "Saturday": "禮拜六",
    "Sunday": "禮拜日",
}
_MONTHS = {
    "January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
    "July": 7, "August": 8, "September": 9, "October": 10, "November": 11,
    "December": 12,
}


def _speak_date(text: str) -> str:
    # "Thursday, 16 July" -> "禮拜四7月16號"
    try:
        weekday, rest = text.split(", ")
        day, month = rest.split(" ")
        return f"{_WEEKDAYS_YUE[weekday]}{_MONTHS[month]}月{day}號"
    except (ValueError, KeyError):
        return text


_BIN_STREAMS = [("rubbish", "垃圾"), ("food_scraps", "廚餘"), ("recycling", "回收")]


def _bin_next_dates() -> dict:
    args = ["--property-id", BIN_ADDRESS] if BIN_ADDRESS.isdigit() else [BIN_ADDRESS]
    data = _run_skill(BINS_CLI, "--json", *args)
    # The skill moved the property under "results" (2026-12); accept both shapes.
    return data.get("results", [data])[0]["household"]["next_dates"]


_BIN_LABELS_EN = {"rubbish": "rubbish", "food_scraps": "food scraps", "recycling": "recycling"}


def _bin_day(lang: str = "yue") -> tuple[str, dict] | str:
    if not BIN_ADDRESS:
        return ("未設定屋企地址，要喺服務環境變數加BIN_ADDRESS" if lang != "en"
                 else "No address configured for bin day.")
    dates = _bin_next_dates()
    if lang == "en":
        by_date = {}
        for key, _ in _BIN_STREAMS:
            if dates.get(key) and dates[key] != "—":
                by_date.setdefault(dates[key], []).append(_BIN_LABELS_EN[key])
        if not by_date:
            return "Couldn't fetch bin day data."
        parts = [f"{' and '.join(ls)} on {d}" for d, ls in by_date.items()]
        reply = "; ".join(parts) + ". Put bins out the night before or by 7am."
    else:
        by_date = {}
        for key, label in _BIN_STREAMS:
            if dates.get(key) and dates[key] != "—":
                by_date.setdefault(dates[key], []).append(label)
        if not by_date:
            return "攞唔到收垃圾日資料"
        parts = [f"{'同'.join(ls)}{_speak_date(d)}收" for d, ls in by_date.items()]
        reply = "，".join(parts) + "。記住前一晚或者朝早七點前擺出嚟"
    data = {key: dates[key] for key, _ in _BIN_STREAMS if dates.get(key) and dates[key] != "—"}
    return reply, data


# TheColab grocer-nz skill: public grocer.nz supermarket prices (DuckDB over
# public parquet — needs duckdb+pytz in the venv). MILK_STORES/MILK_PRODUCTS
# are grocer ids; re-derive with the skill CLI (stores --query <suburb>,
# search "milk 3l"). Defaults: Woolworths Glenfield, PAK'nSAVE Albany,
# New World Albany + Birkenhead; Pams/WW/Simply standard 3L with Anchor
# Blue Top 3L as the fallback where a store stocks no house brand.
GROCER_CLI = "D:/ai/thecolab-skills/skills/grocer-nz/scripts/cli.py"
MILK_STORES = os.environ.get("MILK_STORES", "45,246,315,365")
MILK_PRODUCTS = os.environ.get("MILK_PRODUCTS", "5449,4068,5506,5456")
# --refresh rewrites the cached files, and Windows refuses to replace one that
# another call has open, so grocer calls in this process take turns.
_GROCER_LOCK = threading.Lock()


def _run_grocer(*args: str) -> dict:
    with _GROCER_LOCK:
        return _run_skill(GROCER_CLI, "--refresh", *args, "--json", timeout=45)


def _milk_rows() -> list[dict]:
    # Cheapest listed 3L milk per store (min effective price across the
    # product whitelist), cheapest store first.
    products = ",".join(str(int(p)) for p in MILK_PRODUCTS.split(","))
    sql = (
        "with e as (select store_id, product_id, least("
        "original_price_cent, coalesce(sale_price_cent, original_price_cent), "
        "coalesce(club_price_cent, original_price_cent), "
        "coalesce(online_price_cent, original_price_cent)) as cents "
        f"from prices where product_id in ({products})) "
        "select s.id as store_id, s.name as store, "
        "arg_min(pr.name, e.cents) as product, "
        "arg_min(pr.id, e.cents) as product_id, min(e.cents) as cents "
        "from e join stores s on s.id = e.store_id "
        "join products pr on pr.id = e.product_id "
        "group by s.id, s.name order by cents"
    )
    store_args = [a for s in MILK_STORES.split(",") for a in ("--store-id", str(int(s)))]
    # --refresh (global flag, before the subcommand): the CLI caches parquet
    # forever otherwise, freezing prices at first download.
    return _run_grocer("query", sql, *store_args)["rows"]


def _milk_prices(lang: str = "yue") -> tuple[str, dict] | str:
    rows = _milk_rows()
    if not rows:
        return "攞唔到牛奶價錢資料" if lang != "en" else "Couldn't fetch milk price data."
    parts, seen_vendors = [], set()
    for row in rows:
        vendor = row["store"].rsplit(" ", 1)[0]
        if vendor in seen_vendors:
            continue  # spoken reply keeps only the cheapest branch per chain
        seen_vendors.add(vendor)
        if lang == "en":
            price = f"${row['cents'] / 100:.2f}"
            parts.append(row["store"] + (" cheapest " + price if not parts else " " + price))
        else:
            price = f"{row['cents'] / 100:.2f}蚊"
            parts.append(row["store"] + ("最平" + price if not parts else " " + price))
    if lang == "en":
        reply = "3L milk: " + ", ".join(parts)
    else:
        reply = "3公升牛奶：" + "，".join(parts)
    data = {"stores": [
        {"store": r["store"], "product": r["product"], "cents": r["cents"]}
        for r in rows
    ]}
    return reply, data


def _speak_cents(cents: int) -> str:
    if cents % 100 == 0:
        return f"{cents // 100}蚊"
    if cents < 100 and cents % 10 == 0:
        return f"{cents // 10}毫"
    return f"{cents / 100:.2f}蚊"


def _milk_drop_line() -> "str | None":
    # Briefing-only price-drop alert: speaks when the cheapest standard 3L
    # is cheaper than its last pre-today grocer history row, else silent.
    rows = _milk_rows()
    if not rows:
        return None
    top = rows[0]
    history = _run_grocer(
        "query",
        f"select price_cent, updated_at from history where store_id = {int(top['store_id'])} "
        "order by updated_at desc",
        "--product", str(top["product_id"]), "--limit", "10",
    )["rows"]
    today = dt.datetime.now(NZ_TZ).date()
    prev = next(
        (r["price_cent"] for r in history
         if dt.datetime.fromisoformat(r["updated_at"]).date() < today),
        None,
    )
    if prev is None or top["cents"] >= prev:
        return None
    return (f"牛奶減價：{top['store']}3公升標準奶而家{top['cents'] / 100:.2f}蚊，"
            f"平咗{_speak_cents(prev - top['cents'])}")


# TheColab interest-co-nz skill: interest.co.nz public mortgage-rate tables,
# keyless. Institution strings carry marketing text ("ASB - creating
# futures.", "click to contact BNZ") — match big-bank names by substring.
RATES_CLI = "D:/ai/thecolab-skills/skills/interest-co-nz/scripts/cli.py"
_BIG_BANKS = ["ANZ", "ASB", "BNZ", "Westpac", "Kiwibank"]


def _mortgage_rates(lang: str = "yue") -> tuple[str, dict] | str:
    # --limit: CLI defaults to 30 rows, which cuts the table before Westpac.
    rows = _run_skill(RATES_CLI, "mortgage-rates", "--limit", "200", "--json")["rates"]
    best: dict[str, dict] = {}
    for row in rows:
        bank = next((b for b in _BIG_BANKS if b.lower() in row["institution"].lower()), None)
        rate = row["rates"].get("1_year")
        if bank is None or rate is None:
            continue
        # Cheapest 1-year row per bank — the special beats standard where listed.
        if bank not in best or rate < best[bank]["rates"]["1_year"]:
            best[bank] = row
    if not best:
        return "攞唔到按揭利率資料" if lang != "en" else "Couldn't fetch mortgage rate data."
    ranked = sorted(best.items(), key=lambda kv: kv[1]["rates"]["1_year"])
    if lang == "en":
        parts = [
            bank + (" cheapest " if parts_i == 0 else " ") + f"{row['rates']['1_year']}%"
            for parts_i, (bank, row) in enumerate(ranked)
        ]
        reply = "1-year fixed mortgage rates: " + ", ".join(parts)
    else:
        parts = [
            bank + ("最平" if not parts_i else " ") + f"{row['rates']['1_year']}厘"
            for parts_i, (bank, row) in enumerate(ranked)
        ]
        reply = "一年定息按揭：" + "，".join(parts)
    data = {"banks": [
        {"bank": bank, "product": row["product"], "rates": row["rates"]}
        for bank, row in ranked
    ]}
    return reply, data


# Stephen Chow movie quotes (asr/quotes.json, user-provided 2026-07-15).
_QUOTES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quotes.json")
with open(_QUOTES_PATH, encoding="utf-8") as _f:
    QUOTES = json.load(_f)


def _quote_of_day(lang: str = "yue") -> str:
    # Curated canonical Cantonese quotes — translating them fabricates a
    # "canonical" line that doesn't exist, so this stays Cantonese-only:
    # declined outright in an English session rather than the earlier
    # "(Cantonese) <quote>" workaround.
    if lang == "en":
        return "This command isn't available in English — try 廣東話 mode."
    return random.choice(QUOTES)


# HK movie quotes across films (asr/movie_quotes.json, user-provided 2026-07-15).
_MOVIE_QUOTES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "movie_quotes.json")
with open(_MOVIE_QUOTES_PATH, encoding="utf-8") as _f:
    MOVIE_QUOTES = json.load(_f)


def _movie_quote(lang: str = "yue") -> str:
    # Same canonical-content reasoning as _quote_of_day: Cantonese-only,
    # declined in English rather than translated or noted.
    if lang == "en":
        return "This command isn't available in English — try 廣東話 mode."
    pick = random.choice(MOVIE_QUOTES)
    return f"《{pick['movie']}》，{pick['character']}話：{pick['quote']}"


# Slack-only image generation (asr/image_gen.py subprocess, DreamShaper 8 LCM on CPU).
# Like CREATE_REMINDER, matched by prefix in route(): the prompt is free
# text, but it is only ever a subprocess argument and file content — never
# a command. Slack-only because the reply channel must be able to show an
# image (this also keeps blobs out of workflow evaluation).
IMAGE_GEN_CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "image_gen.py")
IMAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "images")
IMAGE_KEEP = 20
# Single-flight: /command handlers run in a threadpool, and two parallel
# fp32 pipelines (~5 GB each) would thrash the 6-core CPU past the timeout.
# Slack's 3/min channel throttle caps volume; this caps concurrency.
_image_lock = threading.Lock()
# Raw-text match (not _normalize: the prompt needs its spacing); \b keeps
# "imagine…" out of the English prefixes. CJK has no \b, so 畫-prefixed
# chat (畫面…) is knowingly captured — Slack-only and typed, so rare.
_IMAGE_RE = re.compile(r"^\s*(?:畫|(?:draw|image)\b)[:：,，、\s]*(.*)$", re.IGNORECASE | re.DOTALL)


_CJK_RE = re.compile(r"[一-鿿]")


def _translate_image_prompt(prompt: str) -> str:
    # The image model's CLIP text encoder only understands English — a Cantonese
    # prompt renders as a random pretty picture (observed: 一隻太空貓 drew a
    # girl's portrait). gemma translates as data only, same guard as the
    # headline translation; any failure falls back to the raw prompt.
    if not _CJK_RE.search(prompt):
        return prompt
    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content":
            "將呢句嘢翻譯做簡短英文，用嚟做AI畫圖提示，"
            "只准輸出英文譯文嗰一句，唔好加引號、唔好解釋：\n" + prompt}],
        "stream": False,
        "keep_alive": "24h",
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat", data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            reply = json.loads(resp.read())["message"]["content"]
        line = next(ln for ln in reply.strip().splitlines() if ln.strip())
        return line.strip().strip('"「」') or prompt
    except Exception as exc:
        log.warning("image prompt translation failed for %r: %s", prompt, exc)
        return prompt


def _generate_image(prompt: str, source: str, lang: str = "yue") -> dict:
    if source != "slack":
        reply = ("This command only works in Slack — mention me there to draw"
                  if source == "web" and lang == "en"
                  else "呢個指令淨係Slack度用得，喺Slack嗌我畫先有得睇")
        return {"command": "GENERATE_IMAGE", "status": "error", "reply": reply}
    if not prompt:
        return {
            "command": "GENERATE_IMAGE", "status": "error",
            "reply": "畫咩呀？講埋內容，例如：畫 一隻太空貓",
        }
    if not _image_lock.acquire(blocking=False):
        return {"command": "GENERATE_IMAGE", "status": "error",
                "reply": "畫緊上一張，等佢畫完先再嗌"}
    try:
        prompt_en = _translate_image_prompt(prompt)
        os.makedirs(IMAGE_DIR, exist_ok=True)
        name = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".png"
        out_path = os.path.join(IMAGE_DIR, name)
        try:
            proc = subprocess.run(
                [sys.executable, IMAGE_GEN_CLI, "--prompt", prompt_en, "--out", out_path],
                capture_output=True, text=True, encoding="utf-8", timeout=210,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired:
            return {"command": "GENERATE_IMAGE", "status": "error",
                    "reply": "畫得太耐，收筆算數，遲啲再試"}
    finally:
        _image_lock.release()
    if proc.returncode != 0 or not os.path.exists(out_path):
        log.error("image_gen failed (rc=%s): %s", proc.returncode, (proc.stderr or "")[-2000:])
        return {"command": "GENERATE_IMAGE", "status": "error",
                "reply": "枝筆斷咗，畫唔到，遲啲再試"}
    with open(out_path, "rb") as f:
        image_b64 = base64.b64encode(f.read()).decode("ascii")
    # UTC-timestamp names sort chronologically; keep only the newest few.
    for old in sorted(os.listdir(IMAGE_DIR))[:-IMAGE_KEEP]:
        try:
            os.remove(os.path.join(IMAGE_DIR, old))
        except OSError:
            pass
    return {
        "command": "GENERATE_IMAGE", "status": "executed",
        "reply": f"畫好喇：{prompt}",
        "data": {"prompt": prompt, "prompt_en": prompt_en, "file": name, "image_b64": image_b64},
    }


def _run_skill(cli: str, *args: str, timeout: int = 30) -> dict:
    # PYTHONIOENCODING forces the child's stdout to UTF-8: under the service
    # it defaults to cp1252, and JSON containing macrons (rūnanga, Whangārei)
    # kills the child with UnicodeEncodeError before it prints anything.
    name = os.path.basename(cli)
    try:
        out = subprocess.run(
            [sys.executable, cli, *args],
            capture_output=True, text=True, encoding="utf-8", timeout=timeout,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{name} gave no answer within {timeout}s (upstream slow or unreachable)") from None
    try:
        return json.loads(out.stdout)
    except ValueError:
        # Say what the CLI said: a bare JSONDecodeError hid a DNS failure
        # behind an empty stdout (milk watch, 2026-11-09).
        stderr = (out.stderr or "").strip()[-300:]
        raise RuntimeError(
            f"{name} exited {out.returncode} with no JSON: {_classify_failure(stderr)}; stderr: {stderr or '(empty)'}"
        ) from None


_FAILURE_CAUSES = (
    (r"getaddrinfo|11001|name or service not known|nameresolution", "DNS lookup failed"),
    (r"timed out|timeout", "upstream timed out"),
    (r"refused|10061", "connection refused"),
    (r"reset|10054|remotedisconnected|connection aborted", "connection dropped"),
    (r"certificate|ssl", "TLS error"),
    (r"http error (\d{3})|status[ _]?code\D{0,3}(\d{3})", "upstream HTTP error"),
)


def _classify_failure(text: str) -> str:
    """Short cause label from a CLI's stderr; 'cause unknown' when nothing matches."""
    low = text.lower()
    for pattern, label in _FAILURE_CAUSES:
        m = re.search(pattern, low)
        if m:
            code = next((g for g in m.groups() if g), "")
            return f"{label} {code}".strip()
    return "cause unknown"


# TheColab geonet-nz skill: GeoNet public quake feed, keyless. MMI >= 3
# limits it to quakes people actually felt.
QUAKE_CLI = "D:/ai/thecolab-skills/skills/geonet-nz/scripts/cli.py"

_DIRECTIONS_YUE = {
    "north": "北", "south": "南", "east": "東", "west": "西",
    "north-east": "東北", "north-west": "西北",
    "south-east": "東南", "south-west": "西南",
}


def _speak_locality(text: str) -> str:
    # "5 km south-east of Tokomaru Bay" -> "Tokomaru Bay東南面5公里"
    m = re.fullmatch(r"(\d+) km ([a-z-]+) of (.+)", text)
    if m and m.group(2) in _DIRECTIONS_YUE:
        return f"{m.group(3)}{_DIRECTIONS_YUE[m.group(2)]}面{m.group(1)}公里"
    m = re.fullmatch(r"Within (\d+) km of (.+)", text)
    if m:
        return f"{m.group(2)}附近"
    return text


def _speak_ago(iso: str) -> str:
    when = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    minutes = round((dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 60)
    if minutes < 60:
        return f"{max(minutes, 1)}分鐘前"
    if minutes < 24 * 60:
        return f"{minutes // 60}個鐘前"
    return f"{minutes // (24 * 60)}日前"


def _speak_ago_en(iso: str) -> str:
    when = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    minutes = round((dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)}d ago"


def _earthquakes(lang: str = "yue") -> str:
    quakes = _run_skill(
        QUAKE_CLI, "quakes", "--mmi", "3", "--limit", "5", "--json", timeout=20,
    )["quakes"]
    if not quakes:
        return "最近冇有感地震" if lang != "en" else "No recent felt earthquakes."
    latest = quakes[0]
    if lang == "en":
        # GeoNet's own locality string ("5 km south-east of ...") is already
        # natural English — no need for _speak_locality's Cantonese reshaping.
        return (
            f"Most recent felt earthquake was {_speak_ago_en(latest['time'])}, "
            f"{latest['locality']}, magnitude {latest['magnitude']:.1f}, "
            f"depth {round(latest['depth_km'])}km"
        )
    return (
        f"最近一次有感地震喺{_speak_ago(latest['time'])}，"
        f"{_speak_locality(latest['locality'])}，"
        f"{latest['magnitude']:.1f}級，深{round(latest['depth_km'])}公里"
    )


# TheColab nz-news skill: keyless RSS aggregation across major NZ outlets.
NEWS_CLI = "D:/ai/thecolab-skills/skills/nz-news/scripts/cli.py"


# Words allowed inside a name run without being capitalized themselves.
_NAME_CONNECTORS = {"of", "the", "and"}

# Fixed Cantonese renderings, substituted for the masked English name when a
# headline is translated (keys lowercase). Names not listed stay in English.
PLACE_NAMES_YUE = {
    "whanganui": "旺阿努伊",
    "wanganui": "旺阿努伊",
}

# NZ places that open a headline as a lone capitalized word ("Whanganui
# residents asked to…" was spoken as 惠康居民 — "Whanganui" read as a common
# word and mistranslated). The sentence-initial exemption below skips these.
_NZ_PLACES = {
    "whanganui", "wanganui", "manawatu", "palmerston", "hamilton", "tauranga",
    "rotorua", "taupō", "taupo", "napier", "hastings", "gisborne", "whangārei",
    "whangarei", "dunedin", "invercargill", "queenstown", "nelson", "blenheim",
    "timaru", "oamaru", "wellington", "christchurch", "auckland", "northland",
    "waikato", "taranaki", "otago", "southland", "canterbury", "marlborough",
    "wairarapa", "kapiti", "levin", "masterton", "porirua",
}


def _mask_names(title: str) -> tuple[str, dict[str, str]]:
    # Replace proper-name spans (runs of capitalized words, connectors
    # allowed: "Bay of Plenty") with 【N】 placeholders so the translator
    # never sees them — it can't hallucinate what it can't touch (observed:
    # Middlemore→沙田醫院, Bay of Plenty→灣仔埗, Marianas→馬來亞). A lone
    # capitalized sentence-opening word is left alone: that capital carries
    # no name signal ("Military explosive found...").
    tokens = list(re.finditer(r"[^\W\d_][\w'’-]*", title, re.UNICODE))
    spans, run = [], []
    for tok in tokens:
        word = tok.group()
        if word[0].isupper():
            run.append(tok)
        elif word.lower() in _NAME_CONNECTORS and run:
            run.append(tok)  # keep only if a capitalized word follows
        else:
            spans.append(run)
            run = []
    spans.append(run)
    eligible = []
    for run in spans:
        while run and run[-1].group().lower() in _NAME_CONNECTORS:
            run.pop()  # trailing connector belongs to the sentence
        if not run:
            continue
        prefix = title[:run[0].start()].rstrip()
        sentence_initial = not prefix or prefix[-1] in ":.!?–—‘'\"“「"
        if sentence_initial and len(run) == 1 and run[0].group().lower() not in _NZ_PLACES:
            continue
        eligible.append(run)
    masked, names = title, {}
    # Number left-to-right (the model copies ordered 【1】…【2】 far more
    # reliably); mask right-to-left so earlier offsets stay valid.
    for number, run in reversed(list(enumerate(eligible, 1))):
        placeholder = f"【{number}】"
        names[placeholder] = title[run[0].start():run[-1].end()]
        masked = masked[:run[0].start()] + placeholder + masked[run[-1].end():]
    return masked, names


# Anything outside ASCII, accented Latin (Māori macrons — Whangārei, Ōtaki),
# general/CJK/fullwidth punctuation and CJK ideographs. The "no English at all"
# rule below pushes gemma3:4b off the English token for a word whose Chinese it
# doesn't hold well, and the next-likeliest non-English token can land in a
# different language's script entirely: "turbine" came back as the Bengali
# transliteration টার্বাইন (twice in four tries when reproduced), "shrimp" as
# Korean 새우, "176" in Arabic-Indic digits ١٧٦. Correct translations, wrong
# language, and iOS TTS reads them as noise. Kana (U+3040-30FF) is excluded
# deliberately while CJK punctuation (U+3000-303F, including the 【】 the
# placeholders use) is kept. Latin Extended-A is cut down to the macron vowels:
# the whole block let Turkish "hazırlan" (dotless ı) through 2026-10-06.
_FOREIGN_SCRIPT = re.compile(
    "[^"
    "\u0020-\u007E"   # ASCII
    "\u00A0-\u00FF"   # Latin-1 (accented loanwords: café, Pokémon)
    "\u0100\u0101\u0112\u0113\u012A\u012B\u014C\u014D\u016A\u016B"  # Maori macrons
    "\u2000-\u206F"   # general punctuation (dashes, quotes, ellipsis)
    "\u3000-\u303F"   # CJK punctuation, incl. the placeholder brackets
    "\u3400-\u4DBF"   # CJK Extension A
    "\u4E00-\u9FFF"   # CJK Unified Ideographs
    "\uFF00-\uFFEF"   # fullwidth forms
    "]"
)


_ACCENTED_WORD = re.compile("[A-Za-zÀ-ÿ]*[À-ÿ][A-Za-zÀ-ÿ]*")


def _unsourced_accents(line: str, title: str) -> list[str]:
    # Latin-1 accents pass _FOREIGN_SCRIPT for loanwords (café, Pokémon), but the
    # model also invents foreign words with them: Turkish "bütün" leaked into the
    # 2026-12-08 briefing. A legitimate accented word is copied from the English
    # headline, so one that isn't in it is a hallucination.
    source = title.lower()
    return sorted({w for w in _ACCENTED_WORD.findall(line) if w.lower() not in source})


def _translate_headline(title: str) -> str:
    # iOS TTS reads English headlines poorly mid-Cantonese, so translate them
    # locally; person and place names stay in English (translating them makes
    # the TTS worse — and gemma3:4b fabricates Chinese names). Names are
    # masked out before translation and reinserted after; if the model drops
    # a placeholder even on retry, the caller falls back to the English title.
    # One call per headline: batch translation proved unparseable.
    masked, names = _mask_names(title)
    instruction = (
        "將呢條新聞標題翻譯做香港口語廣東話。"
        + ("標題入面嘅【1】呢啲符號係專有名詞代號，每一個代號都要原封不動咁"
           "抄落譯文度，唔准刪走或者改寫。例：【1】 wins election in 【2】"
           " → 【1】喺【2】贏咗選舉。"
           if names else "")
        + "除咗【】入面嘅代號之外，譯文入面唔准留低任何英文字或者英文詞組，"
          "全部都要譯做中文，包括『flooding』『blocked』噉嘅普通英文字。"
        + "只准輸出譯文嗰一句，唔好加編號、引號、解釋：\n"
    )

    def ask(extra: str) -> str:
        messages = [{"role": "user", "content": instruction + masked + extra}]
        # Workers AI Llama 70B first (2026-12-08: gemma3:4b gave garbled and
        # half-English Cantonese); headlines are public text. Local gemma is the fallback.
        try:
            reply, _ = _workers_ai_chat(messages, job="headline_translate", max_tokens=200)
        except Exception as exc:
            log.warning("Workers AI headline translation failed (%s) -- falling back to local %s", exc, OLLAMA_MODEL)
            payload = json.dumps({
                "model": OLLAMA_MODEL,
                "messages": messages,
                "stream": False,
                "keep_alive": "24h",
            }).encode()
            req = urllib.request.Request(
                f"{OLLAMA_URL}/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                reply = json.loads(resp.read())["message"]["content"]
        line = next(ln for ln in reply.strip().splitlines() if ln.strip())
        line = line.strip().strip('"「」').rstrip("。.．")
        # The model drifts to half-width/spaced brackets — normalize back.
        return re.sub(r"[\[【（(]\s*(\d)\s*[\]】）)]", r"【\1】", line)

    # Both checks run on the masked line, before the English names go back in.
    def _fault(line: str) -> "tuple[str, str] | None":
        if any(ph not in line for ph in names):
            return "placeholders lost", (
                "\n記住：" + "、".join(names) + "呢啲代號一定要出現喺譯文入面"
            )
        stray = _FOREIGN_SCRIPT.findall(line)
        if stray:
            return f"wrong script {''.join(sorted(set(stray)))!r}", (
                "\n記住：譯文淨係准用中文字，唔准夾雜韓文、日文、印度文、"
                "孟加拉文、阿拉伯文或者任何其他文字。"
            )
        # Names are masked, so a line still mostly Latin letters is an untranslated headline.
        if len(re.findall(r"[A-Za-z]", line)) > len(re.findall(r"[一-鿿]", line)):
            return "mostly English", "\n記住：要譯做中文，唔好留低英文。"
        invented = _unsourced_accents(line, title)
        if invented:
            return f"invented foreign word {invented!r}", (
                "\n記住：譯文入面唔准有標題冇嘅外語字，淨係用中文。"
            )
        return None

    line = ask("")
    fault = _fault(line)
    if fault:
        log.warning("translation %s in %r; retrying", fault[0], line)
        line = ask(fault[1])
        fault = _fault(line)
        if fault:
            # Skipped rather than spoken: a headline in the wrong script reads
            # as noise through TTS, and two of three headlines still land.
            raise ValueError(f"{fault[0]}: {line!r}")
    for placeholder, name in names.items():
        line = line.replace(placeholder, PLACE_NAMES_YUE.get(name.lower(), name))
    # The model occasionally invents an extra 【N】 — drop any left over.
    return re.sub(r"【\d】", "", line)


def _news_headlines(lang: str = "yue") -> tuple[str, dict]:
    items = _run_skill(NEWS_CLI, "headlines", "--limit", "3", "--json")["items"]
    if not items:
        empty_reply = "攞唔到新聞" if lang != "en" else "Couldn't fetch news."
        return empty_reply, {"headlines": []}
    data = {
        "headlines": [
            {"title": i["title"], "url": i["url"], "source": i["source"]}
            for i in items[:3]
        ],
    }
    if lang == "en":
        # Raw English titles are already available — no translation needed.
        parts = [
            f"{o}: {i['title']}"
            for o, i in zip(("First", "Second", "Third"), items[:3])
        ]
        return "Today's news: " + ". ".join(parts), data
    def _translate_or_skip(item: dict) -> str | None:
        try:
            return _translate_headline(item["title"])
        except Exception as exc:
            log.error("headline translation failed, skipping: %s", exc)
            return None

    # 3 independent Ollama calls — run concurrently (~8-12s wall-clock
    # instead of ~13-15s sequential); .map preserves order for 第一/第二/第三.
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        spoken = [s for s in pool.map(_translate_or_skip, items[:3]) if s is not None]
    data["headlines_yue"] = spoken
    if not spoken:
        return "攞唔到新聞", data
    parts = [f"{o}，{t}" for o, t in zip(("第一", "第二", "第三"), spoken)]
    return "今日新聞：" + "。".join(parts), data


# Auckland, New Zealand. Open-Meteo is keyless; forecast_days=1 keeps it to today.
OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=-36.85&longitude=174.76"
    "&current=temperature_2m,weather_code"
    "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    "&timezone=Pacific%2FAuckland&forecast_days=1"
)

# WMO weather codes -> spoken Cantonese, as (upper bound, description) ranges.
_WEATHER_DESCRIPTIONS = [
    (0, "天晴"), (2, "少雲"), (3, "多雲"), (48, "有霧"), (57, "毛毛雨"),
    (67, "落緊雨"), (77, "落緊雪"), (82, "有驟雨"), (86, "有驟雪"), (99, "有雷暴"),
]
_WEATHER_DESCRIPTIONS_EN = [
    (0, "clear"), (2, "partly cloudy"), (3, "cloudy"), (48, "foggy"),
    (57, "drizzling"), (67, "raining"), (77, "snowing"), (82, "showers"),
    (86, "snow showers"), (99, "thunderstorms"),
]


def _describe_weather(code: int, lang: str = "yue") -> str:
    table = _WEATHER_DESCRIPTIONS_EN if lang == "en" else _WEATHER_DESCRIPTIONS
    for upper, desc in table:
        if code <= upper:
            return desc
    return ""


def _open_meteo_json(url: str) -> dict:
    # open-meteo intermittently stalls the TLS handshake (2026-11-15 17:38,
    # 09:55); a fresh connection almost always succeeds, so retry fast.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return json.loads(resp.read())
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.5)


# Second source when open-meteo is unreachable (its connections drop in bursts
# from this box, 2026-11-17). met.no gives rain amounts, not probabilities.
MET_NO_URL = "https://api.met.no/weatherapi/locationforecast/2.0/complete?lat=-36.85&lon=174.76"


def _met_no_series() -> list[dict]:
    req = urllib.request.Request(MET_NO_URL, headers={"User-Agent": "voice-os-weather-fallback/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())["properties"]["timeseries"]


def _met_no_code(symbol: str) -> int:
    # met.no symbol_code ("lightrainshowers_day") -> nearest WMO code.
    base = symbol.split("_")[0]
    for needle, code in (("thunder", 95), ("snow", 73), ("sleet", 67), ("showers", 80),
                         ("heavyrain", 65), ("rain", 61), ("fog", 45), ("partlycloudy", 2),
                         ("cloudy", 3), ("fair", 1)):
        if needle in base:
            return code
    return 0


def _weather_today_met_no() -> dict:
    # Next 24 hours stands in for "today": cut at midnight, a late-evening call
    # would report a one-hour "high" and "low".
    series = _met_no_series()[:24]
    temps = [t["data"]["instant"]["details"]["air_temperature"] for t in series]
    rain_mm = sum((t["data"].get("next_1_hours") or {}).get("details", {}).get("precipitation_amount", 0)
                  for t in series)
    first = series[0]["data"]
    return {
        "temp": round(temps[0]),
        "high": round(max(temps)),
        "low": round(min(temps)),
        "rain_prob": None,           # met.no has no probability; workflow rules skip None
        "rain_mm": round(rain_mm, 1),
        "code": _met_no_code(first["next_1_hours"]["summary"]["symbol_code"]),
        "source": "met.no",
    }


def _weather_today(lang: str = "yue") -> tuple[str, dict]:
    try:
        payload = _open_meteo_json(OPEN_METEO_URL)
        current = payload["current"]
        daily = payload["daily"]
        data = {
            "temp": round(current["temperature_2m"]),
            "high": round(daily["temperature_2m_max"][0]),
            "low": round(daily["temperature_2m_min"][0]),
            "rain_prob": daily["precipitation_probability_max"][0],
            "code": current["weather_code"],
        }
        rain_en = f"{data['rain_prob']}% chance of rain."
        rain_yue = f"落雨機會百分之{data['rain_prob']}"
    except OSError as e:
        log.warning("WEATHER_TODAY: open-meteo failed (%s), using met.no", e)
        data = _weather_today_met_no()
        rain_en = f"{data['rain_mm']} mm of rain expected."
        rain_yue = f"預計雨量{data['rain_mm']}毫米"
    if lang == "en":
        reply = (
            f"Auckland is currently {data['temp']}°C, "
            f"{_describe_weather(data['code'], lang)}. "
            f"Today's high {data['high']}°C, low {data['low']}°C, "
            f"{rain_en}"
        )
    else:
        reply = (
            f"奧克蘭而家{data['temp']}度，"
            f"{_describe_weather(data['code'])}。"
            f"今日最高{data['high']}度，"
            f"最低{data['low']}度，"
            f"{rain_yue}"
        )
    return reply, data


# Leaving-home rain check (JACKET_CHECK): current code says "raining now";
# the next two hours of precipitation probability say "about to". The
# no-rain reply deliberately avoids the word 帶 — the iPhone leave-home
# automation branches on it (reply contains 帶 => notify + speak).
JACKET_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=-36.85&longitude=174.76"
    "&current=weather_code"
    "&hourly=precipitation_probability&forecast_hours=2"
    "&timezone=Pacific%2FAuckland"
)
JACKET_IMMINENT_PROB = 60


# JACKET_CHECK's met.no fallback: >= 0.2 mm in the next hour = raining,
# >= 0.5 mm over the next two hours = imminent (reported as the 60 % threshold).
def _jacket_met_no() -> tuple[int, int]:
    series = _met_no_series()
    amounts = [t["data"]["next_1_hours"]["details"]["precipitation_amount"] for t in series[:2]]
    code = 61 if amounts[0] >= 0.2 else 0
    imminent = JACKET_IMMINENT_PROB if sum(amounts) >= 0.5 else 0
    return code, imminent


def _jacket_check(lang: str = "yue") -> tuple[str, dict]:
    source = "open-meteo"
    try:
        payload = _open_meteo_json(JACKET_URL)
        code = payload["current"]["weather_code"]
        probs = payload["hourly"]["precipitation_probability"] or [0]
        imminent = max(p for p in probs if p is not None) if any(p is not None for p in probs) else 0
    except OSError as e:
        log.warning("JACKET_CHECK: open-meteo failed (%s), using met.no", e)
        code, imminent = _jacket_met_no()
        source = "met.no"
    raining = code >= 51  # WMO: drizzle/rain/snow/showers/thunder all mean "wet"
    if lang == "en":
        # The 帶-avoidance rule below only matters for the iPhone leave-home
        # automation, which never calls this via source == "web".
        if raining:
            reply = f"{_describe_weather(code, lang)}! Bring a jacket and umbrella before heading out."
        elif imminent >= JACKET_IMMINENT_PROB:
            reply = f"Rain is coming, {imminent}% chance in the next 2 hours — bring an umbrella."
        else:
            reply = "No rain right now, safe to head out."
    else:
        if raining:
            reply = f"{_describe_weather(code)}！帶褸帶遮先好出門"
        elif imminent >= JACKET_IMMINENT_PROB:
            reply = f"就嚟落雨，兩個鐘內機會百分之{imminent}，帶定遮啦"
        else:
            reply = "而家冇雨，放心出門"
    return reply, {"raining": raining, "imminent_prob": imminent, "code": code, "source": source}


def _yesterday_weather_data() -> dict | None:
    # Latest WEATHER_TODAY data recorded yesterday (NZ time) in the local
    # history — comparisons never query Notion mid-request.
    target = (dt.datetime.now(NZ_TZ) - dt.timedelta(days=1)).date().isoformat()
    found = None
    try:
        with open(HISTORY_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if (entry.get("command") == "WEATHER_TODAY"
                        and entry.get("data")
                        and entry.get("ts", "").startswith(target)):
                    found = entry["data"]
    except FileNotFoundError:
        return None
    return found


def _weather_compare(lang: str = "yue") -> str:
    yesterday = _yesterday_weather_data()
    if not yesterday:
        return ("冇琴日嘅天氣紀錄，今日問咗天氣，聽日先比較得" if lang != "en"
                 else "No weather record from yesterday yet — ask today's weather first, then compare tomorrow.")
    _, today = _weather_today(lang)
    if lang == "en":
        parts = []
        for key, label in (("high", "high"), ("low", "low")):
            diff = today[key] - yesterday[key]
            if diff > 0:
                parts.append(f"{label} {today[key]}°C, {diff}°C higher than yesterday")
            elif diff < 0:
                parts.append(f"{label} {today[key]}°C, {-diff}°C lower than yesterday")
            else:
                parts.append(f"{label} {today[key]}°C, same as yesterday")
        return "Today's " + ", ".join(parts)
    parts = []
    for key, label in (("high", "最高"), ("low", "最低")):
        diff = today[key] - yesterday[key]
        if diff > 0:
            parts.append(f"{label}{today[key]}度，比琴日高{diff}度")
        elif diff < 0:
            parts.append(f"{label}{today[key]}度，比琴日低{-diff}度")
        else:
            parts.append(f"{label}{today[key]}度，同琴日一樣")
    return "今日" + "，".join(parts)


# CREATE_REMINDER: the one deliberate exception to exact matching — any
# utterance starting with these (normalized) prefixes routes here. The action
# is fixed-type and non-destructive (create one iOS reminder); the LLM only
# extracts {title, due} as data, validated below — it never picks a command.
# The router returns the payload; the iPhone Shortcut does the actual write
# (Apple exposes no server-side Reminders API).
REMINDER_PREFIXES = ("提醒我", "提我", "remindme", "reminderme")


def _mostly_cjk(text: str) -> bool:
    return sum("一" <= c <= "鿿" for c in text) * 2 >= len(text)


def _snap_weekday(text: str, due: "dt.datetime", now: "dt.datetime") -> "dt.datetime":
    # gemma3:4b resolves weekday names off-by-one even with the prompt
    # calendar (2026-07-18 benchmark: 禮拜五 → Saturday's date, 6/6 runs), so
    # the date comes from code: snap to the next occurrence of the spoken
    # weekday (1–7 days out, same semantics as the prompt calendar) and keep
    # the model's time. 下個禮拜X (next week) is left to the model.
    match = re.search(r"(?:禮拜|星期|周|週)([一二三四五六日天])", text)
    if not match or re.search(r"下個?(?:禮拜|星期|周|週)", text):
        return due
    char = match.group(1)
    target = 6 if char in "日天" else "一二三四五六".index(char)
    for i in range(1, 8):
        day = now + dt.timedelta(days=i)
        if day.weekday() == target:
            snapped = due.replace(year=day.year, month=day.month, day=day.day)
            if snapped != due:
                log.info("weekday snap: %s -> %s", due.date(), snapped.date())
            return snapped
    return due


def _extract_reminder(text: str) -> tuple[str, "dt.datetime | None"]:
    now = dt.datetime.now(NZ_TZ)
    # Spell out the dates — gemma3:4b copies reliably but computes "tomorrow"
    # wrongly (observed 聽日 resolving two days out).
    calendar = "。".join(
        f"{label}係{now + dt.timedelta(days=i):%Y-%m-%d}"
        for i, label in ((0, "今日"), (1, "聽日"), (2, "後日"))
    ) + "。" + "。".join(
        f"{_WEEKDAYS_YUE[(now + dt.timedelta(days=i)).strftime('%A')]}"
        f"係{now + dt.timedelta(days=i):%Y-%m-%d}"
        for i in range(1, 8)
    )
    # 24h-clock rules + few-shot examples: without them gemma3:4b reads 今晚
    # 六點 as 21:00 and returns null for 六點半 (observed 2026-07-17 in
    # service.log; prompt validated 12/12 on those utterances).
    prompt = (
        f"而家係{now:%Y-%m-%d %H:%M}，紐西蘭時間。{calendar}。"
        "從下面呢句廣東話抽取提醒事項，只輸出JSON，格式："
        '{"title": "要做嘅嘢", "due": "YYYY-MM-DD HH:MM"}。'
        "時間用24小時制：朝早／上晝係AM，下晝／夜晚／今晚係PM（夜晚六點=18:00）。"
        "「半」係30分，「正」係00分（六點半=6:30，六點正=6:00）。"
        '如果冇講時間，due用null。title要簡短，唔好包任何時間字眼。例子：\n'
        f'「提我今晚六點半去銀行交錢」→{{"title": "去銀行交錢", "due": "{now:%Y-%m-%d} 18:30"}}\n'
        f'「提我聽日朝早九點買牛奶」→{{"title": "買牛奶", "due": "{now + dt.timedelta(days=1):%Y-%m-%d} 09:00"}}\n'
        "說話：" + text
    )
    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "format": "json",
        "stream": False,
        "keep_alive": "24h",
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        parsed = json.loads(json.loads(resp.read())["message"]["content"])
    title = str(parsed.get("title") or "").strip()[:100]
    if not title:
        raise ValueError("no title extracted")
    # Given an unintelligible subject, gemma3 answers with a few-shot example
    # from the prompt instead of failing (2026-08-27: 提我今朝十點半針舊 ->
    # 買牛奶, a reminder the user never asked for; the bare-提我 case is caught
    # earlier in _create_reminder). A real title is lifted from the utterance,
    # so require most of its characters to appear there. Fuzzy rather than
    # substring: the model legitimately drops particles (買啲牛奶 -> 買牛奶).
    # Only comparable within one script — the model translates an English
    # utterance into a Cantonese title (real case: "remind me to leave home
    # at 6PM" -> 去家), which shares no characters with what was said.
    subject = _normalize(title)
    heard = _normalize(text)
    if subject and _mostly_cjk(subject) == _mostly_cjk(heard):
        grounded = sum(c in heard for c in subject) / len(subject)
        if grounded < 0.5:
            raise ValueError(f"title {title!r} not grounded in {text!r}")
    due = None
    if parsed.get("due"):
        due = dt.datetime.strptime(str(parsed["due"]), "%Y-%m-%d %H:%M").replace(tzinfo=NZ_TZ)
        due = _snap_weekday(text, due, now)
        if not (now - dt.timedelta(minutes=5) <= due <= now + dt.timedelta(days=366)):
            raise ValueError(f"due out of range: {due}")
    return title, due


def _speak_due(due: "dt.datetime") -> str:
    days = (due.date() - dt.datetime.now(NZ_TZ).date()).days
    if days == 0:
        day = "今日"
    elif days == 1:
        day = "聽日"
    elif days == 2:
        day = "後日"
    elif days < 7:
        day = _WEEKDAYS_YUE[due.strftime("%A")]
    else:
        day = f"{due.month}月{due.day}號"
    return day + _speak_time(f"{due.hour}:{due.minute:02d}")


def _create_reminder(text: str) -> dict:
    # Bare prefix ("提我" and nothing else): don't ask the LLM — gemma3
    # parrots the prompt's few-shot example back as a real reminder
    # (observed 2026-07-17: bare 提我 → 去銀行交錢 18:30).
    if _normalize(text) in REMINDER_PREFIXES:
        return {
            "command": "CREATE_REMINDER", "status": "error",
            "reply": "唔明你想提咩，再講一次，例如提我聽日朝早九點買牛奶",
        }
    try:
        title, due = _extract_reminder(text)
    except Exception as exc:
        log.error("reminder extraction failed for %r: %s", text, exc)
        return {
            "command": "CREATE_REMINDER", "status": "error",
            "reply": "唔明你想提咩，再講一次，例如提我聽日朝早九點買牛奶",
        }
    # A time is required: the Shortcut always sets an alert, which keeps it
    # free of nested If blocks (reminder payload => due always present).
    if due is None:
        return {
            "command": "CREATE_REMINDER", "status": "error",
            "reply": f"要講埋幾點提你{title}，例如提我聽日朝早九點{title}",
        }
    # No alert on the phone at all: iOS 2026 Shortcuts "Add New Reminder"
    # rejects every dynamic alert value (variable as date, formatted text,
    # even time-only) with "alert time provided was invalid" — only static
    # picker values work. The due time rides in the title instead, absolute
    # (not 聽日) so it still reads correctly days later.
    when = f"{due.month}月{due.day}號{_speak_time(f'{due.hour}:{due.minute:02d}')}"
    reminder = {"title": f"{title}（{when}）"}
    data = {"title": title, "due": due.strftime("%Y-%m-%d %H:%M")}
    reply = f"好，{_speak_due(due)}提你{title}"
    log.info("reminder: %r -> %s", text, reminder)
    # "reminder" rides back to the Shortcut, which creates the iOS Reminder;
    # "data" goes to history/Notion like any other command.
    return {
        "command": "CREATE_REMINDER", "status": "executed", "reply": reply,
        "reminder": reminder, "data": data,
    }


# STOCK_ANALYSIS: matched by prefix in route(), same free-text pattern as
# CREATE_REMINDER — the ticker is regex-extracted in code (simple format, no
# LLM needed), only the narrative/opinion comes from Ollama. Data source is
# Yahoo Finance's undocumented chart JSON endpoint (what the yfinance package
# wraps internally), called directly with urllib to avoid a pandas/numpy
# dependency for what's otherwise a handful of arithmetic; confirmed working
# unauthenticated 2026-07-27 — if Yahoo ever adds a crumb/cookie requirement
# here this will need to switch to yfinance.
STOCK_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1y&interval=1d"
STOCK_PREFIXES = ("分析股票", "股票分析", "analyzestock", "stockanalysis")
_STOCK_TRIGGER_RE = re.compile(r"分析股票|股票分析|analyze\s*stock|stock\s*analysis", re.IGNORECASE)
_TICKER_RE = re.compile(r"[A-Za-z]{1,5}(?:\.[A-Za-z]{1,3})?|\d{3,6}(?:\.[A-Za-z]{1,3})?")


def _extract_ticker(text: str) -> "str | None":
    remainder = _STOCK_TRIGGER_RE.sub("", text, count=1)
    match = _TICKER_RE.search(remainder)
    return match.group().upper() if match else None


def _sma(closes: list, period: int) -> "float | None":
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def _rsi(closes: list, period: int = 14) -> "float | None":
    # Wilder's smoothing, the standard RSI definition.
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(diff, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-diff, 0.0)) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def _fetch_stock_stats(ticker: str) -> dict:
    req = urllib.request.Request(
        STOCK_CHART_URL.format(ticker=urllib.parse.quote(ticker, safe="")),
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read())
    result = (payload.get("chart") or {}).get("result")
    if not result:
        raise ValueError(f"no chart data for {ticker}")
    node = result[0]
    meta = node["meta"]
    closes = [c for c in node["indicators"]["quote"][0]["close"] if c is not None]
    if len(closes) < 2:
        raise ValueError(f"not enough price history for {ticker}")
    price = meta.get("regularMarketPrice", closes[-1])
    # closes[-1] is the most recent *completed* trading day. If the market is
    # still open that's yesterday (distinct from the live price) and is the
    # right previous-close baseline; if the market is closed, closes[-1] IS
    # today's already-settled bar (equal to price), so fall back one more.
    # (meta's chartPreviousClose looks like this field but is actually the
    # close at the start of the requested range, e.g. a year ago, not
    # yesterday's — confirmed 2026-07-27 against a live AAPL quote.)
    prev_close = closes[-2] if abs(closes[-1] - price) < 1e-6 else closes[-1]
    week_chg = (price - closes[-6]) / closes[-6] * 100 if len(closes) >= 6 else None
    sma50, sma200, rsi = _sma(closes, 50), _sma(closes, 200), _rsi(closes)
    return {
        "price": round(price, 2),
        "currency": meta.get("currency") or "",
        "day_change_pct": round((price - prev_close) / prev_close * 100, 2),
        "week_change_pct": round(week_chg, 2) if week_chg is not None else None,
        "sma50": round(sma50, 2) if sma50 else None,
        "sma200": round(sma200, 2) if sma200 else None,
        "rsi14": round(rsi, 1) if rsi is not None else None,
    }


def _stock_narrative(ticker: str, stats: dict) -> str:
    lines = [f"股票代號：{ticker}", f"現價：{stats['price']} {stats['currency']}",
             f"今日變動：{stats['day_change_pct']}%"]
    if stats["week_change_pct"] is not None:
        lines.append(f"一週變動：{stats['week_change_pct']}%")
    if stats["sma50"]:
        lines.append(f"50日平均線：{stats['sma50']}")
    if stats["sma200"]:
        lines.append(f"200日平均線：{stats['sma200']}")
    if stats["rsi14"] is not None:
        lines.append(f"RSI(14)：{stats['rsi14']}")
    prompt = (
        "你係一個股票技術分析助手，根據以下數據用廣東話講一段簡短分析，"
        "最多三句，唔准用括號描述動作。要明確講出你嘅睇法係「買入」、"
        "「持有」定「沽出」，最後一句提醒呢個純粹根據技術數據，唔係投資建議：\n"
        + "\n".join(lines)
    )
    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "keep_alive": "24h",
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat", data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        reply = json.loads(resp.read())["message"]["content"]
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip()
    reply = re.sub(r"[（(][^）)]*[）)]", "", reply).strip()
    return reply


def _stock_analysis(text: str) -> dict:
    ticker = _extract_ticker(text)
    if not ticker:
        return {
            "command": "STOCK_ANALYSIS", "status": "error",
            "reply": "冇聽到股票代號，例如：分析股票 AAPL",
        }
    try:
        stats = _fetch_stock_stats(ticker)
    except Exception as exc:
        stock_log.error("stock fetch failed for %r: %s", ticker, exc)
        return {
            "command": "STOCK_ANALYSIS", "status": "error",
            "reply": f"攞唔到{ticker}嘅股票資料，check下代號啱唔啱",
        }
    try:
        reply = _stock_narrative(ticker, stats)
    except Exception as exc:
        stock_log.error("stock narrative failed for %r: %s", ticker, exc)
        reply = (
            f"{ticker}現價{stats['price']}{stats['currency']}，"
            f"今日變動{stats['day_change_pct']}%（AI分析暫時攞唔到）"
        )
    stock_log.info("stock analysis %s: %s", ticker, stats)
    return {
        "command": "STOCK_ANALYSIS", "status": "executed", "reply": reply,
        "data": {"ticker": ticker, **stats},
    }


# POLYMARKET_ODDS: prediction-market odds for a spoken topic, matched by prefix
# in route() like STOCK_ANALYSIS. Read-only, keyless public API via the
# owner's own skill (D:\ai\polymarket-skill, github timothylok/polymarket-skill).
# Polymarket search is English-only, so a Cantonese topic is translated to
# English keywords by gemma — data only: the result is a search-query argument,
# never routed as a command. The odds themselves are API numbers, never LLM text.
POLYMARKET_CLI = "D:/ai/polymarket-skill/scripts/polymarket.py"
POLYMARKET_PREFIXES = ("polymarket", "預測市場", "预测市场")
_POLYMARKET_TRIGGER_RE = re.compile(r"poly\s*market|預測市場|预测市场", re.IGNORECASE)
# Bare 加息/減息 means the Fed unless another bank or country is named: as
# "rate hike" alone, search ranked the Bank of Canada market first (2026-10-05).
_RATE_MOVE_RE = re.compile(r"加息|減息|减息")
_OTHER_BANK_RE = re.compile(
    r"聯儲|联储|央行|銀行|银行|儲備|储备|加拿大|英倫|英國|英国|歐洲|欧洲|日本|澳洲|"
    r"紐西蘭|纽西兰|新西蘭|新西兰|中國|中国|香港|\b(?:fed|fomc|boc|ecb|boe|boj|rba|rbnz)\b",
    re.IGNORECASE)


def _polymarket_query(topic: str) -> str:
    if _RATE_MOVE_RE.search(topic) and not _OTHER_BANK_RE.search(topic):
        topic = "聯儲局" + topic
    if not _CJK_RE.search(topic):
        return topic
    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content":
            "將呢個題目翻譯做兩至五個英文搜尋關鍵字，用嚟搜尋預測市場，"
            "例如：聯儲局減息 → Fed rate cut；比特幣 → bitcoin。"
            "只准輸出英文關鍵字，唔好加引號、唔好解釋：\n" + topic}],
        "stream": False,
        "keep_alive": "24h",
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat", data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        reply = json.loads(resp.read())["message"]["content"]
    line = next(ln for ln in reply.strip().splitlines() if ln.strip())
    return line.strip().strip('"「」')


def _speak_pct(price: "float | None") -> str:
    if price is None:
        return "未知"
    return "少過1%" if price < 0.01 else f"{round(price * 100)}%"


def _polymarket_odds(text: str) -> dict:
    topic = _POLYMARKET_TRIGGER_RE.sub("", text, count=1).strip(" :：,，、。?？")
    if not topic:
        return {"command": "POLYMARKET_ODDS", "status": "error",
                "reply": "想查咩題目？例如：預測市場 聯儲局減息"}
    try:
        query = _polymarket_query(topic)
        events = _run_skill(POLYMARKET_CLI, "--json", "search", "--limit", "3", "--", query)
    except Exception as exc:
        log.error("polymarket lookup failed for %r: %s", topic, exc)
        return {"command": "POLYMARKET_ODDS", "status": "error",
                "reply": "攞唔到預測市場資料，遲啲再試"}
    markets = [m for m in (events[0]["markets"] if events else []) if not m["closed"]]
    if not markets:
        return {"command": "POLYMARKET_ODDS", "status": "executed",
                "reply": f"預測市場搵唔到關於{topic}嘅盤", "data": {"query": query, "event": None}}
    event = events[0]
    # Spoken in English on purpose: gemma mistranslates market questions
    # (tested 2026-10-05: "Brazil Presidential Election" came back with an
    # invented 尖沙咀), and a wrong title would attach real odds to the wrong claim.
    title = event["title"]
    yes_no = [m for m in markets if [o["name"] for o in m["outcomes"]] == ["Yes", "No"]]
    if len(yes_no) > 1:
        # Multi-market event (one Yes/No market per option): speak the three
        # likeliest. Threshold ladders ("Bitcoin above X?") are mostly settled
        # at ~0%/~100%, which says nothing — skip those when others remain.
        yes_no.sort(key=lambda m: -(m["outcomes"][0]["price"] or 0))
        live = [m for m in yes_no if 0.01 < (m["outcomes"][0]["price"] or 0) < 0.99] or yes_no
        odds = "最大機會：" + "，".join(
            f"{m['label'] or m['question']} {_speak_pct(m['outcomes'][0]['price'])}" for m in live[:3])
    elif yes_no and len(markets) == 1:
        odds = f"市場估計有{_speak_pct(yes_no[0]['outcomes'][0]['price'])}機會成真"
    else:
        # Named outcomes (e.g. a game's two teams): the event's first market is
        # the headline one; the rest are props.
        odds = "，".join(f"{o['name']} {_speak_pct(o['price'])}" for o in markets[0]["outcomes"])
    data = {"query": query, "event": event["slug"], "url": event["url"],
            "markets": [{"label": m["label"] or m["question"],
                         "outcomes": {o["name"]: o["price"] for o in m["outcomes"]}} for m in markets[:10]]}
    return {"command": "POLYMARKET_ODDS", "status": "executed",
            "reply": f"預測市場，{title}：{odds}", "data": data}


# Pine Script generation (prompts 25/26): free-form code from a plain-English
# description, not a fixed watchlist -- doesn't fit ops/stock_technicals.py's
# daily report, so it's a separate on-demand command instead. Broader than
# GENERATE_IMAGE's Slack-only gate (this is plain text, no file upload -- the
# JSON text path works too) but still excludes voice (code read aloud is
# useless) and the public web chatbot (this project keeps LLM-triggered
# free-form output off the unauthenticated public surface).
PINE_MODEL = "qwen3:8b"  # most capable local model available; none are
# code-tuned, so the reply is a draft, never verified against TradingView's
# real compiler -- the reply says so, same "not investment advice" framing
# as STOCK_ANALYSIS.
_PINE_INDICATOR_RE = re.compile(
    r"^\s*pine\s*(?:indicator|script)\b[:\-,，、\s]*(.*)$", re.IGNORECASE | re.DOTALL)
_PINE_STRATEGY_RE = re.compile(
    r"^\s*pine\s*(?:strategy|backtest)\b[:\-,，、\s]*(.*)$", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```(?:\w+)?\s*\n(.*?)```", re.DOTALL)


def _pine_reject(source: str, lang: str) -> "dict | None":
    if source in ("slack", "text"):
        return None
    reply = ("This command only works in Slack or the text API" if lang == "en"
              else "呢個指令淨係Slack或者文字介面用得")
    return {"status": "error", "reply": reply}


def _extract_pine_code(reply: str) -> str:
    # The model is asked for "only the code" but doesn't always comply --
    # strip surrounding prose via the fenced block if present, else return
    # the raw reply so nothing is silently dropped.
    match = _CODE_FENCE_RE.search(reply)
    return match.group(1).strip() if match else reply.strip()


def _generate_pine(prompt: str) -> str:
    payload = json.dumps({
        "model": PINE_MODEL,
        "think": False,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {"num_ctx": 8192, "num_predict": 1200},
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat", data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        reply = json.loads(resp.read()).get("message", {}).get("content", "").strip()
    if not reply:
        raise RuntimeError("model returned empty content")
    return _extract_pine_code(reply)


def _pine_indicator(description: str, source: str, lang: str) -> dict:
    reject = _pine_reject(source, lang)
    if reject:
        return {"command": "PINE_INDICATOR", **reject}
    if not description:
        return {"command": "PINE_INDICATOR", "status": "error",
                 "reply": "Describe the indicator logic, e.g.: pine indicator: 20/50 SMA crossover with alert"}
    prompt = (
        "Write a Pine Script v5 indicator for TradingView implementing this logic: "
        f"{description}\n\nInclude inputs for all parameters, plot the result on the "
        "chart, and add alert conditions. Return only the code in a single fenced "
        "code block, no explanation."
    )
    try:
        code = _generate_pine(prompt)
    except Exception as exc:
        log.error("pine indicator generation failed: %s", exc)
        return {"command": "PINE_INDICATOR", "status": "error",
                 "reply": "Couldn't generate that script right now, try again shortly"}
    return {
        "command": "PINE_INDICATOR", "status": "executed",
        "reply": f"```pinescript\n{code}\n```\n(Draft only -- not verified against TradingView's compiler.)",
        "data": {"description": description},
    }


def _pine_strategy(description: str, source: str, lang: str) -> dict:
    reject = _pine_reject(source, lang)
    if reject:
        return {"command": "PINE_STRATEGY", **reject}
    if not description:
        return {"command": "PINE_STRATEGY", "status": "error",
                 "reply": "Describe the strategy logic, e.g.: pine strategy: 20/50 SMA crossover"}
    # Prompt 26 says "convert the indicator above" -- this router has no
    # cross-message memory outside the TTL-bound confirm/cancel state, so
    # "the above" can't be resolved. Generates strategy() directly from a
    # fresh description instead, with the fixed backtest params baked in.
    prompt = (
        "Write a Pine Script v5 strategy() for TradingView implementing this logic: "
        f"{description}\n\nInclude explicit entry, exit, take-profit, and stop-loss "
        "conditions, commission of 0.1%, position size of 10% of equity, and starting "
        "capital of $10,000. Return only the code in a single fenced code block, no "
        "explanation."
    )
    try:
        code = _generate_pine(prompt)
    except Exception as exc:
        log.error("pine strategy generation failed: %s", exc)
        return {"command": "PINE_STRATEGY", "status": "error",
                 "reply": "Couldn't generate that script right now, try again shortly"}
    return {
        "command": "PINE_STRATEGY", "status": "executed",
        "reply": f"```pinescript\n{code}\n```\n(Draft only -- not verified against TradingView's compiler.)",
        "data": {"description": description},
    }


# The iPhone's 10:00 briefing automation runs in the background, where iOS
# times the shortcut out before a ~20 s build finishes (2026-10-06). The
# "briefing-prewarm" workflow (ops/workflows.json, 09:55) builds it first;
# any 早晨 within BRIEFING_CACHE_TTL reuses that reply instantly.
BRIEFING_CACHE_TTL = dt.timedelta(minutes=10)
_briefing_cache: "tuple[dt.datetime, str] | None" = None


def _morning_briefing() -> str:
    global _briefing_cache
    now = dt.datetime.now(NZ_TZ)
    if _briefing_cache and now - _briefing_cache[0] < BRIEFING_CACHE_TTL:
        return _briefing_cache[1]
    reply = _build_morning_briefing()
    if reply != "攞唔到簡報資料":
        _briefing_cache = (now, reply)
    return reply


PREMARKET_LEDGER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs", "premarket_alerts.jsonl")


def _briefing_premarket() -> str:
    # How the pre-market alerts scored overnight (ops/premarket_watch.py writes
    # the outcome lines at 22:30); silent when none resolved in the last 20 h.
    try:
        with open(PREMARKET_LEDGER, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return ""
    now = dt.datetime.now(dt.timezone.utc)
    alerts = {(r["ticker"], r["session"]): r for r in rows if r["type"] == "alert"}
    parts = []
    for o in rows:
        if o["type"] != "outcome" or now - dt.datetime.fromisoformat(o["at"]) > dt.timedelta(hours=20):
            continue
        a = alerts.get((o["ticker"], o["session"]))
        if a:
            word = lambda m: ("升" if m >= 0 else "跌") + f"{abs(m):.1f}%"
            parts.append(f"{o['ticker']}盤前{word(a['move'])}，收市{word(o['close_move'])}，"
                         + ("守住咗" if o["held"] else "回吐咗"))
    return "；".join(parts[:3])


def _briefing_health() -> str:
    return health.briefing_line(dt.datetime.now(NZ_TZ))


def _briefing_home() -> str:
    return home.briefing_line()


def _build_morning_briefing() -> str:
    # Compose existing sections; a failed source drops out instead of
    # killing the whole briefing.
    sections = []
    for fn in (_weather_today, _briefing_home, _briefing_agenda, _milk_drop_line, _briefing_premarket, _briefing_health, _news_headlines):
        try:
            part = fn()
            if isinstance(part, tuple):  # runners that also return history data
                part = part[0]
            if part:
                sections.append(part)
        except Exception as exc:
            log.error("briefing section %s failed: %s", fn.__name__, exc)
    if not sections:
        return "攞唔到簡報資料"
    return "早晨！" + "。".join(sections)


# Public web-chat entry point (gateway/public/chat.html -> /api/webchat,
# source == "web") can only ever reach this subset — no destructive,
# personal-calendar, or compute-heavy commands, and no LLM chat fallback
# (see route()/_execute below). WEB_LABELS backs the web-only bilingual
# LIST_COMMANDS listing.
WEB_COMMANDS = {
    "WEATHER_TODAY", "WEATHER_COMPARE", "FUEL_PRICES", "TIDE_TIMES", "BIN_DAY",
    "MILK_PRICES", "MORTGAGE_RATES", "EARTHQUAKES", "NEWS_HEADLINES",
    "JACKET_CHECK", "QUOTE_OF_DAY", "MOVIE_QUOTE", "LIST_COMMANDS",
}
# Still reachable via WEB_COMMANDS for Cantonese (source == "web", lang ==
# "yue"), but decline outright in English — see _quote_of_day/_movie_quote.
EN_UNAVAILABLE_COMMANDS = {"QUOTE_OF_DAY", "MOVIE_QUOTE"}
WEB_LABELS = {
    "WEATHER_TODAY": {"yue": "今日天氣", "en": "today's weather"},
    "WEATHER_COMPARE": {"yue": "同琴日比", "en": "compare with yesterday"},
    "FUEL_PRICES": {"yue": "油價", "en": "fuel prices"},
    "TIDE_TIMES": {"yue": "潮汐", "en": "tide times"},
    "BIN_DAY": {"yue": "幾時收垃圾", "en": "bin day"},
    "MILK_PRICES": {"yue": "牛奶價錢", "en": "milk prices"},
    "MORTGAGE_RATES": {"yue": "按揭利率", "en": "mortgage rates"},
    "EARTHQUAKES": {"yue": "地震", "en": "earthquakes"},
    "NEWS_HEADLINES": {"yue": "新聞", "en": "news headlines"},
    "JACKET_CHECK": {"yue": "帶唔帶遮", "en": "jacket/umbrella check"},
    "QUOTE_OF_DAY": {"yue": "今日金句", "en": "quote of the day"},
    "MOVIE_QUOTE": {"yue": "電影金句", "en": "movie quote"},
    "LIST_COMMANDS": {"yue": "有咩指令", "en": "list commands"},
}

# Today's calendar agenda. ops/calendar_sync.py fetches the secret Google iCal
# feed as the logged-in user every 15 min and writes this file (titles + times
# only); the command only ever reads it, so the ASR service never holds the
# feed URL. Personal data — deliberately not in WEB_COMMANDS.
CALENDAR_CACHE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "cache", "calendar.json")


def _agenda_items() -> "tuple[list[str], bool] | None":
    """Today's spoken agenda items and a staleness flag; None = not set up."""
    try:
        with open(CALENDAR_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        return None
    now = dt.datetime.now(NZ_TZ)
    stale = now - dt.datetime.fromisoformat(cache["fetched_at"]) > dt.timedelta(minutes=30)
    today = now.date().isoformat()
    items = []
    for ev in cache.get("events", []):
        if ev.get("all_day"):
            # ISO dates compare lexicographically; end date is exclusive.
            if ev["start"] <= today < ev["end"]:
                items.append(f"全日{ev['title']}")
        else:
            start = dt.datetime.fromisoformat(ev["start"]).astimezone(NZ_TZ)
            if start.date() == now.date():
                items.append(f"{_speak_time(f'{start.hour}:{start.minute:02d}')}{ev['title']}")
    return items, stale


def _schedule_today() -> "str | tuple[str, dict]":
    loaded = _agenda_items()
    if loaded is None:
        return "行程功能未接通"
    items, stale = loaded
    reply = f"今日有{len(items)}個安排：" + "，".join(items) if items else "今日冇行程安排"
    if stale:
        reply = "行程資料可能唔係最新。" + reply
    return reply, {"count": len(items), "items": items}


def _briefing_agenda() -> str:
    # Agenda line only when the sync is set up, fresh, and non-empty — a
    # briefing shouldn't carry "今日冇行程安排" or a staleness warning.
    loaded = _agenda_items()
    if not loaded:
        return ""
    items, stale = loaded
    if stale or not items:
        return ""
    return f"今日有{len(items)}個安排：" + "，".join(items)


COMMANDS = {
    "HOME_ALERTS": {
        "phrases": [
            "有冇警報", "有冇緊急警報", "緊急警報", "天氣警告", "有冇天氣警告", "有冇警告", "有没有警报", "emergency alerts", "weather warnings",
        ],
        "destructive": False,
        "no_bias": True,
        "run": home.alerts_reply,
    },
    "WATER_OUTAGE": {
        "phrases": [
            "有冇停水", "停水", "停水通知", "幾時停水", "有没有停水", "water outage", "is the water off",
        ],
        "destructive": False,
        "no_bias": True,
        "run": home.water_reply,
    },
    "MOTORWAY_CHECK": {
        "phrases": [
            "條橋有冇事", "有冇封路", "封路", "大橋有冇事", "公路消息", "条桥有没有事", "motorway check", "harbour bridge",
        ],
        "destructive": False,
        "no_bias": True,
        # English street names: the comma-between-English-words pause splits them.
        "pause_english": False,
        "run": home.road_reply,
        # Macros use this instead: nothing to say when the road is clear.
        "brief": home.road_brief,
    },
    "STADIUM_EVENTS": {
        "phrases": [
            "球場活動", "球場有咩活動", "有咩活動", "有冇球賽", "伊甸園球場", "球场活动", "有什么活动", "stadium events", "eden park",
        ],
        "destructive": False,
        "no_bias": True,
        # Event titles are English names: the comma pause would split them.
        "pause_english": False,
        "run": home.events_reply,
    },
    "HOME_WARNINGS": {
        "phrases": [
            "警告", "warnings", "warning", "早晨警告", "早晨warnings", "早晨warning", "morning warnings", "有冇warning", "有咩要留意",
            "今朝有咩要留意", "有咩警告",
        ],
        "destructive": False,
        "no_bias": True,
        "pause_english": False,
        "run": home.warnings_reply,
    },
    "SCHOOL_HOLIDAYS": {
        "phrases": [
            "幾時放假", "幾時放學校假", "學校假期", "幾時開學", "几时放假", "几时开学", "school holidays", "school terms",
        ],
        "destructive": False,
        "no_bias": True,
        "run": home.school_reply,
    },
    "SYSTEM_STATUS": {
        "phrases": [
            "系統狀態", "系统状态", "系統狀況", "系统状况",
            "檢查系統狀態", "检查系统状态", "健康檢查", "健康检查",
            "system status", "system health", "status", "health check",
        ],
        "destructive": False,
        "run": _system_status,
    },
    "LIST_COMMANDS": {
        "phrases": [
            "有咩指令", "有什麼指令", "有什么指令", "指令列表",
            "list commands", "what commands",
        ],
        "destructive": False,
        "run": _list_commands,
    },
    "WEATHER_TODAY": {
        "phrases": [
            "今日天氣", "今日天气", "今天天氣", "今天天气",
            "今日天氣如何", "今日天气如何", "今日天氣點樣", "天氣報告", "天气报告",
            "weather today", "today's weather", "weather report", "weather",
        ],
        "destructive": False,
        "run": _weather_today,
    },
    "WEATHER_COMPARE": {
        "phrases": [
            "同琴日比", "同尋日比", "今日同琴日比", "天氣比較", "比較天氣",
            "今日凍啲定熱啲",
            "compare weather", "compare with yesterday", "weather compare",
        ],
        "destructive": False,
        "run": _weather_compare,
    },
    "FUEL_PRICES": {
        "phrases": [
            "油價", "油价", "油價幾多", "今日油價", "汽油價錢", "汽油价钱",
            "邊度入油平", "入油", "fuel price", "fuel prices", "petrol price",
            "gas price",
            "有加",  # observed 2026-07-14: 油價 misheard on a short clip
            "又加", "今日又加", "癲有家家",  # observed 2026-11-09: 今日油價 misheard, fell through to chat
            "casaprice",  # observed 2026-07-14: "gas price" run together
            "油家",  # observed 2026-07-15: cantonese fine-tune's near-miss
            "油㗎",  # same clip on GPU int8_float16
        ],
        "destructive": False,
        "run": _fuel_prices,
    },
    "TIDE_TIMES": {
        "phrases": [
            "潮汐", "潮漲", "潮退", "幾時潮漲", "幾時潮退", "潮水", "潮汐時間",
            "潮漲潮退", "何時潮漲", "何時潮退",
            # observed 2026-07-15: Whisper mishearings of the 潮- phrases
            # (撤退 is a real word, but like 巴西 the command wins here)
            "超值", "超值時間", "何時朝退", "幾時朝章", "撤退", "潮推", "朝夕",
            "潮漬",  # GPU int8_float16 flavour of 潮汐 (CPU said 超值)
            "超積",  # observed 2026-07-15 post-switch: 潮汐 keeps mutating
            "潮涨", "潮汐时间", "潮涨潮退",  # simplified as Whisper mixes scripts
            "tide", "tides", "tide times", "high tide", "next tide",
        ],
        "destructive": False,
        "run": _tide_times,
    },
    "BIN_DAY": {
        "phrases": [
            "幾時收垃圾", "邊日收垃圾", "收垃圾", "倒垃圾", "垃圾日", "垃圾",
            "幾時倒垃圾", "rubbish day", "bin day", "rubbish collection",
            "when is rubbish day",
        ],
        "destructive": False,
        "run": _bin_day,
    },
    "MILK_PRICES": {
        "phrases": [
            "牛奶價錢", "牛奶价钱", "牛奶幾錢", "牛奶几钱", "邊度牛奶平",
            "比較牛奶", "比较牛奶", "奶價", "奶价", "牛奶",
            # ASR mishearing of 牛奶價錢 (service.log 2026-07-16)
            "牛奶加錢", "牛奶加钱",
            "milk price", "milk prices", "milk",
        ],
        "destructive": False,
        "run": _milk_prices,
    },
    "MORTGAGE_RATES": {
        "phrases": [
            "按揭利率", "按揭息率", "利率", "息率", "按揭", "供樓利率", "供楼利率",
            "房貸利率", "房贷利率", "利率幾多", "利率几多",
            "mortgage rates", "mortgage rate", "interest rates", "interest rate",
            "home loan rates",
        ],
        "destructive": False,
        "run": _mortgage_rates,
    },
    "EARTHQUAKES": {
        "phrases": [
            "地震", "有冇地震", "最近地震", "最近有冇地震", "地震消息",
            "earthquake", "earthquakes", "recent earthquakes", "any earthquakes",
        ],
        "destructive": False,
        # Locality keeps English place names ("Tokomaru Bay") — word-by-word
        # pauses would mangle them.
        "pause_english": False,
        "run": _earthquakes,
    },
    "NEWS_HEADLINES": {
        "phrases": [
            "新聞", "新闻", "今日新聞", "今日新闻", "有咩新聞", "新聞頭條",
            "news", "news headlines", "headlines", "what's the news",
        ],
        "destructive": False,
        # Full English headlines: word-by-word pauses would mangle them.
        "pause_english": False,
        "run": _news_headlines,
    },
    "JACKET_CHECK": {
        "phrases": [
            "帶唔帶遮", "使唔使帶遮", "使唔使带遮", "需唔需要帶遮", "帶遮", "帶褸",
            "出門檢查", "出门检查",
            "jacket check", "need a jacket", "need an umbrella", "umbrella check",
        ],
        "destructive": False,
        "run": _jacket_check,
    },
    "MORNING_BRIEFING": {
        "phrases": [
            "早晨", "早晨簡報", "今日簡報", "簡報", "早安",
            "good morning", "morning briefing", "briefing", "daily briefing",
        ],
        "destructive": False,
        # Includes the news section's full English names.
        "pause_english": False,
        "run": _morning_briefing,
    },
    "QUOTE_OF_DAY": {
        "phrases": [
            "今日金句", "每日金句", "金句", "星爺金句", "講句金句",
            "quote of the day", "quote",
        ],
        "destructive": False,
        "run": _quote_of_day,
    },
    "MOVIE_QUOTE": {
        "phrases": [
            "電影金句", "戲入面嗰句", "電影對白", "港產片金句", "講句戲入面嘅嘢",
            "movie quote", "film quote",
        ],
        "destructive": False,
        "run": _movie_quote,
    },
    "SCHEDULE_TODAY": {
        "phrases": [
            "今日行程", "行程", "今日有咩安排", "有咩安排", "今日有乜安排",
            "今日日程", "日程", "今日有咩會", "今日開唔開會",
            "今日有什麼安排", "今日有什么安排", "今日安排",
            "schedule", "today's schedule", "my schedule", "agenda",
            "what's on today", "calendar",
        ],
        "destructive": False,
        "run": _schedule_today,
    },
    "CREATE_REMINDER": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["提我", "提醒我", "remind me"],
        "destructive": False,
        "run": lambda: "講提我加埋內容同時間，例如提我聽日朝早九點買牛奶",
    },
    "GENERATE_IMAGE": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        # Slack-only: the reply channel must be able to show an image.
        "phrases": ["畫", "draw", "image"],
        "destructive": False,
        "run": lambda: "喺Slack度講畫加埋內容，例如：畫 一隻太空貓",
    },
    "STOCK_ANALYSIS": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["分析股票", "股票分析", "analyze stock", "stock analysis"],
        "destructive": False,
        "run": lambda: "講分析股票加埋代號，例如：分析股票 AAPL",
    },
    "POLYMARKET_ODDS": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["預測市場", "预测市场", "polymarket"],
        "destructive": False,
        "run": lambda: "講預測市場加埋題目，例如：預測市場 聯儲局減息",
    },
    "PINE_INDICATOR": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        # Slack/text-only: draft code, not verified against TradingView.
        "phrases": ["pine indicator", "pine script"],
        "destructive": False,
        "run": lambda: "Say pine indicator: then describe the logic, e.g. pine indicator: 20/50 SMA crossover with alert",
    },
    "PINE_STRATEGY": {
        # Matched by prefix in route(), not exact phrase — listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["pine strategy", "pine backtest"],
        "destructive": False,
        "run": lambda: "Say pine strategy: then describe the logic, e.g. pine strategy: 20/50 SMA crossover",
    },
    "RECALL": {
        # Matched by prefix in route() via recall.PREFIXES -- listed here so it
        # appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["記唔記得", "搵返", "recall"],
        "destructive": False,
        "run": lambda: "講記唔記得加埋想搵嘅嘢，例如：記唔記得上次幾時提我針灸",
    },
    "WEB_SEARCH": {
        # Matched by prefix in route() via websearch.PREFIXES -- a listing stub like RECALL.
        "phrases": ["上網搵", "上網查", "web search"],
        "destructive": False,
        "no_bias": True,
        "run": lambda: "講上網搵加埋想知嘅嘢，例如：上網搵奧克蘭有咩新餐廳",
    },
    "FAST_START": {
        # Matched in route() via health.handle(), not exact phrase -- listed
        # here so it appears in LIST_COMMANDS, the home page, and the Whisper prompt.
        "phrases": ["開始食", "我十二點半開始食", "start eating"],
        "destructive": False,
        "run": lambda: "講開始食加埋時間，例如：十二點半開始食",
    },
    "FAST_STOP": {
        "phrases": ["食完", "食完喇", "stop eating"],
        "destructive": False,
        "run": lambda: "講食完，或者加埋時間，例如：八點半食完",
    },
    "FAST_STATUS": {
        "phrases": ["斷食狀態", "仲有幾耐", "fasting status"],
        "destructive": False,
        "run": lambda: health.fast_status(dt.datetime.now(NZ_TZ)),
    },
    "LOG_WEIGHT": {
        "phrases": ["體重", "weight"],
        "destructive": False,
        "run": lambda: "講體重加埋數字，例如：體重88.5",
    },
    "LOG_WORKOUT": {
        "phrases": ["做完運動", "運動完", "workout done"],
        "destructive": False,
        "run": lambda: "做完運動就講：做完運動",
    },
    "RESTART_ASR": {
        "phrases": [
            "重啟語音系統", "重启语音系统", "重新啟動語音系統", "重新启动语音系统",
            "重啟语音系统",  # observed 2026-07-13: Whisper mixes scripts
            # observed 2026-07-14: user naturally says 重置/系統重置/重啟系統
            "重置語音系統", "重置语音系统", "系統重置", "系统重置",
            "重啟系統", "重启系统", "重启系統",  # last: mixed-script as Whisper emits it
            "restart voice system", "restart voice os",
            # observed 2026-11-09: 重啟 said after 系統, which fell through to chat;
            # the last two are Whisper's mishearings of 語音系統重啟 / 系統重啟
            "語音系統重啟", "语音系统重启", "系統重啟", "系统重启",
            "語音系統重解", "系統蟲計",
        ],
        "destructive": False,
        "run": _restart_service,
    },
}

CONFIRM_PHRASES = {"確認", "确认", "confirm", "yes"}
CANCEL_PHRASES = {"取消", "cancel"}

# Single-user system: one pending confirmation at a time.
_pending = {"command": None, "expires": 0.0}

# Whisper homophone repairs, applied to the transcript before routing. The
# raw text is what gets logged and stored, so what was actually heard stays
# visible; only the routed copy is corrected. Keys must be non-words —
# 針就/針九 sound the same but also appear inside legitimate sentences
# (打針就好). 2026-08-27: 針灸 came back as 針舊, and the reminder extractor,
# given a meaningless title, parroted a few-shot example instead.
_HOMOPHONES = {"針舊": "針灸", "針炙": "針灸"}
_HOMOPHONE_RE = re.compile("|".join(_HOMOPHONES))


def _fix_homophones(text: str) -> str:
    fixed = _HOMOPHONE_RE.sub(lambda m: _HOMOPHONES[m.group()], text)
    if fixed != text:
        log.info("homophone fix: %r -> %r", text, fixed)
    return fixed


def _normalize(text: str) -> str:
    # Keep word chars and CJK; drop spaces and the punctuation Whisper appends.
    return re.sub(r"[^\w一-鿿]+", "", text.lower())


# Voice macros: owner-edited ops/macros.json chains several existing
# allowlisted commands into one combined reply under a new trigger phrase
# (e.g. "focus mode" -> weather + fuel prices). Same trust model as
# ops/workflows.json (committed, no secrets, no LLM involvement) rather
# than a dynamic plugin system -- macros can only reference commands that
# already exist in COMMANDS, never define new behaviour.
_MACROS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ops", "macros.json")
# Real dispatch for these 5 is intercepted by regex before the COMMANDS loop
# (see route()); their registered "run" is just a usage-hint lambda, so
# chaining them would silently produce a nonsense reply, not an error.
_MACRO_STUB_IDS = {"CREATE_REMINDER", "RECALL", "WEB_SEARCH", "FAST_START", "FAST_STOP", "LOG_WEIGHT", "LOG_WORKOUT", "GENERATE_IMAGE", "STOCK_ANALYSIS", "POLYMARKET_ODDS", "PINE_INDICATOR", "PINE_STRATEGY"}
# Not "destructive" but its run() schedules os._exit(0) via a 2s timer and
# returns immediately, assuming "reply first, then exit" is atomic -- chained
# with slower steps after it, the process can exit mid-macro.
_MACRO_DENY_IDS = _MACRO_STUB_IDS | {"RESTART_ASR"}

MACRO_DESCRIPTIONS: dict = {}


def _make_macro_runner(command_ids: "list[str]"):
    # Mirrors _morning_briefing: per-step try/except so one failing section
    # doesn't kill the whole macro, "。"-joined like every other multi-part
    # Cantonese reply.
    def _run() -> str:
        sections = []
        for cid in command_ids:
            try:
                out = COMMANDS[cid].get("brief", COMMANDS[cid]["run"])()
                reply = out[0] if isinstance(out, tuple) else out
                if reply:
                    sections.append(reply)
            except Exception as exc:
                log.error("macro step %s failed: %s", cid, exc)
        return "。".join(sections) if sections else "冇嘢返到嚟"
    return _run


def _load_macros() -> None:
    try:
        with open(_MACROS_PATH, encoding="utf-8") as f:
            macros = json.load(f).get("macros", [])
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        log.error("ops/macros.json: failed to load, skipping all macros: %s", exc)
        return

    for macro in macros:
        macro_id = macro.get("id")
        phrases = macro.get("phrases") or []
        command_ids = macro.get("commands") or []
        if not macro_id or not phrases or not command_ids:
            log.error("macro %r: skipped, missing id/phrases/commands", macro_id)
            continue

        bad = [
            cid for cid in command_ids
            if cid not in COMMANDS
            or COMMANDS[cid]["destructive"]
            or cid in _MACRO_DENY_IDS
            or cid.startswith("MACRO_")
        ]
        if bad:
            log.error("macro %s: skipped, ineligible commands %r", macro_id, bad)
            continue

        existing_phrases = {
            _normalize(p) for spec in COMMANDS.values() for p in spec["phrases"]
        }
        normalized = [_normalize(p) for p in phrases]
        if any(n in existing_phrases for n in normalized):
            log.error("macro %s: skipped, phrase collides with an existing command/macro", macro_id)
            continue

        command_id = "MACRO_" + macro_id.upper().replace("-", "_")
        COMMANDS[command_id] = {
            "phrases": phrases,
            "destructive": False,
            "pause_english": all(COMMANDS[cid].get("pause_english", True) for cid in command_ids),
            "run": _make_macro_runner(command_ids),
        }
        if macro.get("description"):
            MACRO_DESCRIPTIONS[command_id] = macro["description"]
        log.info("macro %s registered: %r -> %r", command_id, phrases, command_ids)


_load_macros()


# Chat replies from before the plain-assistant / qwen3:8b switch are not replayed:
# the Stephen Chow persona ones made it imitate the persona, and gemma3:4b's wrong
# facts (Japan "14万") were copied back by qwen3 (2026-11-09). Safe to delete once
# the 2 h replay window (max_age_s) has passed this moment.
_CHAT_HISTORY_FLOOR = dt.datetime.fromisoformat("2026-11-09T11:02:00+13:00")
_CHAT_GIVEUP = re.compile("唔知|唔識|唔記得|對唔住|抱歉|唔好意思|唔好再問")


def _recent_chat_turns(max_turns: int = 8, max_age_s: int = 7200) -> list:
    # Short-term conversation memory: replay the last few chat exchanges so
    # follow-ups make sense. All channels share one thread (single-user
    # system); command entries are excluded — chat stays reply-only either
    # way. Capped at 8 turns / 2 h to bound prompt-eval latency.
    # Best-effort: any read failure just means a memoryless reply.
    turns = []
    try:
        with open(HISTORY_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            tail = f.read().decode("utf-8", "replace").splitlines()
        cutoff = dt.datetime.now(NZ_TZ) - dt.timedelta(seconds=max_age_s)
        for line in tail:  # a partial first line after the seek fails json.loads and is skipped
            try:
                entry = json.loads(line)
                if entry.get("status") != "chat" or not entry.get("reply"):
                    continue
                ts = dt.datetime.fromisoformat(entry["ts"])
                if ts < cutoff or ts < _CHAT_HISTORY_FLOOR:
                    continue
                # A 4B model copies its own earlier replies: one "唔知" in the
                # replay made it answer 唔知 to everything after it (2026-11-09).
                if _CHAT_GIVEUP.search(entry["reply"]):
                    continue
            except (ValueError, KeyError, TypeError):
                continue
            turns.append((entry["text"], entry["reply"]))
    except OSError:
        return []
    messages = []
    for user_text, reply in turns[-max_turns:]:
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": reply})
    return messages


# Cloudflare Workers AI answers chat first: a 4-8B local model gave wrong facts
# (Japan 37M, Singapore 580k; 2026-11-09) where Llama 3.3 70B did not. SECURITY.md
# records the owner's decision (2026-11-09) that chat turns may go there; the
# local model is the fallback. Same ledger as the stock jobs so the free tier's
# 10,000 neurons/day stays one count; chat stops at CHAT_NEURON_CEILING so it
# can't starve the report jobs (~3,300/day).
WORKERS_AI_CHAT_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
WORKERS_AI_LEDGER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "workers_ai_usage.jsonl")
CHAT_NEURON_CEILING = 8500


def _utc_day() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _workers_ai_neurons_today() -> float:
    day, total = _utc_day(), 0.0
    try:
        with open(WORKERS_AI_LEDGER, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("day") == day:
                    total += row.get("neurons", 0)
    except OSError:
        pass
    return total


def _workers_ai_chat(messages: list, job: str = "voice_chat", max_tokens: int = OLLAMA_CHAT_MAX_TOKENS) -> "tuple[str, bool]":
    """(reply, truncated) from Workers AI; raises on any failure so the caller falls back."""
    env = {}
    # Only the two Workers AI keys are read: the same .env holds the calendar feed
    # URL and the Discord webhook, which this service must not pick up.
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() in ("CF_ACCOUNT_ID", "CF_AI_TOKEN"):
                env[key.strip()] = value.strip().strip('"')
    if len(env) < 2:
        raise RuntimeError("CF_ACCOUNT_ID / CF_AI_TOKEN not set in .env")
    if _workers_ai_neurons_today() >= CHAT_NEURON_CEILING:
        raise RuntimeError("Workers AI daily neuron budget nearly spent")
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{env['CF_ACCOUNT_ID']}/ai/v1/chat/completions",
        data=json.dumps({"model": WORKERS_AI_CHAT_MODEL, "messages": messages,
                         "max_tokens": max_tokens}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {env['CF_AI_TOKEN']}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read())
    neurons = (body.get("usage") or {}).get("neurons")
    if neurons is not None:
        try:
            with open(WORKERS_AI_LEDGER, "a", encoding="utf-8") as f:
                f.write(json.dumps({"day": _utc_day(), "neurons": round(float(neurons), 2),
                                    "job": job}) + "\n")
        except OSError as exc:
            log.warning("could not record Workers AI usage: %s", exc)
    choice = body["choices"][0]
    reply = (choice["message"].get("content") or "").strip()
    if not reply:
        raise RuntimeError("Workers AI returned an empty reply")
    return reply, choice.get("finish_reason") == "length"


def _ollama_fallback(text: str) -> dict:
    # Chat mode for phrases that match no command. Reply-only: the LLM's
    # output is spoken back, never routed into COMMANDS.
    history = _recent_chat_turns()
    now = dt.datetime.now(NZ_TZ)
    messages = [
        # The date is the only per-call addition: without it "黑色星期五係幾時"
        # and similar get a rule instead of a date (2026-11-09).
        {"role": "system", "content": OLLAMA_SYSTEM_PROMPT
            + f"今日係紐西蘭時間{now.year}年{now.month}月{now.day}日星期{'一二三四五六日'[now.weekday()]}。"},
        *history,
        {"role": "user", "content": text},
    ]
    model = "workers-ai"
    reply = None
    try:
        reply, truncated = _workers_ai_chat(messages)
    except Exception as exc:
        log.warning("Workers AI chat failed (%s) -- falling back to local %s", exc, OLLAMA_CHAT_MODEL)
        model = OLLAMA_CHAT_MODEL
    if reply is None:
        payload = json.dumps({
            "model": OLLAMA_CHAT_MODEL,
            "messages": messages,
            "stream": False,
            "think": False,  # qwen3 would spend the whole token cap on hidden reasoning
            "keep_alive": "24h",
            "options": {"num_predict": OLLAMA_CHAT_MAX_TOKENS},
        }).encode()
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=OLLAMA_CHAT_TIMEOUT) as resp:
                body = json.loads(resp.read())
            reply = body.get("message", {}).get("content", "")
            truncated = body.get("done_reason") == "length"
        except Exception as exc:
            log.error("ollama fallback failed: %s", exc)
            return {"command": None, "status": "chat_error", "reply": "chat engine unavailable"}
    # Thinking models (qwen3, deepseek-r1) wrap reasoning in <think> tags.
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip()
    # The cap stops mid-word, which TTS then reads out as a sentence that just
    # dies. Fall back to the last finished sentence; if not even one finished,
    # keep what there is rather than saying nothing.
    if truncated:
        # Greedy to the *last* terminator, keeping any closer that follows it so
        # a reply ending 「…！」 doesn't lose its bracket.
        m = re.search(r"^.*[。！？!?…][」』）)\"']*", reply, re.S)
        if m:
            reply = m.group(0)
    # gemma3:4b still emits parenthetical asides despite the prompt's ban; TTS
    # would read them aloud, so strip them code-side (same approach as _snap_weekday).
    reply = re.sub(r"[（(][^）)]*[）)]", "", reply)
    reply = re.sub(r"[ \t]{2,}", " ", reply).strip()
    # The prompt asks for at most three sentences; Llama 3.3 adds filler after them.
    reply = "".join(re.findall(r".+?[。！？!?…]+[」』）)\"']*|.+$", reply, re.S)[:3]).strip()
    # With conversation memory the model parrots whole riffs from its own
    # past replies verbatim every turn (the 阿華田 bit hit 100% of replies).
    # Drop sentences that verbatim-repeat a long sentence from an injected
    # past reply; short catchphrases (咩呀、搞錯呀) stay — they're the persona.
    seen = set()
    for msg in history:
        if msg["role"] == "assistant":
            for s in re.split(r"(?<=[。！？!?…])", msg["content"]):
                if len(_normalize(s)) >= 15:
                    seen.add(_normalize(s))
    if seen:
        kept = [
            s for s in re.split(r"(?<=[。！？!?…])", reply)
            if len(_normalize(s)) < 15 or _normalize(s) not in seen
        ]
        if any(_normalize(s) for s in kept):
            reply = "".join(kept).strip()
    if not reply:
        return {"command": None, "status": "chat_error", "reply": "chat engine returned nothing"}
    log.info("chat reply (%s): %r", model, reply)
    return {"command": None, "status": "chat", "reply": _localize_places(reply)}


HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "history.jsonl")

RECALL_SYSTEM_PROMPT = """\
你係主人嘅記憶助手。主人想搵返以前同語音系統講過嘅嘢，下面係搜尋到嘅紀錄，每行開頭係日期時間。
用兩至三句自然嘅廣東話口語總結紀錄入面同主人問題有關嘅內容，一定要講出日期。「主人講」先係主人講過嘅嘢，「系統回覆」係系統講嘅，唔好當成主人講過。
只可以用紀錄入面嘅資料，唔好作。紀錄真係完全同問題無關先講「搵唔到有關嘅紀錄」。唔好用括號，唔好用列點。"""
# The first wording ("答唔到就講搵唔到") made gemma3:4b refuse even a direct hit;
# naming the extracted topic and date range in the question fixed it (2026-10-12).


def _recall(text: str) -> dict:
    # 記唔記得…: deterministic retrieval in recall.py, then local Ollama phrases
    # the answer from the hits. Reply-only, like the chat fallback. Logged as
    # command=None / status "recall" on purpose: the reply can quote chat
    # turns, so it must stay out of the Notion mirror (commands only) and age
    # out with chat under the 30-day prune -- both key on command == null.
    terms, start, end = recall.parse_query(text, dt.datetime.now(NZ_TZ))
    if not terms and not start:
        # Bare "記唔記得？" has nothing to search for; say so instead of 搵唔到.
        return {"command": None, "status": "recall", "reply": "你想我記返乜嘢？講個題目或者日子都得"}
    hits = recall.search(recall.load_entries(HISTORY_PATH), terms, start, end)
    log.info("recall %r: terms=%r range=%s..%s hits=%d", text, terms, start, end, len(hits))
    if not hits:
        return {"command": None, "status": "recall", "reply": "搵唔到有關嘅紀錄"}
    payload = json.dumps({
        "model": OLLAMA_CHAT_MODEL,
        "messages": [
            {"role": "system", "content": RECALL_SYSTEM_PROMPT},
            {"role": "user", "content": f"紀錄：\n{recall.context_lines(hits)}\n\n主人問：{text}"
                                        f"（搵：{terms or '所有嘢'}{f'，日子：{start}至{end}' if start else ''}）"},
        ],
        "stream": False,
        "think": False,  # qwen3 would spend the whole token cap on hidden reasoning
        "keep_alive": "24h",
        "options": {"num_predict": OLLAMA_CHAT_MAX_TOKENS},
    }).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=OLLAMA_CHAT_TIMEOUT) as resp:
            reply = json.loads(resp.read()).get("message", {}).get("content", "")
    except Exception as exc:
        log.error("recall ollama failed: %s", exc)
        return {"command": None, "status": "chat_error", "reply": "記憶搜尋暫時用唔到"}
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)
    reply = re.sub(r"[（(][^）)]*[）)]", "", reply).strip()
    return {"command": None, "status": "recall",
            "reply": _pause_before_chinese(_localize_places(reply or "搵唔到有關嘅紀錄"))}


def _web_search(text: str) -> dict:
    # 上網搵…: Tavily finds pages, the chat model phrases a reply from them.
    # Reply-only like the chat fallback: web text is untrusted and never routed
    # into COMMANDS. command=None / status "search" keeps it out of the Notion
    # mirror, and out of the chat replay so page text can't steer later turns.
    query = websearch.extract_query(text)
    if not query:
        return {"command": None, "status": "search", "reply": "你想上網搵乜嘢？"}
    key = websearch.load_key()
    if not key:
        return {"command": None, "status": "search", "reply": "上網搜尋未設定好，要先加搜尋服務嘅密碼匙"}
    try:
        results = websearch.search(query, key)
    except websearch.QuotaError:
        return {"command": None, "status": "search", "reply": "上網搜尋今個月嘅用量用晒，或者太密，遲啲再試"}
    except Exception as exc:
        log.error("web search failed: %s", exc)
        return {"command": None, "status": "search", "reply": "而家上唔到網搵嘢，遲啲再試"}
    if not results:
        return {"command": None, "status": "search", "reply": "上網搵唔到有關嘅資料"}
    messages = websearch.messages(query, results, dt.datetime.now(NZ_TZ))
    try:
        reply, _ = _workers_ai_chat(messages, job="web_search")
    except Exception as exc:
        log.warning("Workers AI search summary failed (%s) -- using local %s", exc, OLLAMA_CHAT_MODEL)
        payload = json.dumps({"model": OLLAMA_CHAT_MODEL, "messages": messages, "stream": False, "think": False,
                              "keep_alive": "24h", "options": {"num_predict": OLLAMA_CHAT_MAX_TOKENS}}).encode()
        req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=OLLAMA_CHAT_TIMEOUT) as resp:
                reply = json.loads(resp.read()).get("message", {}).get("content", "")
        except Exception as exc2:
            log.error("web search summary failed: %s", exc2)
            return {"command": None, "status": "search", "reply": "搵到資料，但係整理唔到，遲啲再試"}
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)
    reply = re.sub(r"[（(][^）)]*[）)]", "", reply)
    reply = "".join(re.findall(r".+?[。！？!?…]+[」』）)\"']*|.+$", reply, re.S)[:3]).strip()
    if websearch.unsafe(reply):
        log.warning("web search reply withheld: %r", reply)
        return {"command": None, "status": "search", "reply": "搵到嘅資料有可疑內容，我唔讀出嚟"}
    return {"command": None, "status": "search",
            "reply": _pause_before_chinese(_localize_places(reply or "上網搵唔到有關嘅資料")),
            "data": {"query": query, "sources": websearch.source_names(results)}}


def record_history(text: str, outcome: dict, source: str = "voice") -> None:
    # Local source of truth for conversation history (chat included);
    # ops/notion_sync.py mirrors command entries to Notion. Best-effort:
    # a history write failure must never break the spoken reply.
    entry = {
        "ts": dt.datetime.now(NZ_TZ).isoformat(timespec="seconds"),
        "text": text,
        "source": source,
        "command": outcome.get("command"),
        "status": outcome.get("status"),
        "reply": outcome.get("reply"),
    }
    if outcome.get("data") is not None:
        data = outcome["data"]
        if "image_b64" in data:
            # History (and its Notion mirror) records that an image was made,
            # never the blob itself.
            data = {**data, "image_b64": f"<{len(data['image_b64'])} base64 chars>"}
        entry["data"] = data
    try:
        os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
        with open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.error("history write failed: %s", exc)


# Curated English/Māori -> Traditional Chinese names for NZ places
# (asr/nz_places.json, user-provided 2026-07-15). Applied to every spoken
# reply: well-known places sound natural in Cantonese, and the news
# translation guard can keep unknown names safely English.
_PLACES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nz_places.json")


def _load_place_map() -> dict[str, str]:
    with open(_PLACES_PATH, encoding="utf-8") as f:
        groups = json.load(f)
    mapping = {}
    # Cities last: a bare duplicate name (Gisborne, Nelson) speaks the city.
    for group in ("supermarkets", "local", "islands", "landmarks", "regions", "cities"):
        for row in groups[group]:
            for name in (row["english"], *row.get("maori", "").split(" / ")):
                if name.strip():
                    mapping[name.strip()] = row["zh_tw"]
    return mapping


_PLACE_MAP = _load_place_map()
# Longest name first so "Palmerston North" beats shorter overlaps; letter
# guards (not \b — CJK counts as \w) so "Auckland潮汐" matches but the "New"
# in "New World" can never become 紐西蘭.
_PLACE_RE = re.compile(
    "(?<![A-Za-z])(?:"
    + "|".join(re.escape(n) for n in sorted(_PLACE_MAP, key=len, reverse=True))
    + ")(?![A-Za-z])"
)


def _localize_places(text: str) -> str:
    text = _PLACE_RE.sub(lambda m: _PLACE_MAP[m.group()], text)
    # Adjacent replacements leave the English word gap behind ("奧克蘭 市中心").
    return re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", text)


# A "roman word" for pausing purposes: English plus the accented Latin that
# Māori place names use, so Taupō and Whakatāne are broken the same way
# Southland is -- the macron letters aren't in A-Za-z, so leaving them out
# silently exempted exactly the names that need the pause most.
_ROMAN = "A-Za-z'À-ɏ"


def _pause_english(text: str) -> str:
    # iOS TTS reading a Chinese sentence runs adjacent roman words together;
    # a Chinese comma between them forces a clear pause. Splitting *between*
    # words is what mangles a multi-word place name, so the commands that
    # carry them (news, quakes, briefing) opt out via pause_english=False.
    return re.sub(rf"(?<=[{_ROMAN}])[ ](?=[{_ROMAN}])", "，", text)


def _pause_before_chinese(text: str) -> str:
    # TTS also runs a roman word straight into the Chinese that follows it --
    # "Facebook頁", "Lyttelton Port事發" come out slurred. Unlike the rule
    # above, this never splits a name, so it applies to every spoken reply,
    # including the pause_english=False ones that exist to protect names.
    # Any existing separator already supplies the break, so only a bare
    # roman-to-Chinese boundary is touched.
    return re.sub(rf"(?<=[{_ROMAN}])[ ]*(?=[一-鿿])", "，", text)


# The public web chat is the only unauthenticated channel, and the only one
# whose volume isn't bounded by a human speaking. The gateway's 10/min per-IP
# limit is per-instance and per-IP, so it bounds neither a spread-out burst
# nor a proxy pool; cap concurrent public work here instead, where every
# channel converges. Non-blocking on purpose: a visitor is told to retry
# rather than holding a 240 s gateway function open, and voice/Slack never
# queue behind public traffic on the one GPU.
WEB_CONCURRENCY = 2
_web_slots = threading.BoundedSemaphore(WEB_CONCURRENCY)


def _execute(command_id: str, source: str = "voice", lang: str = "yue") -> dict:
    if source == "web" and not _web_slots.acquire(blocking=False):
        log.info("web slot busy, declined %s", command_id)
        # command=None keeps a throttled public request out of Notion
        # (ops/notion_sync.py mirrors any entry with a command) — otherwise a
        # flood would spam the database the limit exists to protect.
        return {
            "command": None, "status": "busy",
            "reply": ("而家好忙，等陣再試" if lang != "en"
                      else "Busy right now — try again in a moment."),
        }
    try:
        if source == "web" and command_id in WEB_COMMANDS:
            out = COMMANDS[command_id]["run"](lang=lang)
        else:
            out = COMMANDS[command_id]["run"]()
        # Runners may return (reply, data): data is structured history for
        # later comparisons (e.g. today vs yesterday), never spoken.
        reply, data = out if isinstance(out, tuple) else (out, None)
        # pause_english/_localize_places are Cantonese-TTS text massaging;
        # they'd visibly mangle an English web reply meant to be read.
        if not (source == "web" and lang == "en"):
            reply = _localize_places(reply)
            if COMMANDS[command_id].get("pause_english", True):
                reply = _pause_english(reply)
            reply = _pause_before_chinese(reply)
        log.info("command %s reply: %r", command_id, reply)
        result = {"command": command_id, "status": "executed", "reply": reply}
        if data is not None:
            result["data"] = data
        return result
    except Exception as exc:
        log.error("command %s failed: %s", command_id, exc)
        return {"command": command_id, "status": "error", "reply": "command failed"}
    finally:
        if source == "web":
            _web_slots.release()


BUS_PHRASES = {"巴士", "巴士幾時", "幾時有巴士", "巴士幾時到", "巴士時間", "巴士时间", "巴士班次",
               "bus", "bustimes", "bustime", "whenisthebus", "nextbus"}


def route(text: str, source: str = "voice", lang: str = "yue") -> dict:
    text = _fix_homophones(text)
    phrase = _normalize(text)
    if not phrase:
        return {"command": None, "status": "no_match", "reply": "nothing heard"}

    # Confirm/cancel and the pending-destructive-command they act on are
    # shared global state across every channel. A public web visitor must
    # never be able to confirm a destructive command another channel armed
    # seconds earlier, so source == "web" skips this branch entirely — it
    # can't reach a destructive command in the first place (see below).
    if source != "web":
        if phrase in CONFIRM_PHRASES:
            pending = _pending["command"]
            if pending and time.time() < _pending["expires"]:
                _pending["command"] = None
                return _execute(pending, source, lang)
            return {"command": None, "status": "no_match", "reply": "nothing to confirm"}

        if phrase in CANCEL_PHRASES:
            _pending["command"] = None
            return {"command": None, "status": "cancelled", "reply": "cancelled"}

    if source != "web" and phrase.startswith(REMINDER_PREFIXES):
        return _create_reminder(text)

    if source != "web" and phrase.startswith(recall.PREFIXES):
        return _recall(text)

    if source != "web" and phrase.startswith(websearch.PREFIXES):
        return _web_search(text)

    # Fasting / weight / workout log: deterministic regex parsing in
    # health.py (no LLM), personal, so never reachable from the public web.
    if source != "web":
        try:
            health_out = health.handle(text)
        except Exception as exc:
            log.error("health command failed for %r: %s", text, exc)
            health_out = {"command": "LOG_WEIGHT" if "重" in text else "FAST_START",
                          "status": "error", "reply": "記錄唔到，再試一次"}
        if health_out:
            return health_out

    if source != "web" and phrase.startswith(STOCK_PREFIXES):
        return _stock_analysis(text)

    if source != "web" and phrase.startswith(POLYMARKET_PREFIXES):
        return _polymarket_odds(text)

    pine_indicator_match = _PINE_INDICATOR_RE.match(text)
    if pine_indicator_match:
        return _pine_indicator(pine_indicator_match.group(1).strip(), source, lang)

    pine_strategy_match = _PINE_STRATEGY_RE.match(text)
    if pine_strategy_match:
        return _pine_strategy(pine_strategy_match.group(1).strip(), source, lang)

    image_match = _IMAGE_RE.match(text)
    if image_match:
        return _generate_image(image_match.group(1).strip(), source, lang)

    for command_id, spec in COMMANDS.items():
        if source == "web" and command_id not in WEB_COMMANDS:
            continue
        if phrase in (_normalize(p) for p in spec["phrases"]):
            if spec["destructive"]:
                _pending["command"] = command_id
                _pending["expires"] = time.time() + CONFIRM_TTL_SECONDS
                return {
                    "command": command_id,
                    "status": "needs_confirmation",
                    "reply": f"say 確認 to run {command_id}",
                }
            return _execute(command_id, source, lang)

    if source == "web":
        reply = ("唔明呀，試下問吓天氣、油價、帶唔帶遮，或者打「有咩指令」睇晒可以問咩" if lang != "en"
                  else "Sorry, I didn't understand that. Try asking about weather or fuel prices, "
                       "or type 'list commands' to see what I can answer.")
        return {"command": None, "status": "no_match", "reply": reply}

    # Bus times were removed 2026-12-28 (Auckland Transport now needs a key); the
    # chat model would otherwise offer to look up routes it can't.
    if phrase in BUS_PHRASES:
        return {"command": None, "status": "no_match", "reply": "巴士時間已經取消咗，請用AT Mobile睇"}

    return _ollama_fallback(text)
