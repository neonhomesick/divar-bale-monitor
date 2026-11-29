"""Watch-list value analysis (list-card fields only, stdlib only).

Reads ONLY live list-card data of active watch_list ads and cleans it in memory on every run.
Per brand it fits a robust (Huber) model

        ln(price) = a + b * age_years + c * km/10k

so coefficients read as "% per year" / "% per 10k km" and the residual is a plain percentage.
Cross-validated on the live data this is as accurate as any richer model I tried (variant, paint
and title features did not help at ~50-80 ads per brand), so the model stays small and the
title is used for what it is good at: *flags* (repaint, repair wording, claims vs. mileage).

Each ad then gets: expected price + fair range, gap %, z-score, a verdict, comparable-ad count
(confidence) and one action tier:

    act    clearly below market (z <= -1.25), no warnings, enough comparable ads -> go now
    look   below market (z <= -0.5), no warnings                         -> worth a look
    check  cheap but with a warning (repaint/repair wording, stale, odd km) -> ask why first

Only list-card columns are used (brand/title/price/km/year/city/district/seller/photos/created_at);
detail-only columns (color, fuel, scores, description...) are stored for reading but never scored or watched.

Usage:
    python analyze.py                       # console report on data/divar.db
    python analyze.py data/divar.db --top 15 --new-hours 24
    python analyze.py --md data/analysis.md --json data/analysis.json
"""
import argparse
import json
import math
import os
import re
import sqlite3
import statistics as st
import sys
from datetime import datetime, timezone

DB_PATH = os.environ.get("DB_PATH", "data/divar.db")

# ---- cleaning rules (tuned to the live watch_list cohort) ----
YEAR_MIN, YEAR_MAX = 1380, 1410
KM_MIN, KM_MAX = 5_000, 350_000
PRICE_MIN, PRICE_MAX = 200_000_000, 2_000_000_000
BRANDS = ("Pride",)

# ---- model / decision knobs ----
MIN_FIT = 12              # fewer ads than this per brand -> no model, median only
SIGMA_FLOOR = 0.06        # never trust the model tighter than +-6% (negotiation noise)
STALE_DAYS = 21           # a cheap ad still listed after this long is suspicious
ACT_Z = -1.25             # 'act now' needs to be clearly below the market (>= ~8-11% for these cohorts)
COMP_YEARS, COMP_KM = 1, 40_000   # "comparable ad" window
TIER = {"act": 0, "look": 1, "check": 2, None: 3}

SELECT = ("token, brand, title, price, mileage, year_jalali, city, district,"
          " seller_type, image_count, created_at, first_seen, last_seen")

# ------------------------------------------------------------------ text helpers
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def norm(s: str | None) -> str:
    """Persian/Arabic digits -> ASCII, ZWNJ -> space, unify yeh/kaf."""
    return (s or "").translate(_DIGITS).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک").lower()


_VARIANT = re.compile(r"(?<!\d)(?:111|131|132|141|151)(?!\d)")          # Pride model numbers, not years
_YEAR = re.compile(r"(?<!\d)(13\d\d|140\d|[89]\d)(?!\d)(?!\s*(?:هزار|k\b|کیلو))")


def guess_year(title: str | None) -> int | None:
    """Year from a title that lacks 'مدل': 'پراید ۹۵ ...' -> 1395 (only if exactly one candidate)."""
    found = {int(x) + (1300 if len(x) == 2 else 0) for x in _YEAR.findall(_VARIANT.sub(" ", norm(title)))}
    found = [y for y in found if YEAR_MIN <= y <= YEAR_MAX]
    return found[0] if len(found) == 1 else None


_PRIDE_TRIM = re.compile(r"(?<!\d)(111|131|132|141|151)(?!\d)")   # hatchback/sedan body codes, not years


def variant(title: str | None, brand: str | None) -> str | None:
    """Trim code from the title: Pride 111/131/132, Tiba 1 (sedan) / 2 (hatchback). None if unstated."""
    t = (title or "").translate(_DIGITS).replace("\u200c", " ")
    if brand == "Pride":
        # a bare km figure ('111 هزار ... کیلومتر') is mileage, not a trim
        t = re.sub(r"(?<!\d)(?:111|131|132)(?!\d)\s*(?:هزار|k\b|کیلو|km)", " ", t)
        m = _PRIDE_TRIM.search(t)
        return m.group(1) if m else None
    if brand == "Tiba":
        t = norm(title).translate(_DIGITS).replace("دوگانه", " ")   # dual-fuel marker, not 'Tiba 2'
        if re.search(r"تیبا\s*(?:2|۲|دو)\b|تیبای\s*2|هاچ|hatch", t):
            return "2"
        if re.search(r"تیبا\s*(?:1|۱|یک|يك)\b|تیبای\s*1|صندوق|s[hx]\b|ex\b", t):
            return "1"
    return None


# (key, label, kind, regex) -- kind: good | warn | info.  Matched on the normalised title.
_NOPAINT = r"بدون ?رنگ|بی ?رنگ|بیرنگ"
_PARTS = r"گلگیر|کاپوت|درب|سقف|صندوق|ستون|رکاب|کلاف"
TAGS = [
    ("nopaint", "no repaint claimed", "good", _NOPAINT),
    ("sealed", "sealed chassis", "good", r"پلمپ"),
    ("repaint", "repaint wording", "warn",
     rf"تمام ?رنگ|دور ?رنگ|فول ?رنگ|(?:{_PARTS})\S* ?رنگ|رنگ ?(?:شده|شد|داره|دارد|شدگی)|رنگی"),
    ("repair", "repair/accident wording", "warn", r"تصادف|خسارت|صافکاری|تعمیر|ضربه|ترمیم|ریخته ?گری|سوخت(?:ه|گی)"),
    ("lowuse", "claims low use", "info", r"کم ?کار|کارکرد کم"),
    ("cng", "dual-fuel", "info", r"دوگانه|cng"),
    ("urgent", "urgent-sale wording", "info", r"فوری|زیر ?قیمت|عجله|نیازمند"),
    ("bare", "title has no details", "info", r"(?:خودرو|وسیله نقلیه|ماشین)"),
]
_TAGS = [(k, lbl, kind, re.compile(p)) for k, lbl, kind, p in TAGS]


def title_flags(title: str | None) -> list[dict]:
    t = norm(title)
    clean = re.sub(_NOPAINT, " ", t)                  # 'بدون رنگ' must not look like a repaint
    out = []
    for k, lbl, kind, rx in _TAGS:
        hit = rx.fullmatch(t.strip()) if k == "bare" else rx.search(clean if k == "repaint" else t)
        if hit:
            out.append({"k": k, "t": lbl, "kind": kind})
    return out


# ------------------------------------------------------------------ load + clean
def jalali_year(now: datetime) -> int:
    """Current Solar-Hijri year (new year ~ Mar 21): Oct 2026 -> 1405."""
    return now.year - 621 if (now.month, now.day) >= (3, 21) else now.year - 622


def load(conn: sqlite3.Connection) -> list[dict]:
    """Only rows the analysis may ever see: live list cards on the watch_list."""
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(
        f"SELECT {SELECT} FROM ads WHERE track_status='watch_list' AND is_deleted=0 AND list_seen=1")]


def clean(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split into (usable, excluded-with-reason). Rescues a missing year from the title."""
    good, out = [], []
    for r in rows:
        r = dict(r, year_guess=False)
        if r["year_jalali"] is None and (y := guess_year(r["title"])):
            r["year_jalali"], r["year_guess"] = y, True
        why = hint = None
        km = r["mileage"]
        if r["brand"] not in BRANDS:
            why = f"brand={r['brand']!r}"
        elif r["price"] is None or not (PRICE_MIN <= r["price"] <= PRICE_MAX):
            why = f"price={r['price']}"
        elif r["year_jalali"] is None:
            why = "year missing -- open the card to verify"
        elif not (YEAR_MIN <= r["year_jalali"] <= YEAR_MAX):
            why = f"year={r['year_jalali']}"
        elif km is None:
            why = "mileage missing"
        elif not (KM_MIN <= km <= KM_MAX):
            why = f"mileage={km:,} suspicious"
            if km < 1000:
                hint = f"typed in thousands? maybe {km * 1000:,} km"
        if why is None:
            good.append(r)
        else:
            out.append(r | {"reason": why, "hint": hint})
    return good, out


# ------------------------------------------------------------------ model
def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """Gauss-Jordan with partial pivoting for tiny systems."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            raise ZeroDivisionError("singular")
        M[c], M[p] = M[p], M[c]
        M[c] = [x / M[c][c] for x in M[c]]
        for r in range(n):
            if r != c and M[r][c]:
                f = M[r][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] for i in range(n)]


def huber_fit(X: list[list[float]], y: list[float], iters: int = 30) -> tuple[list[float], float]:
    """Huber IRLS: outliers (the very bargains we hunt for) cannot drag the fit. Returns (coef, sigma)."""
    p, w = len(X[0]), [1.0] * len(y)
    for _ in range(iters):
        coef = _solve([[sum(wi * r[i] * r[j] for wi, r in zip(w, X)) for j in range(p)] for i in range(p)],
                      [sum(wi * r[i] * yi for wi, r, yi in zip(w, X, y)) for i in range(p)])
        res = [yi - sum(c * v for c, v in zip(coef, r)) for r, yi in zip(X, y)]
        med = st.median(res)
        s = 1.4826 * st.median(abs(e - med) for e in res) or 1e-6      # robust sigma (MAD)
        k = 1.345 * s
        w = [1.0 if abs(e) <= k else k / abs(e) for e in res]
    return coef, s


def _row(r: dict, jy: int) -> list[float]:
    return [1.0, max(jy - r["year_jalali"], 0), r["mileage"] / 1e4]


def fit_brand(cohort: list[dict], jy: int) -> dict:
    m = {"n": len(cohort), "ok": False, "median": st.median(r["price"] for r in cohort) if cohort else 0}
    if not cohort:
        return m
    m["kmy"] = st.median(r["mileage"] / max(jy - r["year_jalali"], 1) for r in cohort)   # typical km per year
    if len(cohort) < MIN_FIT:
        return m
    try:
        (a, b, c), s = huber_fit([_row(r, jy) for r in cohort], [math.log(r["price"]) for r in cohort])
    except ZeroDivisionError:
        return m
    n = len(cohort)
    sigma = max(s * math.sqrt(n / (n - 3)), SIGMA_FLOOR)
    return m | {"ok": True, "a": a, "b": b, "c": c, "sigma": sigma,
                "per_year_pct": (math.exp(b) - 1) * 100, "per_10kkm_pct": (math.exp(c) - 1) * 100,
                "err_pct": (math.exp(sigma) - 1) * 100}


def verdict(z: float) -> str:
    return "great" if z <= -1 else "good" if z <= -0.5 else "fair" if z <= 0.5 else "pricey" if z <= 1 else "over"


VERDICT_LABEL = {"great": "🟢 great value", "good": "🟡 good", "fair": "⚪ fair", "pricey": "🟠 pricey", "over": "🔴 overpriced"}
ACTION_LABEL = {"act": "⚡ Act now", "look": "👀 Worth a look", "check": "🧐 Check why", None: ""}


def _dt(s: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return None


def score(r: dict, m: dict, cohort: list[dict], jy: int, now: datetime, new_hours: float) -> dict:
    age = max(jy - r["year_jalali"], 0)
    v = r.get("variant", variant(r["title"], r["brand"]))
    flags = title_flags(r["title"])
    if r["seller_type"] == "premium-panel":
        flags.append({"k": "dealer", "t": "dealer listing", "kind": "info"})
    if r["year_guess"]:
        flags.append({"k": "yearguess", "t": f"year {r['year_jalali']} guessed from title -- confirm on the card", "kind": "warn"})
    if (r["image_count"] or 0) <= 2:
        flags.append({"k": "photos", "t": f"only {r['image_count'] or 0} photo{'' if r['image_count'] == 1 else 's'}", "kind": "warn"})
    fs, cr = _dt(r["first_seen"]), _dt(r["created_at"])
    out = r | {"age": age, "variant": v, "is_new": bool(fs and (now - fs).total_seconds() < new_hours * 3600),
               "listed_h": (now - cr).total_seconds() / 3600 if cr else None, "model_ok": m["ok"],
               "expected": m["median"], "lo": m["median"], "hi": m["median"], "z": 0.0, "verdict": None,
               "action": None, "conf": "low", "n_comps": 0, "comps_median": None, "same_trim": False}
    in_window = [c for c in cohort if c is not r and abs(c["year_jalali"] - r["year_jalali"]) <= COMP_YEARS
                 and abs(c["mileage"] - r["mileage"]) <= COMP_KM]
    same = [c["price"] for c in in_window
            if (c.get("variant", variant(c["title"], c["brand"])) or "?") == (v or "?")] if v else []
    # confidence comes from the same trim when there are enough of them; otherwise the whole window
    comps = same if len(same) >= 3 else [c["price"] for c in in_window]
    out["same_trim"] = comps is same
    out["n_comps"] = len(comps)
    out["comps_median"] = st.median(comps) if comps else None
    if m["ok"]:
        exp = math.exp(m["a"] + m["b"] * age + m["c"] * r["mileage"] / 1e4)
        z = math.log(r["price"] / exp) / m["sigma"]
        out |= {"expected": exp, "lo": exp * math.exp(-m["sigma"]), "hi": exp * math.exp(m["sigma"]),
                "z": z, "verdict": verdict(z), "conf": "high" if len(comps) >= 6 else "medium" if len(comps) >= 3 else "low"}
    out["discount"] = out["expected"] - r["price"]
    out["gap_pct"] = 100 * out["discount"] / out["expected"] if out["expected"] else 0.0
    # claims vs. the card's own numbers
    ratio = r["mileage"] / max(age, 1) / m["kmy"]
    out["km_ratio"] = ratio
    if any(f["k"] == "lowuse" for f in flags) and ratio > 1.0:
        flags.append({"k": "claim", "t": "claims low use but km is above typical for its age", "kind": "warn"})
    if age >= 3 and ratio < 0.4:
        flags.append({"k": "lowkm", "t": "very low km for its age -- verify odometer", "kind": "warn"})
    cheap = m["ok"] and out["z"] <= -0.5
    if cheap and out["listed_h"] and out["listed_h"] > STALE_DAYS * 24:
        flags.append({"k": "stale", "t": f"still unsold after {out['listed_h'] / 24:.0f}d at this price", "kind": "warn"})
    out["flags"] = flags
    if cheap:
        warned = any(f["kind"] == "warn" for f in flags)
        out["action"] = "check" if warned else "act" if out["z"] <= ACT_Z and out["conf"] != "low" else "look"
    return out


def analyze(conn: sqlite3.Connection, new_hours: float = 24.0, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    jy = jalali_year(now)
    rows = load(conn)
    good, excluded = clean(rows)
    models, ranked = {}, []
    for brand in BRANDS:
        cohort = [r for r in good if r["brand"] == brand]
        models[brand] = fit_brand(cohort, jy)
        ranked += [score(r, models[brand], cohort, jy, now, new_hours) for r in cohort]
    ranked.sort(key=lambda r: (TIER[r["action"]], -r["gap_pct"]))
    # fair-price guide: per (brand, year)
    groups: dict[tuple, list[dict]] = {}
    for r in good:
        groups.setdefault((r["brand"], r["year_jalali"]), []).append(r)
    guide = []
    for (brand, year), g in sorted(groups.items()):
        prices = sorted(r["price"] for r in g)
        q = st.quantiles(prices, n=4, method="inclusive") if len(prices) >= 4 else None
        guide.append({"brand": brand, "year": year, "n": len(g), "median_M": st.median(prices) / 1e6,
                      "lo_M": (q[0] if q else prices[0]) / 1e6, "hi_M": (q[2] if q else prices[-1]) / 1e6,
                      "km": st.median(r["mileage"] for r in g)})
    counts = {k: sum(1 for r in ranked if r["action"] == k) for k in ("act", "look", "check")}
    return {"n_seen": len(rows), "n_usable": len(good), "n_excluded": len(excluded), "models": models,
            "ranked": ranked, "excluded": excluded, "guide": guide, "new_hours": new_hours, "jy": jy,
            "counts": counts, "n_new": sum(1 for r in ranked if r["is_new"]), "now": now.isoformat(timespec="seconds")}


# ------------------------------------------------------------------ console / markdown report
def line(r: dict) -> str:
    flags = " ".join(("✅ " if f["kind"] == "good" else "⚠️ " if f["kind"] == "warn" else "") + f["t"]
                     for f in r["flags"] if f["kind"] != "info")
    return (f"{'🆕 ' if r['is_new'] else ''}{r['brand']}{r['variant'] or ''} {r['year_jalali']} · {r['mileage']:,}km · "
            f"{r['price'] / 1e6:.0f}M vs ~{r['expected'] / 1e6:.0f}M ({round(-r['gap_pct']):+d}%) · "
            f"{r['city'] or '?'} {r['district'] or ''} · {r['title']}"
            f"{' · ' + flags if flags else ''} · conf {r['conf']}({r['n_comps']}{' same-trim' if r['same_trim'] else ''}) · https://divar.ir/v/{r['token']}")


def text(rep: dict, top: int = 15) -> str:
    L = ["# Watch-list value analysis",
         f"{rep['n_usable']}/{rep['n_seen']} active watch_list cards usable · {rep['n_excluded']} need verification · "
         f"{rep['counts']['act']} act · {rep['counts']['look']} look · {rep['counts']['check']} check · {rep['n_new']} new", ""]
    for b, d in rep["models"].items():
        L.append(f"- {b}: n={d['n']} median={d['median'] / 1e6:.0f}M " + (
            f"· {d['per_year_pct']:.1f}%/yr · {d['per_10kkm_pct']:+.1f}%/10k km · typical error ±{d['err_pct']:.0f}%"
            if d["ok"] else "· too few ads for a model (median only)"))
    for key in ("act", "look", "check"):
        items = [r for r in rep["ranked"] if r["action"] == key][:top]
        L += ["", f"## {ACTION_LABEL[key]} ({rep['counts'][key]})", ""]
        L += [f"{i}. {line(r)}" for i, r in enumerate(items, 1)] or ["- none right now"]
    new = [r for r in rep["ranked"] if r["is_new"]]
    L += ["", f"## 🆕 New (first seen < {rep['new_hours']:.0f}h, {len(new)})", ""]
    L += [f"- {VERDICT_LABEL.get(r['verdict'], '⚪ no model')} {line(r)}" for r in new] or ["- none"]
    L += ["", f"## ⚠️ Verify first ({len(rep['excluded'])} excluded from model)", ""]
    L += [f"- {r['brand']} {r['title']} {r['price'] / 1e6 if r['price'] else '?'}M [{r['reason']}"
          f"{'; ' + r['hint'] if r['hint'] else ''}] https://divar.ir/v/{r['token']}" for r in rep["excluded"]] or ["- none"]
    return "\n".join(L)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Watch-list value analysis (list-only fields).")
    ap.add_argument("db", nargs="?", default=DB_PATH)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--new-hours", type=float, default=24)
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    a = ap.parse_args(argv)
    if not os.path.isfile(a.db):
        print(f"Error: database file does not exist: {a.db}", file=sys.stderr)
        sys.exit(1)
    rep = analyze(sqlite3.connect(a.db), new_hours=a.new_hours)
    out = text(rep, top=a.top)
    print(out)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({k: rep[k] for k in ("models", "guide", "ranked", "excluded", "counts", "jy", "now")},
                      f, ensure_ascii=False, indent=1)
        print(f"\nwrote {a.json}", file=sys.stderr)
    if a.md:
        with open(a.md, "w", encoding="utf-8") as f:
            f.write(out + "\n")
        print(f"wrote {a.md}", file=sys.stderr)


if __name__ == "__main__":
    main()