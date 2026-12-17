from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from netease_to_apple.config import (
    DEFAULTS,
    config_dir,
    config_path,
    load_config,
    mask,
    normalize_apple_user_token,
    normalize_netease_cookie,
    save_config,
)
from netease_to_apple.errors import AuthError


class CookieNormalizationTests(unittest.TestCase):
    def test_full_cookie_header(self):
        raw = "Cookie: MUSIC_U=abc123; __csrf=def456"
        result = normalize_netease_cookie(raw)
        self.assertEqual(result, "MUSIC_U=abc123; __csrf=def456; os=pc; appver=2.9.7")

    def test_music_u_value_only_is_wrapped(self):
        self.assertEqual(normalize_netease_cookie("deadbeef123"), "MUSIC_U=deadbeef123; os=pc; appver=2.9.7")

    def test_existing_extra_cookies_are_kept(self):
        result = normalize_netease_cookie("__csrf=x; MUSIC_U=abc; os=pc; appver=9.0")
        self.assertEqual(result, "__csrf=x; MUSIC_U=abc; os=pc; appver=9.0")

    def test_multiline_paste_is_accepted(self):
        result = normalize_netease_cookie("MUSIC_U=abc;\n__csrf=xyz")
        self.assertIn("MUSIC_U=abc", result)
        self.assertIn("__csrf=xyz", result)

    def test_missing_music_u_or_empty_value_is_rejected(self):
        for raw in ("", "   ", "foo=bar; baz=qux", "MUSIC_U=; os=pc", "__csrf=only"):
            with self.subTest(raw=raw):
                with self.assertRaises(AuthError):
                    normalize_netease_cookie(raw)

    def test_apple_raw_token(self):
        token = "A" * 40
        self.assertEqual(normalize_apple_user_token(token), token)

    def test_apple_token_with_prefix_or_cookie_header(self):
        token = "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        self.assertEqual(normalize_apple_user_token(f"media-user-token={token}"), token)
        self.assertEqual(normalize_apple_user_token(f"foo=bar; media-user-token={token}; baz=1"), token)
        self.assertEqual(normalize_apple_user_token(f"Cookie: foo=bar; media-user-token={token}"), token)

    def test_apple_token_rejects_empty_cookie_without_token(self):
        for raw in ("", "   ", "foo=bar; baz=qux", "short"):
            with self.subTest(raw=raw):
                with self.assertRaises(AuthError):
                    normalize_apple_user_token(raw)


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"NTA_CONFIG_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_when_file_missing(self):
        cfg = load_config()
        self.assertEqual(cfg, DEFAULTS)
        self.assertEqual(config_dir(), Path(self.tmp.name))
        self.assertEqual(config_path(), Path(self.tmp.name) / "config.json")

    def test_roundtrip_and_unknown_keys_ignored(self):
        cfg = load_config()
        cfg["netease_cookie"] = "MUSIC_U=secret"
        cfg["storefront"] = "us"
        path = save_config(cfg)
        self.assertTrue(path.exists())
        loaded = load_config()
        self.assertEqual(loaded["netease_cookie"], "MUSIC_U=secret")
        self.assertEqual(loaded["storefront"], "us")
        path.write_text('{"storefront": "jp", "unknown": 1}', encoding="utf-8")
        loaded = load_config()
        self.assertEqual(loaded["storefront"], "jp")
        self.assertNotIn("unknown", loaded)

    def test_corrupt_file_falls_back_to_defaults(self):
        config_path().write_text("{not json", encoding="utf-8")
        self.assertEqual(load_config(), DEFAULTS)

    def test_mask_hides_secret(self):
        self.assertEqual(mask("abcdefghijklmnop"), "abcd…mnop")
        self.assertEqual(mask("short"), "•••••")
        self.assertEqual(mask(""), "")


if __name__ == "__main__":
    unittest.main()
