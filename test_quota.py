#!/usr/bin/env python3
"""Offline self-test of the 2026-12-22 quota fixes (no network, no keys, a temp state folder):
  python test_quota.py
Gemini per-day quota fallback, the run deadline, and the YouTube pulse Data API fallback with its unit budget."""
import json, os, sys, tempfile, time, unittest
from datetime import timedelta
from unittest import mock

os.environ["RADAR_STATE"] = tempfile.mkdtemp(prefix="radar-test-")
os.environ.update(GEMINI_API_KEY="test", YOUTUBE_API_KEY="test")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar as R  # noqa: E402

class Resp:
    def __init__(self, code, body=None, content=b""):
        self.status_code, self._body, self.content = code, body, content
        self.text = json.dumps(body) if body is not None else content.decode()
    def json(self):
        if self._body is None: raise ValueError("no json")
        return self._body
    def raise_for_status(self):
        if self.status_code >= 400: raise R.requests.HTTPError(f"HTTP {self.status_code}")

def per_day_429(delay="2653s"):
    return Resp(429, {"error": {"code": 429, "message": "Generate content requests per day limit exceeded on Free Tier",
                                "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
                                            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}})

def ok(obj):
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}]})

def model_of(url): return url.split("/models/")[1].split(":")[0]

class Base(unittest.TestCase):
    def setUp(self):
        for f in ("ai_quota.json", "yt_pulse_quota.json", "yt_rss.json"):
            p = R.STATE / f
            if p.exists(): p.unlink()
        R._LATE.clear(); R.START = time.time()
        self.sleeps = []
        self.p_sleep = mock.patch.object(R.time, "sleep", lambda s: self.sleeps.append(s)); self.p_sleep.start()
    def tearDown(self): self.p_sleep.stop()

class GeminiQuota(Base):
    MODELS = ["m-a", "m-b", "m-c"]
    def setUp(self):
        super().setUp()
        self.p_cfg = mock.patch.dict(R.CFG, {"gemini_models": self.MODELS, "gemini_max_calls_per_day": 1500}); self.p_cfg.start()
    def tearDown(self): self.p_cfg.stop(); super().tearDown()

    def test_per_day_429_marks_and_moves_on_without_sleep(self):
        calls = []
        def post(url, **kw):
            calls.append(model_of(url)); return per_day_429() if model_of(url) == "m-a" else ok({"x": 1})
        day = {"ai_calls": 0}
        with mock.patch.object(R.requests, "post", post):
            self.assertEqual(R.gemini("p", day), {"x": 1})
        self.assertEqual(calls, ["m-a", "m-b"])
        self.assertEqual(self.sleeps, [])
        q = json.loads((R.STATE / "ai_quota.json").read_text())
        self.assertIn("m-a", q["exhausted"])
        self.assertEqual(q["n"], 2); self.assertEqual(day["ai_calls"], 2)
        # the next call skips m-a up front
        calls.clear()
        with mock.patch.object(R.requests, "post", post):
            R.gemini("p", day)
        self.assertEqual(calls, ["m-b"])

    def test_all_exhausted_fails_fast(self):
        def post(url, **kw): return per_day_429()
        t = time.time()
        with mock.patch.object(R.requests, "post", post):
            with self.assertRaises(R.AIQuota): R.gemini("p", {"ai_calls": 0})
        posted = []
        with mock.patch.object(R.requests, "post", lambda url, **kw: posted.append(url)):
            with self.assertRaises(R.AIQuota): R.gemini("p", {"ai_calls": 0})  # nothing is even sent now
        self.assertEqual(posted, []); self.assertEqual(self.sleeps, []); self.assertLess(time.time() - t, 2)

    def test_quota_returns_after_retry_delay(self):
        with mock.patch.object(R.requests, "post", lambda url, **kw: per_day_429("1s") if model_of(url) == "m-a" else ok({})):
            R.gemini("p", {"ai_calls": 0})
        q = json.loads((R.STATE / "ai_quota.json").read_text())
        q["exhausted"]["m-a"] = R.iso(R.datetime.now(R.timezone.utc) - timedelta(seconds=1)); R.save("ai_quota.json", q)
        calls = []
        with mock.patch.object(R.requests, "post", lambda url, **kw: (calls.append(model_of(url)), ok({}))[1]):
            R.gemini("p", {"ai_calls": 0})
        self.assertEqual(calls, ["m-a"])

    def test_per_minute_429_short_capped_wait(self):
        def post(url, **kw):
            return Resp(429, {"error": {"message": "per minute", "details": [{"retryDelay": "45s"}]}}) if model_of(url) == "m-a" else ok({})
        with mock.patch.object(R.requests, "post", post):
            R.gemini("p", {"ai_calls": 0})
        self.assertEqual(self.sleeps, [10])  # one wait, capped at 10 s, then the next model
        self.assertNotIn("m-a", json.loads((R.STATE / "ai_quota.json").read_text())["exhausted"])

    def test_deadline_stops_new_ai_calls(self):
        R.START = time.time() - R.CFG.get("run_deadline_min", 15) * 60 - 1
        posted = []
        with mock.patch.object(R.requests, "post", lambda url, **kw: posted.append(url)):
            with self.assertRaises(R.AIQuota): R.gemini("p", {"ai_calls": 0})
        self.assertEqual(posted, [])

    def test_classify_keeps_judged_batches_at_deadline(self):
        items = [{"id": f"i{n}", "title": f"t{n}", "source": "s", "summary": ""} for n in range(60)]
        posted = []
        def post(url, **kw):
            posted.append(url); R.START = time.time() - 10 ** 6  # time runs out during the first batch
            return ok([{"id": f"i{n}", "story_key": f"k{n}", "topic": "x"} for n in range(30)])
        with mock.patch.object(R.requests, "post", post):
            out = R.classify(items, {"ai_calls": 0})
        self.assertEqual(len(posted), 1); self.assertEqual(len(out), 30)

class PulseFallback(Base):
    def chans(self, n_comp=4, n_other=16):
        return [{"id": f"UCcomp{n:02d}", "name": f"Comp {n}", "comp": True} for n in range(n_comp)] + \
               [{"id": f"UCother{n:02d}", "name": f"Other {n}"} for n in range(n_other)]

    def fake_get(self, log):
        pub = (R.NOW - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        old = (R.NOW - timedelta(days=5)).isoformat().replace("+00:00", "Z")
        def get(url, params=None, **kw):
            if "feeds/videos.xml" in url:
                log.append("rss"); return Resp(503, content=b"Service Unavailable")
            path = url.rsplit("/", 1)[1]; log.append(path)
            if path == "playlistItems":
                cid = "UC" + params["playlistId"][2:]
                return Resp(200, {"items": [{"contentDetails": {"videoId": f"{cid}-v{i}"}} for i in range(15)]})
            if path == "videos":
                ids = params["id"].split(",")
                return Resp(200, {"items": [{"id": v, "statistics": {"viewCount": str(100000 if v.endswith("-v0") else 5000)},
                                             "snippet": {"title": "t " + v, "publishedAt": pub if v.endswith("-v0") else old}}
                                            for v in ids]})
            raise AssertionError(url)
        return get

    def test_outage_detected_api_used_budget_respected(self):
        log = []
        w = dict(R.W, watch_channels=self.chans(), yt_pulse_api_units_per_day=12, yt_pulse_api_units_per_run=150)
        with mock.patch.object(R, "W", w), mock.patch.object(R.requests, "get", self.fake_get(log)):
            rows = R.yt_pulse()
        self.assertEqual(log.count("rss"), 10)  # outage found by the probe: no RSS tries after the first 10
        self.assertTrue(json.loads((R.STATE / "yt_rss.json").read_text())["down"])
        self.assertTrue(R.rss_down())
        q = json.loads((R.STATE / "yt_pulse_quota.json").read_text())
        api = log.count("playlistItems") + log.count("videos")
        self.assertEqual(api, q["units"]); self.assertLessEqual(q["units"], 12)
        self.assertTrue({f"UCcomp{n:02d}" for n in range(4)} <= set(q["last"]))  # competitors first
        self.assertEqual(len(q["last"]), 9)  # 9 playlists + 3 videos.list calls = 12 units
        self.assertEqual({r["channel"] for r in rows if r["comp"]}, {f"Comp {n}" for n in range(4)})
        r = rows[0]
        self.assertEqual(set(r), {"channel", "comp", "title", "vid", "views", "hours", "vph", "x"})
        self.assertEqual(r["views"], 100000); self.assertEqual(r["x"], 20)  # 100K vs median 5K of the last 15
        # same Pacific day, budget used: no API call; the next run would take the channels not seen yet
        log.clear()
        with mock.patch.object(R, "W", w), mock.patch.object(R.requests, "get", self.fake_get(log)):
            R.yt_pulse()
        self.assertEqual(log.count("playlistItems") + log.count("videos"), 0)

    def test_rotation_covers_the_rest(self):
        log = []
        w = dict(R.W, watch_channels=self.chans(), yt_pulse_api_units_per_day=1000, yt_pulse_api_units_per_run=12)
        with mock.patch.object(R, "W", w), mock.patch.object(R.requests, "get", self.fake_get(log)):
            R.yt_pulse()
            first = set(json.loads((R.STATE / "yt_pulse_quota.json").read_text())["last"])
            R.NOW += timedelta(minutes=30)
            try: R.yt_pulse()
            finally: R.NOW -= timedelta(minutes=30)
        last = json.loads((R.STATE / "yt_pulse_quota.json").read_text())["last"]
        self.assertGreater(len(last), len(first))  # new channels were taken in the second run

class YtwatchRss(Base):
    fake_get = PulseFallback.fake_get

    def test_uploads_skips_rss_when_down(self):
        import ytwatch
        log = []
        R.save("yt_rss.json", {"at": R.iso(R.NOW), "down": True})
        with mock.patch.object(R.requests, "get", self.fake_get(log)):
            ids = ytwatch.uploads("UCcomp00", 15)
        self.assertEqual(log, ["playlistItems"]); self.assertEqual(len(ids), 15)
        (R.STATE / "yt_rss.json").unlink(); log.clear(); ytwatch.RSS.update(ok=0, fail=0)
        with mock.patch.object(R.requests, "get", self.fake_get(log)):
            for n in range(8): ytwatch.uploads(f"UCother{n:02d}", 15)
        self.assertEqual(log.count("rss"), 5)  # 5 failures in a row, then no more RSS tries this run

if __name__ == "__main__":
    unittest.main(verbosity=2)
