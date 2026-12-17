from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from netease_to_apple.apple import AppleSong
from netease_to_apple.errors import AppError, PartialApplyError, RateLimitError
from netease_to_apple.matching import build_entry
from netease_to_apple.netease import NeteaseSong
from netease_to_apple.transfer import (
    apply_plan,
    create_plan,
    load_plan_file,
    match_plan,
    plan_songs,
    resume_compatible,
    save_plan_file,
)


def nsong(sid, title, artists=None, album="专辑", duration_ms=200000):
    return NeteaseSong(
        id=sid,
        title=title,
        artists=list(artists if artists is not None else ["歌手"]),
        album=album,
        duration_ms=duration_ms,
    )


def asong(sid, title, artists=None, album="专辑", duration_ms=200000):
    return AppleSong(
        id=str(sid),
        title=title,
        artist=artists if artists is not None else "歌手",
        album=album,
        duration_ms=duration_ms,
    )


class FakeApple:
    def __init__(self, search_map=None, *, fail_queries=None, existing=None, fail_add_once=False, storefront="cn"):
        self.search_map = search_map or {}
        self.fail_queries = dict(fail_queries or {})
        self.existing = set(existing or set())
        self.fail_add_once = fail_add_once
        self.storefront = storefront
        self.search_calls = []
        self.create_calls = []
        self.add_calls = []
        self.playlists = {}
        self.verify_calls = 0

    def verify(self):
        self.verify_calls += 1
        return {"storefront": self.storefront, "name": "Test"}

    def search_songs(self, term, *, limit=15, storefront=None):
        self.search_calls.append((term, limit, storefront))
        if self.fail_queries.get(term, 0) > 0:
            self.fail_queries[term] -= 1
            raise RateLimitError("429 from fake")
        return list(self.search_map.get(term, []))

    def create_playlist(self, name, description="", track_ids=None, *, is_public=False):
        ids = list(track_ids or [])
        self.create_calls.append({"name": name, "description": description, "track_ids": ids, "is_public": is_public})
        pid = f"p.CREATED{len(self.playlists) + 1}"
        self.playlists[pid] = list(ids)
        return pid

    def add_tracks(self, playlist_id, track_ids):
        self.add_calls.append((playlist_id, list(track_ids)))
        if self.fail_add_once:
            self.fail_add_once = False
            raise RateLimitError("429 mid-way")
        self.playlists.setdefault(playlist_id, []).extend(track_ids)

    def get_playlist_catalog_ids(self, playlist_id):
        return set(self.playlists.get(playlist_id, self.existing))


def make_selected_plan(n, *, apple_offset=1000, unselected=0):
    plan = {"schema": 1, "storefront": "cn", "songs": [], "entries": [], "total_songs": n + unselected}
    for i in range(n):
        song = nsong(i + 1, f"歌曲{i + 1}")
        cand = asong(str(apple_offset + i), f"歌曲{i + 1}")
        entry = build_entry(song, [cand])
        # Force selection regardless of confidence rules in case data changes.
        entry["selected_id"] = str(apple_offset + i)
        plan["songs"].append(song.to_dict())
        plan["entries"].append(entry)
    for j in range(unselected):
        song = nsong(50000 + j, f"未选{j}")
        entry = build_entry(song, [])
        plan["songs"].append(song.to_dict())
        plan["entries"].append(entry)
    return plan


class PlanMatchingTests(unittest.TestCase):
    def test_create_plan_and_roundtrip(self):
        songs = [nsong(1, "晴天"), nsong(2, "七里香")]
        plan = create_plan(songs, "CN", {"uid": "42"})
        self.assertEqual(plan["storefront"], "cn")
        self.assertEqual([s.id for s in plan_songs(plan)], [1, 2])
        self.assertEqual(plan["entries"], [])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "plan.json"
            save_plan_file(plan, path)
            loaded = load_plan_file(path)
            self.assertEqual(loaded["netease"]["uid"], "42")
            self.assertTrue(resume_compatible(loaded, songs, "cn"))
            self.assertFalse(resume_compatible(loaded, songs, "us"))
            self.assertFalse(resume_compatible(loaded, songs[:1], "cn"))

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AppError):
                load_plan_file(Path(tmp) / "missing.json")
            bad = Path(tmp) / "bad.json"
            bad.write_text("{oops", encoding="utf-8")
            with self.assertRaises(AppError):
                load_plan_file(bad)

    def test_match_plan_resolves_and_uses_fallback_query(self):
        s1 = nsong(1, "晴天", ["周杰伦"], "叶惠美", 269747)
        s2 = nsong(2, "海阔天空", ["Beyond"], "乐与怒", 324840)
        apple_map = {
            "晴天 周杰伦": [asong(10, "晴天", "周杰伦", "叶惠美", 269747)],
            "海阔天空 Beyond": [],  # first query returns nothing -> fallback is tried
        }
        plan = create_plan([s1, s2], "cn")
        saves = []
        events = []
        client = FakeApple(apple_map)
        summary = match_plan(
            client,
            plan,
            delay=0,
            progress=lambda done, total, song, stage: events.append((done, total, song.id, stage)),
            save=lambda p: saves.append(len(p["entries"])),
            sleep=lambda _: None,
        )
        self.assertEqual(summary["completed"], 2)
        self.assertEqual(len(plan["entries"]), 2)
        self.assertEqual([e["netease"]["id"] for e in plan["entries"]], [1, 2])
        self.assertEqual(saves, [1, 2])
        self.assertEqual([c[0] for c in client.search_calls], ["晴天 周杰伦", "海阔天空 Beyond"])
        self.assertEqual(plan["entries"][0]["status"], "matched")
        # The fallback query is identical here, so it is not sent twice.
        self.assertEqual(plan["entries"][1]["status"], "unmatched")
        self.assertIn((2, 2, 2, "done"), events)

    def test_fallback_query_differs_for_live_titles(self):
        s1 = nsong(1, "晴天 (Live)", ["周杰伦"], "演唱会", 299360)
        client = FakeApple({"晴天 Live 周杰伦": [], "晴天 周杰伦": [asong(5, "晴天 (Live)", "周杰伦", "演唱会", 299360)]})
        plan = create_plan([s1], "cn")
        summary = match_plan(client, plan, delay=0, sleep=lambda _: None)
        self.assertEqual([c[0] for c in client.search_calls], ["晴天 Live 周杰伦", "晴天 周杰伦"])
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(plan["entries"][0]["selected_id"], "5")

    def test_resume_after_failure_skips_completed_and_preserves_selection(self):
        songs = [nsong(1, "第一首"), nsong(2, "第二首"), nsong(3, "第三首")]
        search_map = {
            "第一首 歌手": [asong(101, "第一首"), asong(102, "第一首 (Live)", "别的歌手", "现场", 230000)],
            "第二首 歌手": [asong(201, "第二首")],
            "第三首 歌手": [asong(301, "第三首")],
        }
        plan = create_plan(songs, "cn")
        first_client = FakeApple(search_map, fail_queries={"第二首 歌手": 1})
        with self.assertRaises(RateLimitError):
            match_plan(first_client, plan, delay=0, sleep=lambda _: None)
        self.assertEqual([e["netease"]["id"] for e in plan["entries"]], [1])
        # Simulate manual choice on the completed entry.
        plan["entries"][0]["selected_id"] = "101"
        plan["entries"][0]["manual"] = True

        second_client = FakeApple(search_map)
        summary = match_plan(second_client, plan, delay=0, sleep=lambda _: None)
        self.assertEqual(summary["completed"], 3)
        self.assertEqual([c[0] for c in second_client.search_calls], ["第二首 歌手", "第三首 歌手"])
        self.assertEqual([e["netease"]["id"] for e in plan["entries"]], [1, 2, 3])
        self.assertEqual(plan["entries"][0]["selected_id"], "101")
        self.assertTrue(plan["entries"][0]["manual"])

    def test_cancel_stops_between_songs(self):
        songs = [nsong(1, "一"), nsong(2, "二"), nsong(3, "三")]
        search_map = {f"{s.title} 歌手": [asong(100 + s.id, s.title)] for s in songs}
        client = FakeApple(search_map)
        plan = create_plan(songs, "cn")
        event = threading.Event()
        summary = match_plan(
            client,
            plan,
            delay=0,
            cancel_event=event,
            on_entry=lambda entry: event.set(),
            sleep=lambda _: None,
        )
        self.assertTrue(summary["cancelled"])
        self.assertEqual(len(plan["entries"]), 1)
        self.assertEqual(len(client.search_calls), 1)

    def test_refresh_re_queries_and_discards_manual_selection(self):
        songs = [nsong(1, "第一首")]
        plan = create_plan(songs, "cn")
        match_plan(FakeApple({"第一首 歌手": [asong(101, "第一首")]}), plan, delay=0, sleep=lambda _: None)
        plan["entries"][0]["selected_id"] = None
        plan["entries"][0]["manual"] = True
        client = FakeApple({"第一首 歌手": [asong(999, "第一首")]})
        match_plan(client, plan, refresh=True, delay=0, sleep=lambda _: None)
        self.assertEqual(len(client.search_calls), 1)
        self.assertEqual(plan["entries"][0]["selected_id"], "999")
        self.assertFalse(plan["entries"][0]["manual"])

    def test_rate_delay_is_applied_between_requests(self):
        songs = [nsong(1, "一"), nsong(2, "二")]
        client = FakeApple({"一 歌手": [], "二 歌手": []})
        plan = create_plan(songs, "cn")
        sleeps = []
        match_plan(client, plan, delay=0.25, sleep=sleeps.append)
        self.assertEqual(sleeps, [0.25])


class ApplyPlanTests(unittest.TestCase):
    def test_create_playlist_batches_100_and_50(self):
        plan = make_selected_plan(150, unselected=3)
        client = FakeApple()
        progress = []
        result = apply_plan(client, plan, "  我的红心  ", "从网易云导入", progress=lambda a, b: progress.append((a, b)))
        self.assertEqual(result["playlist_id"], "p.CREATED1")
        self.assertTrue(result["created"])
        self.assertEqual(result["added"], 150)
        self.assertEqual(result["selected"], 150)
        self.assertEqual(result["not_selected"], 3)
        self.assertEqual(result["batches"], 2)
        self.assertEqual(result["playlist_url"], "https://music.apple.com/cn/library/playlist/p.CREATED1")
        self.assertEqual(len(client.create_calls[0]["track_ids"]), 100)
        self.assertEqual(client.create_calls[0]["name"], "我的红心")
        self.assertEqual(client.create_calls[0]["description"], "从网易云导入")
        self.assertEqual(len(client.add_calls), 1)
        self.assertEqual(len(client.add_calls[0][1]), 50)
        self.assertEqual(progress[-1], (150, 150))
        self.assertEqual(len(client.playlists["p.CREATED1"]), 150)
        self.assertEqual(len(set(client.playlists["p.CREATED1"])), 150)

    def test_partial_failure_then_resume_without_duplicates(self):
        plan = make_selected_plan(150)
        client = FakeApple(fail_add_once=True)
        with self.assertRaises(PartialApplyError) as ctx:
            apply_plan(client, plan, "红心")
        exc = ctx.exception
        self.assertEqual(exc.playlist_id, "p.CREATED1")
        self.assertEqual(exc.added, 100)
        self.assertEqual(exc.total, 150)
        self.assertIsInstance(exc.original, RateLimitError)
        self.assertEqual(len(client.playlists["p.CREATED1"]), 100)

        result = apply_plan(client, plan, "红心", playlist_id=exc.playlist_id)
        self.assertFalse(result["created"])
        self.assertEqual(result["added"], 50)
        self.assertEqual(result["already_present"], 100)
        self.assertEqual(result["selected"], 150)
        self.assertEqual(len(client.playlists["p.CREATED1"]), 150)
        self.assertEqual(len(set(client.playlists["p.CREATED1"])), 150)
        self.assertEqual(len(client.create_calls), 1)

    def test_append_all_present_is_noop(self):
        plan = make_selected_plan(5)
        client = FakeApple(existing={"1000", "1001", "1002", "1003", "1004"})
        result = apply_plan(client, plan, "红心", playlist_id="p.EXISTING")
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["already_present"], 5)
        self.assertEqual(client.add_calls, [])
        self.assertEqual(client.create_calls, [])

    def test_append_partial_existing_adds_only_missing(self):
        plan = make_selected_plan(5)
        client = FakeApple(existing={"1000", "1002"})
        result = apply_plan(client, plan, "红心", playlist_id="p.EXISTING")
        self.assertEqual(result["added"], 3)
        self.assertEqual(result["already_present"], 2)
        self.assertEqual(len(client.add_calls), 1)
        self.assertEqual(client.add_calls[0][1], ["1001", "1003", "1004"])

    def test_duplicate_selected_catalog_ids_are_written_once(self):
        song1 = nsong(1, "第一首")
        song2 = nsong(2, "第二首")
        cand = asong(777, "第一首")
        e1 = build_entry(song1, [cand]); e1["selected_id"] = "777"
        e2 = build_entry(song2, [cand]); e2["selected_id"] = "777"
        plan = {"storefront": "cn", "songs": [song1.to_dict(), song2.to_dict()], "entries": [e1, e2]}
        client = FakeApple()
        result = apply_plan(client, plan, "红心")
        self.assertEqual(result["selected"], 1)
        self.assertEqual(result["entry_selected"], 2)
        self.assertEqual(result["not_selected"], 0)
        self.assertEqual(client.create_calls[0]["track_ids"], ["777"])

    def test_errors_for_no_selection_unknown_candidate_and_blank_name(self):
        plan = make_selected_plan(0, unselected=2)
        with self.assertRaises(AppError):
            apply_plan(FakeApple(), plan, "红心")

        plan = make_selected_plan(1)
        with self.assertRaises(AppError):
            apply_plan(FakeApple(), plan, "   ")

        plan["entries"][0]["selected_id"] = "does-not-exist"
        with self.assertRaises(AppError) as ctx:
            apply_plan(FakeApple(), plan, "红心")
        self.assertIn("候选列表", str(ctx.exception))

    def test_first_create_failure_has_no_playlist_id(self):
        class FailingCreate(FakeApple):
            def create_playlist(self, *args, **kwargs):
                raise RateLimitError("429 on create")

        plan = make_selected_plan(3)
        with self.assertRaises(RateLimitError):
            apply_plan(FailingCreate(), plan, "红心")


if __name__ == "__main__":
    unittest.main()
