"""
movieboxonline.org upstream client.

All network calls go through ProxyPool (proxy-only). Playback URLs returned
to Stremio are the site's signed CDN URLs, so the *user* streams directly
from the CDN -- the proxy never carries media bytes.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

import requests

from proxy_pool import ProxyPool, SITE, UA, TZ

CINEMETA = os.environ.get("MB_CINEMETA", "https://v3-cinemeta.strem.io")
SEARCH_PATH = "/wefeed-h5api-bff/subject/search"
DETAIL_PATH = "/wefeed-h5api-bff/detail"
PLAY_PATH = "/wefeed-h5api-bff/subject/play"

_SEASON_RE = re.compile(r"\s*S\d+(?:\s*[-–]\s*S?\d+)?\s*$", re.I)
_BRACKET_RE = re.compile(r"\s*[\[\(][^\]\)]*[\]\)]")
_NONALNUM = re.compile(r"[^a-z0-9]+")
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")

LANG_WORDS = (
    "english", "hindi", "bangla", "bengali", "tamil", "telugu", "punjabi",
    "malayalam", "marathi", "kannada", "urdu", "russian", "chinese",
    "mandarin", "cantonese", "korean", "japanese", "spanish", "portuguese",
    "arabic", "turkish", "french", "german", "italian", "filipino",
    "indonesian", "esla", "ptbr",
)
LANGS = {
    "bengali": "bangla", "mandarin": "chinese", "cantonese": "chinese",
    "ptbr": "portuguese (br)", "esla": "spanish (latam)",
}
_JUNK = re.compile(r"\b(trailer|teaser|recap|review|explained|full movie|cam)\b", re.I)


class TTL:
    def __init__(self):
        self.d: dict = {}
        self.lock = __import__("threading").Lock()

    def get(self, key):
        with self.lock:
            v = self.d.get(key)
            if not v:
                return False, None
            exp, val = v
            if time.time() > exp:
                del self.d[key]
                return False, None
            return True, val

    def put(self, key, val, ttl):
        with self.lock:
            self.d[key] = (time.time() + ttl, val)
            if len(self.d) > 6000:
                now = time.time()
                for k in [k for k, (t, _) in self.d.items() if t < now]:
                    del self.d[k]

    def __len__(self):
        with self.lock:
            return len(self.d)


def _norm(t: str) -> str:
    t = _BRACKET_RE.sub(" ", t or "")
    t = _SEASON_RE.sub("", t)
    return _NONALNUM.sub(" ", t.lower()).strip()


def _compact(t: str) -> str:
    return _NONALNUM.sub("", (t or "").lower())


def lang_of(raw: str) -> str:
    scan = re.sub(r"[\[\]\(\)]", " ", raw or "")
    for w in LANG_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", scan, re.I):
            return LANGS.get(w, w)
    return ""


def _year_of(s: str) -> int | None:
    m = _YEAR_RE.search(s or "")
    return int(m.group(0)) if m else None


def title_score(want: str, got: str, year: int | None = None,
                got_date: str = "") -> float:
    """Fuzzy match that handles 'MobLand' <-> 'Mob Land', 'S1-S4', '[Hindi]'."""
    if _JUNK.search(got or ""):
        return 0.0
    a, b = _norm(want), _norm(got)
    if not a or not b:
        return 0.0
    ca, cb = _compact(want), _compact(got)
    score = 0.0
    if a == b or ca == cb:
        score = 100.0
    elif ca in cb or cb in ca:
        ratio = min(len(ca), len(cb)) / max(len(ca), len(cb), 1)
        score = 62.0 + 28.0 * ratio
    else:
        ta, tb = set(a.split()), set(b.split())
        if ta and tb:
            jac = len(ta & tb) / len(ta | tb)
            contained = len(ta & tb) / min(len(ta), len(tb))
            score = max(jac * 65.0, contained * 52.0)
            if contained >= 0.75:
                score += 8.0
    if score < 40:
        return 0.0
    gy = _year_of(got_date)
    if year and gy:
        score += 10.0 if abs(gy - year) <= 1 else -14.0
    # Prefer the un-suffixed original row over a dub row on equal score.
    if lang_of(got):
        score -= 2.0
    return score


class MovieBoxClient:
    def __init__(self, pool: ProxyPool):
        self.pool = pool
        self.meta_cache = TTL()
        self.search_cache = TTL()
        self.detail_cache = TTL()
        self.play_cache = TTL()
        self.dub_cache = TTL()

    # ------------------------------------------------------------- headers
    @staticmethod
    def _hdrs(referer: str = "", kind: str = "api") -> dict:
        h = {
            "Accept": "application/json",
            "User-Agent": UA,
            "X-Client-Info": json.dumps({"timezone": TZ}),
        }
        if kind == "api":
            h.update({
                "Content-Type": "application/json",
                "Origin": SITE,
                "Referer": referer or SITE + "/",
                "X-Source": "h5",
            })
        if referer:
            h["Referer"] = referer
        return h

    # ------------------------------------------------------------ Cinemeta
    def cinemeta(self, ctype: str, imdb: str, deadline: float | None = None) -> dict | None:
        key = (ctype, imdb)
        hit, val = self.meta_cache.get(key)
        if hit:
            return val
        url = f"{CINEMETA}/meta/{ctype}/{imdb}.json"
        ok = lambda resp: bool((resp.json() or {}).get("meta", {}).get("name"))
        # Prefer the verified proxy pool; Cinemeta is public title metadata
        # (not site content), so allow a direct fallback if proxies fail.
        r = self.pool.request(
            "GET", url, headers={"Accept": "application/json", "User-Agent": UA},
            timeout=5, attempts=2, needs_token=False, set_auth=False,
            accept=ok, deadline=deadline,
        )
        if r is None:
            try:
                tmo = 5 if deadline is None else min(5.0, max(0.5, deadline - time.time()))
                direct = requests.get(url, headers={"Accept": "application/json",
                                                    "User-Agent": UA}, timeout=tmo)
                if direct.status_code == 200 and ok(direct):
                    r = direct
            except Exception:
                pass
        meta = None
        if r is not None:
            try:
                m = (r.json() or {}).get("meta") or {}
                if m.get("name"):
                    meta = {"name": m["name"], "year": _year_of(m.get("released") or m.get("year") or "")}
            except Exception:
                pass
        self.meta_cache.put(key, meta, 86400 if meta else 300)
        return meta

    # -------------------------------------------------------------- search
    def _search_raw(self, kw: str, stype: int, page: int = 1,
                    deadline: float | None = None) -> list[dict]:
        r = self.pool.request(
            "POST", SITE + SEARCH_PATH,
            json_body={"keyword": kw, "page": page, "perPage": 50,
                       "subjectType": stype, "tabId": "All"},
            headers=self._hdrs(kind="api"),
            timeout=3.5, attempts=2, needs_token=True, set_auth=True,
            accept=lambda resp: (resp.json() or {}).get("code") == 0,
            deadline=deadline,
        )
        if r is None:
            return []
        try:
            return (r.json().get("data") or {}).get("items") or []
        except Exception:
            return []

    def search(self, title: str, ctype: str, year: int | None = None,
               deadline: float | None = None) -> list[dict]:
        """Collect *all* matching rows (including language variants), no early stop."""
        stype = 1 if ctype == "movie" else 2
        key = (ctype, title.lower().strip(), year)
        hit, val = self.search_cache.get(key)
        if hit:
            return val

        base = _norm(title)
        queries = [base]
        compacted = _compact(base)
        if compacted and compacted != base.replace(" ", ""):
            queries.append(compacted)
        stripped = re.sub(r"^the\s+", "", base)
        if stripped and stripped not in queries:
            queries.append(stripped)

        found: dict[str, dict] = {}
        for q in queries[:1]:
            for page in (1,):
                if deadline and time.time() > deadline:
                    break
                items = self._search_raw(q, stype, page, deadline)
                if not items:
                    break
                for it in items:
                    sid = str(it.get("subjectId") or "")
                    dp = str(it.get("detailPath") or "")
                    name = str(it.get("title") or "").strip()
                    if not sid or not dp or not name:
                        continue
                    sc = title_score(title, name, year, it.get("releaseDate") or "")
                    if sc <= 0:
                        continue
                    prev = found.get(sid)
                    if not prev or sc > prev["score"]:
                        found[sid] = {
                            "subjectId": sid,
                            "detailPath": dp,
                            "title": name,
                            "releaseDate": str(it.get("releaseDate") or ""),
                            "lang": lang_of(name),
                            "score": sc,
                        }
                if len(items) < 45:
                    break
        # Fallback only when the primary query found nothing.
        if not found:
            for q in queries[1:]:
                for page in (1, 2):
                    if deadline and time.time() > deadline:
                        break
                    items = self._search_raw(q, stype, page, deadline)
                    for it in items:
                        sid = str(it.get("subjectId") or "")
                        dp = str(it.get("detailPath") or "")
                        name = str(it.get("title") or "").strip()
                        if not sid or not dp or not name:
                            continue
                        sc = title_score(title, name, year, it.get("releaseDate") or "")
                        if sc > 0 and sid not in found:
                            found[sid] = {
                                "subjectId": sid, "detailPath": dp, "title": name,
                                "releaseDate": str(it.get("releaseDate") or ""),
                                "lang": lang_of(name), "score": sc,
                            }
                    if items and len(items) >= 45:
                        continue
                    break
                if found:
                    break

        out = sorted(found.values(), key=lambda x: -x["score"])
        if out or not (deadline and time.time() >= deadline):
            self.search_cache.put(key, out, 1800 if out else 20)
        return out

    # -------------------------------------------------------------- dubs
    @staticmethod
    def _parse_nuxt_dubs(text: str) -> list[dict]:
        """Decode Nuxt __NUXT_DATA__ devalue payload -> all audio/sub variants."""
        m = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>',
                      text, re.S)
        if not m:
            return []
        try:
            arr = json.loads(m.group(1))
        except Exception:
            return []
        if not isinstance(arr, list):
            return []

        def ref(v):
            return arr[v] if isinstance(v, int) and 0 <= v < len(arr) else v

        out = []
        for obj in arr:
            if not (isinstance(obj, dict) and "subjectId" in obj
                    and "lanName" in obj and "detailPath" in obj):
                continue
            sid = str(ref(obj["subjectId"]) or "")
            dp = str(ref(obj["detailPath"]) or "")
            label = str(ref(obj["lanName"]) or "").strip()
            code = str(ref(obj.get("lanCode")) or "").strip()
            if not sid or not dp or not label:
                continue
            lang = lang_of(code) or lang_of(label)
            out.append({
                "subjectId": sid,
                "detailPath": dp,
                "title": label,
                "label": "Original" if "original" in label.lower() else label,
                "lang": lang,
                "is_sub": ref(obj.get("type")) == 1,
                "score": 100.0,
            })
        return out

    def dubs(self, sid: str, dp: str, deadline: float | None = None) -> list[dict]:
        """Fetch every language variant listed on the title's detail page."""
        key = (sid, dp)
        hit, val = self.dub_cache.get(key)
        if hit:
            return val
        out = []
        for seg in ("movies", "tv"):
            if deadline and time.time() > deadline:
                break
            r = self.pool.request(
                "GET", f"{SITE}/{seg}/{dp}",
                headers={"Accept": "text/html", "User-Agent": UA},
                timeout=3.5, attempts=2, needs_token=False, set_auth=False,
                accept=lambda resp: '"__NUXT_DATA__"' in resp.text,
                deadline=deadline,
            )
            if r is None:
                continue
            out = self._parse_nuxt_dubs(r.text)
            if out:
                break
        if out or not (deadline and time.time() >= deadline):
            self.dub_cache.put(key, out, 1800 if out else 20)
        return out

    # -------------------------------------------------------------- detail
    def detail(self, sid: str, dp: str, deadline: float | None = None) -> dict | None:
        key = (sid, dp)
        hit, val = self.detail_cache.get(key)
        if hit:
            return val
        r = self.pool.request(
            "GET", SITE + DETAIL_PATH,
            params={"subjectId": sid, "detailPath": dp},
            headers=self._hdrs(referer=f"{SITE}/movies/{dp}"),
            timeout=5, attempts=3, needs_token=False, set_auth=False,
            accept=lambda resp: bool((resp.json().get("data") or {}).get("subject")),
            deadline=deadline,
        )
        d = None
        if r is not None:
            try:
                d = (r.json().get("data") or {})
            except Exception:
                pass
        if d or not (deadline and time.time() >= deadline):
            self.detail_cache.put(key, d, 1800 if d else 20)
        return d

    # ---------------------------------------------------------------- play
    def play(self, sid: str, dp: str, se: int = 0, ep: int = 0,
             deadline: float | None = None) -> list[dict]:
        key = (sid, dp, se, ep)
        hit, val = self.play_cache.get(key)
        if hit:
            return val
        referer = f"{SITE}/movies/{dp}"
        r = self.pool.request(
            "GET", SITE + PLAY_PATH,
            params={"subjectId": sid, "se": str(se), "ep": str(ep),
                    "detailPath": dp},
            headers=self._hdrs(referer=referer),
            timeout=3.5, attempts=1, needs_token=True,
            set_auth=False, set_cookie=True,
            accept=lambda resp: self._has_media(resp),
            deadline=deadline,
        )
        streams = []
        if r is not None:
            try:
                streams = self._parse_streams((r.json().get("data") or {}))
            except Exception:
                streams = []
        # A deadline expiry is a timeout, not an empty upstream answer:
        # never poison the cache with a false negative in that case.
        timed_out = deadline is not None and time.time() >= deadline
        if streams or not timed_out:
            self.play_cache.put(key, streams, 1500 if streams else 8)
        return streams

    @staticmethod
    def _has_media(resp: requests.Response) -> bool:
        try:
            d = (resp.json().get("data") or {})
        except Exception:
            return False
        return bool(d.get("streams") or d.get("hls") or d.get("dash"))

    @staticmethod
    def _parse_streams(data: dict) -> list[dict]:
        out = []
        for family in ("streams", "hls", "dash"):
            for st in data.get(family) or []:
                url = str(st.get("url") or "")
                if not url.startswith(("http://", "https://")):
                    continue
                if st.get("vipLocked"):
                    continue
                raw_res = str(st.get("resolutions") or "")
                known = re.search(r"\b(4320|2160|1440|1080|720|480|360|240)\b", raw_res)
                if known:
                    res = int(known.group(1))
                elif re.search(r"\b4k\b|uhd", raw_res, re.I):
                    res = 2160
                else:
                    m = re.search(r"\b(\d{3,4})\b", raw_res)
                    res = int(m.group(1)) if m else 0
                if family == "streams" and ".mp4" not in url.lower():
                    continue
                out.append({
                    "url": url,
                    "res": res,
                    "size": int(st.get("size") or 0),
                    "codec": str(st.get("codecName") or ""),
                    "format": str(st.get("format") or family.upper()),
                    "family": family,
                })
        # Dedupe by URL, keep highest resolution variant.
        seen = {}
        for s in out:
            prev = seen.get(s["url"])
            if not prev or s["res"] > prev["res"]:
                seen[s["url"]] = s
        return sorted(seen.values(), key=lambda x: -x["res"])

    # ------------------------------------------------------------- season
    @staticmethod
    def season_ok(detail: dict | None, se: int, ep: int) -> bool:
        if not detail:
            return True
        res = detail.get("resource") or {}
        seasons = res.get("seasons") or []
        if not seasons:
            return True
        for s in seasons:
            if int(s.get("se") or 0) != se:
                continue
            all_ep = str(s.get("allEp") or "").strip()
            if all_ep:
                eps = {int(x) for x in re.findall(r"\d+", all_ep)}
                return ep in eps
            return ep <= int(s.get("maxEp") or 0)
        return False
