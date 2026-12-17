from __future__ import annotations

import json
import unittest
import urllib.parse

from netease_to_apple.errors import AuthError, UpstreamError
from netease_to_apple.http import HttpResponse
from netease_to_apple.netease import NeteaseClient, parse_song


def json_response(payload, status=200):
    return HttpResponse(status, {"content-type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        path = urllib.parse.urlsplit(url).path
        handler = self.routes.get(path)
        if handler is None:
            raise AssertionError(f"unexpected request: {method} {url}")
        if callable(handler):
            return handler(kwargs)
        if isinstance(handler, HttpResponse):
            return handler
        return json_response(handler)


def detail_song(sid, name, artists, album, dt, alia=None, tns=None):
    return {
        "id": sid,
        "name": name,
        "ar": [{"id": i, "name": a} for i, a in enumerate(artists)],
        "al": {"id": 1, "name": album},
        "dt": dt,
        "alia": alia or [],
        "tns": tns or [],
    }


class ParseSongTests(unittest.TestCase):
    def test_parse_song(self):
        raw = detail_song(347230, "海阔天空", ["Beyond"], "乐与怒", 324840, alia=["原版"], tns=["Boundless Oceans, Vast Skies", "原版"])
        parsed = parse_song(raw)
        self.assertEqual(parsed.id, 347230)
        self.assertEqual(parsed.title, "海阔天空")
        self.assertEqual(parsed.artists, ["Beyond"])
        self.assertEqual(parsed.album, "乐与怒")
        self.assertEqual(parsed.duration_ms, 324840)
        self.assertEqual(parsed.aliases, ["原版", "Boundless Oceans, Vast Skies"])


class FetchLikedSongsTests(unittest.TestCase):
    def make_client(self, routes, cookie="MUSIC_U=secret; __csrf=abc"):
        fake = FakeHttp(routes)
        client = NeteaseClient(cookie, http=fake)
        return client, fake

    def test_playlist_path_preserves_order_and_sends_cookie(self):
        account = {"code": 200, "account": {"id": 42}, "profile": {"userId": 42, "nickname": "测试用户"}}
        playlists = {
            "code": 200,
            "playlist": [
                {"id": 111, "name": "别的歌单", "specialType": 0},
                {"id": 999, "name": "测试用户喜欢的音乐", "specialType": 5},
            ],
        }
        detail = {
            "code": 200,
            "playlist": {
                "name": "测试用户喜欢的音乐",
                "trackCount": 3,
                "trackIds": [{"id": 3}, {"id": 1}, {"id": 2}],
            },
        }
        details_by_id = {
            1: detail_song(1, "第一首", ["甲"], "专辑一", 200000),
            2: detail_song(2, "第二首", ["乙", "丙"], "专辑二", 210000, tns=["Second"]),
            3: detail_song(3, "第三首", ["丁"], "专辑三", 220000),
        }

        def on_detail(kwargs):
            ids = [item["id"] for item in json.loads(kwargs["form"]["c"])]
            return json_response({"code": 200, "songs": [details_by_id[i] for i in reversed(ids)]})

        client, fake = self.make_client(
            {
                "/api/nuser/account/get": account,
                "/api/user/playlist": playlists,
                "/api/v6/playlist/detail": detail,
                "/api/v3/song/detail": on_detail,
            }
        )
        result = client.fetch_liked_songs(sleep=lambda _: None)
        self.assertEqual(result.uid, "42")
        self.assertEqual(result.nickname, "测试用户")
        self.assertEqual(result.playlist_id, 999)
        self.assertEqual(result.playlist_name, "测试用户喜欢的音乐")
        self.assertEqual(result.source, "playlist")
        self.assertEqual([s.id for s in result.songs], [3, 1, 2])
        self.assertEqual(result.missing_ids, [])
        self.assertEqual(result.songs[2].artists, ["乙", "丙"])
        self.assertEqual(result.songs[2].aliases, ["Second"])

        account_call = fake.calls[0]
        self.assertEqual(account_call["method"], "POST")
        self.assertEqual(account_call["url"], "https://music.163.com/api/nuser/account/get")
        self.assertIn("MUSIC_U=secret", account_call["headers"]["Cookie"])
        self.assertEqual(account_call["headers"]["Referer"], "https://music.163.com/")

    def test_falls_back_to_likelist_and_reports_missing_details(self):
        routes = {
            "/api/nuser/account/get": {"code": 200, "profile": {"userId": 7, "nickname": "N"}},
            "/api/user/playlist": {"code": 200, "playlist": []},
            "/api/song/like/get": {"code": 200, "ids": [5, 6, 5]},
            "/api/v3/song/detail": {"code": 200, "songs": [detail_song(6, "六", ["A"], "B", 1000)]},
        }
        client, _ = self.make_client(routes)
        result = client.fetch_liked_songs(sleep=lambda _: None)
        self.assertEqual(result.source, "likelist")
        self.assertIsNone(result.playlist_id)
        self.assertEqual([s.id for s in result.songs], [6])
        self.assertEqual(result.missing_ids, [5])

    def test_playlist_detail_failure_falls_back_to_likelist(self):
        routes = {
            "/api/nuser/account/get": {"code": 200, "profile": {"userId": 7}},
            "/api/user/playlist": {"code": 200, "playlist": [{"id": 5, "specialType": 5, "name": "liked"}]},
            "/api/v6/playlist/detail": {"code": 500},
            "/api/song/like/get": {"code": 200, "ids": [9]},
            "/api/v3/song/detail": {"code": 200, "songs": [detail_song(9, "九", ["A"], "B", 1000)]},
        }
        client, _ = self.make_client(routes)
        result = client.fetch_liked_songs(sleep=lambda _: None)
        self.assertEqual(result.source, "likelist")
        self.assertEqual([s.id for s in result.songs], [9])

    def test_empty_liked_playlist_returns_empty_without_error(self):
        routes = {
            "/api/nuser/account/get": {"code": 200, "profile": {"userId": 7}},
            "/api/user/playlist": {"code": 200, "playlist": [{"id": 5, "specialType": 5, "name": "liked"}]},
            "/api/v6/playlist/detail": {"code": 200, "playlist": {"name": "liked", "trackCount": 0, "trackIds": []}},
        }
        client, fake = self.make_client(routes)
        result = client.fetch_liked_songs(sleep=lambda _: None)
        self.assertEqual(result.songs, [])
        self.assertEqual(result.source, "playlist")
        self.assertFalse(any(c["url"].endswith("/api/song/like/get") for c in fake.calls))

    def test_account_requires_login(self):
        routes = {"/api/nuser/account/get": {"code": 200, "account": None, "profile": None}}
        client, _ = self.make_client(routes)
        with self.assertRaises(AuthError):
            client.get_account()

    def test_mismatched_uid_is_rejected_before_fetching(self):
        routes = {"/api/nuser/account/get": {"code": 200, "profile": {"userId": 42}}}
        client, fake = self.make_client(routes)
        with self.assertRaises(AuthError):
            client.fetch_liked_songs(uid="99")
        self.assertEqual(len(fake.calls), 1)

    def test_likelist_auth_error_becomes_auth_error(self):
        routes = {
            "/api/nuser/account/get": {"code": 200, "profile": {"userId": 7}},
            "/api/user/playlist": {"code": 301},
            "/api/song/like/get": {"code": 301},
        }
        client, _ = self.make_client(routes)
        with self.assertRaises(AuthError):
            client.fetch_liked_songs(sleep=lambda _: None)

    def test_non_json_and_http_errors_are_upstream_errors(self):
        client, _ = self.make_client({"/api/nuser/account/get": HttpResponse(200, {}, b"<html>blocked</html>")})
        with self.assertRaises(UpstreamError):
            client.get_account()

        client, _ = self.make_client({"/api/nuser/account/get": HttpResponse(503, {}, b"")})
        with self.assertRaises(UpstreamError):
            client.get_account()

    def test_detail_requests_are_batched(self):
        ids = list(range(1, 206))
        calls = []

        def on_detail(kwargs):
            wanted = [item["id"] for item in json.loads(kwargs["form"]["c"])]
            calls.append(wanted)
            return json_response({"code": 200, "songs": [detail_song(i, f"歌曲{i}", ["A"], "B", 1000) for i in wanted]})

        routes = {
            "/api/nuser/account/get": {"code": 200, "profile": {"userId": 7}},
            "/api/user/playlist": {"code": 200, "playlist": [{"id": 5, "specialType": 5, "name": "liked"}]},
            "/api/v6/playlist/detail": {"code": 200, "playlist": {"name": "liked", "trackCount": len(ids), "trackIds": [{"id": i} for i in ids]}},
            "/api/v3/song/detail": on_detail,
        }
        client, _ = self.make_client(routes)
        result = client.fetch_liked_songs(sleep=lambda _: None)
        self.assertEqual([len(c) for c in calls], [200, 5])
        self.assertEqual([s.id for s in result.songs], ids)


if __name__ == "__main__":
    unittest.main()
