"""Tiny dashboard: Flask + waitress, reads the same SQLite file. Status buttons write track_status directly."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from flask import Flask, abort, render_template_string, request
from waitress import serve as _serve

SORTS = {"new": ("Newest", "created_at DESC"), "changed": ("Recently changed", "updated_at DESC"),
         "price_asc": ("Price ↑", "price ASC"), "price_desc": ("Price ↓", "price DESC"),
         "km_asc": ("Mileage ↑", "mileage ASC"), "km_desc": ("Mileage ↓", "mileage DESC"),
         "year_asc": ("Year ↑", "year_jalali ASC"), "year_desc": ("Year ↓", "year_jalali DESC"),
         "age_asc": ("Age ↑", "created_at ASC"), "age_desc": ("Age ↓", "created_at DESC"),
         "del_asc": ("Deleted ↑", "deleted_at ASC"), "del_desc": ("Deleted ↓", "deleted_at DESC")}

# "show only ads younger than" options: value -> (label, hours). Filtered on created_at (the Age column).
AGE_FILTERS = {"1h": ("Last hour", 1), "6h": ("Last 6 hours", 6), "24h": ("Last 24 hours", 24),
               "3d": ("Last 3 days", 72), "7d": ("Last 7 days", 168), "30d": ("Last 30 days", 720)}


def age(iso):
    if not iso:
        return "–"
    dt = datetime.fromisoformat(iso)
    s = max(0, (datetime.now(timezone.utc) - (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))).total_seconds())
    return ("now" if s < 60 else f"{int(s // 60)}m ago" if s < 3600 else f"{int(s // 3600)}h ago" if s < 86400
            else f"{int(s // 86400)}d ago")


# small badges for the detail-API fields (app.DETAIL_COLS), shown under the ad title
DETAIL_BADGES = (("🎨", "color"), ("⛽", "fuel_type"), ("⚙️", "gearbox"), ("🛡", "insurance"), ("📄", "ownership"),
                 ("قیمت پایه", "base_price"), ("موتور", "engine_status"), ("شاسی", "chassis_status"),
                 ("بدنه", "body_status"), ("گیربکس", "gearbox_status"))


def detail_badges(r):
    """Small badges for the detail-API fields (app.DETAIL_COLS), in reading order; empty = no detail yet."""
    out = []
    for label, col in DETAIL_BADGES:
        v = r[col]
        if col == "base_price" and v:
            v = f"{v:,}"
        if v:
            out.append(f"{label} {v}")
    return out


def extra_specs(s):
    """`extra_specs` JSON (unmapped detail rows) -> a readable one-liner."""
    try:
        d = json.loads(s or "{}")
    except ValueError:
        return ""
    return " · ".join(f"{k}: {v}" for k, v in d.items() if v)


def bar(r):
    """Position (in %) of the fair band, expected price and asking price on a 70%..130%-of-expected track."""
    pos = lambda ratio: max(0.0, min(100.0, (ratio - 0.7) / 0.6 * 100))
    e = r["expected"] or 1
    return {"l": pos(r["lo"] / e), "w": pos(r["hi"] / e) - pos(r["lo"] / e), "e": pos(1), "p": pos(r["price"] / e)}


def make_app(connect, statuses):
    web = Flask(__name__)
    web.jinja_env.filters["n"] = lambda v: f"{v:,}" if isinstance(v, int) else "–"
    web.jinja_env.filters["m"] = lambda v: f"{v / 1e6:,.0f}M" if isinstance(v, (int, float)) else "–"   # million toman
    web.jinja_env.filters["age"] = age
    web.jinja_env.filters["det"] = detail_badges
    web.jinja_env.filters["specs"] = extra_specs

    @web.get("/")
    def index():
        a = request.args
        db = connect()
        try:
            where, args = [], []
            for col, key in (("track_status", "status"), ("city", "city")):
                if a.get(key):
                    where.append(f"{col}=?"); args.append(a[key])
            if a.get("q"):
                where.append("(title LIKE ? OR note LIKE ?)"); args += [f"%{a['q']}%"] * 2
            if a.get("nq"):
                where.append("(title NOT LIKE ? AND (note IS NULL OR note NOT LIKE ?))"); args += [f"%{a['nq']}%"] * 2
            if a.get("hide_black"):
                where.append("track_status!='black_list'")
            for col, op, key, mul in (("price", ">=", "pmin", 10**6), ("price", "<=", "pmax", 10**6), ("mileage", "<=", "kmax", 1)):
                try:
                    args.append(int(float(a[key]) * mul)); where.append(f"{col}{op}?")
                except (KeyError, ValueError):
                    pass
            if a.get("age") in AGE_FILTERS:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=AGE_FILTERS[a["age"]][1])
                where.append("created_at >= ?"); args.append(cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
            if a.get("deleted") in ("only", "deleted"):
                where.append("is_deleted=1")
            elif not a.get("deleted"):
                where.append("is_deleted=0")
            # deleted=1 (filter checkbox): no is_deleted clause, shows active + deleted together
            if a.get("note") == "with":
                where.append("note IS NOT NULL AND note!=''")
            elif a.get("note") == "without":
                where.append("(note IS NULL OR note='')")
            sort = a.get("sort") if a.get("sort") in SORTS else "new"
            w = " WHERE " + " AND ".join(where) if where else ""
            total = db.execute(f"SELECT count(*) FROM ads{w}", args).fetchone()[0]
            per = a.get("per", 50, type=int) or 50
            per = per if per in (10, 25, 50, 100) else 50
            pages = max(1, -(-total // per))
            page = min(max(1, a.get("page", 1, type=int) or 1), pages)
            rows = db.execute(f"SELECT * FROM ads{w} ORDER BY {SORTS[sort][1]} NULLS LAST LIMIT ? OFFSET ?",
                              [*args, per, (page - 1) * per]).fetchall()
            keep = sorted(p for p in {1, page - 1, page, page + 1, pages} if 1 <= p <= pages)
            nav, prev = [], 0
            for p in keep:
                if p - prev > 1:
                    nav.append(None)
                nav.append(p)
                prev = p
            stats = dict(db.execute("SELECT track_status, count(*) FROM ads WHERE is_deleted=0 GROUP BY 1").fetchall())
            one = lambda q: db.execute(q).fetchone()[0]
            cities = [r[0] for r in db.execute("SELECT DISTINCT city FROM ads WHERE city IS NOT NULL ORDER BY 1")]
            q = {k: v for k, v in a.items() if k != "page" and v}
            qs = urlencode({k: v for k, v in q.items() if k != "sort"})
            out = render_template_string(PAGE, rows=rows, a=a, q=q, qs=qs, sort=sort, sorts=SORTS, statuses=statuses, cities=cities,
                                          ages=AGE_FILTERS,
                                          stats=stats, total=total, page=page, pages=pages, per=per, nav=nav,
                                          pending=one("SELECT count(*) FROM ads WHERE is_alert_sent=0 AND track_status!='black_list' AND is_deleted=0"),
                                          deleted=one("SELECT count(*) FROM ads WHERE is_deleted=1"),
                                          noted=one("SELECT count(*) FROM ads WHERE note IS NOT NULL AND note!='' AND is_deleted=0"),
                                          last=one("SELECT max(last_seen) FROM ads"))
            return out
        finally:
            db.close()

    @web.post("/status/<token>")
    def status(token):
        s = (request.get_json(silent=True) or {}).get("status")
        db = connect()
        try:
            ok = s in statuses and db.execute("UPDATE ads SET track_status=? WHERE token=?", (s, token)).rowcount == 1
        finally:
            db.close()
        if not ok:
            abort(400)
        return "", 204

    @web.post("/note/<token>")
    def note(token):
        n = (request.get_json(silent=True) or {}).get("note")
        if not isinstance(n, str) or len(n) > 2000:
            abort(400)
        db = connect()
        try:
            ok = db.execute("UPDATE ads SET note=? WHERE token=?", (n.strip(), token)).rowcount == 1
        finally:
            db.close()
        if not ok:
            abort(400)
        return "", 204

    @web.get("/analysis")
    def analysis():
        import analyze as az
        db = connect()
        try:
            rep = az.analyze(db, new_hours=request.args.get("new_hours", 24, type=float) or 24)
        finally:
            db.close()
        top = request.args.get("top", 24, type=int) or 24
        picks = [r for r in rep["ranked"] if r["action"]][:top]
        pts = [{"x": round(r["expected"] / 1e6, 1), "y": round(r["price"] / 1e6, 1), "t": r["title"] or r["token"],
                "k": r["token"], "a": r["action"] or "", "b": r["brand"]} for r in rep["ranked"] if r["model_ok"]]
        pts.sort(key=lambda p: bool(p["a"]))          # highlighted dots drawn last (on top)
        return render_template_string(ANALYSIS, rep=rep, picks=picks, pts=pts, bar=bar, labels=az.ACTION_LABEL,
                                      vlabels=az.VERDICT_LABEL)

    return web


def serve(connect, statuses, port=8000, host="127.0.0.1"):
    _serve(make_app(connect, statuses), host=host, port=port, threads=4, _quiet=True)


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Divar</title><style>
:root,:root[data-theme=light]{--bg:#f7f7f8;--card:#fff;--ink:#17181c;--mut:#80848e;--line:#ececf0;--acc:#4f46e5;--ok:#16a34a;--bad:#dc2626;--warn:#d97706}
:root[data-theme=dark]{--bg:#0e0f12;--card:#17181d;--ink:#ececf1;--mut:#8b8f9a;--line:#25262d;--acc:#818cf8;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0e0f12;--card:#17181d;--ink:#ececf1;--mut:#8b8f9a;--line:#25262d;--acc:#818cf8;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px}a{color:inherit;text-decoration:none}
header{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:16px}h1{font-size:20px;margin:0;font-weight:650}
.mut{color:var(--mut);font-size:12px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-bottom:14px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 14px}.stat b{display:block;font-size:22px}
.stat span{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.5px}
form{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
input,select,button{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:9px;padding:7px 10px}
input[type=number]{width:96px}input[type=search]{flex:1;min-width:140px}
button.go{background:var(--acc);border-color:var(--acc);color:#fff;cursor:pointer}
.box{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse}th{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--mut);text-align:center;font-weight:600}
th a:hover{color:var(--acc)}
th,td{padding:10px 12px;border-bottom:1px solid var(--line);white-space:nowrap}tr:last-child td{border:0}tr:hover td{background:color-mix(in srgb,var(--acc) 5%,transparent)}
td{text-align:center;font-variant-numeric:tabular-nums}td.t{white-space:normal;min-width:220px;max-width:340px}td.t a{font-weight:550}td.t a:hover{color:var(--acc)}
tr.del{opacity:.45}.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--warn);margin-right:6px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;overflow:hidden}
.seg button{border:0;border-radius:0;padding:4px 9px;font-size:12px;color:var(--mut);cursor:pointer;background:none}
.seg button.on[data-s=watch_list]{background:var(--ok);color:#fff}.seg button.on[data-s=black_list]{background:var(--bad);color:#fff}
.seg button.on[data-s=not_decided]{background:var(--mut);color:#fff}
.note{width:200px;min-width:160px;max-width:280px;min-height:30px;font-size:12px;line-height:1.4;padding:5px 8px;resize:none;overflow:hidden;white-space:pre-wrap;word-break:break-word;vertical-align:top}textarea.note{field-sizing:content}.note.saving{border-color:var(--warn)}.note.saved{border-color:var(--ok)}
.det{display:flex;flex-wrap:wrap;gap:4px;margin-top:5px}
.badge{font-size:10px;padding:1px 7px;border-radius:99px;border:1px solid var(--line);color:var(--mut);white-space:nowrap}
details.dsc{margin-top:5px}details.dsc summary{cursor:pointer;font-size:11px;color:var(--acc)}
.dsc div{white-space:pre-wrap;font-size:12px;line-height:1.5;margin-top:4px}
.dsc .specs{font-size:11px;margin-top:4px}
td.nt{white-space:normal;min-width:170px}
.pg{display:flex;gap:8px;justify-content:center;align-items:center;margin-top:14px}.pg a{padding:6px 12px;border:1px solid var(--line);border-radius:9px;background:var(--card)}
.pg b{padding:6px 12px;border:1px solid var(--acc);border-radius:9px;background:var(--acc);color:#fff}
</style></head><body><main>
<header><h1>Divar monitor</h1><span><a href="/analysis" style="font-size:12px;color:var(--acc)">📊 analysis</a> · <span class="mut">last scan {{ last|age }} · {{ total }} shown</span> <button id="th" title="Toggle theme" style="cursor:pointer">🌙</button></span></header>
<div class="stats">
{% for s in statuses %}<a class="stat" href="/?status={{ s }}"><b>{{ stats.get(s,0) }}</b><span>{{ s.replace('_',' ') }}</span></a>{% endfor %}
<div class="stat"><b>{{ pending }}</b><span>alerts pending</span></div><a class="stat" href="/?deleted=only"><b>{{ deleted }}</b><span>deleted</span></a><a class="stat" href="/?note=with"><b>{{ noted }}</b><span>with note</span></a></div>
<form>
<input type="search" name="q" placeholder="Search title or note…" value="{{ a.get('q','') }}">
<input type="search" name="nq" placeholder="Exclude word…" value="{{ a.get('nq','') }}">
<select name="status"><option value="">Any status</option>{% for s in statuses %}<option {{ 'selected' if a.get('status')==s }}>{{ s }}</option>{% endfor %}</select>
<select name="city"><option value="">Any city</option>{% for c in cities %}<option {{ 'selected' if a.get('city')==c }}>{{ c }}</option>{% endfor %}</select>
<select name="note" title="Filter by note"><option value="">Any note</option><option value="with" {{ 'selected' if a.get('note')=='with' }}>With note</option><option value="without" {{ 'selected' if a.get('note')=='without' }}>Without note</option></select>
<input type="number" name="pmin" placeholder="Min M" title="Min price (million)" value="{{ a.get('pmin','') }}">
<input type="number" name="pmax" placeholder="Max M" title="Max price (million)" value="{{ a.get('pmax','') }}">
<input type="number" name="kmax" placeholder="Max km" value="{{ a.get('kmax','') }}">
<select name="age" title="Show only ads listed within…"><option value="">Any age</option>{% for k,v in ages.items() %}<option value="{{ k }}" {{ 'selected' if a.get('age')==k }}>{{ v[0] }}</option>{% endfor %}</select>
<select name="sort">{% for k,v in sorts.items() %}<option value="{{ k }}" {{ 'selected' if sort==k }}>{{ v[0] }}</option>{% endfor %}</select>
<select name="per" title="Ads per page">{% for n in [10,25,50,100] %}<option value="{{ n }}" {{ 'selected' if per==n }}>{{ n }}/page</option>{% endfor %}</select>
<label class="mut" style="align-self:center"><input type="checkbox" name="hide_black" value="1" {{ 'checked' if a.get('hide_black') }}> hide ✕</label>
<label class="mut" style="align-self:center"><input type="checkbox" name="deleted" value="1" {{ 'checked' if a.get('deleted') }}> deleted</label>
<button class="go">Filter</button></form>
<div class="box"><table><tr><th>Ad</th><th><a href="/?sort={{ 'price_desc' if sort=='price_asc' else 'price_asc' }}{% if qs %}&{{ qs }}{% endif %}" title="Sort by price">Price{{ ' ↑' if sort=='price_asc' else (' ↓' if sort=='price_desc' else '') }}</a></th><th><a href="/?sort={{ 'km_desc' if sort=='km_asc' else 'km_asc' }}{% if qs %}&{{ qs }}{% endif %}" title="Sort by mileage">Km{{ ' ↑' if sort=='km_asc' else (' ↓' if sort=='km_desc' else '') }}</a></th><th><a href="/?sort={{ 'year_desc' if sort=='year_asc' else 'year_asc' }}{% if qs %}&{{ qs }}{% endif %}" title="Sort by year">Year{{ ' ↑' if sort=='year_asc' else (' ↓' if sort=='year_desc' else '') }}</a></th><th>Place</th><th><a href="/?sort={{ 'age_desc' if sort=='age_asc' else 'age_asc' }}{% if qs %}&{{ qs }}{% endif %}" title="Sort by age">Age{{ ' ↑' if sort=='age_asc' else (' ↓' if sort=='age_desc' else '') }}</a></th><th>Status</th><th>Note</th>{% if a.get('deleted') %}<th><a href="/?sort={{ 'del_asc' if sort=='del_desc' else 'del_desc' }}{% if qs %}&{{ qs }}{% endif %}" title="Sort by delete time">Deleted{{ ' ↓' if sort=='del_desc' else (' ↑' if sort=='del_asc' else '') }}</a></th>{% endif %}</tr>
{% for r in rows %}<tr class="{{ 'del' if r.is_deleted }}"><td class="t" dir="auto">{% if not r.is_alert_sent and r.track_status!='black_list' %}<span class="dot" title="alert pending"></span>{% endif %}<a href="https://divar.ir/v/{{ r.token }}" target="_blank" rel="noopener">{{ r.title or r.token }}</a>{% set det = r|det %}{% if det %}<div class="det">{% for b in det %}<span class="badge">{{ b }}</span>{% endfor %}</div>{% endif %}{% if r.description or r.extra_specs %}<details class="dsc"><summary>📄 توضیحات</summary>{% if r.description %}<div dir="auto">{{ r.description }}</div>{% endif %}{% set sp = r.extra_specs|specs %}{% if sp %}<div class="specs mut" dir="auto">{{ sp }}</div>{% endif %}</details>{% endif %}</td>
<td>{{ r.price|n }}</td><td>{{ r.mileage|n }}</td><td>{{ r.year_jalali or '–' }}</td><td dir="auto">{{ r.city or '–' }}{{ ' · ' ~ r.district if r.district }}</td><td class="mut">{{ r.created_at|age }}</td>
<td><div class="seg" data-t="{{ r.token }}">{% for s in statuses %}<button data-s="{{ s }}" class="{{ 'on' if r.track_status==s }}">{{ {'not_decided':'?','watch_list':'★','black_list':'✕'}[s] }}</button>{% endfor %}</div></td><td class="nt"><textarea class="note" data-t="{{ r.token }}" rows="1" placeholder="why this status…" title="Why did you pick this status? (auto-saves as you type)">{{ r.note or '' }}</textarea></td>{% if a.get('deleted') %}<td class="mut">{{ r.deleted_at|age }}</td>{% endif %}</tr>
{% else %}<tr><td colspan="{{ 9 if a.get('deleted') else 8 }}" class="mut" style="text-align:center;padding:40px">No ads match.</td></tr>{% endfor %}</table></div>
{% if pages>1 %}<div class="pg">{% if page>1 %}<a href="/?page={{ page-1 }}&{% for k,v in q.items() %}{{ k }}={{ v|urlencode }}&{% endfor %}">←</a>{% endif %}{% for p in nav %}{% if p %}{% if p==page %}<b>{{ p }}</b>{% else %}<a href="/?page={{ p }}&{% for k,v in q.items() %}{{ k }}={{ v|urlencode }}&{% endfor %}">{{ p }}</a>{% endif %}{% else %}<span class="mut">…</span>{% endif %}{% endfor %}{% if page<pages %}<a href="/?page={{ page+1 }}&{% for k,v in q.items() %}{{ k }}={{ v|urlencode }}&{% endfor %}">→</a>{% endif %}</div>{% endif %}
</main><script>
const h=document.documentElement,b=document.getElementById('th');
if(localStorage.t)h.dataset.theme=localStorage.t;
b.textContent=(h.dataset.theme||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light'))=='dark'?'☀️':'🌙';
b.onclick=()=>{h.dataset.theme=h.dataset.theme=='dark'?'light':'dark';localStorage.t=h.dataset.theme;b.textContent=h.dataset.theme=='dark'?'☀️':'🌙'};
document.querySelectorAll('.seg').forEach(g=>g.onclick=async e=>{const b=e.target.closest('button');if(!b)return;
const r=await fetch('/status/'+g.dataset.t,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({status:b.dataset.s})});
if(r.ok)g.querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));else alert('Update failed')});
document.querySelectorAll('.note').forEach(n=>{const grow=()=>{n.style.height='auto';n.style.height=n.scrollHeight+'px'};grow();
let tm;const save=async()=>{clearTimeout(tm);n.classList.remove('saved');n.classList.add('saving');
const r=await fetch('/note/'+n.dataset.t,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note:n.value})});
n.classList.remove('saving');if(r.ok){n.classList.add('saved');clearTimeout(n._t);n._t=setTimeout(()=>n.classList.remove('saved'),1500)}else alert('Note save failed')};
n.addEventListener('input',()=>{grow();clearTimeout(tm);tm=setTimeout(save,800)});n.addEventListener('change',()=>{clearTimeout(tm);save()})});
</script></body></html>"""

ANALYSIS = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Watch-list value</title><style>
:root,:root[data-theme=light]{--bg:#f7f7f8;--card:#fff;--ink:#17181c;--mut:#80848e;--line:#ececf0;--acc:#4f46e5;--ok:#16a34a;--bad:#dc2626;--warn:#d97706}
:root[data-theme=dark]{--bg:#0e0f12;--card:#17181d;--ink:#ececf1;--mut:#8b8f9a;--line:#25262d;--acc:#818cf8;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0e0f12;--card:#17181d;--ink:#ececf1;--mut:#8b8f9a;--line:#25262d;--acc:#818cf8;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 60px}a{color:inherit;text-decoration:none}h1{font-size:20px;margin:0;font-weight:650}h2{font-size:15px;margin:26px 0 10px;font-weight:650}h3{font-size:14px;margin:0 0 4px}
header{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:16px}.nav{color:var(--acc);font-size:13px;margin-right:8px}.mut{color:var(--mut)}.small{font-size:12px}
button,input,select{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:9px;padding:6px 10px}button{cursor:pointer}
.card,.box,.kpi,.deal{background:var(--card);border:1px solid var(--line);border-radius:14px}.card{padding:16px}.box{overflow:auto}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.kpi{padding:10px 14px;text-align:left;display:block;border-left:3px solid var(--line)}.kpi b{display:block;font-size:24px;line-height:1.2}.kpi span{color:var(--mut);font-size:12px}
button.kpi.on,button.kpi:hover{border-color:var(--acc)}.kpi.act{border-left-color:var(--ok)}.kpi.look{border-left-color:var(--acc)}.kpi.chk{border-left-color:var(--warn)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}@media(max-width:760px){.grid2{grid-template-columns:1fr}}
.calc{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}.calc input{width:104px}#cr{min-height:62px}.models p{margin:6px 0}
.filters{display:flex;flex-wrap:wrap;gap:14px;margin:22px 0 10px;align-items:center}.chips{display:inline-flex;gap:6px;flex-wrap:wrap}
.chip{border-radius:99px;padding:4px 12px;font-size:13px;color:var(--mut)}.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
.deals{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:10px}
.deal{padding:14px;display:flex;flex-direction:column;gap:6px;border-top:3px solid var(--line)}.deal.act{border-top-color:var(--ok)}.deal.look{border-top-color:var(--acc)}.deal.check{border-top-color:var(--warn)}
.row{display:flex;gap:6px;align-items:center}.sp{flex:1}.x{border:0;background:none;color:var(--mut);padding:2px 6px}.x:hover{color:var(--bad)}
.pill{font-size:11px;font-weight:600;padding:2px 9px;border-radius:99px;color:#fff;background:var(--mut)}.pill.act{background:var(--ok)}.pill.look{background:var(--acc)}.pill.check{background:var(--warn)}.pill.new{background:none;color:var(--acc);border:1px solid var(--acc)}
.ttl{font-weight:600;font-size:15px}.ttl:hover{color:var(--acc)}.meta{color:var(--mut);font-size:12px}
.price{display:flex;align-items:baseline;gap:8px}.price b{font-size:22px}.gap{font-size:13px;font-weight:600}.gap.dn{color:var(--ok)}.gap.up{color:var(--bad)}
.track{position:relative;height:6px;border-radius:3px;background:var(--line);margin:6px 0 2px}.track i{position:absolute;top:0;height:6px}
.band{background:color-mix(in srgb,var(--acc) 35%,transparent);border-radius:3px}.tick{width:2px;background:var(--ink);opacity:.5}
.dot{width:12px!important;height:12px!important;top:-3px!important;margin-left:-6px;border-radius:50%;background:var(--acc);border:2px solid var(--card)}
.tags{display:flex;flex-wrap:wrap;gap:4px}.tag{font-size:11px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mut)}
.tag.good{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,transparent)}.tag.warn{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 50%,transparent);font-weight:600}
table{width:100%;border-collapse:collapse}th{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--mut);text-align:center;font-weight:600;position:sticky;top:0;background:var(--card)}th[data-i]{cursor:pointer}th[data-i]:hover{color:var(--acc)}
th,td{padding:8px 12px;border-bottom:1px solid var(--line);white-space:nowrap}tr:last-child td{border:0}td{text-align:center;font-variant-numeric:tabular-nums}td.t{white-space:normal;min-width:220px;max-width:340px;text-align:left}td.t a{font-weight:550}td.t a:hover{color:var(--acc)}
td.g.dn{color:var(--ok);font-weight:600}td.g.up{color:var(--bad)}
details{margin-top:22px}summary{cursor:pointer;font-weight:650;font-size:15px;margin-bottom:10px}
svg#ch{width:100%;height:auto;display:block;margin-top:8px}svg .g{stroke:var(--line)}svg .ax{fill:var(--mut);font-size:10px}svg .id{stroke:var(--mut);stroke-dasharray:4 3}svg .below{fill:var(--ok);opacity:.07}
svg .p{stroke:var(--card);stroke-width:1.5;cursor:pointer}svg .p.o{fill:var(--mut);opacity:.4}svg .p.act{fill:var(--ok)}svg .p.look{fill:var(--acc)}svg .p.check{fill:var(--warn)}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--ink);color:var(--bg);padding:8px 16px;border-radius:99px;font-size:13px}#toast button{background:none;border:0;color:var(--acc);font-weight:600;padding:0 0 0 10px}
</style></head><body><main>
<header><div><h1>📊 Watch-list value</h1><span class="mut small">{{ rep.n_usable }} of {{ rep.n_seen }} watch_list ads modelled · robust price model per brand · list-card data only</span></div>
<span><a class="nav" href="/">← Ads</a><button id="th" title="Toggle theme">🌙</button></span></header>

<section class="kpis">
<button class="kpi act" data-g="act" data-v="act"><b>{{ rep.counts.act }}</b><span>⚡ act now</span></button>
<button class="kpi look" data-g="act" data-v="look"><b>{{ rep.counts.look }}</b><span>👀 worth a look</span></button>
<button class="kpi chk" data-g="act" data-v="check"><b>{{ rep.counts.check }}</b><span>🧐 check why</span></button>
<div class="kpi"><b>{{ rep.n_new }}</b><span>🆕 new in {{ rep.new_hours|int }}h</span></div>
{% for b,d in rep.models.items() %}<div class="kpi"><b>{{ d.median|m }}</b><span>{{ b }} median · {{ d.n }} ads</span></div>{% endfor %}
</section>

<section class="grid2">
<div class="card"><h3>🔎 Check an ad</h3><span class="mut small">Saw a new ad on Divar? Type its numbers for an instant verdict.</span>
<div class="calc"><select id="cb">{% for b in rep.models %}<option>{{ b }}</option>{% endfor %}</select><input id="cy" type="number" placeholder="Year (1396)"><input id="ck" type="number" placeholder="Km"><input id="cp" type="number" placeholder="Price (M)"></div><div id="cr" class="small"></div></div>
<div class="card models"><h3>How the market prices a car</h3>
{% for b,d in rep.models.items() %}{% if d.ok %}<p><b>{{ b }}</b> <span class="mut">(n={{ d.n }})</span><br>{{ '%.1f'|format(d.per_year_pct) }}% per year of age · {{ '%.1f'|format(d.per_10kkm_pct) }}% per 10k km · typical error ±{{ '%.0f'|format(d.err_pct) }}%{% if d.per_year_pct < 0 %} <span class="mut">≈ {{ '%.1f'|format(d.err_pct / -d.per_year_pct) }} years of age</span>{% endif %}</p>
{% else %}<p><b>{{ b }}</b> <span class="mut">n={{ d.n }} · too few ads for a model</span></p>{% endif %}{% endfor %}
<span class="mut small">Asking prices vary more than age or mileage explain, so condition matters more than the numbers: read the card before trusting a verdict.</span></div>
</section>

<div class="card" style="margin-top:10px"><h3>Asking vs expected price <span class="mut small">· below the dashed line = cheaper than the model expects · click a dot to open the ad</span></h3><svg id="ch" viewBox="0 0 760 300"></svg></div>

<div class="filters"><span class="chips"><button class="chip on" data-g="brand" data-v="">All brands</button>{% for b in rep.models %}<button class="chip" data-g="brand" data-v="{{ b }}">{{ b }}</button>{% endfor %}</span>
<span class="chips"><button class="chip on" data-g="act" data-v="">All</button><button class="chip" data-g="act" data-v="act">⚡ Act now</button><button class="chip" data-g="act" data-v="look">👀 Look</button><button class="chip" data-g="act" data-v="check">🧐 Check</button></span></div>

<h2>🎯 Shortlist <span class="mut small">· cheap vs the market, best first · ✕ moves an ad to the black list</span></h2>
<div class="deals">{% for r in picks %}{% set b = bar(r) %}
<article class="deal {{ r.action }}" data-brand="{{ r.brand }}" data-act="{{ r.action }}" data-tok="{{ r.token }}">
<div class="row"><span class="pill {{ r.action }}">{{ labels[r.action] }}</span>{% if r.is_new %}<span class="pill new">NEW</span>{% endif %}<span class="sp"></span><button class="x" data-t="{{ r.token }}" title="Not interested: move to black list">✕</button></div>
<a class="ttl" href="https://divar.ir/v/{{ r.token }}" target="_blank" rel="noopener"><span dir="auto">{{ r.title or r.token }}</span></a>
<div class="meta">{{ r.brand }}{% if r.variant %}{{ r.variant }}{% endif %} · {{ r.year_jalali }} · {{ r.mileage|n }} km · <span dir="auto">{{ r.city or '?' }}{{ ' · ' ~ r.district if r.district }}</span></div>
<div class="price"><b>{{ r.price|m }}</b><span class="gap {{ 'dn' if r.gap_pct > 0 else 'up' }}">{{ '%+.0f'|format(-r.gap_pct) }}% vs {{ r.expected|m }}</span></div>
<div><div class="track"><i class="band" style="left:{{ b.l }}%;width:{{ b.w }}%"></i><i class="tick" style="left:{{ b.e }}%"></i><i class="dot" style="left:{{ b.p }}%"></i></div><span class="mut small">fair range {{ r.lo|m }} – {{ r.hi|m }}</span></div>
<div class="tags">{% for f in r.flags %}<span class="tag {{ f.kind }}">{{ f.t }}</span>{% endfor %}</div>
<div class="mut small">listed {{ r.created_at|age }} · {{ r.image_count or 0 }} photos · {% if r.n_comps %}{{ r.n_comps }} comparable ads{% if r.same_trim %} (same trim){% endif %} (median {{ r.comps_median|m }}){% else %}no comparable ads{% endif %}</div>
</article>{% else %}<p class="mut">No standout deals right now.</p>{% endfor %}</div>

<h2>All ads <span class="mut small">· click a header to sort</span></h2>
<div class="box"><table id="tb"><thead><tr><th>Ad</th><th data-i="1">Year</th><th data-i="2">Km</th><th data-i="3">Price</th><th data-i="4">Expected</th><th data-i="5">vs expected</th><th data-i="6">Listed</th><th data-i="7">Verdict</th><th></th></tr></thead><tbody>
{% for r in rep.ranked %}<tr data-brand="{{ r.brand }}" data-act="{{ r.action or '' }}" data-tok="{{ r.token }}">
<td class="t" dir="auto"><a href="https://divar.ir/v/{{ r.token }}" target="_blank" rel="noopener">{{ r.title or r.token }}</a>{% if r.is_new %} <span class="pill new">NEW</span>{% endif %}<br><span class="mut small">{{ r.brand }}{% if r.variant %}{{ r.variant }}{% endif %} · {{ r.city or '?' }}{{ ' · ' ~ r.district if r.district }}{% for f in r.flags if f.kind == 'warn' %} · <span style="color:var(--warn)" title="{{ f.t }}">⚠ {{ f.t }}</span>{% endfor %}</span></td>
<td data-v="{{ r.year_jalali }}">{{ r.year_jalali }}</td><td data-v="{{ r.mileage }}">{{ r.mileage|n }}</td><td data-v="{{ r.price }}">{{ r.price|m }}</td><td data-v="{{ r.expected|int }}">{{ r.expected|m }}</td>
<td class="g {{ 'dn' if r.gap_pct > 5 else 'up' if r.gap_pct < -5 }}" data-v="{{ -r.gap_pct }}">{{ '%+.0f'|format(-r.gap_pct) }}%</td><td class="mut" data-v="{{ r.listed_h or 0 }}">{{ r.created_at|age }}</td>
<td data-v="{{ r.z }}">{{ vlabels[r.verdict] if r.verdict else '–' }}</td><td><button class="x" data-t="{{ r.token }}" title="Move to black list">✕</button></td></tr>
{% endfor %}</tbody></table></div>

{% if rep.excluded %}<details><summary>⚠️ Verify first ({{ rep.excluded|length }} not modelled)</summary><div class="box"><table><tr><th>Ad</th><th>Price</th><th>Why</th></tr>
{% for r in rep.excluded %}<tr><td class="t" dir="auto"><a href="https://divar.ir/v/{{ r.token }}" target="_blank" rel="noopener">{{ r.title or r.token }}</a></td><td>{{ r.price|m if r.price else '–' }}</td><td class="mut" style="white-space:normal">{{ r.reason }}{% if r.hint %} · {{ r.hint }}{% endif %}</td></tr>{% endfor %}</table></div></details>{% endif %}

<details><summary>💰 Price guide (brand × year)</summary><div class="box"><table><tr><th>Brand</th><th>Year</th><th>Ads</th><th>Typical km</th><th>Median</th><th>Middle half</th></tr>
{% for g in rep.guide %}<tr><td>{{ g.brand }}</td><td>{{ g.year }}</td><td>{{ g.n }}</td><td>{{ '{:,.0f}'.format(g.km) }}</td><td>{{ '%.0f'|format(g.median_M) }}M</td><td class="mut">{{ '%.0f'|format(g.lo_M) }}–{{ '%.0f'|format(g.hi_M) }}M</td></tr>{% endfor %}</table></div></details>
</main><div id="toast" hidden></div><script>
const PTS={{ pts|tojson }},M={{ rep.models|tojson }},JY={{ rep.jy }};
const h=document.documentElement,tb=document.getElementById('th'),$=id=>document.getElementById(id);
if(localStorage.t)h.dataset.theme=localStorage.t;
const dark=()=>(h.dataset.theme||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light'))=='dark';
tb.textContent=dark()?'☀️':'🌙';
tb.onclick=()=>{h.dataset.theme=dark()?'light':'dark';localStorage.t=h.dataset.theme;tb.textContent=dark()?'☀️':'🌙'};
// filters (brand chips + action chips/KPIs) apply to cards and table rows
const F={brand:'',act:''};
const vis=()=>document.querySelectorAll('[data-brand]').forEach(el=>el.hidden=!!el.dataset.gone||!((!F.brand||el.dataset.brand===F.brand)&&(!F.act||el.dataset.act===F.act)));
document.addEventListener('click',e=>{const c=e.target.closest('[data-g]');if(!c)return;F[c.dataset.g]=c.dataset.v;
document.querySelectorAll('[data-g]').forEach(x=>x.classList.toggle('on',F[x.dataset.g]===x.dataset.v));vis()});
// sortable table
document.querySelectorAll('#tb th[data-i]').forEach(th=>th.onclick=()=>{const i=+th.dataset.i,d=th.dataset.d==='1'?-1:1;th.dataset.d=d;
const body=th.closest('table').tBodies[0];[...body.rows].sort((a,b)=>d*(a.cells[i].dataset.v-b.cells[i].dataset.v)).forEach(r=>body.append(r))});
// dismiss -> black_list, with undo
const setStatus=async(t,s)=>(await fetch('/status/'+t,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({status:s})})).ok;
const show=(t,on)=>{document.querySelectorAll('[data-tok="'+t+'"]').forEach(el=>{if(on)delete el.dataset.gone;else el.dataset.gone='1'});vis()};
let tm;document.addEventListener('click',async e=>{const x=e.target.closest('.x');if(!x)return;const t=x.dataset.t;
if(!await setStatus(t,'black_list'))return alert('Update failed');show(t,false);
const el=$('toast');el.innerHTML='Moved to black list <button>Undo</button>';el.hidden=false;clearTimeout(tm);tm=setTimeout(()=>el.hidden=true,6000);
el.querySelector('button').onclick=async()=>{if(await setStatus(t,'watch_list')){show(t,true);el.hidden=true}}});
// "check an ad" calculator: same model as the server
const V=[[-1,'🟢 great value'],[-.5,'🟡 good'],[.5,'⚪ fair'],[1,'🟠 pricey'],[1e9,'🔴 overpriced']],pos=r=>Math.max(0,Math.min(100,(r-.7)/.6*100));
function calc(){const m=M[$('cb').value],y=+$('cy').value,k=+$('ck').value,p=+$('cp').value*1e6,o=$('cr');
if(!(y&&k&&p)){o.innerHTML='<span class="mut">Enter year, km and price.</span>';return}
if(!m.ok){o.textContent='Not enough ads for a model yet (median '+Math.round(m.median/1e6)+'M).';return}
const e=Math.exp(m.a+m.b*Math.max(JY-y,0)+m.c*k/1e4),z=Math.log(p/e)/m.sigma,g=Math.round((p-e)/e*100),lo=e*Math.exp(-m.sigma),hi=e*Math.exp(m.sigma),f=x=>Math.round(x/1e6)+'M';
o.innerHTML='<b>'+V.find(v=>z<=v[0])[1]+'</b> · asking '+f(p)+' is '+Math.abs(g)+'% '+(g<=0?'below':'above')+' the expected '+f(e)+' <span class="mut">(fair range '+f(lo)+' – '+f(hi)+')</span>'+
'<div class="track"><i class="band" style="left:'+pos(lo/e)+'%;width:'+(pos(hi/e)-pos(lo/e))+'%"></i><i class="tick" style="left:50%"></i><i class="dot" style="left:'+pos(p/e)+'%"></i></div>'+
(z<=-.5?'<span class="mut">Cheap: before driving over, read the description for repaint, accident or repair.</span>':'')}
['cb','cy','ck','cp'].forEach(id=>$(id).oninput=calc);calc();
// scatter: asking vs expected
(function(){const s=$('ch'),W=760,H=300,L=44,B=28,T=22,R=12,v=PTS.flatMap(p=>[p.x,p.y]);if(!v.length)return;
const lo=Math.floor(Math.min(...v)/50)*50,hi=Math.ceil(Math.max(...v)/50)*50,X=a=>L+(a-lo)/(hi-lo)*(W-L-R),Y=a=>H-B-(a-lo)/(hi-lo)*(H-B-T),esc=t=>t.replace(/&/g,'&amp;').replace(/</g,'&lt;');let o='';
for(let t=lo;t<=hi;t+=50)o+='<line class="g" x1="'+L+'" x2="'+(W-R)+'" y1="'+Y(t)+'" y2="'+Y(t)+'"/><text class="ax" x="'+(L-6)+'" y="'+(Y(t)+3)+'" text-anchor="end">'+t+'</text><text class="ax" x="'+X(t)+'" y="'+(H-12)+'" text-anchor="middle">'+t+'</text>';
o+='<polygon class="below" points="'+X(lo)+','+Y(lo)+' '+X(hi)+','+Y(hi)+' '+X(hi)+','+Y(lo)+'"/><line class="id" x1="'+X(lo)+'" y1="'+Y(lo)+'" x2="'+X(hi)+'" y2="'+Y(hi)+'"/>'+
'<text class="ax" x="'+(W-R)+'" y="'+(H-1)+'" text-anchor="end">expected price (M)</text><text class="ax" x="2" y="9">asking (M)</text>';
o+=PTS.map(p=>'<circle class="p '+(p.a||'o')+'" r="4.5" cx="'+X(p.x)+'" cy="'+Y(p.y)+'" data-k="'+p.k+'"><title>'+esc(p.t)+' — '+p.y+'M vs '+p.x+'M</title></circle>').join('');
s.innerHTML=o;s.onclick=e=>{const c=e.target.closest('circle');if(c)open('https://divar.ir/v/'+c.dataset.k)}})();
</script></body></html>"""