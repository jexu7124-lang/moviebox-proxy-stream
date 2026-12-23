"""
MovieBox Online -- Stremio STREAM-ONLY addon (4x verified proxy pool).

  * All upstream site calls go through a continuously refreshed, verified
    free proxy pool; platform tokens are minted through proxy exits.
  * Playback URLs are CDN-direct signed links -- the user streams directly
    from the CDN, the proxy never carries media bytes.
  * Manifest exposes only the `stream` resource; full /configure UI supports
    up to 4K (2160p), multi-language audio selection, sorting and labels.

Run:  PORT=7000 python addon.py
Install: http://localhost:7000/manifest.json  or  /configure
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse, parse_qs

from moviebox import MovieBoxClient, TTL, lang_of, _norm
from proxy_pool import ProxyPool, NoVerifiedProxy, SITE

PORT = int(os.environ.get("PORT", "7000"))
HOST = os.environ.get("HOST", "0.0.0.0")
VERSION = "2.0.0"
BOOT_TS = time.time()
BUILD_HASH = __import__("hashlib").sha256(
    b"|".join(open(os.path.join(os.path.dirname(__file__), f), "rb").read()
             for f in ("addon.py", "moviebox.py", "proxy_pool.py"))
).hexdigest()[:12]
ADDON_ID = "com.movieboxonline.proxy.streams"
ADDON_NAME = "MovieBox Online · 4K Proxy Streams"
DEADLINE = float(os.environ.get("MB_DEADLINE", "9.0"))
FULL_BUDGET = float(os.environ.get("MB_FULL_BUDGET", "35"))
WORKERS = int(os.environ.get("MB_WORKERS", "16"))
MAX_CANDIDATES = int(os.environ.get("MB_MAX_CANDIDATES", "30"))
SAFETY_MAX = int(os.environ.get("MB_MAX_STREAMS", "250"))

POOL = ProxyPool()
MB = MovieBoxClient(POOL)
ANSWER_CACHE = TTL()
BUILD_LOCK = threading.Lock()
_BUILDING: set = set()

IMDB = re.compile(r"^(tt\d+)(?::(\d{1,3}):(\d{1,4}))?$")

# max_streams = 0 -> ALL streams. langs = [] -> ALL languages.
DEFAULT_CFG = {
    "min_res": 0,
    "max_streams": 0,
    "include_dubs": True,
    "include_subs": True,
    "langs": [],
    "lang": "all",
    "sort": "quality",
    "style": "detailed",
}

AUDIO_LANGS = [
    ("", "Original"), ("english", "English"), ("hindi", "Hindi"),
    ("bangla", "Bangla"), ("tamil", "Tamil"), ("telugu", "Telugu"),
    ("malayalam", "Malayalam"), ("kannada", "Kannada"), ("punjabi", "Punjabi"),
    ("urdu", "Urdu"), ("spanish", "Spanish"), ("french", "French"),
    ("portuguese", "Portuguese"), ("russian", "Russian"), ("arabic", "Arabic"),
    ("turkish", "Turkish"), ("indonesian", "Indonesian"), ("korean", "Korean"),
    ("japanese", "Japanese"), ("chinese", "Chinese"), ("german", "German"),
    ("italian", "Italian"), ("filipino", "Filipino"), ("kurdish", "Kurdish"),
]


# ------------------------------------------------------------------ config
def decode_cfg(raw: str) -> dict:
    if not raw:
        return dict(DEFAULT_CFG)
    try:
        s = raw + "=" * (-len(raw) % 4)
        obj = json.loads(base64.urlsafe_b64decode(s.encode()).decode())
        cfg = dict(DEFAULT_CFG)
        for k in DEFAULT_CFG:
            if k in obj:
                cfg[k] = obj[k]
        cfg["min_res"] = max(0, min(4320, int(cfg["min_res"] or 0)))
        cfg["max_streams"] = max(0, min(SAFETY_MAX, int(cfg["max_streams"] or 0)))
        cfg["include_dubs"] = bool(cfg["include_dubs"])
        cfg["include_subs"] = bool(cfg["include_subs"])
        cfg["lang"] = str(cfg["lang"] or "all").lower()
        langs = cfg["langs"]
        if not isinstance(langs, list):
            langs = [langs] if isinstance(langs, str) and langs else []
        cfg["langs"] = sorted({str(x).lower() for x in langs if str(x).strip()})
        cfg["sort"] = cfg["sort"] if cfg["sort"] in ("quality", "size", "language") else "quality"
        cfg["style"] = cfg["style"] if cfg["style"] in ("clean", "detailed", "technical") else "detailed"
        return cfg
    except Exception:
        return dict(DEFAULT_CFG)


def encode_cfg(cfg: dict) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(cfg, separators=(",", ":")).encode()
    ).decode().rstrip("=")


def manifest(cfg_b64: str = "") -> dict:
    return {
        "id": ADDON_ID,
        "version": VERSION,
        "name": ADDON_NAME,
        "description": ("Stream-only bridge for movieboxonline.org up to 4K. "
                        "4x verified free proxy pool fetches metadata/stream links; "
                        "video plays directly from the signed CDN."),
        "types": ["movie", "series"],
        "resources": ["stream"],
        "catalogs": [],
        "stream": [
            {"type": "movie", "idPrefix": "tt"},
            {"type": "series", "idPrefix": "tt"},
        ],
        "idPrefixes": ["tt"],
        "config": [],
        "behaviorHints": {"configurable": True, "configurationRequired": False},
    }


# ----------------------------------------------------------- stream resolve
def _quality_label(res: int, fmt: str) -> str:
    if res >= 4320:
        return "8K"
    if res >= 2160:
        return "4K"
    return f"{res}p" if res else ("HLS" if fmt.upper() == "HLS" else "HD")


def _card(s: dict, label: str, style: str) -> tuple[str, str]:
    q = _quality_label(s["res"], s["format"])
    codec = (s["codec"] or s["format"]).upper()
    size = f"{s['size'] / (1024 ** 3):.2f} GB" if s["size"] > 0 else ""
    lang = (label or "Original").strip().title()
    if style == "clean":
        return f"MovieBox Online · {q}", " • ".join(x for x in (lang, size) if x)
    if style == "technical":
        parts = [q, codec]
        if s["res"]:
            parts.append(f"{s['res']}p")
        if size:
            parts.append(size)
        parts += [lang, s["format"].upper()]
        return "MovieBox Online", " • ".join(parts)
    return f"MovieBox Online · {q}", " • ".join(
        x for x in (codec, size, lang) if x)


def _allowed_lang(c: dict, cfg: dict) -> bool:
    if cfg["langs"]:
        return c["lang"] in ("",) or c["lang"] in cfg["langs"]
    if cfg["lang"] != "all":
        return c["lang"] in ("", cfg["lang"])
    return True


def _resolve(ctype: str, imdb: str, se: int, ep: int, cfg: dict,
             budget: float = DEADLINE) -> tuple[list[dict], bool]:
    """Collect ALL stream rows across every resolution (up to 4K) and language."""
    t_end = time.time() + budget
    meta = MB.cinemeta(ctype, imdb, deadline=t_end)
    if not meta or not meta.get("name"):
        return [], True
    title, year = meta["name"], meta.get("year")

    cands = MB.search(title, ctype, year, deadline=t_end)
    if not cands:
        return [], True
    best = cands[0]["score"]
    core = _norm(cands[0]["title"])
    limit = cfg["max_streams"] or SAFETY_MAX

    found: dict[str, dict] = {}
    for c in cands:
        if len(found) >= MAX_CANDIDATES:
            break
        same_core = _norm(c["title"]) == core
        if found and not (same_core or c["score"] >= best - 12):
            continue
        found[c["subjectId"]] = {
            "subjectId": c["subjectId"], "detailPath": c["detailPath"],
            "title": c["title"], "lang": c.get("lang", ""),
            "label": c.get("label") or c.get("lang") or "Original",
            "is_sub": False, "score": c["score"],
        }

    def one(c: dict, c_se: int, c_ep: int) -> list[dict]:
        if ctype == "series":
            d = MB.detail(c["subjectId"], c["detailPath"], deadline=t_end)
            if not MB.season_ok(d, c_se, c_ep):
                return []
        streams = MB.play(c["subjectId"], c["detailPath"], c_se, c_ep,
                          deadline=t_end)
        label = str(c.get("label") or c.get("lang") or "Original")
        out = []
        for s in streams:
            if s["res"] and s["res"] < cfg["min_res"]:
                continue
            name, title_line = _card(s, label, cfg["style"])
            out.append({
                "name": name, "title": title_line, "url": s["url"],
                "_res": s["res"], "_size": s["size"],
                "_lang": c["lang"], "_label": label,
            })
        return out

    cards: list[dict] = []
    complete = True
    pending: dict = {}
    ex = ThreadPoolExecutor(max_workers=WORKERS)

    def add_play(c: dict):
        if c["is_sub"] and not cfg["include_subs"]:
            return
        if c["lang"] and not cfg["include_dubs"]:
            return
        if not _allowed_lang(c, cfg):
            return
        c_se, c_ep = (se, ep) if ctype == "series" else (0, 0)
        f = ex.submit(one, c, c_se, c_ep)
        pending[f] = ("play", c)

    def add_dubs(c: dict):
        f = ex.submit(MB.dubs, c["subjectId"], c["detailPath"], t_end)
        pending[f] = ("dub", c)

    try:
        # Play the primary candidates immediately, in parallel with dub lookup,
        # so no wall-clock budget is wasted waiting for __NUXT_DATA__.
        for c in list(found.values()):
            add_play(c)
        if len(found) < MAX_CANDIDATES and (cfg["include_dubs"] or cfg["include_subs"]):
            for c in list(found.values())[:3]:
                add_dubs(c)
        while pending and time.time() < t_end:
            try:
                done, _ = wait(pending, timeout=max(0.05, t_end - time.time()),
                               return_when=FIRST_COMPLETED)
            except TimeoutError:
                done = set()
            if not done:
                complete = False
                break
            for f in done:
                kind, c = pending.pop(f)
                try:
                    res = f.result()
                except Exception:
                    continue
                if kind == "play":
                    cards.extend(res)
                else:
                    for d in (res or []):
                        if len(found) >= MAX_CANDIDATES:
                            break
                        sid = d["subjectId"]
                        if sid in found:
                            if d.get("label") and d["label"] != "Original":
                                found[sid]["label"] = d["label"]
                                found[sid]["lang"] = d.get("lang") or found[sid]["lang"]
                                found[sid]["is_sub"] = bool(d.get("is_sub"))
                            continue
                        nc = {
                            "subjectId": sid, "detailPath": d["detailPath"],
                            "title": d.get("title") or title,
                            "lang": d.get("lang") or "",
                            "label": d.get("label") or "Original",
                            "is_sub": bool(d.get("is_sub")), "score": best,
                        }
                        found[sid] = nc
                        add_play(nc)
        if pending:
            complete = False
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    seen = set()
    uniq = []
    for c in cards:
        if c["url"] in seen:
            continue
        seen.add(c["url"])
        uniq.append(c)
    lang_order = {code: i for i, (code, _) in enumerate(AUDIO_LANGS)}
    if cfg["sort"] == "size":
        uniq.sort(key=lambda c: (-c["_size"], -c["_res"], c["_label"].lower()))
    elif cfg["sort"] == "language":
        uniq.sort(key=lambda c: (lang_order.get(c["_lang"], 99), -c["_res"]))
    else:
        order = {"": 0, cfg["lang"]: 1}
        uniq.sort(key=lambda c: (-c["_res"],
                                 order.get(c["_lang"], 5) if c["_lang"] else 0,
                                 c["_label"].lower()))
    return ([{"name": c["name"], "title": c["title"], "url": c["url"]}
             for c in uniq[:limit]], complete)


def _background_fill(ctype: str, imdb: str, se: int, ep: int,
                     cfg: dict, key: tuple):
    try:
        full, _ = _resolve(ctype, imdb, se, ep, cfg, budget=FULL_BUDGET)
        if full:
            ANSWER_CACHE.put(key, full, 1200)
    except Exception:
        pass


def stream_answer(ctype: str, imdb: str, se: int, ep: int, cfg: dict) -> tuple[list[dict], bool]:
    key = (ctype, imdb, se, ep, encode_cfg(cfg))
    hit, val = ANSWER_CACHE.get(key)
    if hit:
        return val, False
    with BUILD_LOCK:
        active = key in _BUILDING
        if not active:
            _BUILDING.add(key)
    try:
        streams, complete = _resolve(ctype, imdb, se, ep, cfg, budget=DEADLINE)
        ANSWER_CACHE.put(key, streams,
                         1200 if complete and streams else (2 if streams else 0))
        if not complete or not streams:
            threading.Thread(target=_background_fill,
                             args=(ctype, imdb, se, ep, cfg, key),
                             daemon=True).start()
        return streams, not complete
    except NoVerifiedProxy:
        threading.Thread(target=POOL.top_up, daemon=True).start()
        return [], False
    finally:
        with BUILD_LOCK:
            _BUILDING.discard(key)


def _diagnose(ctype: str, imdb: str, se: int, ep: int) -> dict:
    out = {"meta": None, "search": 0, "dubs": 0, "plays": []}
    meta = MB.cinemeta(ctype, imdb)
    out["meta"] = meta
    if not meta:
        return out
    cands = MB.search(meta["name"], ctype, meta.get("year"))
    out["search"] = len(cands)
    if not cands:
        return out
    dubs = MB.dubs(cands[0]["subjectId"], cands[0]["detailPath"])
    out["dubs"] = len(dubs)
    for c in (cands[:3] + dubs[:6]):
        c_se, c_ep = (se, ep) if ctype == "series" else (0, 0)
        p = MB.play(c["subjectId"], c["detailPath"], c_se, c_ep)
        out["plays"].append({"title": c.get("label") or c.get("title"),
                             "sid": c["subjectId"], "streams": len(p)})
    return out


# --------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MovieBoxProxyAddon/" + VERSION

    def log_message(self, fmt, *args):
        if os.environ.get("MB_LOG", "info") != "quiet":
            super().log_message(fmt, *args)

    def _send(self, code: int, body, ctype="application/json; charset=utf-8",
              extra: dict | None = None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("X-Proxy-Only", "1")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Accel-Expires", "0")
        for k, v in (extra or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200, extra=None):
        self._send(code, json.dumps(obj, separators=(",", ":"), ensure_ascii=False),
                   extra=extra)

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        try:
            cfg_b64, rest = "", path
            if path.startswith("/c/"):
                parts = path.split("/", 3)
                cfg_b64 = parts[2] if len(parts) > 2 else ""
                rest = "/" + (parts[3] if len(parts) > 3 else "")
            cfg = decode_cfg(cfg_b64)

            if rest == "/manifest.json":
                return self._json(manifest(cfg_b64))
            if rest == "/":
                if "stremio" in qs:
                    return self._json(manifest(cfg_b64))
                return self._landing(cfg_b64)
            if rest == "/configure":
                return self._configure(cfg_b64, qs)
            if rest == "/health":
                st = POOL.state()
                return self._json({
                    "ok": st["healthy_exits"] > 0,
                    "addon": ADDON_NAME,
                    "version": VERSION,
                    "mode": "proxy-only",
                    "boot": BOOT_TS,
                    "now": time.time(),
                    "pid": os.getpid(),
                    "threads": sorted(t.name for t in threading.enumerate()),
                    "build": BUILD_HASH,
                    "cache": {
                        "answers": len(ANSWER_CACHE),
                        "meta": len(MB.meta_cache),
                        "search": len(MB.search_cache),
                        "play": len(MB.play_cache),
                        "dubs": len(MB.dub_cache),
                    },
                    "pool": st,
                }, 200 if st["healthy_exits"] > 0 else 503)
            if rest == "/debug/pool":
                return self._json(POOL.state())
            if rest == "/debug/resolve":
                ctype = qs.get("type", ["movie"])[0]
                raw_id = qs.get("id", [""])[0]
                im = IMDB.match(raw_id)
                if not im or ctype not in ("movie", "series"):
                    return self._json({"err": "use ?type=movie&id=tt..."}, 400)
                return self._json(_diagnose(ctype, im.group(1),
                                            int(im.group(2) or 1),
                                            int(im.group(3) or 1)))

            m = re.fullmatch(r"/stream/(movie|series)/([^/]+)\.json", rest)
            if m:
                ctype, raw_id = m.group(1), unquote(m.group(2))
                im = IMDB.match(raw_id)
                if not im:
                    return self._json({"streams": []})
                se, ep = int(im.group(2) or 1), int(im.group(3) or 1)
                st = POOL.state()
                streams, building = stream_answer(ctype, im.group(1), se, ep, cfg)
                return self._json(
                    {"streams": streams},
                    extra={
                        "Cache-Control": "public, max-age=600",
                        "X-Proxy-Exits": st["healthy_exits"],
                        "X-Stream-Verified": st["stream_verified_exits"],
                        "X-Building": "1" if building else "0",
                    },
                )
            return self._json({"err": "not found"}, 404)
        except Exception as exc:
            traceback.print_exc()
            return self._json({"err": type(exc).__name__, "streams": []}, 500)

    # ---------------------------------------------------------------- pages
    def _landing(self, cfg_b64: str):
        st = POOL.state()
        proto = self.headers.get("X-Forwarded-Proto", "http")
        origin = f"{proto}://{self.headers.get('Host', f'localhost:{PORT}')}"
        install = (f"{origin}/c/{cfg_b64}/manifest.json"
                   if cfg_b64 else f"{origin}/manifest.json")
        stremio = "stremio://" + install.split("://", 1)[1]
        page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{ADDON_NAME}</title><style>
*{{box-sizing:border-box}}body{{background:#0b0e14;color:#e8ecf4;font:15px/1.6 system-ui,sans-serif;max-width:820px;margin:32px auto;padding:0 20px}}
h1{{font-size:26px;margin-bottom:4px}}.sub{{color:#8b95a9;margin-top:0}}
.card{{background:#141923;border:1px solid #252d3d;border-radius:14px;padding:20px 24px;margin:16px 0}}
.btn{{display:inline-block;background:#00c46a;color:#04190e;text-decoration:none;font-weight:700;padding:11px 20px;border-radius:9px;margin:10px 8px 0 0}}
.btn2{{background:#222b3d;color:#dbe3f2}}code{{background:#1d2433;padding:4px 8px;border-radius:6px;word-break:break-all;font-size:13px}}
.ok{{color:#3ee08f}}.warn{{color:#ffb454}}a{{color:#7ec8ff}}
</style></head><body>
<h1>{ADDON_NAME}</h1><p class="sub">Stream-only Stremio addon for {SITE} — up to 4K, all languages</p>
<div class="card"><b>4× Verified free proxy pool</b><br>
Healthy exits: <span class="{'ok' if st['healthy_exits'] else 'warn'}">{st['healthy_exits']}</span>
 / {st['pool_capacity']} (stream-verified: {st['stream_verified_exits']})<br>
Continuous harvests: {st['harvests']} (every {st['harvest_every_sec']}s) · top-ups: {st['topups']} (every {st['topup_every_sec']}s)<br>
Proxy-only tokens minted: {st['tokens_minted_through_proxies']} · mode: <code>{html.escape(st['mode'])}</code></div>
<div class="card"><b>Install in Stremio</b><br>
<a class="btn" href="{html.escape(stremio)}">Add to Stremio</a>
<a class="btn btn2" href="/configure">⚙ Configure (4K / Languages)</a><br><br>
<code>{html.escape(install)}</code></div>
<div class="card"><a href="/health">/health</a> · <a href="/debug/pool">/debug/pool</a> · <a href="/debug/resolve?type=movie&amp;id=tt1160419">/debug/resolve</a></div>
</body></html>"""
        return self._send(200, page, "text/html; charset=utf-8")

    def _configure(self, cfg_b64: str, qs: dict):
        cfg = decode_cfg(qs.get("config", [cfg_b64])[0] if qs else cfg_b64)
        lang_chips = "".join(
            f'<label class="chip"><input type="checkbox" name="lang" value="{code}"'
            f'{" checked" if (cfg["langs"] and code in cfg["langs"]) or (not cfg["langs"] and cfg["lang"] == "all") else ""}>'
            f'{html.escape(name)}</label>'
            for code, name in AUDIO_LANGS
        )
        selected = ", ".join(
            name for code, name in AUDIO_LANGS
            if (cfg["langs"] and code in cfg["langs"]) or (not cfg["langs"] and cfg["lang"] == "all")
        )
        page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Configure · {ADDON_NAME}</title><style>
*{{box-sizing:border-box}}
body{{background:#0b0e14;color:#e8ecf4;font:14px/1.55 system-ui,-apple-system,sans-serif;margin:0;padding:28px 20px}}
.wrap{{max-width:1120px;margin:auto;display:grid;grid-template-columns:1.25fr .85fr;gap:22px}}
@media(max-width:840px){{.wrap{{grid-template-columns:1fr}}}}
h1{{font-size:24px;margin:0 0 2px}}.sub{{color:#8b95a9;margin:0 0 20px}}
.card{{background:#141923;border:1px solid #252d3d;border-radius:14px;padding:20px 22px;margin-bottom:18px}}
.card h2{{font-size:14px;text-transform:uppercase;letter-spacing:.09em;color:#8fa3c2;margin:0 0 14px}}
.row{{display:flex;gap:14px;flex-wrap:wrap}}.field{{flex:1;min-width:160px;margin-bottom:12px}}
label.lbl{{display:block;color:#b9c5d8;font-weight:600;margin-bottom:5px;font-size:13px}}
select,input[type=number]{{width:100%;background:#1b2231;color:#eef2fa;border:1px solid #313c52;border-radius:8px;padding:9px 11px;font:inherit}}
.chips{{display:flex;flex-wrap:wrap;gap:7px}}
.chip{{display:inline-flex;align-items:center;gap:6px;background:#1b2231;border:1px solid #313c52;border-radius:999px;padding:5px 11px;cursor:pointer;font-size:12.5px;user-select:none}}
.chip:has(input:checked){{background:#0f3a2a;border-color:#00c46a;color:#8ff3c4}}
.chip input{{accent-color:#00c46a;margin:0}}
.toggle{{display:flex;align-items:center;gap:8px;margin:7px 0;cursor:pointer}}
.toggle input{{accent-color:#00c46a}}
.btn{{display:inline-block;background:#00c46a;color:#04190e;text-decoration:none;font-weight:700;padding:11px 20px;border-radius:9px;cursor:pointer;border:0;font:inherit}}
.btn2{{background:#222b3d;color:#dbe3f2}}
.urlbox{{background:#0e131d;border:1px solid #2a3447;border-radius:8px;padding:10px 12px;word-break:break-all;font:12px/1.5 monospace;color:#8ff3c4;margin:12px 0}}
.preview{{background:#1e2535;border:1px solid #33405a;border-radius:10px;padding:12px 14px;margin:10px 0;display:flex;gap:12px;align-items:center}}
.badge{{background:#00c46a;color:#04190e;font-weight:800;border-radius:6px;padding:4px 8px;font-size:12px}}
.note{{color:#8b95a9;font-size:12px}}a{{color:#7ec8ff}}
</style></head><body>
<div class="wrap"><div>
<h1>⚙ MovieBox Online · Stream Configuration</h1>
<p class="sub">4K up to 2160p · all languages · 4× verified proxy pool · CDN-direct playback</p>
<form id="f">
<div class="card"><h2>Quality &amp; Streams</h2><div class="row">
<div class="field"><label class="lbl">Minimum quality</label><select name="min_res">
<option value="0">All (360p → 4K 2160p)</option>
<option value="480">480p and above</option>
<option value="720">720p HD and above</option>
<option value="1080">1080p Full HD and above</option>
<option value="2160">4K (2160p) only</option></select></div>
<div class="field"><label class="lbl">Max streams (0 = ALL)</label><input name="max_streams" type="number" value="{cfg['max_streams']}" min="0" max="250"></div>
<div class="field"><label class="lbl">Sort by</label><select name="sort">
<option value="quality">Highest quality first</option><option value="size">Largest file first</option><option value="language">By language</option></select></div>
<div class="field"><label class="lbl">Stream label style</label><select name="style">
<option value="detailed">Detailed (codec • size • lang)</option><option value="clean">Clean (quality • lang)</option><option value="technical">Technical (all tags)</option></select></div>
</div></div>
<div class="card"><h2>Audio Language Selection</h2>
<div class="chips" id="chips">{lang_chips}</div>
<p class="note">No language selected = ALL languages. Original audio is always included.</p>
<label class="toggle"><input type="checkbox" name="include_dubs" {"checked" if cfg["include_dubs"] else ""}> Include dubbed audio versions (Hindi, Spanish, French, ptBR…)</label>
<label class="toggle"><input type="checkbox" name="include_subs" {"checked" if cfg["include_subs"] else ""}> Include subtitle-only versions</label>
</div>
<div class="card"><button class="btn" type="submit">Generate Install Link</button>
<button class="btn btn2" type="button" id="copy">Copy URL</button></div>
</form></div>
<div>
<div class="card"><h2>Stremio Preview</h2>
<div class="preview"><span class="badge">4K</span><div><div id="pv-name">MovieBox Online · 4K</div><div class="note" id="pv-title">H264 • 2.17 GB • Hindi Dub</div></div></div>
<div class="preview"><span class="badge">1080p</span><div><div id="pv-name2">MovieBox Online · 1080p</div><div class="note">H264 • 1.80 GB • Original</div></div></div>
<p class="note">Selected audio: <span id="pv-lang">{html.escape(selected)}</span></p></div>
<div class="card"><h2>Install URL</h2><div class="urlbox" id="out">Choose options and click Generate</div>
<a class="btn" id="install" href="#">Add to Stremio</a>
<p class="note" style="margin-top:14px">Every call is routed through the verified proxy pool; your player streams directly from the signed CDN.</p></div>
</div></div>
<script>
const b64=o=>btoa(JSON.stringify(o)).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
const f=document.getElementById('f');
f.min_res.value='{cfg["min_res"]}';f.sort.value='{cfg["sort"]}';f.style.value='{cfg["style"]}';
const choose=(all)=>{{document.querySelectorAll('#chips input').forEach(i=>i.checked=all||i.value==='')}};
if(!{str(bool(cfg['langs'])).lower()}) choose(true);
f.addEventListener('change',()=>{{
  const ls=[...document.querySelectorAll('#chips input:checked')].map(i=>i.value).filter(Boolean);
  document.getElementById('pv-lang').textContent=ls.length?ls.join(', '):'All languages';
}});
f.addEventListener('submit',e=>{{e.preventDefault();
  const d=new FormData(f);
  const cfg={{min_res:+d.get('min_res'),max_streams:+d.get('max_streams'),
    include_dubs:d.has('include_dubs'),include_subs:d.has('include_subs'),
    langs:[...document.querySelectorAll('#chips input:checked')].map(i=>i.value).filter(Boolean),
    lang:'all',sort:d.get('sort'),style:d.get('style')}};
  const url=location.origin+'/c/'+b64(cfg)+'/manifest.json';
  document.getElementById('out').textContent=url;
  document.getElementById('install').href='stremio://'+url.replace(/^https?:\\/\\//,'');
}});
document.getElementById('copy').addEventListener('click',()=>{{
  navigator.clipboard&&navigator.clipboard.writeText(document.getElementById('out').textContent);
}});
</script></body></html>"""
        return self._send(200, page, "text/html; charset=utf-8")


def main():
    POOL.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"{ADDON_NAME} v{VERSION} on http://{HOST}:{PORT}/manifest.json", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
