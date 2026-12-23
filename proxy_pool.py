"""
Verified free-proxy pool for movieboxonline.org -- 4x extreme edition.

LAW: every upstream site request goes through a *verified* proxy exit.
There is no direct egress fallback for site/Cinemeta calls.

Verification is two-stage:
  1. token  - POST /subject/search-suggest through the exit returns a valid
              `x-user` JWT (proxy-only token, minted via that exit).
  2. canary - GET /subject/play through the exit returns a signed CDN stream.

Three always-running daemon loops:
  * _harvest_loop : full proxy fetch + verify on a timer (and urgent top-ups)
  * _topup_loop   : continuous small waves of fresh unseen proxies
  * _health_loop  : parallel re-verification of active exits
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

import requests

SITE = os.environ.get("MB_SITE", "https://movieboxonline.org").rstrip("/")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
TZ = os.environ.get("MB_TIMEZONE", "Asia/Dhaka")

POOL_SOURCES = [
    s.strip() for s in os.environ.get("MB_POOL_SOURCES", (
        "https://api.proxyscrape.com/v4/free-proxy-list/get"
        "?request=display_proxies&proxy_format=protocolipport&format=text|"
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt|"
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt|"
        "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt|"
        "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt"
    )).split("|") if s.strip()
]
if not POOL_SOURCES:
    POOL_SOURCES = ["https://api.proxyscrape.com/v4/free-proxy-list/get"
                    "?request=display_proxies&proxy_format=protocolipport&format=text"]

MAX_CANDIDATES = int(os.environ.get("MB_MAX_CANDIDATES", "1200"))
POOL_SIZE = int(os.environ.get("MB_POOL_SIZE", "160"))
PROBE_WORKERS = int(os.environ.get("MB_PROBE_WORKERS", "64"))
HARVEST_EVERY = int(os.environ.get("MB_HARVEST_EVERY", "10"))
TOPUP_EVERY = int(os.environ.get("MB_TOPUP_EVERY", "8"))
FULL_REFRESH_EVERY = int(os.environ.get("MB_POOL_REFRESH", "90"))
MIN_HEALTHY = int(os.environ.get("MB_MIN_HEALTHY", "16"))
PROBE_TIMEOUT = float(os.environ.get("MB_PROBE_TIMEOUT", "3.5"))

CANARY = {
    "subjectId": "3718704959911776056",
    "detailPath": "give-me-some-sugah-ilsavcUHHq4",
    "se": "0", "ep": "0",
}
CANARY_FALLBACK = {
    "subjectId": "838354851242329272",
    "detailPath": "frisco-king-CvI40iNFVZ",
    "se": "1", "ep": "1",
}

_PROXY_LINE = re.compile(
    r"^(?:(?:https?)://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})$")


class NoVerifiedProxy(Exception):
    pass


def _jwt_exp(token: str, fallback: float) -> float:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        exp = json.loads(base64.urlsafe_b64decode(part)).get("exp")
        if exp:
            return float(exp) - 90
    except Exception:
        pass
    return fallback


def _parse_candidates(text: str) -> list[str]:
    out, seen = [], set()
    for line in text.replace("\r", "").splitlines():
        m = _PROXY_LINE.match(line.strip())
        if not m:
            continue
        url = "http://" + m.group(1)
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


@dataclass
class Exit:
    url: str
    token: str = ""
    token_exp: float = 0.0
    latency: float = 0.0
    ok: int = 0
    fail: int = 0
    stream_verified: bool = False
    benched_until: float = 0.0
    last_used: float = 0.0
    last_err: str = ""
    created: float = field(default_factory=time.time)

    @property
    def healthy(self) -> bool:
        return self.benched_until <= time.time()

    def score(self) -> float:
        rate = (self.ok + 1.0) / (self.ok + self.fail + 2.0)
        speed = 3000.0 / max(self.latency or 1000.0, 200.0)
        bonus = 1.4 if self.stream_verified else 1.0
        return rate * speed * bonus


class ProxyPool:
    """Thread-safe, proxy-only HTTP transport with 4x verified exit harvesting."""

    def __init__(self):
        self._lock = threading.RLock()
        self._exits: dict[str, Exit] = {}
        self._refresh_lock = threading.Lock()
        self._topup_lock = threading.Lock()
        self._started = False
        self._last_refresh = 0.0
        self._last_harvest = 0.0
        self._last_topup = 0.0
        self._last_cand_fetch = 0.0
        self._harvests = 0
        self._topups = 0
        self._candidates: list[str] = []
        self._seen: set[str] = set()
        self._last_error = ""
        self._tokens_minted = 0
        self._requests = 0
        self._requests_ok = 0
        self._mode = "cold"
        self._sources_used: list[str] = []
        self._ticks: dict[str, float] = {}

    # ------------------------------------------------------------ lifecycle
    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._harvest_loop, name="proxy-harvest", daemon=True).start()
        threading.Thread(target=self._topup_loop, name="proxy-topup", daemon=True).start()
        threading.Thread(target=self._health_loop, name="proxy-health", daemon=True).start()
        threading.Thread(target=self.refresh, kwargs={"force": True},
                         name="proxy-boot", daemon=True).start()
        # Rapid early growth: fresh proxy waves right after boot so the pool
        # reaches full strength in seconds, even on short-lived hosts.
        def _boost():
            for i in range(3):
                time.sleep(4 + i * 3)
                try:
                    self.top_up(wave=90, fast=True)
                except Exception:
                    pass
        threading.Thread(target=_boost, name="proxy-boost", daemon=True).start()

    def _harvest_loop(self):
        """Full fetch + verify across all sources; never stops."""
        while True:
            self._ticks["harvest"] = time.time()
            try:
                self.refresh(force=True)
            except Exception:
                pass
            time.sleep(HARVEST_EVERY)

    def _topup_loop(self):
        """Continuous small waves of fresh unseen proxies."""
        while True:
            self._ticks["topup"] = time.time()
            time.sleep(TOPUP_EVERY)
            if time.time() - self._last_cand_fetch > 90 or not self._candidates:
                try:
                    self._fetch_candidates()
                except Exception:
                    pass
            try:
                self.top_up()
            except Exception:
                pass

    def _health_loop(self):
        """Parallel re-probe of active exits; urgent top-up if thin."""
        while True:
            self._ticks["health"] = time.time()
            time.sleep(20)
            try:
                with self._lock:
                    healthy = [e for e in self._exits.values() if e.healthy]
                if not healthy:
                    continue

                def recheck(e: Exit):
                    tok = self.bootstrap_token(e)
                    if not tok:
                        return e, False
                    return e, self._canary_ok(e)

                results = []
                with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(healthy))) as ex:
                    for res in ex.map(recheck, healthy):
                        results.append(res)
                passes = sum(1 for _, ok in results if ok)
                # Do not bench every exit on a global canary outage.
                if passes > 0 or not results:
                    for e, ok in results:
                        if e.benched_until <= time.time():
                            self._note(e, ok, 0 if ok else 9999,
                                       "" if ok else "soft-canary-dead")
                with self._lock:
                    left = sum(1 for e in self._exits.values() if e.healthy)
                if left < MIN_HEALTHY:
                    threading.Thread(target=self.top_up, daemon=True).start()
            except Exception:
                pass

    # --------------------------------------------------------- discovery
    def _fetch_candidates(self) -> list[str]:
        texts, used = [], []
        for src in POOL_SOURCES:
            try:
                r = requests.get(src, timeout=12, headers={"User-Agent": UA})
                if r.status_code == 200 and len(r.text) > 30:
                    texts.append(r.text)
                    used.append(src.split("?")[0])
            except Exception as exc:
                self._last_error = f"source {src.split('?')[0]}: {type(exc).__name__}"
        random.shuffle(texts)
        out, seen = [], set()
        for text in texts:
            for u in _parse_candidates(text):
                if u not in seen:
                    seen.add(u)
                    out.append(u)
        random.shuffle(out)
        with self._lock:
            self._candidates = out[:MAX_CANDIDATES]
            self._last_cand_fetch = time.time()
            self._sources_used = used
        return self._candidates

    # ------------------------------------------------------- verification
    @staticmethod
    def _px(exit_or_url):
        url = exit_or_url.url if isinstance(exit_or_url, Exit) else exit_or_url
        return {"http": url, "https": url}

    def bootstrap_token(self, target: Exit | str, timeout: float | None = None) -> str | None:
        """Mint the platform JWT *through* the given proxy exit."""
        tmo = timeout or PROBE_TIMEOUT
        try:
            t0 = time.time()
            r = requests.post(
                SITE + "/wefeed-h5api-bff/subject/search-suggest",
                json={"keyword": "a", "perPage": 1},
                headers={"Content-Type": "application/json", "User-Agent": UA,
                         "Origin": SITE, "Referer": SITE + "/"},
                proxies=self._px(target), timeout=tmo,
            )
            xuser = r.headers.get("x-user") or ""
            token = (json.loads(xuser).get("token") if xuser else "") or ""
            if r.status_code != 200 or not token or "." not in token:
                return None
            ms = int((time.time() - t0) * 1000)
            with self._lock:
                e = self._get_or_create(target)
                e.token = token
                e.token_exp = _jwt_exp(token, time.time() + 45 * 60)
                e.latency = ms if not e.latency else int(0.5 * e.latency + 0.5 * ms)
                self._tokens_minted += 1
            return token
        except Exception:
            return None

    @staticmethod
    def _canary_ok(target: Exit | str, timeout: float | None = None) -> bool:
        tmo = timeout or PROBE_TIMEOUT
        url = SITE + "/wefeed-h5api-bff/subject/play"
        base = {"Accept": "application/json",
                "X-Client-Info": json.dumps({"timezone": TZ}),
                "User-Agent": UA}
        for item in (CANARY, CANARY_FALLBACK):
            p = dict(item)
            dp = p.pop("detailPath")
            h = {**base, "Referer": f"{SITE}/movies/{dp}"}
            try:
                r = requests.get(url, params={"detailPath": dp, **p}, headers=h,
                                 proxies=ProxyPool._px(target), timeout=tmo)
                if r.status_code != 200:
                    continue
                d = (r.json().get("data") or {})
                if d.get("streams") or d.get("hls") or d.get("dash"):
                    return True
            except Exception:
                continue
        return False

    def _probe(self, url: str, timeout: float | None = None) -> tuple[str, float, bool] | None:
        tok = self.bootstrap_token(url, timeout=timeout)
        if not tok:
            return None
        with self._lock:
            e = self._exits.get(url)
            ms = e.latency if e else 9999
        return (url, ms, self._canary_ok(url, timeout=timeout))

    def _get_or_create(self, target: Exit | str) -> Exit:
        url = target.url if isinstance(target, Exit) else target
        if url not in self._exits:
            self._exits[url] = Exit(url=url)
        return self._exits[url]

    # ---------------------------------------------------------- full sweep
    def refresh(self, force: bool = False):
        now = time.time()
        with self._lock:
            healthy = [e for e in self._exits.values() if e.healthy]
            enough = len(healthy) >= max(MIN_HEALTHY, POOL_SIZE // 4)
            if not force and now - self._last_refresh < FULL_REFRESH_EVERY and enough:
                return
        if not self._refresh_lock.acquire(blocking=False):
            if not healthy:
                for _ in range(20):
                    time.sleep(0.5)
                    with self._lock:
                        if sum(1 for e in self._exits.values() if e.healthy) >= 1:
                            break
            return
        try:
            self._last_refresh = time.time()
            self._last_harvest = time.time()
            cand = self._fetch_candidates()
            if not cand:
                self._last_error = "no proxy sources reachable"
                return
            with self._lock:
                keep = [e.url for e in self._exits.values()
                        if e.healthy and e.stream_verified]
                seen = set(cand)
            todo = list(dict.fromkeys(keep + cand))[:MAX_CANDIDATES + POOL_SIZE]

            verified: dict[str, tuple[float, bool]] = {}
            with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as ex:
                for res in ex.map(self._probe, todo):
                    if res:
                        u, ms, ok = res
                        prev = verified.get(u)
                        verified[u] = (ms, ok or (prev[1] if prev else False))

            probed = set(todo)
            with self._lock:
                for u in probed:
                    if u not in verified and u in self._exits:
                        self._exits[u].benched_until = time.time() + 90
                        self._exits[u].last_err = "probe-token-failed"
                self._seen.update(probed)

            for u, (ms, ok) in verified.items():
                e = self._get_or_create(u)
                e.latency = ms if not e.latency else int(0.5 * e.latency + 0.5 * ms)
                e.stream_verified = e.stream_verified or ok
                e.benched_until = 0.0
                e.fail = 0
                e.ok += 1
            # Keep the best verified exits up to POOL_SIZE, don't kill healthy ones.
            with self._lock:
                ranked = sorted(self._exits.values(),
                                key=lambda e: (e.stream_verified, e.score()),
                                reverse=True)
                survivors = {e.url for e in ranked[:POOL_SIZE]}
                for u in list(self._exits):
                    if u not in survivors and u not in verified:
                        del self._exits[u]
                count = sum(1 for e in self._exits.values() if e.healthy)
                sv = sum(1 for e in self._exits.values() if e.healthy and e.stream_verified)
                self._mode = ("stream_verified" if sv >= MIN_HEALTHY
                              else "token_verified" if count else "empty")
            self._harvests += 1
            if count == 0:
                self._last_error = "no exit passed token bootstrap"
        except Exception as exc:
            self._last_error = f"refresh: {type(exc).__name__}: {exc}"
        finally:
            self._refresh_lock.release()

    # ---------------------------------------------------------- fast top-up
    def top_up(self, wave: int = 90, fast: bool = False):
        """Verify a fresh wave of unseen candidates and merge into the pool."""
        if not self._topup_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                healthy = sum(1 for e in self._exits.values() if e.healthy)
                unseen = [u for u in self._candidates
                          if u not in self._seen and u not in self._exits]
            if healthy >= POOL_SIZE and not unseen:
                return
            if not unseen:
                self._fetch_candidates()
                with self._lock:
                    unseen = [u for u in self._candidates
                              if u not in self._seen and u not in self._exits]
            random.shuffle(unseen)
            todo = unseen[:wave]
            if not todo:
                return
            verified: dict[str, tuple[float, bool]] = {}
            tmo = 2.5 if fast else None
            with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(todo))) as ex:
                for res in ex.map(lambda u: self._probe(u, timeout=tmo), todo):
                    if res:
                        u, ms, ok = res
                        verified[u] = (ms, ok)
            with self._lock:
                self._seen.update(todo)
            for u, (ms, ok) in verified.items():
                e = self._get_or_create(u)
                e.latency = ms
                e.stream_verified = ok
                e.benched_until = 0.0
                e.ok = 1
            with self._lock:
                ranked = sorted(self._exits.values(),
                                key=lambda e: (e.stream_verified, e.score()),
                                reverse=True)
                if len(ranked) > POOL_SIZE:
                    for e in ranked[POOL_SIZE:]:
                        if e.last_used < time.time() - 300:
                            del self._exits[e.url]
                count = sum(1 for e in self._exits.values() if e.healthy)
                sv = sum(1 for e in self._exits.values() if e.healthy and e.stream_verified)
                self._mode = ("stream_verified" if sv >= MIN_HEALTHY
                              else "token_verified" if count else "empty")
            self._last_topup = time.time()
            self._topups += 1
        except Exception as exc:
            self._last_error = f"top_up: {type(exc).__name__}: {exc}"
        finally:
            self._topup_lock.release()

    # ------------------------------------------------------------- scoring
    def _ranked(self, n: int = 4) -> list[Exit]:
        with self._lock:
            healthy = [e for e in self._exits.values() if e.healthy]
            if not healthy:
                return []
            top = sorted(healthy, key=lambda e: e.score(), reverse=True)[:max(n + 4, 12)]
            jittered = sorted(top, key=lambda e: e.score() * (0.85 + 0.3 * random.random()),
                              reverse=True)
            pick = jittered[:n]
            for e in pick:
                e.last_used = time.time()
            return pick

    def _note(self, e: Exit, ok: bool, ms: int, err: str = ""):
        with self._lock:
            if ok:
                e.ok += 1
                e.latency = ms if not e.latency else int(0.7 * e.latency + 0.3 * ms)
                e.benched_until = 0.0
                e.last_err = ""
            else:
                e.fail += 1
                e.last_err = err[:120]
                penalty = (120 if "auth" in err.lower() else
                           45 if "transport" in err else
                           30 if "soft" in err else 90)
                e.benched_until = time.time() + penalty
                if e.token and "auth" in err.lower():
                    e.token = ""

    def get_token(self, e: Exit, force: bool = False) -> str:
        if not force and e.token and e.token_exp > time.time():
            return e.token
        return self.bootstrap_token(e) or e.token

    # -------------------------------------------------------- proxy-only IO
    def request(self, method: str, url: str, *, params=None, json_body=None,
                headers: dict | None = None, timeout: float = 8.0,
                attempts: int = 4, needs_token: bool = True,
                accept: Callable[[requests.Response], bool] | None = None,
                set_auth: bool = True, set_cookie: bool = False,
                deadline: float | None = None) -> requests.Response | None:
        exits = self._ranked(attempts)
        if not exits and (deadline is None or deadline - time.time() > 3.5):
            self.top_up(wave=60, fast=True)
            exits = self._ranked(attempts)
        if not exits and (deadline is None or deadline - time.time() > 2.0):
            self.refresh(force=True)
            exits = self._ranked(attempts)
        if not exits:
            if deadline is None:
                threading.Thread(target=self.top_up, daemon=True).start()
            raise NoVerifiedProxy("no verified proxy exit available")

        hdrs = dict(headers or {})
        for e in exits:
            if deadline is not None:
                left = deadline - time.time()
                if left <= 0.25:
                    break
                tmo = min(timeout, left)
            else:
                tmo = timeout
            self._requests += 1
            if not needs_token:
                tok = ""
            elif deadline is not None and deadline - time.time() <= 0.8:
                tok = e.token      # skip slow token bootstrap near the wall
            else:
                tok = self.get_token(e)
            h = dict(hdrs)
            if set_auth and tok:
                h["Authorization"] = "Bearer " + tok
            if set_cookie and tok:
                h["Cookie"] = "mb_token=" + tok
            t0 = time.time()
            try:
                r = requests.request(
                    method, url, params=params, json=json_body, headers=h,
                    proxies=self._px(e), timeout=tmo,
                )
                ms = int((time.time() - t0) * 1000)
                if r.status_code in (401, 403) and needs_token:
                    self.get_token(e, force=True)
                    self._note(e, False, ms, "auth-fail")
                    continue
                if not (200 <= r.status_code < 400):
                    self._note(e, False, ms, f"http-{r.status_code}")
                    continue
                if accept is not None and not accept(r):
                    self._note(e, False, ms, "soft-reject")
                    continue
                self._note(e, True, ms)
                self._requests_ok += 1
                return r
            except Exception as exc:
                ms = int((time.time() - t0) * 1000)
                self._note(e, False, ms, "transport-" + type(exc).__name__)
        return None

    # -------------------------------------------------------------- status
    def state(self) -> dict:
        with self._lock:
            exits = list(self._exits.values())
            healthy = [e for e in exits if e.healthy]
            sv = [e for e in healthy if e.stream_verified]
            top = sorted(healthy, key=lambda e: e.score(), reverse=True)[:10]
            return {
                "mode": self._mode,
                "total_exits": len(exits),
                "healthy_exits": len(healthy),
                "stream_verified_exits": len(sv),
                "candidates_seen": len(self._seen),
                "pool_capacity": POOL_SIZE,
                "tokens_minted_through_proxies": self._tokens_minted,
                "requests": self._requests,
                "requests_ok": self._requests_ok,
                "last_refresh": self._last_refresh,
                "last_harvest": self._last_harvest,
                "harvests": self._harvests,
                "last_topup": self._last_topup,
                "topups": self._topups,
                "harvest_every_sec": HARVEST_EVERY,
            "ticks": dict(self._ticks),
                "topup_every_sec": TOPUP_EVERY,
                "last_error": self._last_error,
                "sources": self._sources_used,
                "top": [
                    {"host": e.url.split("//")[1].split(":")[0],
                     "ms": e.latency, "ok": e.ok, "fail": e.fail,
                     "stream_verified": e.stream_verified,
                     "has_proxy_only_token": bool(e.token),
                     "token_exp": e.token_exp}
                    for e in top
                ],
            }
