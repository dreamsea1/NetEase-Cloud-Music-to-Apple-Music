from __future__ import annotations

import base64
import json
import time
import unittest
import urllib.parse

from netease_to_apple.apple import (
    API_BASE,
    AppleClient,
    DeveloperTokenSource,
    decode_jwt_payload,
    extract_developer_tokens,
    fetch_web_developer_token,
    library_playlist_url,
)
from netease_to_apple.errors import AuthError, NetworkError, RateLimitError, UpstreamError
from netease_to_apple.http import HttpResponse


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_jwt(payload: dict) -> str:
    header = b64url(json.dumps({"alg": "ES256", "kid": "TESTKEY"}).encode())
    body = b64url(json.dumps(payload).encode())
    return f"{header}.{body}.{'signature_' + 'x' * 20}"


def json_response(payload, status=200):
    return HttpResponse(status, {"content-type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


class FakeHttp:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.handler(method, url, kwargs)


def valid_manual_source():
    token = make_jwt({"iss": "TEAM", "exp": int(time.time()) + 3600})
    http = FakeHttp(lambda *_: (_ for _ in ()).throw(AssertionError("network should not be used")))
    return token, DeveloperTokenSource(manual_token=token, fetcher=lambda: (_ for _ in ()).throw(AssertionError("no fetch")))


def catalog_song(sid, name, artist, album, duration_ms, artwork=True):
    attrs = {
        "name": name,
        "artistName": artist,
        "albumName": album,
        "durationInMillis": duration_ms,
        "isrc": "USXXX0000001",
        "url": f"https://music.apple.com/cn/song/{sid}",
    }
    if artwork:
        attrs["artwork"] = {"url": "https://is1-ssl.mzstatic.com/image/thumb/x/{w}x{h}bb.{f}", "width": 3000, "height": 3000}
    return {"id": str(sid), "type": "songs", "attributes": attrs}


class TokenExtractionTests(unittest.TestCase):
    def test_jwt_decode_and_extract(self):
        token = make_jwt({"iss": "AMPWebPlay", "exp": 123})
        self.assertEqual(decode_jwt_payload(token)["iss"], "AMPWebPlay")
        js = ('const a="' + token + '"; const b="not.a.jwt"; const c="eyJhbGciOiJFUzI1NiJ9.eyJicm9rZW4i.sig";').encode()
        found = extract_developer_tokens(js)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0], token)

    def test_fetch_web_token_from_page_bundle(self):
        good = make_jwt({"iss": "AMPWebPlay", "exp": int(time.time()) + 5000})
        other = make_jwt({"iss": "SOME_TEAM", "exp": int(time.time()) + 5000})
        html = b'<html><script type="module" crossorigin src="/assets/index~abc123.js"></script></html>'
        js = ("var a='" + other + "';var b='" + good + "';").encode()

        def handler(method, url, kwargs):
            if url == "https://music.apple.com/us/browse":
                return HttpResponse(200, {}, html)
            if url == "https://music.apple.com/assets/index~abc123.js":
                return HttpResponse(200, {}, js)
            raise AssertionError(f"unexpected URL {url}")

        token, exp = fetch_web_developer_token(http=FakeHttp(handler))
        self.assertEqual(token, good)
        self.assertGreater(exp, int(time.time()) + 3600)
        self.assertEqual(exp, decode_jwt_payload(good)["exp"])

    def test_fetch_web_token_prefers_ampwebplay_over_expired(self):
        expired = make_jwt({"iss": "AMPWebPlay", "exp": 1})
        good = make_jwt({"iss": "AMPWebPlay", "exp": int(time.time()) + 7200})
        html = b'<script src="https://music.apple.com/assets/index~x.js"></script>'
        js = ("'" + expired + "','" + good + "'").encode()

        def handler(method, url, kwargs):
            if "browse" in url or "new" in url:
                return HttpResponse(200, {}, html)
            return HttpResponse(200, {}, js)

        token, exp = fetch_web_developer_token(http=FakeHttp(handler))
        self.assertEqual(token, good)
        self.assertGreater(exp, time.time() + 3600)

    def test_fetch_web_token_errors_when_no_valid_token(self):
        expired = make_jwt({"iss": "AMPWebPlay", "exp": 1})
        html = b'<script src="/assets/index~x.js"></script>'

        def handler(method, url, kwargs):
            if "assets" in url:
                return HttpResponse(200, {}, ("'" + expired + "'").encode())
            return HttpResponse(200, {}, html)

        with self.assertRaises(AuthError) as ctx:
            fetch_web_developer_token(http=FakeHttp(handler))
        self.assertIn("AMPWebPlay", str(ctx.exception))

    def test_fetch_web_token_errors_when_page_unavailable(self):
        def handler(method, url, kwargs):
            raise NetworkError("offline")

        with self.assertRaises(AuthError) as ctx:
            fetch_web_developer_token(http=FakeHttp(handler))
        self.assertIn("NTA_APPLE_DEVELOPER_TOKEN", str(ctx.exception))


class DeveloperTokenSourceTests(unittest.TestCase):
    def test_cached_token_is_reused_until_close_to_expiry(self):
        calls = []

        def fetcher():
            calls.append(1)
            return "fresh", int(time.time()) + 3600

        source = DeveloperTokenSource(cached_token="cached", cached_exp=int(time.time()) + 3600, fetcher=fetcher)
        self.assertEqual(source.get(), "cached")
        self.assertEqual(calls, [])
        self.assertTrue(source.status()["valid"])

    def test_expired_cache_refreshes_and_notifies(self):
        updates = []
        source = DeveloperTokenSource(
            cached_token="old",
            cached_exp=int(time.time()) - 10,
            fetcher=lambda: ("new", int(time.time()) + 3600),
            on_update=lambda token, exp: updates.append((token, exp)),
        )
        self.assertEqual(source.get(), "new")
        self.assertEqual(updates[0][0], "new")
        self.assertEqual(source.get(), "new")
        self.assertEqual(len(updates), 1)

    def test_force_refresh_ignores_valid_cache(self):
        source = DeveloperTokenSource(
            cached_token="old",
            cached_exp=int(time.time()) + 3600,
            fetcher=lambda: ("new", int(time.time()) + 3600),
        )
        self.assertEqual(source.get(), "old")
        self.assertEqual(source.get(force=True), "new")

    def test_manual_token_takes_precedence(self):
        token, source = valid_manual_source()
        self.assertEqual(source.get(), token)
        self.assertEqual(source.status()["source"], "manual")
        self.assertTrue(source.status()["valid"])

    def test_expired_or_malformed_manual_token_raises(self):
        expired = make_jwt({"exp": 1})
        source = DeveloperTokenSource(manual_token=expired)
        with self.assertRaises(AuthError):
            source.get()
        source = DeveloperTokenSource(manual_token="not-a-jwt")
        with self.assertRaises(AuthError):
            source.get()


class AppleClientTests(unittest.TestCase):
    def make_client(self, handler, storefront="cn"):
        _, source = valid_manual_source()
        fake = FakeHttp(handler)
        client = AppleClient("user-token-1234567890", storefront, tokens=source, http=fake)
        return client, fake

    def test_verify_detects_storefront_and_sends_both_tokens(self):
        def handler(method, url, kwargs):
            self.assertEqual(method, "GET")
            self.assertEqual(url, API_BASE + "/v1/me/storefront")
            headers = kwargs["headers"]
            self.assertTrue(headers["Authorization"].startswith("Bearer "))
            self.assertEqual(headers["Music-User-Token"], "user-token-1234567890")
            self.assertEqual(headers["Media-User-Token"], "user-token-1234567890")
            self.assertEqual(headers["Origin"], "https://music.apple.com")
            return json_response({"data": [{"id": "us", "type": "storefronts", "attributes": {"name": "United States"}}]})

        client, _ = self.make_client(handler)
        info = client.verify()
        self.assertEqual(info, {"storefront": "us", "name": "United States"})
        self.assertEqual(client.storefront, "us")

    def test_403_authentication_error_is_auth_error(self):
        payload = {"errors": [{"status": "403", "code": "40300", "title": "Authentication required for request"}]}
        client, _ = self.make_client(lambda *_: json_response(payload, 403))
        with self.assertRaises(AuthError) as ctx:
            client.verify()
        self.assertIn("media-user-token", str(ctx.exception))

    def test_403_write_permission_is_upstream_error(self):
        payload = {"errors": [{"status": "403", "title": "Forbidden", "detail": "This playlist cannot be modified"}]}
        client, _ = self.make_client(lambda *_: json_response(payload, 403))
        with self.assertRaises(UpstreamError) as ctx:
            client.add_tracks("p.ABC", ["1"])
        self.assertIn("403", str(ctx.exception))

    def test_429_is_rate_limit_error(self):
        client, _ = self.make_client(lambda *_: json_response({"errors": []}, 429))
        with self.assertRaises(RateLimitError) as ctx:
            client.verify()
        self.assertIn("429", str(ctx.exception))

    def test_500_and_400_are_upstream_errors_with_details(self):
        payload = {"errors": [{"status": "400", "title": "Bad Request", "detail": "Invalid track id"}]}
        client, _ = self.make_client(lambda *_: json_response(payload, 400))
        with self.assertRaises(UpstreamError) as ctx:
            client.create_playlist("x", "", ["bad"])
        self.assertIn("Invalid track id", str(ctx.exception))
        client, _ = self.make_client(lambda *_: HttpResponse(503, {}, b"down"))
        with self.assertRaises(UpstreamError):
            client.verify()

    def test_401_refreshes_developer_token_once_and_retries(self):
        fetches = []

        def fetcher():
            fetches.append(1)
            return "new-token", int(time.time()) + 3600

        source = DeveloperTokenSource(cached_token="old-token", cached_exp=int(time.time()) + 3600, fetcher=fetcher)
        seen_auth = []

        def handler(method, url, kwargs):
            seen_auth.append(kwargs["headers"]["Authorization"])
            if len(seen_auth) == 1:
                return json_response({"errors": [{"title": "Unauthorized"}]}, 401)
            return json_response({"data": [{"id": "cn", "attributes": {"name": "China"}}]})

        fake = FakeHttp(handler)
        client = AppleClient("user-token-1234567890", "cn", tokens=source, http=fake)
        info = client.verify()
        self.assertEqual(info["storefront"], "cn")
        self.assertEqual(seen_auth, ["Bearer old-token", "Bearer new-token"])
        self.assertEqual(len(fetches), 1)

    def test_401_with_manual_token_raises_auth_error(self):
        client, fake = self.make_client(lambda *_: json_response({"errors": []}, 401))
        with self.assertRaises(AuthError):
            client.verify()
        self.assertEqual(len(fake.calls), 1)

    def test_search_parses_catalog_songs_and_parameters(self):
        payload = {
            "results": {
                "songs": {
                    "data": [
                        catalog_song("535824738", "晴天", "周杰伦", "叶惠美", 269747),
                        catalog_song("1485220317", "晴天 (Live)", "周杰伦", "演唱会", 249760),
                        {"id": "bad", "attributes": {}},
                    ]
                }
            }
        }

        def handler(method, url, kwargs):
            self.assertEqual(method, "GET")
            self.assertEqual(url, API_BASE + "/v1/catalog/cn/search")
            self.assertEqual(kwargs["params"]["types"], "songs")
            self.assertEqual(kwargs["params"]["term"], "晴天 周杰伦")
            self.assertEqual(kwargs["params"]["limit"], "25")
            self.assertNotIn("Music-User-Token", kwargs["headers"])
            return json_response(payload)

        client, _ = self.make_client(handler)
        songs = client.search_songs("  晴天   周杰伦 ", limit=100)
        self.assertEqual([s.id for s in songs], ["535824738", "1485220317", "bad"])
        self.assertEqual(songs[0].title, "晴天")
        self.assertEqual(songs[0].artist, "周杰伦")
        self.assertEqual(songs[0].album, "叶惠美")
        self.assertEqual(songs[0].duration_ms, 269747)
        self.assertEqual(songs[0].artwork_url, "https://is1-ssl.mzstatic.com/image/thumb/x/160x160bb.jpg")
        self.assertEqual(songs[0].isrc, "USXXX0000001")

    def test_search_empty_term_makes_no_request(self):
        client, fake = self.make_client(lambda *_: (_ for _ in ()).throw(AssertionError("no request")))
        self.assertEqual(client.search_songs("   "), [])
        self.assertEqual(fake.calls, [])

    def test_create_playlist_body_and_id(self):
        def handler(method, url, kwargs):
            self.assertEqual(method, "POST")
            self.assertEqual(url, API_BASE + "/v1/me/library/playlists")
            body = kwargs["json_body"]
            self.assertEqual(body["attributes"]["name"], "红心歌曲")
            self.assertEqual(body["attributes"]["description"], "从网易云导入")
            self.assertIs(body["attributes"]["isPublic"], False)
            self.assertEqual(
                body["relationships"]["tracks"]["data"],
                [{"id": "1", "type": "songs"}, {"id": "2", "type": "songs"}],
            )
            return json_response({"data": [{"id": "p.NEWPLAYLIST", "type": "library-playlists"}]}, 201)

        client, _ = self.make_client(handler)
        pid = client.create_playlist("红心歌曲", "从网易云导入", ["1", "2"])
        self.assertEqual(pid, "p.NEWPLAYLIST")

    def test_create_playlist_limits_and_missing_id(self):
        client, fake = self.make_client(lambda *_: json_response({"data": []}, 201))
        with self.assertRaises(ValueError):
            client.create_playlist("x", "", [str(i) for i in range(101)])
        self.assertEqual(fake.calls, [])
        with self.assertRaises(UpstreamError):
            client.create_playlist("x", "", ["1"])

    def test_add_tracks_path_body_and_noop(self):
        def handler(method, url, kwargs):
            self.assertEqual(method, "POST")
            self.assertEqual(url, API_BASE + "/v1/me/library/playlists/p.ABC/tracks")
            self.assertEqual(
                kwargs["json_body"],
                {"data": [{"id": "11", "type": "songs"}, {"id": "22", "type": "songs"}]},
            )
            return HttpResponse(204, {}, b"")

        client, _ = self.make_client(handler)
        client.add_tracks("p.ABC", ["11", "22"])
        client.add_tracks("p.ABC", [])
        self.assertEqual(len(client._http.calls), 1)
        with self.assertRaises(ValueError):
            client.add_tracks("p.ABC", [str(i) for i in range(101)])

    def test_get_playlist_catalog_ids_follows_next_and_extracts_ids(self):
        page1 = {
            "data": [
                {"id": "i.LIB1", "attributes": {"playParams": {"catalogId": "555"}}},
                {"id": "i.LIB2", "relationships": {"catalog": {"data": [{"id": "111"}]}}},
                {"id": "222", "attributes": {}},
            ],
            "next": "/v1/me/library/playlists/p.ABC/tracks?offset=100&limit=100",
        }
        page2 = {
            "data": [
                {"id": "i.LIB3", "attributes": {"playParams": {"catalogId": "333"}}},
            ]
        }

        def handler(method, url, kwargs):
            self.assertEqual(method, "GET")
            if url.endswith("/tracks"):
                self.assertEqual(kwargs["params"], {"limit": "100", "offset": "0", "include": "catalog"})
                return json_response(page1)
            if url.endswith("offset=100&limit=100"):
                self.assertIsNone(kwargs.get("params"))
                return json_response(page2)
            raise AssertionError(url)

        client, _ = self.make_client(handler)
        ids = client.get_playlist_catalog_ids("p.ABC")
        self.assertEqual(ids, {"555", "111", "222", "333"})

    def test_library_playlist_url(self):
        self.assertEqual(
            library_playlist_url("cn", "p.ABC"),
            "https://music.apple.com/cn/library/playlist/p.ABC",
        )


if __name__ == "__main__":
    unittest.main()
