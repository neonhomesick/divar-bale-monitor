"""Divar list-only monitor: list search API -> SQLite -> Bale alerts. Never calls the detail API."""
import json, logging, os, re, sqlite3, sys, threading, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

if os.path.exists(".env"):
    try:
        with open(".env", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _v = _v.split(" #", 1)[0].split("\t#", 1)[0].strip().strip("'\"")
                    os.environ.setdefault(_k.strip(), _v)
    except Exception:
        pass

E = os.environ.get
TOKEN, CHAT = E("BALE_TOKEN", ""), E("BALE_CHAT_ID", "")
DB_PATH = E("DB_PATH", "data/divar.db")
INTERVAL = int(E("POLL_INTERVAL", "60"))      # seconds between cycles
DELAY = float(E("REQUEST_DELAY", "1.0"))      # seconds between Divar requests (be polite)
MAX_PAGES = int(E("LIST_MAX_PAGES", "30"))
MISS_LIMIT = int(E("MISS_LIMIT", "5"))        # consecutive full cycles an ad may be absent before "deleted"
SEND_ALERT = E("SEND_ALERT", "1") == "1"      # 0 = shadow mode: never message Bale
BOT = E("BOT", "1") == "1"                    # 0 = don't long-poll Bale buttons (shadow mode)
HEARTBEAT = E("HEARTBEAT", "/tmp/ok")

def _parse_cities(raw: str | None) -> dict[str, str]:
    if not raw:
        return {"mashhad": "3", "quchan": "1777", "shandiz": "1775", "shirvan": "795", "torghabeh": "1774"}
    cities = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            name, cid = part.split(":", 1)
            cities[name.strip()] = cid.strip()
        else:
            cities[part] = part
    return cities


def _parse_list(raw: str | None, default: list[str]) -> list[str]:
    if not raw:
        return default
    items = [x.strip() for x in raw.split(",") if x.strip()]
    return items if items else default


CITIES = _parse_cities(E("CITIES"))
MODELS = _parse_list(E("MODELS"), ["Pride"])
SEARCH_COLORS = _parse_list(E("SEARCH_COLORS"), ["سفید", "نقره‌ای", "خاکستری", "نوک‌مدادی"])
PRICE_MIN = E("PRICE_MIN", "480000000")
PRICE_MAX = E("PRICE_MAX", "600000000")
YEAR_MIN = E("YEAR_MIN", "1385")
YEAR_MAX = E("YEAR_MAX", "1395")
USAGE_MAX = E("USAGE_MAX", "350000")
CHASSIS_STATUS = E("CHASSIS_STATUS", "both-healthy")
LIST_URL = "https://api.divar.ir/v8/postlist/w/search"
STATUSES = ("not_decided", "black_list", "watch_list")
ICON = {"not_decided": "❔", "black_list": "🚫", "watch_list": "⭐"}
LIST_TRACKED = ("price", "title", "mileage", "image_count")   # watch_list compares these; others: price only
log = logging.getLogger("divar")

# ---------------------------------------------------------------- detail API (description + spec/score rows)
# Fetched once per *new* token, informational only: detail columns are never compared, so a detail request can
# never queue a change alert (the watch_list diff stays list-card-only, and the row is never re-read).
DETAIL_URL = "https://api.divar.ir/v8/posts-v2/web/{}"
DETAIL_DELAY = max(1.0, float(E("REQUEST_DELAY", "1.0")))     # seconds between detail requests (be polite)
DETAIL_MAX_PER_CYCLE = int(E("DETAIL_MAX_PER_CYCLE", "20"))   # cap the backlog we drain per cycle
DETAIL_RETRIES = int(E("DETAIL_RETRIES", "3"))                # attempts per token before we give up on it
DETAIL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36",
    "accept": "application/json-filled", "accept-language": "en-US,en;q=0.9,fa;q=0.8",
    "origin": "https://divar.ir", "referer": "https://divar.ir/", "x-render-type": "CSR",
}
# Only these columns may ever be written from a detail response: list-tracked fields (price/mileage/title/
# image_count) are deliberately absent, so detail data can't leak into change detection.
DETAIL_COLS = ("description", "color", "fuel_type", "gearbox", "gearbox_status", "engine_status", "chassis_status",
               "body_status", "insurance", "ownership", "technical_inspection", "base_price", "extra_specs",
               "latitude", "longitude", "is_location_exact")
DETAIL_SPECS = (("قیمت پایه", "base_price"), ("مهلت بیمه", "insurance"), ("بیمه", "insurance"),
                ("نوع سوخت", "fuel_type"), ("گیربکس", "gearbox"), ("رنگ", "color"),
                ("وضعیت سند", "ownership"), ("سند", "ownership"), ("معاینه", "technical_inspection"))
DETAIL_SCORES = (("موتور", "engine_status"), ("شاسی", "chassis_status"),
                 ("بدنه", "body_status"), ("گیربکس", "gearbox_status"))

# Same column names as the Postgres `ads` table (so rows copy 1:1) + 4 new: raw, misses, list_seen, last_seen.
_T, _I, _R = "TEXT", "INTEGER", "REAL"
COLS = {
    "token": "TEXT PRIMARY KEY", "track_status": "TEXT NOT NULL DEFAULT 'not_decided'",
    "is_alert_sent": "INTEGER NOT NULL DEFAULT 0", "is_deleted": "INTEGER NOT NULL DEFAULT 0",
    "pending_change": _T, "title": _T, "description": _T, "city": _T, "district": _T, "category": _T,
    "seller_type": _T, "brand": _T, "model": _T, "color": _T, "year_jalali": _I, "year_gregorian": _I,
    "mileage": _I, "price": _I, "base_price": _I, "insurance": _T, "fuel_type": _T, "gearbox": _T,
    "gearbox_status": _T, "chassis_status": _T, "engine_status": _T, "body_status": _T,
    "technical_inspection": _T, "ownership": _T, "damage_locations": _T, "extra_specs": _T,
    "image_count": _I, "image_ids": _T, "latitude": _R, "longitude": _R, "is_location_exact": _I,
    "expires_at": _T, "created_at": _T,
    "first_seen": "TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
    "updated_at": "TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
    "raw": _T,                                    # full list widget JSON: nothing the API returned is lost
    "misses": "INTEGER NOT NULL DEFAULT 0",       # consecutive complete cycles the ad was absent
    "list_seen": "INTEGER NOT NULL DEFAULT 0",    # 0 = row migrated from the old DB, not yet seen in a list
    "last_seen": _T,
    "note": "TEXT NOT NULL DEFAULT ''",          # user's own memo: why this track_status was chosen
    "deleted_at": _T,                            # when the ad was flagged deleted (NULL while active)
    "detail_at": _T,                             # when the detail API answered for this token (NULL = still owed)
    "detail_tries": "INTEGER NOT NULL DEFAULT 0",  # failed detail attempts, so a dead token isn't hammered
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def init_db(db: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """Run DDL / schema migrations once. Safe to run repeatedly."""
    close_after = False
    if db is None:
        db = connect()
        close_after = True
    db.execute(f"CREATE TABLE IF NOT EXISTS ads ({', '.join(f'{k} {v}' for k, v in COLS.items())})")
    db.execute("CREATE INDEX IF NOT EXISTS ads_flags ON ads (is_alert_sent, track_status)")
    cols = {r[1] for r in db.execute("PRAGMA table_info(ads)")}
    if "note" not in cols:
        db.execute("ALTER TABLE ads ADD COLUMN note TEXT NOT NULL DEFAULT ''")
    if "deleted_at" not in cols:
        db.execute("ALTER TABLE ads ADD COLUMN deleted_at TEXT")
    if "detail_at" not in cols:
        db.execute("ALTER TABLE ads ADD COLUMN detail_at TEXT")
        db.execute("ALTER TABLE ads ADD COLUMN detail_tries INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE ads SET detail_at=coalesce(first_seen, ?)", (now(),))
    if close_after:
        db.close()
    return db


def connect() -> sqlite3.Connection:
    """Create a lightweight SQLite connection without running DDL on every connection."""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)   # autocommit; explicit BEGIN where needed
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


# ---------------------------------------------------------------- Divar list API
def body(city_id: str, model: str) -> dict:   # search payload for Divar API
    rng = lambda lo, hi: {"number_range": {"minimum": lo, "maximum": hi, "value": {"minimum": lo, "maximum": hi}}}
    return {
        "city_ids": [city_id],
        "pagination_data": {"@type": "type.googleapis.com/post_list.PaginationData", "page": 1, "layer_page": 1},
        "search_data": {
            "form_data": {"data": {
                "brand_model": {"repeated_string": {"value": [model]}},
                "color": {"repeated_string": {"value": SEARCH_COLORS}},
                "recent_ads": {"str": {"value": "1d"}},
                "category": {"str": {"value": "light"}},
                "chassis_status": {"str": {"value": CHASSIS_STATUS}},
                "price": rng(PRICE_MIN, PRICE_MAX),
                "production-year": rng(YEAR_MIN, YEAR_MAX),
                "usage": {"number_range": {"maximum": USAGE_MAX, "value": {"maximum": USAGE_MAX}}},
            }},
            "server_payload": {"@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
                               "additional_form_data": {"data": {"sort": {"str": {"value": "sort_date"}}}}},
        },
    }


def post(h: httpx.Client, payload: dict) -> dict:
    for i in range(4):                                       # retry transport errors, 429 and 5xx
        try:
            r = h.post(LIST_URL, json=payload)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("retry-after") or 5 * (i + 1)))
                continue
            r.raise_for_status()
            return r.json()
        except httpx.TransportError:
            time.sleep(2 ** i)
    raise RuntimeError("list request kept failing")


FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)


def num(s) -> int | None:
    s = str(s or "").translate(FA)
    if "صفر" in s:
        return 0
    d = re.sub(r"\D", "", s)
    return int(d) if d else None


def deep(o, key):
    """First value stored under `key` anywhere in the widget (robust to Divar moving things around)."""
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            if (r := deep(v, key)) is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            if (r := deep(v, key)) is not None:
                return r


def texts(w: dict) -> list[str]:
    """The card's visible text lines (top/middle/bottom description ...)."""
    return [v.strip() for k, v in w["data"].items() if k.endswith("_text") and isinstance(v, str) and v.strip()]


def year(title) -> int | None:
    """'پراید 111 مدل 95 SE' -> 1395 (also accepts a 4-digit year)."""
    m = re.search(r"مدل\s*(\d{2,4})", str(title or "").translate(FA))
    n = int(m.group(1)) if m else None
    return n if n is None or n > 999 else (1300 if n >= 50 else 1400) + n


def parse(w: dict, model: str) -> dict:
    """One list widget -> dict of `ads` columns. Missing values stay None (= never overwrite stored data)."""
    d, ts = w["data"], texts(w)
    price = deep(w, "price")
    price = num(price) if isinstance(price, (str, int)) and not isinstance(price, bool) else None
    price = price or next((num(t) for t in ts if "تومان" in t and num(t)), None)
    km = next((t for t in ts if "کیلومتر" in t), None)
    jal = year(d.get("title") or deep(w, "title"))
    ic = deep(w, "image_count")
    return {
        "token": d["token"], "brand": model, "title": d.get("title") or deep(w, "title"),
        "price": price, "mileage": num(km) if km else None, "year_jalali": jal,
        "city": deep(w, "city_persian"), "district": deep(w, "district_persian"),
        "category": deep(w, "category_slug_persian"), "seller_type": deep(w, "business_type"),
        "image_count": ic if isinstance(ic, int) else num(ic),
        "created_at": deep(w, "sort_date"), "raw": json.dumps(w, ensure_ascii=False),
    }


def fetch(h: httpx.Client, city_id: str, model: str) -> dict[str, dict]:
    payload, out = body(city_id, model), {}
    for page in range(1, MAX_PAGES + 1):
        time.sleep(DELAY)
        j = post(h, payload)
        for w in j.get("list_widgets", []):
            if (w.get("data") or {}).get("token"):
                out[w["data"]["token"]] = parse(w, model)
        pg = j.get("pagination") or {}
        payload["pagination_data"] = pg.get("data") or {}
        if not pg.get("has_next_page"):
            break
    return out


# ---------------------------------------------------------------- DB logic
def put(db, token: str, data: dict) -> None:
    db.execute(f"UPDATE ads SET {', '.join(f'{k}=?' for k in data)} WHERE token=?", [*data.values(), token])


def queue(row, changes: dict) -> dict:
    """Merge a diff into the row's unsent pending_change (keeps the FIRST old value) and flag it for alerting."""
    p = json.loads(row["pending_change"] or "{}")
    for k, (old, cur) in changes.items():
        p[k] = [p[k][0] if k in p else old, cur]
    p = {k: v for k, v in p.items() if v[0] != v[1]}          # change reverted before it was sent -> drop
    return ({"pending_change": json.dumps(p, ensure_ascii=False), "is_alert_sent": 0, "updated_at": now()}
            if p else {"pending_change": None, "is_alert_sent": 1})


def apply(db, ads: dict[str, dict], complete: bool) -> None:
    """One atomic transaction: upsert listed ads, detect changes, count misses, flag deletions (silently)."""
    t = now()
    db.execute("BEGIN IMMEDIATE")                  # waits for the bot thread's button updates; no lost updates
    try:
        silent = db.execute("SELECT 1 FROM ads LIMIT 1").fetchone() is None   # empty DB: baseline, no alert flood
        for tok, new in ads.items():
            data = {k: v for k, v in new.items() if v is not None}
            old = db.execute("SELECT * FROM ads WHERE token=?", (tok,)).fetchone()
            if old is None:
                data |= {"is_alert_sent": int(silent), "list_seen": 1, "last_seen": t}
                db.execute(f"INSERT INTO ads ({','.join(data)}) VALUES ({','.join('?' * len(data))})", list(data.values()))
                continue
            ch = {}
            if old["track_status"] != "black_list" and (old["is_alert_sent"] or old["pending_change"]):
                # watch_list: all list fields (only once the row has been seen in a list, so values copied from
                # the old DB's detail API can't cause false diffs); everyone else: price only
                fields = LIST_TRACKED if old["track_status"] == "watch_list" and old["list_seen"] else ("price",)
                ch = {f: [old[f], new[f]] for f in fields if new.get(f) is not None and old[f] != new[f]}
            data.pop("token")
            data |= {"misses": 0, "is_deleted": 0, "deleted_at": None, "list_seen": 1, "last_seen": t}
            put(db, tok, data | (queue(old, ch) if ch else {}))
        if complete:                               # only trust absence when ALL list queries succeeded
            for r in db.execute("SELECT * FROM ads WHERE is_deleted=0").fetchall():
                if r["token"] in ads:
                    continue
                d = {"misses": r["misses"] + 1}
                if d["misses"] >= MISS_LIMIT:
                    d |= {"is_deleted": 1, "deleted_at": t}   # silent: deletions never queue an alert
                put(db, r["token"], d)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- detail fetch (new tokens only)
def detail_parse(j: dict) -> dict:
    """Detail widgets -> detail-only `ads` columns. Never returns a list-tracked field, so it cannot
    look like an ad change. Unmapped spec rows are kept verbatim in `extra_specs` (nothing is lost)."""
    out, extra, scores = {}, {}, {}
    for s in j.get("sections") or []:
        for w in s.get("widgets") or []:
            d, wt = w.get("data") or {}, w.get("widget_type")
            title = (d.get("title") or "").strip()
            if wt == "DESCRIPTION_ROW" and s.get("section_name") == "DESCRIPTION" and (d.get("text") or "").strip():
                out["description"] = d["text"].strip()
            elif wt == "UNEXPANDABLE_ROW" and title:
                col = next((c for k, c in DETAIL_SPECS if k in title), None)
                if col == "base_price":
                    out[col] = num(d.get("value"))
                elif col:
                    out[col] = d.get("value")
                elif title not in ("برند و مدل", "مایل به معاوضه"):
                    extra[title] = d.get("value")
            elif wt == "SCORE_ROW" and title:
                if (col := next((c for k, c in DETAIL_SCORES if k in title), None)):
                    scores.setdefault(col, []).append((title, d.get("descriptive_score") or d.get("value")))
            elif wt == "MAP_ROW":
                loc = d.get("location") or {}
                pt = (loc.get("exact_data") or loc.get("fuzzy_data") or loc).get("point") or {}
                if pt.get("latitude") is not None:
                    out["latitude"], out["longitude"] = pt["latitude"], pt["longitude"]
                out["is_location_exact"] = int(loc.get("type") == "EXACT")
    for col, rows in scores.items():
        vals = [v for _, v in rows if v]
        # a split score ("شاسی جلو" + "شاسی عقب") keeps both readings, labelled by their row title
        if vals:
            out[col] = vals[0] if len(vals) == 1 else " · ".join(f"{t}: {v}" for t, v in rows)
    if extra:
        out["extra_specs"] = json.dumps(extra, ensure_ascii=False)
    return {k: v for k, v in out.items() if k in DETAIL_COLS and v not in (None, "", [])}


def detail_request(h: httpx.Client, token: str) -> dict:
    """GET one detail page with the retry policy used everywhere else (transport errors / 429 / 5xx)."""
    for i in range(4):
        try:
            r = h.get(DETAIL_URL.format(token), headers=DETAIL_HEADERS)
        except httpx.TransportError:
            time.sleep(2 ** i)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(float(r.headers.get("retry-after") or 5 * (i + 1)))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"detail request kept failing for {token}")


def store_detail(db, token: str, data: dict) -> None:
    """Write detail-only columns: no list field, no alert flag, no updated_at — a detail fetch is invisible
    to change detection and to the watch_list diff."""
    fields = {"detail_at": now(), "detail_tries": 0} | {k: v for k, v in data.items() if k in DETAIL_COLS}
    db.execute(f"UPDATE ads SET {', '.join(f'{k}=?' for k in fields)} WHERE token=?", [*fields.values(), token])


def fetch_details(db, h: httpx.Client, limit: int = DETAIL_MAX_PER_CYCLE, retry_failed: bool = False) -> int:
    """Fetch detail for tokens we don't have it for yet (i.e. rows added since the last run), oldest first.
    limit=-1 drains the whole backlog; runs before send_alerts so the first card already has the description."""
    where = ["detail_at IS NULL", "is_deleted=0"] + ([] if retry_failed else ["detail_tries<?"])
    args = ([] if retry_failed else [DETAIL_RETRIES]) + [limit]
    tokens = [r["token"] for r in db.execute(
        f"SELECT token FROM ads WHERE {' AND '.join(where)} ORDER BY first_seen LIMIT ?", args)]
    done = 0
    for i, tok in enumerate(tokens):
        if i:
            time.sleep(DETAIL_DELAY)
        try:
            store_detail(db, tok, detail_parse(detail_request(h, tok)))
            done += 1
            log.info("detail %d/%d %s", i + 1, len(tokens), tok)
        except Exception:                          # gone (404/410) or persistent 5xx: retried up to DETAIL_RETRIES
            log.warning("detail fetch failed for %s", tok, exc_info=True)
            db.execute("UPDATE ads SET detail_tries=detail_tries+1 WHERE token=?", (tok,))
    return done


# ---------------------------------------------------------------- Bale
_bale = httpx.Client(timeout=15)


def _sanitize_error(msg: str) -> str:
    """Strip token from any URL or message string."""
    if TOKEN:
        msg = msg.replace(TOKEN, "***")
    return re.sub(r"(/bot)[^/]+(/|$)", r"\1***\2", msg)


def bale(method: str, _timeout: float = 15, **payload):
    if not TOKEN:
        raise ValueError("BALE_TOKEN is not configured")
    url = f"https://tapi.bale.ai/bot{TOKEN}/{method}"
    for i in range(4):
        try:
            r = _bale.post(url, json=payload, timeout=_timeout)
        except httpx.HTTPError as e:
            if i < 3:
                time.sleep(2 ** i)
                continue
            clean_err = _sanitize_error(str(e))
            raise RuntimeError(f"{method}: network error {clean_err}") from None
        try:
            j = r.json()
        except ValueError:
            raise RuntimeError(f"{method}: HTTP {r.status_code}")
        if j.get("ok"):
            return j.get("result")
        if j.get("error_code") == 429 and i < 3:
            time.sleep(j.get("parameters", {}).get("retry_after", 2 ** i))
            continue
        clean_desc = _sanitize_error(str(j.get("description", "")))
        raise RuntimeError(f"{method}: {clean_desc}")


def chat_id():
    return int(CHAT) if CHAT.lstrip("-").isdigit() else CHAT


def ago(iso: str | None) -> str:
    if not iso:
        return "—"
    dt = datetime.fromisoformat(iso)
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    s = max(0, (datetime.now(timezone.utc) - dt).total_seconds())
    rel = ("لحظاتی پیش" if s < 60 else f"{int(s // 60)} دقیقه پیش" if s < 3600 else f"{int(s // 3600)} ساعت پیش"
           if s < 86400 else f"{int(s // 86400)} روز پیش")
    return f"{rel} ({dt.astimezone(ZoneInfo('Asia/Tehran')):%Y-%m-%d %H:%M} به‌وقت تهران)"


def _M(v) -> str:
    return f"{v / 1e6:,.0f}M" if isinstance(v, (int, float)) else "–"


CHG_LABEL = {"price": "💰 قیمت", "mileage": "🛣 کارکرد", "title": "✏️ عنوان", "image_count": "📷 عکس"}


def card(r) -> str:
    """Compact, scannable card: price first, specs grouped per line, stale detail-only fields (fuel,
    color, health scores — never refreshed without the detail API) collapsed into one 📋 line."""
    pend = json.loads(r["pending_change"] or "null")
    lines = [f"{'🔄 تغییر آگهی' if pend else '🆕 آگهی جدید'}: {r['title'] or '—'}", ""]
    if r["price"] is not None:
        lines.append(f"💰 {_M(r['price'])} تومان")
    spec = []
    if r["year_jalali"]:
        spec.append(f"📅 مدل {r['year_jalali']}")
    if r["mileage"] is not None:
        spec.append(f"🛣 {r['mileage']:,} km")
    if spec:
        lines.append(" · ".join(spec))
    place = "، ".join(p for p in (r["city"], r["district"]) if p)
    if place:
        lines.append(f"📍 {place}")
    meta = []
    if r["image_count"] is not None:
        meta.append(f"📷 {r['image_count']} عکس")
    if r["seller_type"]:
        meta.append(f"🏷 {r['seller_type']}")
    if meta:
        lines.append(" · ".join(meta))
    extra = []
    for emoji, c in (("⛽", "fuel_type"), ("🎨", "color"), ("⚙️", "gearbox"), ("🛡", "insurance"), ("📄", "ownership")):
        if r[c]:
            extra.append(f"{emoji} {r[c]}")
    for label, c in (("موتور", "engine_status"), ("شاسی", "chassis_status"),
                     ("بدنه", "body_status"), ("گیربکس", "gearbox_status")):
        if r[c]:
            extra.append(f"{label} {r[c]}")
    if extra:
        lines.append("📋 " + " · ".join(extra))
    lines.append(f"⏳ {ago(r['created_at'])}")
    if pend:
        fmt = lambda k, v: _M(v) if k == "price" and isinstance(v, (int, float)) else \
            f"{v:,}" if isinstance(v, int) else v
        lines += ["", "📝 تغییرات:"] + [f"• {CHG_LABEL.get(k, k)}: {fmt(k, o)} ← {fmt(k, n)}"[:200]
                                        for k, (o, n) in pend.items()]
    desc = (r["description"] or "").strip()
    if desc:
        lines += ["", desc]
    note = (r["note"] or "").strip()
    if note:
        lines += ["", f"📝 یادداشت: {note}"]
    lines.append(f"🔗 https://divar.ir/v/{r['token']}")
    return "\n".join(lines)


def keyboard(token: str, current: str) -> dict:
    return {"inline_keyboard": [[{"text": f"{'✅' if s == current else ICON[s]} {s}", "callback_data": f"st:{s}:{token}"}
                                 for s in STATUSES]]}


def send_alerts(db) -> None:
    if not SEND_ALERT:                             # shadow mode: drain flags so nothing floods later
        db.execute("UPDATE ads SET is_alert_sent=1, pending_change=NULL WHERE is_alert_sent=0")
        return
    db.execute("UPDATE ads SET is_alert_sent=1, pending_change=NULL WHERE is_deleted=1 AND is_alert_sent=0")
    rows = db.execute("SELECT * FROM ads WHERE is_alert_sent=0 AND track_status!='black_list' AND is_deleted=0 "
                      "ORDER BY updated_at LIMIT 30").fetchall()
    for r in rows:
        try:
            bale("sendMessage", chat_id=chat_id(), text=card(r)[:4000], reply_markup=keyboard(r["token"], r["track_status"]))
        except Exception:
            log.exception("send failed, will retry next cycle")   # flag stays 0 -> at-least-once delivery
            return
        db.execute("UPDATE ads SET is_alert_sent=1, pending_change=NULL WHERE token=?", (r["token"],))


def on_click(db, cq: dict) -> None:
    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(CHAT):
        return log.warning("callback from unexpected chat ignored")
    try:
        _, status, token = str(cq.get("data")).split(":", 2)
    except ValueError:
        return
    ok = status in STATUSES and db.execute("UPDATE ads SET track_status=? WHERE token=?", (status, token)).rowcount == 1
    text = f"{'✅' if ok else '⛔️'} {token} → {status}"
    if str(cq.get("id", "")).startswith("1"):     # old Bale clients can't show toasts
        bale("sendMessage", chat_id=chat_id(), text=text)
    else:
        bale("answerCallbackQuery", callback_query_id=cq["id"], text=text)
    if ok and msg.get("message_id") is not None:
        try:
            bale("editMessageReplyMarkup", chat_id=chat_id(), message_id=msg["message_id"], reply_markup=keyboard(token, status))
        except RuntimeError as e:
            if "not modified" in str(e).lower():
                pass
            else:
                raise


HELP = ("🤖 دستورها:\n"
        "/stats — شمار آگهی‌ها و آخرین اسکن\n"
        "/list [watch|not|black|all] [new|cheap|exp] [city] — مرور آگهی‌ها مثل صفحه اصلی\n"
        "/deals [N] — بهترین‌ها از تحلیل قیمت (پیش‌فرض ۵)\n"
        "/new [H] — تازه‌ها در H ساعت اخیر (پیش‌فرض ۲۴)\n"
        "/find <متن> — جست‌وجو در عنوان (با دکمه‌های ?/★/✕)\n"
        "/help — همین راهنما")


def send_long(text: str, **kw) -> None:
    """Send a possibly long text in ≤3500-char chunks (Bale caps messages at ~4000)."""
    parts, cur = [], ""
    for ln in text.splitlines(keepends=True):
        if cur and len(cur) + len(ln) > 3500:
            parts.append(cur)
            cur = ""
        cur += ln
    if cur:
        parts.append(cur)
    for p in parts or ["—"]:
        bale("sendMessage", chat_id=chat_id(), text=p[:4000], **kw)


def _when(s: str | None):
    try:
        d = datetime.fromisoformat((s or "").replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def on_message(db, msg: dict) -> None:
    """Answer /commands from the owner's chat only; everyone else is ignored (same rule as on_click)."""
    if str((msg.get("chat") or {}).get("id")) != str(CHAT):
        return log.warning("message from unexpected chat ignored")
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return bale("sendMessage", chat_id=chat_id(), text=HELP)
    head, _, arg = text.partition(" ")
    cmd, arg = head.split("@")[0].lower(), arg.strip()
    if cmd in ("/start", "/help"):
        bale("sendMessage", chat_id=chat_id(), text=HELP)
    elif cmd == "/stats":
        stats = dict(db.execute("SELECT track_status, count(*) FROM ads WHERE is_deleted=0 GROUP BY 1").fetchall())
        pending = db.execute("SELECT count(*) FROM ads WHERE is_alert_sent=0 AND track_status!='black_list' "
                             "AND is_deleted=0").fetchone()[0]
        deleted = db.execute("SELECT count(*) FROM ads WHERE is_deleted=1").fetchone()[0]
        last = db.execute("SELECT max(last_seen) FROM ads").fetchone()[0]
        bale("sendMessage", chat_id=chat_id(), text=(
            f"📊 وضعیت (فعال، بدون حذف‌شده‌ها):\n"
            f"⭐ watch_list: {stats.get('watch_list', 0)}\n"
            f"❔ not_decided: {stats.get('not_decided', 0)}\n"
            f"🚫 black_list: {stats.get('black_list', 0)}\n"
            f"⏳ alerts pending: {pending}\n"
            f"🗑 deleted: {deleted}\n"
            f"🕒 last scan: {ago(last)}"))
    elif cmd == "/deals":
        import analyze as az
        try:
            n = min(max(int(arg.split()[0]), 1), 10)
        except (IndexError, ValueError):
            n = 5
        rep = az.analyze(db)
        picks = [r for r in rep["ranked"] if r["action"]][:n]
        if not picks:
            return bale("sendMessage", chat_id=chat_id(), text="فعلاً معامله‌ای نیست 🙂")
        M = lambda v: f"{v / 1e6:,.0f}M"
        lines = [f"{az.ACTION_LABEL[r['action']]}: {r['title'] or r['token']}\n"
                 f"💰 {M(r['price'])} ({-r['gap_pct']:+.0f}% vs {M(r['expected'])}) · {r['city'] or '؟'} · "
                 f"https://divar.ir/v/{r['token']}" for r in picks]
        send_long("\n\n".join(lines))
    elif cmd == "/new":
        try:
            hours = min(max(float(arg.split()[0]), 1), 24 * 30)
        except (IndexError, ValueError):
            hours = 24
        t = datetime.now(timezone.utc)
        rows = [r for r in db.execute("SELECT * FROM ads WHERE is_deleted=0 ORDER BY first_seen DESC LIMIT 50").fetchall()
                if (w := _when(r["first_seen"])) and (t - w).total_seconds() <= hours * 3600][:10]
        if not rows:
            return bale("sendMessage", chat_id=chat_id(), text=f"در {hours:g} ساعت اخیر آگهی تازه‌ای نیست 🙂")
        M = lambda v: f"{v / 1e6:,.0f}M" if isinstance(v, (int, float)) else "–"
        send_long("\n\n".join(f"🆕 {r['title'] or r['token']}\n"
                              f"💰 {M(r['price'])} · {r['city'] or '؟'} · https://divar.ir/v/{r['token']}" for r in rows))
    elif cmd == "/find":
        if not arg:
            return bale("sendMessage", chat_id=chat_id(), text="متن جست‌وجو را هم بفرست: /find پراید")
        rows = db.execute("SELECT * FROM ads WHERE is_deleted=0 AND title LIKE ? ORDER BY updated_at DESC LIMIT 5",
                          (f"%{arg}%",)).fetchall()
        if not rows:
            return bale("sendMessage", chat_id=chat_id(), text="چیزی پیدا نشد 🙂")
        for r in rows:
            bale("sendMessage", chat_id=chat_id(), text=card(r)[:4000],
                 reply_markup=keyboard(r["token"], r["track_status"]))
        if len(rows) == 5:
            bale("sendMessage", chat_id=chat_id(), text="…فقط ۵ مورد اول نمایش داده شد.")
    elif cmd == "/list":
        sort, sidx, city = "new", 0, []
        for tok in arg.split():
            low = tok.lower()
            if low in LIST_STATUS_WORDS:
                sidx = LIST_STATUS_WORDS[low]
            elif low in LIST_SORT_WORDS:
                sort = LIST_SORT_WORDS[low]
            else:
                city.append(tok)
        text, kb = render_list(db, 1, sort, sidx, " ".join(city))
        bale("sendMessage", chat_id=chat_id(), text=text[:4000], reply_markup=kb)
    else:
        bale("sendMessage", chat_id=chat_id(), text=f"دستور ناشناخته 🙂\n\n{HELP}")


# ---------------------------------------------------------------- Bale list browser (mirrors the dashboard main page)
LIST_PER = 5
LIST_SORTS = {"new": ("Newest", "created_at DESC"), "cheap": ("Price ↑", "price ASC"), "exp": ("Price ↓", "price DESC")}
LIST_STATUS = ("", "not_decided", "watch_list", "black_list")
LIST_STATUS_LABEL = {"": "All", "not_decided": "❔", "watch_list": "⭐", "black_list": "🚫"}
LIST_STATUS_WORDS = {"watch": 2, "star": 2, "⭐": 2, "not": 1, "nd": 1, "❔": 1, "not_decided": 1,
                     "notdecided": 1, "undecided": 1, "black": 3, "🚫": 3, "all": 0}
LIST_SORT_WORDS = {"new": "new", "جدید": "new", "cheap": "cheap", "ارزان": "cheap", "exp": "exp", "گران": "exp"}


def _truncate_utf8(s: str, max_bytes: int = 60) -> str:
    """Safely truncate UTF-8 string to max_bytes without breaking multi-byte characters."""
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s
    return b[:max_bytes].decode("utf-8", "ignore")


def list_keyboard(tokens: list, page: int, pages: int, sort: str, sidx: int, city: str) -> dict:
    """Number buttons expand to full cards; nav/sort/status edit the list in place. All state is in the
    payload itself (stateless: no session store, survives restarts) and stays under the 64-byte limit."""
    enc = lambda p, s, i: _truncate_utf8(f"l:{p}:{s}:{i}:{city}", 60)
    kb = []
    if tokens:
        kb.append([{"text": str(i + 1), "callback_data": f"show:{t}"} for i, t in enumerate(tokens)])
    kb.append([{"text": "◀", "callback_data": enc(page - 1, sort, sidx)},
               {"text": f"{page}/{pages}", "callback_data": enc(page, sort, sidx)},
               {"text": "▶", "callback_data": enc(page + 1, sort, sidx)}])
    nxt = {"new": "cheap", "cheap": "exp", "exp": "new"}[sort]
    kb.append([{"text": f"↕ {LIST_SORTS[sort][0]}", "callback_data": enc(1, nxt, sidx)},
               {"text": LIST_STATUS_LABEL[LIST_STATUS[sidx]], "callback_data": enc(1, sort, (sidx + 1) % len(LIST_STATUS))}])
    return {"inline_keyboard": kb}


def _short(iso: str | None) -> str:
    """Compact age for list rows ('3 ساعت پیش'); the full Tehran timestamp lives in the expanded card."""
    d = _when(iso)
    if not d:
        return "—"
    s = max(0, (datetime.now(timezone.utc) - d).total_seconds())
    return ("لحظاتی پیش" if s < 60 else f"{int(s // 60)} دقیقه پیش" if s < 3600 else f"{int(s // 3600)} ساعت پیش"
            if s < 86400 else f"{int(s // 86400)} روز پیش")


def render_list(db, page: int, sort: str, sidx: int, city: str = "") -> tuple[str, dict]:
    sort = sort if sort in LIST_SORTS else "new"
    sidx = sidx if 0 <= sidx < len(LIST_STATUS) else 0
    where, args = ["is_deleted=0"], []
    if LIST_STATUS[sidx]:
        where.append("track_status=?")
        args.append(LIST_STATUS[sidx])
    if city:
        where.append("city LIKE ?")
        args.append(f"%{city}%")
    w = " WHERE " + " AND ".join(where)
    total = db.execute(f"SELECT count(*) FROM ads{w}", args).fetchone()[0]
    pages = max(1, -(-total // LIST_PER))
    page = min(max(1, page), pages)
    rows = db.execute(f"SELECT * FROM ads{w} ORDER BY {LIST_SORTS[sort][1]} NULLS LAST LIMIT ? OFFSET ?",
                      [*args, LIST_PER, (page - 1) * LIST_PER]).fetchall()
    head = (f"📋 آگهی‌ها (صفحه {page} از {pages}، {total} مورد) · {LIST_SORTS[sort][0]} · "
            f"{LIST_STATUS_LABEL[LIST_STATUS[sidx]]}{f' · {city}' if city else ''}")
    lines = []
    for i, r in enumerate(rows, (page - 1) * LIST_PER + 1):
        spec = [f"💰 {_M(r['price'])} تومان" if r["price"] is not None else "💰 –"]
        if r["year_jalali"]:
            spec.append(f"📅 {r['year_jalali']}")
        if r["mileage"] is not None:
            spec.append(f"🛣 {r['mileage']:,} km")
        loc = "، ".join(p for p in (r["city"], r["district"]) if p)
        mark = " 📝" if (r["note"] or "").strip() else ""
        lines.append(f"{i}. {r['title'] or r['token']}{mark}\n" + " · ".join(spec) + "\n"
                     + (f"📍 {loc} · " if loc else "") + f"⏳ {_short(r['created_at'])}\n"
                     f"🔗 https://divar.ir/v/{r['token']}")
    return f"{head}\n\n{chr(10).join(lines) if lines else 'چیزی نیست 🙂'}", \
        list_keyboard([r["token"] for r in rows], page, pages, sort, sidx, city)


def on_list_page(db, cq: dict) -> None:
    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(CHAT):
        return log.warning("callback from unexpected chat ignored")
    try:
        _, p, sort, s, city = str(cq.get("data")).split(":", 4)
        page, sidx = int(p), int(s)
    except ValueError:
        return bale("answerCallbackQuery", callback_query_id=cq["id"], text="⛔️")
    text, kb = render_list(db, page, sort, sidx, city)
    try:
        bale("editMessageText", chat_id=chat_id(), message_id=msg.get("message_id"), text=text[:4000], reply_markup=kb)
    except RuntimeError as e:
        if "not modified" in str(e).lower():
            pass                                    # same-page tap: nothing changed
        else:
            log.warning("edit failed, sending fresh: %s", e)
            bale("sendMessage", chat_id=chat_id(), text=text[:4000], reply_markup=kb)
    bale("answerCallbackQuery", callback_query_id=cq["id"], text="")


def on_show(db, cq: dict) -> None:
    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(CHAT):
        return log.warning("callback from unexpected chat ignored")
    token = str(cq.get("data") or "").partition(":")[2]
    r = db.execute("SELECT * FROM ads WHERE token=?", (token,)).fetchone() if token else None
    if r is None:
        return bale("answerCallbackQuery", callback_query_id=cq["id"], text="پیدا نشد 🙂")
    bale("sendMessage", chat_id=chat_id(), text=card(r)[:4000], reply_markup=keyboard(r["token"], r["track_status"]))
    bale("answerCallbackQuery", callback_query_id=cq["id"], text="")


def on_callback(db, cq: dict) -> None:
    data = str(cq.get("data") or "")
    if data.startswith("st:"):
        on_click(db, cq)
    elif data.startswith("l:"):
        on_list_page(db, cq)
    elif data.startswith("show:"):
        on_show(db, cq)


def bot() -> None:
    db, offset = connect(), None
    log.info("bot poller started — commands + status buttons are live")
    while True:
        try:
            for u in bale("getUpdates", _timeout=35, timeout=25, **({"offset": offset} if offset else {})) or []:
                offset = u["update_id"] + 1
                if u.get("callback_query"):
                    try:
                        on_callback(db, u["callback_query"])
                    except Exception:
                        log.exception("callback failed")
                elif u.get("message"):
                    try:
                        on_message(db, u["message"])
                    except Exception:
                        log.exception("message failed")
        except Exception:
            log.exception("bot poll failed")
            time.sleep(5)


# ---------------------------------------------------------------- main loop
def beat() -> None:
    open(HEARTBEAT, "a").close()
    os.utime(HEARTBEAT)


def cycle(db, h: httpx.Client) -> None:
    ads, ok = {}, True
    for city, cid in CITIES.items():
        for model in MODELS:
            try:
                got = fetch(h, cid, model)
                ads.update(got)
                log.info("%-10s %-6s → %d ads", city, model, len(got))
            except Exception:
                ok = False                         # skip this query; absence is NOT trusted this cycle
                log.exception("%s/%s failed", city, model)
            beat()
    apply(db, ads, complete=ok and bool(ads))
    fetch_details(db, h)                           # new tokens: fill description/specs before the first alert
    send_alerts(db)
    log.info("cycle done: %d listed%s", len(ads), "" if ok else " (incomplete)")


def probe(city: str = "3", model: str = "Pride") -> None:
    """Print one raw list card + what we extracted from it, to verify the parser against the live API."""
    with httpx.Client(headers={"User-Agent": "Mozilla/5.0"}, timeout=20) as h:
        j = post(h, body(city, model))
    ws = [w for w in j.get("list_widgets", []) if (w.get("data") or {}).get("token")]
    print(f"{len(j.get('list_widgets', []))} widgets, {len(ws)} ads, has_next={(j.get('pagination') or {}).get('has_next_page')}")
    if ws:
        print(json.dumps(ws[0], ensure_ascii=False, indent=1))
        print(json.dumps({k: v for k, v in parse(ws[0], model).items() if k != "raw"}, ensure_ascii=False, indent=1))


def details(limit: int = -1, missing: bool = False) -> None:
    """`python app.py details [N] [--missing]`: drain the tokens the daemon still owes detail for.
    --missing also re-queues older rows with no description yet (rows that predate the fetcher are
    parked as already-done, so this is how you backfill the existing ads on demand)."""
    db = connect()
    if missing:
        queued = db.execute("UPDATE ads SET detail_at=NULL, detail_tries=0 WHERE is_deleted=0 "
                            "AND (description IS NULL OR description='')").rowcount
        print(f"queued {queued} rows that have no description yet")
    with httpx.Client(timeout=20) as h:
        stored = fetch_details(db, h, limit=limit, retry_failed=True)
    left = db.execute("SELECT count(*) FROM ads WHERE detail_at IS NULL AND is_deleted=0").fetchone()[0]
    print(f"stored {stored} details, {left} rows still without detail")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        return probe(*sys.argv[2:4])
    if len(sys.argv) > 1 and sys.argv[1] == "details":
        rest = sys.argv[2:]
        nums = [x for x in rest if x.isdigit()]
        return details(int(nums[0]) if nums else -1, "--missing" in rest)
    if SEND_ALERT and not (TOKEN and CHAT):
        log.warning("SEND_ALERT is enabled but BALE_TOKEN or BALE_CHAT_ID is missing. Disabling alerts.")
    if BOT and not TOKEN:
        log.warning("BOT is enabled but BALE_TOKEN is missing. Disabling bot listener.")
    init_db()
    db = connect()
    if BOT and TOKEN:
        threading.Thread(target=bot, daemon=True).start()
    if E("DASHBOARD", "1") == "1":
        import dashboard
        threading.Thread(target=dashboard.serve, args=(connect, STATUSES, int(E("PORT", "8000"))), daemon=True).start()
    with httpx.Client(headers={"User-Agent": "Mozilla/5.0"}, timeout=20) as h:
        while True:
            try:
                cycle(db, h)
            except Exception:
                log.exception("cycle failed")      # never die; next cycle retries
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
