"""Offline, fully mocked tests for the MovieBox proxy-stream addon."""

import base64
import json
import time
import unittest
from unittest.mock import patch

import addon
import moviebox
import proxy_pool


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if isinstance(body, str) else json.dumps(body or {})
        self.headers = headers or {}

    @property
    def text(self):
        return self._body

    def json(self):
        return json.loads(self._body)


class TestProxyPool(unittest.TestCase):
    def test_parse_candidates_http_only(self):
        txt = ("http://1.2.3.4:8080\r\n5.6.7.8:3128\nsocks5://9.9.9.9:1080\n"
               "http://1.2.3.4:8080\nnot a proxy\n")
        self.assertEqual(proxy_pool._parse_candidates(txt),
                         ["http://1.2.3.4:8080", "http://5.6.7.8:3128"])

    def test_jwt_exp(self):
        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 3600}).encode()
        ).decode().rstrip("=")
        tok = "eyJhbGciOiJIUzI1NiJ9." + payload + ".sig"
        exp = proxy_pool._jwt_exp(tok, 0)
        self.assertGreater(exp, time.time() + 3000)
        self.assertEqual(proxy_pool._jwt_exp("bad", 123.0), 123.0)

    def test_bootstrap_token_through_proxy_only(self):
        pool = proxy_pool.ProxyPool()
        token = "aaa." + base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 3600}).encode()
        ).decode().rstrip("=") + ".ccc"
        with patch.object(proxy_pool.requests, "post", return_value=Resp(
                200, {"code": 0}, {"x-user": json.dumps({"token": token})}
        )) as post:
            got = pool.bootstrap_token("http://1.2.3.4:8080")
        self.assertEqual(got, token)
        self.assertEqual(post.call_args.kwargs["proxies"],
                         {"http": "http://1.2.3.4:8080",
                          "https": "http://1.2.3.4:8080"})
        self.assertEqual(pool._tokens_minted, 1)

    def test_request_never_direct_and_skips_rejected_exits(self):
        pool = proxy_pool.ProxyPool()
        e1 = proxy_pool.Exit("http://1.1.1.1:8080", token="t1",
                             token_exp=time.time() + 900)
        e2 = proxy_pool.Exit("http://2.2.2.2:8080", token="t2",
                             token_exp=time.time() + 900)
        pool._exits = {e1.url: e1, e2.url: e2}
        calls = []

        def fake_request(method, url, **kw):
            calls.append(kw.get("proxies"))
            if kw["proxies"]["http"] == e1.url:
                return Resp(200, {"data": {"streams": []}})
            return Resp(200, {"data": {"streams": [{"url": "https://cdn/x.mp4"}]}})

        with patch.object(pool, "_ranked", return_value=[e1, e2]), \
             patch.object(proxy_pool.requests, "request", side_effect=fake_request):
            r = pool.request("GET", "https://example.com/x",
                             accept=lambda resp: bool(
                                 (resp.json().get("data") or {}).get("streams")))
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c and c.get("http", "").startswith("http://") for c in calls))
        self.assertIn("cdn/x.mp4", r.text)
        self.assertGreater(e1.fail, 0)
        self.assertGreater(e2.ok, 0)

    def test_continuous_harvest_refresh(self):
        pool = proxy_pool.ProxyPool()
        def fake_probe(url):
            return (url, 500, "good" in url)
        with patch.object(pool, "_fetch_candidates", return_value=[
                 "http://good1:8080", "http://good2:8080", "http://bad:8080"]), \
             patch.object(pool, "_probe", side_effect=fake_probe):
            pool.refresh(force=True)
            first = pool.state()["harvests"]
            pool.refresh(force=True)
        st = pool.state()
        self.assertEqual(st["harvests"], first + 1)
        self.assertEqual(st["stream_verified_exits"], 2)
        self.assertGreaterEqual(st["last_harvest"], st["last_refresh"] - 1)

    def test_no_direct_fallback_when_pool_empty(self):
        pool = proxy_pool.ProxyPool()
        with patch.object(pool, "refresh"), patch.object(pool, "top_up"):
            with self.assertRaises(proxy_pool.NoVerifiedProxy):
                pool.request("GET", "https://example.com/x")
        with patch.object(proxy_pool.requests, "request") as req:
            self.assertEqual(req.call_count, 0)


class TestMovieBox(unittest.TestCase):
    def test_title_score(self):
        self.assertEqual(moviebox.title_score("MobLand", "MobLand S1-S2"), 100.0)
        self.assertGreater(moviebox.title_score("MobLand", "Mob Land"), 80)
        self.assertGreater(moviebox.title_score(
            "Maxton Hall: The World Between Us",
            "Maxton Hall - The World Between Us S1-S3"), 80)
        self.assertEqual(moviebox.title_score("Frisco King", "Trailer - Frisco King"), 0)
        self.assertLess(moviebox.title_score("Frisco King", "King Lear"), 50)

    def test_lang_of(self):
        self.assertEqual(moviebox.lang_of("Dune [Hindi]"), "hindi")
        self.assertEqual(moviebox.lang_of("Maxton Hall [English] S1-S3"), "english")
        self.assertEqual(moviebox.lang_of("Frisco King"), "")

    def test_parse_streams(self):
        data = {"streams": [
            {"url": "https://bcdnxw.hakunaymatata.com/a.mp4?sign=x",
             "resolutions": "1080", "size": "1999650327", "codecName": "h264"},
            {"url": "https://bcdnxw.hakunaymatata.com/a.mp4?sign=x",
             "resolutions": "480", "size": "123"},
            {"url": "https://x/vip.mp4", "resolutions": "1080", "vipLocked": True},
        ]}
        out = moviebox.MovieBoxClient._parse_streams(data)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["res"], 1080)
        self.assertEqual(out[0]["codec"], "h264")

    def test_season_ok(self):
        d = {"resource": {"seasons": [{"se": 1, "maxEp": 2, "allEp": ""}]}}
        self.assertTrue(moviebox.MovieBoxClient.season_ok(d, 1, 2))
        self.assertFalse(moviebox.MovieBoxClient.season_ok(d, 1, 3))
        self.assertFalse(moviebox.MovieBoxClient.season_ok(d, 2, 1))
        d2 = {"resource": {"seasons": [{"se": 1, "maxEp": 0, "allEp": "1,3,7"}]}}
        self.assertTrue(moviebox.MovieBoxClient.season_ok(d2, 1, 7))
        self.assertFalse(moviebox.MovieBoxClient.season_ok(d2, 1, 2))

    def test_play_uses_referer_and_proxy_cookie(self):
        pool = proxy_pool.ProxyPool()
        e = proxy_pool.Exit("http://1.2.3.4:8080", token="TOK",
                            token_exp=time.time() + 900)
        pool._exits = {e.url: e}
        mb = moviebox.MovieBoxClient(pool)
        canary = {"data": {"streams": [
            {"url": "https://bcdnxw.hakunaymatata.com/x.mp4",
             "resolutions": "1080", "size": 100, "codecName": "h264"}]}}
        with patch.object(proxy_pool.requests, "request", return_value=Resp(200, canary)) as req:
            out = mb.play("123", "some-title-AbC123", 0, 0)
        self.assertEqual(len(out), 1)
        kw = req.call_args.kwargs
        self.assertEqual(kw["proxies"], {"http": e.url, "https": e.url})
        self.assertEqual(kw["headers"]["Referer"],
                         "https://movieboxonline.org/movies/some-title-AbC123")
        self.assertEqual(kw["headers"]["Cookie"], "mb_token=TOK")


class TestAddon(unittest.TestCase):
    def test_manifest_is_stream_only(self):
        m = addon.manifest()
        self.assertEqual(m["resources"], ["stream"])
        self.assertNotIn("catalog", m["resources"])
        self.assertEqual(m["catalogs"], [])  # Beamup stremio-addon-linter requires array
        self.assertEqual([x["type"] for x in m["stream"]], ["movie", "series"])
        self.assertIsInstance(m["id"], str)
        self.assertIsInstance(m["name"], str)
        self.assertIsInstance(m["version"], str)
        self.assertIsInstance(m["types"], list)

    def test_default_streams_unlimited(self):
        self.assertEqual(addon.DEFAULT_CFG["max_streams"], 0)

    def test_config_roundtrip(self):
        cfg = {"min_res": 2160, "lang": "all", "max_streams": 0,
               "include_dubs": True, "include_subs": False,
               "langs": ["hindi", "english"], "sort": "size", "style": "4k"}
        decoded = addon.decode_cfg(addon.encode_cfg(cfg))
        self.assertEqual(decoded["min_res"], 2160)
        self.assertEqual(decoded["langs"], ["english", "hindi"])
        self.assertEqual(decoded["sort"], "size")
        self.assertFalse(decoded["include_subs"])
        self.assertEqual(decoded["style"], "detailed")  # invalid -> default
        self.assertEqual(addon.decode_cfg("!!!"), addon.DEFAULT_CFG)

    def test_4k_label(self):
        self.assertEqual(addon._quality_label(2160, "MP4"), "4K")
        self.assertEqual(addon._quality_label(1080, "MP4"), "1080p")
        self.assertEqual(addon._quality_label(0, "HLS"), "HLS")

    def test_stream_answer_full_flow(self):
        cfg = dict(addon.DEFAULT_CFG)
        mb = addon.MB
        with patch.object(mb, "cinemeta", return_value={"name": "Give Me Some Sugah", "year": 2026}), \
             patch.object(mb, "search", return_value=[{
                 "subjectId": "123", "detailPath": "give-me-some-sugah-abc",
                 "title": "Give Me Some Sugah", "lang": "", "score": 100.0}]), \
             patch.object(mb, "dubs", return_value=[]), \
             patch.object(mb, "play", return_value=[
                 {"url": "https://cdn/1080.mp4", "res": 1080, "size": 2_000_000_000,
                  "codec": "h264", "format": "MP4"},
                 {"url": "https://cdn/480.mp4", "res": 480, "size": 500_000_000,
                  "codec": "h264", "format": "MP4"}]):
            streams, building = addon.stream_answer("movie", "tt1234567", 1, 1, cfg)
        self.assertFalse(building)
        self.assertEqual(len(streams), 2)
        self.assertIn("1080p", streams[0]["name"])
        self.assertEqual(streams[0]["url"], "https://cdn/1080.mp4")

    def test_all_dubs_and_all_streams(self):
        cfg = dict(addon.DEFAULT_CFG)
        cands = [{
            "subjectId": "1", "detailPath": "x-orig", "title": "X",
            "lang": "", "score": 100.0},
        ]
        dubs = [
            {"subjectId": "2", "detailPath": "x-hindi", "title": "Hindi dub",
             "lang": "hindi", "label": "Hindi dub", "is_sub": False},
            {"subjectId": "3", "detailPath": "x-french", "title": "French dub",
             "lang": "french", "label": "French dub", "is_sub": False},
            {"subjectId": "4", "detailPath": "x-sub", "title": "Spanish sub",
             "lang": "spanish", "label": "Spanish sub", "is_sub": True},
        ]
        def fake_play(sid, dp, se=0, ep=0, deadline=None):
            return [
                {"url": f"https://cdn/{sid}-1080.mp4", "res": 1080,
                 "size": 1000, "codec": "h264", "format": "MP4"},
                {"url": f"https://cdn/{sid}-480.mp4", "res": 480,
                 "size": 500, "codec": "h264", "format": "MP4"},
            ]
        with patch.object(addon.MB, "cinemeta", return_value={"name": "X", "year": 2025}), \
             patch.object(addon.MB, "search", return_value=cands), \
             patch.object(addon.MB, "dubs", return_value=dubs), \
             patch.object(addon.MB, "play", side_effect=fake_play):
            streams, _ = addon.stream_answer("movie", "tt9876543", 1, 1, cfg)
        self.assertEqual(len(streams), 8)   # 4 variants x 2 resolutions, no cap
        self.assertTrue(any("Hindi Dub" in s["title"] for s in streams))

    def test_min_res_filter(self):
        cfg = {**addon.DEFAULT_CFG, "min_res": 720}
        with patch.object(addon.MB, "cinemeta", return_value={"name": "X", "year": 2025}), \
             patch.object(addon.MB, "search", return_value=[{
                 "subjectId": "1", "detailPath": "x", "title": "X",
                 "lang": "", "score": 100.0}]), \
             patch.object(addon.MB, "dubs", return_value=[]), \
             patch.object(addon.MB, "play", return_value=[
                 {"url": "https://cdn/480.mp4", "res": 480, "size": 1,
                  "codec": "h264", "format": "MP4"},
                 {"url": "https://cdn/1080.mp4", "res": 1080, "size": 1,
                  "codec": "h264", "format": "MP4"}]):
            streams, _ = addon.stream_answer("movie", "tt999", 1, 1, cfg)
        self.assertEqual([s["url"] for s in streams], ["https://cdn/1080.mp4"])

    def test_deadline_returns_partial_not_error(self):
        cfg = dict(addon.DEFAULT_CFG)
        with patch.object(addon.MB, "cinemeta", return_value={"name": "X", "year": 2025}), \
             patch.object(addon.MB, "search", return_value=[{
                 "subjectId": "1", "detailPath": "x", "title": "X",
                 "lang": "", "score": 100.0}]), \
             patch.object(addon.MB, "dubs", return_value=[]), \
             patch.object(addon, "as_completed", side_effect=TimeoutError):
            streams, _ = addon.stream_answer("movie", "tt1112223", 1, 1, cfg)
        self.assertEqual(streams, [])

    def test_parse_nuxt_dubs(self):
        payload = json.dumps([
            "root", "838354851242329272", "Frisco King", "frisco-king-CvI40iNFVZ",
            "Original Audio", "", False, 0,
            {"subjectId": 1, "lanName": 4, "lanCode": 5, "original": 6,
             "type": 7, "detailPath": 3},
            "849920965168493200", "Hindi dub", "hi",
            {"subjectId": 9, "lanName": 10, "lanCode": 11, "original": 6,
             "type": 7, "detailPath": 3},
        ])
        text = f'<script type="application/json" id="__NUXT_DATA__">{payload}</script>'
        dubs = moviebox.MovieBoxClient._parse_nuxt_dubs(text)
        self.assertEqual(len(dubs), 2)
        self.assertEqual(dubs[1]["lang"], "hindi")
        self.assertEqual(dubs[1]["label"], "Hindi dub")


if __name__ == "__main__":
    unittest.main()
