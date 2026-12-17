from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from netease_to_apple.apple import AppleSong
from netease_to_apple.errors import AppError, RateLimitError
from netease_to_apple.netease import FetchResult, NeteaseSong
from netease_to_apple.web import AppState, create_server


class FakeNetease:
    def __init__(self, cookie, songs, result_override=None):
        self.cookie = cookie
        self.songs = songs
        self.calls = 0
        self.result_override = result_override

    def fetch_liked_songs(self, uid=None, progress=None, detail_progress=None):
        self.calls += 1
        if progress:
            progress("正在定位「我喜欢的音乐」歌单…")
        if detail_progress:
            detail_progress(len(self.songs), len(self.songs))
        if self.result_override is not None:
            return self.result_override
        return FetchResult(
            uid="42",
            nickname="测试用户",
            playlist_id=999,
            playlist_name="测试用户喜欢的音乐",
            source="playlist",
            songs=list(self.songs),
            missing_ids=[],
        )


class FakeApple:
    def __init__(self, search_map=None, storefront="cn"):
        self.search_map = dict(search_map or {})
        self.storefront = storefront
        self.playlists = {}
        self.add_calls = []
        self.create_calls = []
        self.fail_add_once = False
        self.create_seq = 0

    def verify(self):
        return {"storefront": self.storefront, "name": "中国大陆" if self.storefront == "cn" else "Test"}

    def search_songs(self, term, *, limit=15, storefront=None):
        value = self.search_map.get(term, [])
        if callable(value):
            return value(term, limit, storefront)
        return list(value)

    def create_playlist(self, name, description="", track_ids=None, *, is_public=False):
        self.create_seq += 1
        pid = f"p.TEST{self.create_seq}"
        self.create_calls.append({"name": name, "description": description, "track_ids": list(track_ids or [])})
        self.playlists[pid] = list(track_ids or [])
        return pid

    def add_tracks(self, playlist_id, track_ids):
        self.add_calls.append((playlist_id, list(track_ids)))
        if self.fail_add_once:
            self.fail_add_once = False
            raise RateLimitError("Apple Music 返回 429 限流。")
        self.playlists.setdefault(playlist_id, []).extend(track_ids)

    def get_playlist_catalog_ids(self, playlist_id):
        return set(self.playlists.get(playlist_id, []))


def three_songs():
    return [
        NeteaseSong(1, "晴天", ["周杰伦"], "叶惠美", 269747),
        NeteaseSong(2, "海阔天空", ["Beyond"], "乐与怒", 324840),
        NeteaseSong(3, "夜曲", ["周杰伦"], "十一月的萧邦", 226000),
    ]


def three_search_map():
    return {
        "晴天 周杰伦": [
            AppleSong("11", "晴天 (Live)", "周杰伦", "2004 无与伦比演唱会 (Live)", 299360),
            AppleSong("10", "晴天", "周杰伦", "叶惠美", 269747),
        ],
        "海阔天空 Beyond": [
            AppleSong("41", "海阔天空 (Live)", "Beyond", "演唱会", 400000),
            AppleSong("40", "海阔天空", "Beyond", "乐与怒", 324840),
        ],
        "夜曲 周杰伦": [AppleSong("30", "夜曲", "翻唱歌手", "新专辑", 226000)],
        "海阔天空 自定义": [
            AppleSong("40", "海阔天空", "Beyond", "乐与怒", 324840),
            AppleSong("41", "海阔天空 (Live)", "Beyond", "演唱会", 400000),
        ],
    }


class WebHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {
            "NTA_CONFIG_DIR": self.tmp.name,
            "NTA_NETEASE_COOKIE": "",
            "NTA_NETEASE_UID": "",
            "NTA_APPLE_MUSIC_USER_TOKEN": "",
            "NTA_APPLE_DEVELOPER_TOKEN": "",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.songs = three_songs()
        self.netease = FakeNetease("cookie", self.songs)
        self.apple = FakeApple(three_search_map())
        self.state = AppState(
            config_file=False,
            netease_factory=lambda cookie: self.netease,
            apple_factory=lambda token, sf: self.apple,
            match_delay=0.0,
        )
        self.token = "test-api-token"
        self.server = create_server(self.state, port=0, api_token=self.token)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None, token="default"):
        headers = {}
        if token == "default":
            token = self.token
        if token is not None:
            headers["X-API-Token"] = token
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def call_json(self, method, path, body=None, token="default"):
        status, headers, raw = self.call(method, path, body, token)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = None
        return status, payload, headers

    def wait_job(self, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.state.snapshot()
            job = snap.get("job")
            if job and job["status"] != "running":
                return job, snap
            time.sleep(0.02)
        raise AssertionError("job did not finish in time")

    def test_index_and_auth_and_error_shapes(self):
        status, headers, raw = self.call("GET", "/", token=None)
        html = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("红心搬运", html)
        self.assertIn(self.token, html)
        self.assertNotIn("__NTA_API_TOKEN__", html)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))

        for method, path, body in (
            ("GET", "/api/state", None),
            ("GET", "/api/plan", None),
            ("POST", "/api/fetch", {}),
            ("POST", "/api/apply", {}),
        ):
            status, payload, _ = self.call_json(method, path, body, token=None)
            self.assertEqual(status, 401, (method, path))
            self.assertFalse(payload["ok"])
        status, payload, _ = self.call_json("GET", "/api/state", token="wrong-token")
        self.assertEqual(status, 401)

        status, payload, _ = self.call_json("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["state"]["credentials"]["has_netease"])
        self.assertEqual(payload["state"]["plan"], {"exists": False, "rev": 0})

        status, _, _ = self.call("GET", "/favicon.ico")
        self.assertEqual(status, 204)
        status, payload, _ = self.call_json("GET", "/api/unknown")
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        status, payload, _ = self.call_json("POST", "/api/unknown", {})
        self.assertEqual(status, 404)

        status, payload, _ = self.call_json("POST", "/api/credentials", b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("JSON", payload["error"])

        status, payload, _ = self.call_json("POST", "/api/credentials", {"netease_cookie": "foo=bar; baz=qux"})
        self.assertEqual(status, 400)
        self.assertIn("MUSIC_U", payload["error"])

    def test_full_workflow_over_http(self):
        # 1) Save credentials
        status, payload, _ = self.call_json(
            "POST",
            "/api/credentials",
            {
                "netease_cookie": "MUSIC_U=secret-cookie; __csrf=xyz",
                "apple_user_token": "A" * 40,
                "storefront": "cn",
                "remember": False,
            },
        )
        self.assertEqual(status, 200, payload)
        cred = payload["state"]["credentials"]
        self.assertTrue(cred["has_netease"])
        self.assertTrue(cred["has_apple"])
        self.assertEqual(cred["netease_source"], "session")
        self.assertFalse(cred["remember"])
        # Secrets never appear in state responses.
        self.assertNotIn("secret-cookie", json.dumps(payload))
        self.assertNotIn("A" * 40, json.dumps(payload))

        # 2) Fetch liked songs
        status, payload, _ = self.call_json("POST", "/api/fetch", {})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"]["job"]["kind"], "fetch")
        job, snap = self.wait_job()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(snap["songs"]["count"], 3)
        self.assertEqual(snap["songs"]["nickname"], "测试用户")
        self.assertEqual(snap["credentials"]["netease_uid"], "42")
        self.assertFalse(snap["plan"]["exists"])

        # 3) Match
        status, payload, _ = self.call_json("POST", "/api/match", {"refresh": False})
        self.assertEqual(status, 200, payload)
        job, snap = self.wait_job()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(snap["plan"]["total"], 3)
        self.assertEqual(snap["plan"]["matched"], 2)
        self.assertEqual(snap["plan"]["review"], 1)
        self.assertEqual(snap["plan"]["review_pending"], 1)
        self.assertEqual(snap["plan"]["selected"], 2)

        status, payload, _ = self.call_json("GET", "/api/plan")
        plan = payload["plan"]
        self.assertTrue(plan["exists"])
        self.assertEqual([e["netease"]["id"] for e in plan["entries"]], [1, 2, 3])
        by_id = {e["netease"]["id"]: e for e in plan["entries"]}
        self.assertEqual(by_id[1]["selected_id"], "10")
        self.assertEqual(by_id[2]["selected_id"], "40")
        self.assertEqual(by_id[3]["status"], "review")
        self.assertIsNone(by_id[3]["selected_id"])
        self.assertEqual(by_id[3]["suggested_id"], "30")
        self.assertEqual(by_id[1]["candidates"][0]["id"], "10")

        # 4) Manual selection, deselect, invalid candidate and accept-review
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 3, "selected_id": "30"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"]["plan"]["selected"], 3)
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 3, "selected_id": None})
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"]["plan"]["selected"], 2)
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 3, "selected_id": "999"})
        self.assertEqual(status, 400)
        self.assertIn("候选", payload["error"])
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 99999, "selected_id": "30"})
        self.assertEqual(status, 400)

        status, payload, _ = self.call_json("POST", "/api/plan/accept-review", {})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"]["changed"], 1)
        self.assertEqual(payload["state"]["plan"]["selected"], 3)
        self.assertEqual(payload["state"]["plan"]["review_pending"], 0)

        # 5) Custom search on the second song updates candidates, never auto-selects
        status, payload, _ = self.call_json("POST", "/api/search", {"netease_id": 2, "query": "海阔天空 自定义"})
        self.assertEqual(status, 200, payload)
        entry = payload["entry"]
        self.assertEqual([c["id"] for c in entry["candidates"]], ["40", "41"])
        self.assertEqual(entry["status"], "review")
        self.assertIsNone(entry["selected_id"])
        self.assertEqual(entry["suggested_id"], "40")
        self.assertTrue(entry["custom_search"])
        # Because the manual selection was cleared, selected drops to 2 and the
        # recomputed song now needs confirmation again.
        self.assertEqual(payload["state"]["plan"]["selected"], 2)
        self.assertEqual(payload["state"]["plan"]["review_pending"], 1)
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 2, "selected_id": "41"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"]["plan"]["selected"], 3)

        # 6) Apply
        status, payload, _ = self.call_json(
            "POST", "/api/apply", {"name": "  测试歌单  ", "description": "来自网易云"}
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"]["job"]["kind"], "apply")
        job, snap = self.wait_job()
        self.assertEqual(job["status"], "done", job)
        result = snap["result"]
        self.assertEqual(result["playlist_id"], "p.TEST1")
        self.assertEqual(result["name"], "测试歌单")
        self.assertEqual(result["added"], 3)
        self.assertEqual(result["selected"], 3)
        self.assertEqual(result["not_selected"], 0)
        self.assertTrue(result["created"])
        self.assertEqual(self.apple.playlists["p.TEST1"], ["10", "41", "30"])
        self.assertEqual(self.apple.create_calls[0]["name"], "测试歌单")
        self.assertEqual(self.apple.create_calls[0]["description"], "来自网易云")
        self.assertIn("已写入 3 首", job["message"])

        # 7) Editing or matching is blocked after success; re-fetch starts over
        status, payload, _ = self.call_json("POST", "/api/plan/entry", {"netease_id": 3, "selected_id": None})
        self.assertEqual(status, 400)
        self.assertIn("重新读取", payload["error"])
        status, payload, _ = self.call_json("POST", "/api/match", {"refresh": False})
        self.assertEqual(status, 400)
        self.assertIn("重新读取", payload["error"])
        status, payload, _ = self.call_json("POST", "/api/apply", {"name": "另一个"})
        self.assertEqual(status, 400)

        status, payload, _ = self.call_json("POST", "/api/fetch", {})
        self.assertEqual(status, 200, payload)
        job, snap = self.wait_job()
        self.assertEqual(job["status"], "done")
        self.assertIsNone(snap["result"])
        self.assertFalse(snap["plan"]["exists"])
        self.assertEqual(self.netease.calls, 2)

    def test_cancel_without_running_job_is_harmless(self):
        status, payload, _ = self.call_json("POST", "/api/job/cancel", {})
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["state"]["cancel_result"]["cancelled"])

    def test_forget_clears_session_and_plan(self):
        self.call_json(
            "POST",
            "/api/credentials",
            {"netease_cookie": "MUSIC_U=secret", "apple_user_token": "B" * 40, "remember": False},
        )
        self.call_json("POST", "/api/fetch", {})
        self.wait_job()
        status, payload, _ = self.call_json("POST", "/api/forget", {})
        self.assertEqual(status, 200)
        cred = payload["state"]["credentials"]
        self.assertFalse(cred["has_netease"])
        self.assertFalse(cred["has_apple"])
        self.assertIsNone(payload["state"]["songs"])
        self.assertFalse(payload["state"]["plan"]["exists"])
        self.assertTrue(cred["remember"])


class WebStateTests(unittest.TestCase):
    """Direct AppState tests that don't need an HTTP server."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {
            "NTA_CONFIG_DIR": self.tmp.name,
            "NTA_NETEASE_COOKIE": "",
            "NTA_NETEASE_UID": "",
            "NTA_APPLE_MUSIC_USER_TOKEN": "",
            "NTA_APPLE_DEVELOPER_TOKEN": "",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait(self, state, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = state.snapshot()
            job = snap.get("job")
            if job and job["status"] != "running":
                return job, snap
            time.sleep(0.01)
        raise AssertionError("job did not finish")

    def test_partial_apply_is_remembered_and_resumed_without_duplicates(self):
        songs = [NeteaseSong(i + 1, f"歌曲{i + 1}", ["歌手"], "专辑", 200000) for i in range(150)]
        search_map = {
            f"歌曲{i + 1} 歌手": [AppleSong(str(10000 + i), f"歌曲{i + 1}", "歌手", "专辑", 200000)]
            for i in range(150)
        }
        netease = FakeNetease("cookie", songs)
        apple = FakeApple(search_map)
        apple.fail_add_once = True
        state = AppState(
            config_file=False,
            netease_factory=lambda cookie: netease,
            apple_factory=lambda token, sf: apple,
            match_delay=0.0,
        )
        state.update_credentials(
            {"netease_cookie": "MUSIC_U=abc", "apple_user_token": "C" * 40, "storefront": "cn", "remember": False}
        )
        state.start_fetch()
        job, snap = self.wait(state)
        self.assertEqual(job["status"], "done")
        state.start_match(False)
        job, snap = self.wait(state)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(snap["plan"]["selected"], 150)
        self.assertEqual(snap["plan"]["total"], 150)

        state.start_apply({"name": "大批量歌单", "description": "测试断点续写"})
        job, snap = self.wait(state)
        self.assertEqual(job["status"], "error")
        self.assertIn("429", job["error"])
        pending = snap["pending"]
        self.assertIsNotNone(pending)
        self.assertEqual(pending["playlist_id"], "p.TEST1")
        self.assertEqual(pending["added"], 100)
        self.assertEqual(pending["total"], 150)
        self.assertEqual(len(apple.playlists["p.TEST1"]), 100)
        self.assertIsNone(snap["result"])

        # Resume the same playlist through the normal apply endpoint payload.
        state.start_apply({"name": "大批量歌单", "playlist_id": pending["playlist_id"]})
        job, snap = self.wait(state)
        self.assertEqual(job["status"], "done", job)
        result = snap["result"]
        self.assertFalse(result["created"])
        self.assertEqual(result["added"], 50)
        self.assertEqual(result["already_present"], 100)
        self.assertEqual(result["selected"], 150)
        self.assertIsNone(snap["pending"])
        playlist = apple.playlists["p.TEST1"]
        self.assertEqual(len(playlist), 150)
        self.assertEqual(len(set(playlist)), 150)
        self.assertEqual(len(apple.create_calls), 1)
        self.assertIn("已有 100 首", job["message"])

    def test_storefront_change_discards_plan_and_cookie_change_resets_all(self):
        songs = three_songs()
        netease = FakeNetease("cookie", songs)
        apple = FakeApple(three_search_map())
        state = AppState(
            config_file=False,
            netease_factory=lambda cookie: netease,
            apple_factory=lambda token, sf: apple,
            match_delay=0.0,
        )
        state.update_credentials(
            {"netease_cookie": "MUSIC_U=abc", "apple_user_token": "D" * 40, "storefront": "cn", "remember": False}
        )
        state.start_fetch()
        self.wait(state)
        state.start_match(False)
        self.wait(state)
        self.assertTrue(state.snapshot()["plan"]["exists"])

        state.update_credentials({"storefront": "us"})
        snap = state.snapshot()
        self.assertEqual(snap["credentials"]["storefront"], "us")
        self.assertIsNotNone(snap["songs"])
        self.assertFalse(snap["plan"]["exists"])

        state.update_credentials({"netease_cookie": "MUSIC_U=another"})
        snap = state.snapshot()
        self.assertIsNone(snap["songs"])
        self.assertFalse(snap["plan"]["exists"])
        self.assertEqual(snap["credentials"]["netease_uid"], "")

    def test_start_guards(self):
        state = AppState(
            config_file=False,
            netease_factory=lambda cookie: FakeNetease(cookie, three_songs()),
            apple_factory=lambda token, sf: FakeApple(three_search_map()),
            match_delay=0.0,
        )
        with self.assertRaises(AppError):
            state.start_fetch()
        with self.assertRaises(AppError):
            state.start_match(False)
        with self.assertRaises(AppError):
            state.start_apply({})
        with self.assertRaises(AppError):
            state.accept_review()
        with self.assertRaises(AppError):
            state.search_custom(1, "x")

        state.update_credentials(
            {"netease_cookie": "MUSIC_U=abc", "apple_user_token": "E" * 40, "storefront": "cn", "remember": False}
        )
        # Songs not fetched yet -> match error.
        with self.assertRaises(AppError):
            state.start_match(False)
        state.start_fetch()
        self.wait(state)
        # Plan not built yet -> apply error.
        with self.assertRaises(AppError):
            state.start_apply({"name": "x"})
        self.assertTrue(state.snapshot()["credentials"]["has_netease"])


if __name__ == "__main__":
    unittest.main()
