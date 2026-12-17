from __future__ import annotations

import unittest

from netease_to_apple.apple import AppleSong
from netease_to_apple.matching import (
    apply_accept_review,
    build_entry,
    build_fallback_query,
    build_search_query,
    core_text,
    rank_candidates,
    summarize_plan,
    version_tags,
)
from netease_to_apple.netease import NeteaseSong


def song(sid=1, title="晴天", artists=None, album="叶惠美", duration_ms=269747, aliases=None):
    return NeteaseSong(
        id=sid,
        title=title,
        artists=list(artists if artists is not None else ["周杰伦"]),
        album=album,
        duration_ms=duration_ms,
        aliases=list(aliases or []),
    )


def apple(sid="100", title="晴天", artist="周杰伦", album="叶惠美", duration_ms=269747):
    return AppleSong(
        id=str(sid),
        title=title,
        artist=artist,
        album=album,
        duration_ms=duration_ms,
    )


class TextNormalizationTests(unittest.TestCase):
    def test_core_text_strips_brackets_suffixes_and_punctuation(self):
        self.assertEqual(core_text("晴天 (Live)"), "晴天")
        self.assertEqual(core_text("晴天【Live】"), "晴天")
        self.assertEqual(core_text("Love Story (Taylor’s Version)"), "lovestory")
        self.assertEqual(core_text("Don’t Stop Me Now"), "dontstopmenow")
        self.assertEqual(core_text("Hotel California - 2013 Remaster"), "hotelcalifornia")
        self.assertEqual(core_text("ＡＢＣ　（伴奏）"), "abc")

    def test_version_tags_detect_hard_and_soft_versions(self):
        self.assertIn("live", version_tags("晴天 (Live)"))
        self.assertIn("live", version_tags("晴天", "2004 无与伦比演唱会 (Live)"))
        self.assertIn("instrumental", version_tags("晴天 (伴奏)"))
        self.assertIn("remix", version_tags("Song (DJ Remix)"))
        self.assertIn("remaster", version_tags("Hotel California (2013 Remaster)"))
        self.assertNotIn("live", version_tags("晴天", "叶惠美"))
        self.assertNotIn("live", version_tags("Live a Life", "Live a Life"))

    def test_search_query_removes_version_brackets_but_keeps_keyword(self):
        live = song(title="晴天 (Live)")
        self.assertEqual(build_search_query(live), "晴天 Live 周杰伦")
        self.assertEqual(build_fallback_query(live), "晴天 周杰伦")

    def test_search_query_drops_long_soundtrack_description(self):
        track = song(title="光年之外 (电影《太空旅客》主题曲)", artists=["G.E.M.邓紫棋"], album="光年之外")
        self.assertEqual(build_search_query(track), "光年之外 G.E.M.邓紫棋")

    def test_search_query_has_no_dash_separator(self):
        track = song(title="Hotel California", artists=["Eagles"], album="Hotel California")
        query = build_search_query(track)
        self.assertNotIn(" - ", query)
        self.assertEqual(query, "Hotel California Eagles")


class ScoringTests(unittest.TestCase):
    def test_exact_match_is_high_and_selected(self):
        entry = build_entry(song(), [apple()])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "100")
        best = entry["candidates"][0]
        self.assertEqual(best["confidence"], "high")
        self.assertGreaterEqual(best["score"], 95)
        self.assertIn("标题一致", best["reasons"])
        self.assertIn("艺人一致", best["reasons"])

    def test_studio_song_prefers_studio_over_live_and_instrumental(self):
        live = apple("1", "晴天 (Live)", "周杰伦", "2004 无与伦比演唱会 (Live)", 299360)
        studio = apple("2", "晴天", "周杰伦", "叶惠美", 269747)
        instrumental = apple("3", "晴天 (伴奏)", "周杰伦", "叶惠美 (伴奏)", 269700)
        entry = build_entry(song(), [live, instrumental, studio])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "2")
        by_id = {c["id"]: c for c in entry["candidates"]}
        self.assertEqual(by_id["2"]["confidence"], "high")
        self.assertEqual(by_id["1"]["confidence"], "low")
        self.assertIn("live", by_id["1"]["signals"]["version_mismatches"])
        self.assertNotEqual(by_id["3"]["confidence"], "high")
        self.assertIn("instrumental", by_id["3"]["signals"]["version_mismatches"])

    def test_studio_song_is_not_replaced_when_only_live_exists(self):
        live = apple("1", "晴天 (Live)", "周杰伦", "2004 无与伦比演唱会 (Live)", 299360)
        entry = build_entry(song(), [live])
        self.assertIsNone(entry["selected_id"])
        self.assertNotEqual(entry["status"], "matched")
        cand = entry["candidates"][0]
        self.assertEqual(cand["confidence"], "low")
        self.assertIn("live", cand["signals"]["version_mismatches"])

    def test_live_source_selects_live_version_not_studio(self):
        live_src = song(title="晴天 (Live)", album="2004 无与伦比演唱会 (Live)", duration_ms=299360)
        studio = apple("2", "晴天", "周杰伦", "叶惠美", 269747)
        live = apple("1", "晴天 (Live)", "周杰伦", "2004 无与伦比演唱会 (Live)", 299360)
        entry = build_entry(live_src, [studio, live])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "1")
        by_id = {c["id"]: c for c in entry["candidates"]}
        self.assertEqual(by_id["1"]["confidence"], "high")
        self.assertIn("live", by_id["2"]["signals"]["version_mismatches"])

    def test_different_artist_is_never_auto_selected(self):
        other = apple("9", "晴天", "某翻唱歌手", "新专辑", 269500)
        entry = build_entry(song(), [other])
        self.assertIsNone(entry["selected_id"])
        self.assertNotEqual(entry["status"], "matched")
        self.assertEqual(entry["status"], "review")
        self.assertEqual(entry["candidates"][0]["confidence"], "medium")

    def test_wrong_artist_with_very_different_duration_is_unmatched(self):
        other = apple("9", "晴天", "某翻唱歌手", "新专辑", 400000)
        entry = build_entry(song(), [other])
        self.assertEqual(entry["status"], "unmatched")
        self.assertIsNone(entry["selected_id"])
        self.assertIsNone(entry["suggested_id"])

    def test_alias_title_can_produce_high_confidence(self):
        track = song(
            title="海阔天空",
            artists=["Beyond"],
            album="乐与怒",
            duration_ms=324840,
            aliases=["Boundless Oceans, Vast Skies"],
        )
        english = apple("20", "Boundless Oceans, Vast Skies", "Beyond", "Rock'n'Roll", 324840)
        entry = build_entry(track, [english])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "20")
        self.assertIn("译名/别名一致", entry["candidates"][0]["reasons"])

    def test_language_versions_and_dj_remix_are_hard_constraints(self):
        mandarin = apple("1", "千千阙歌 (国语版)", "陈慧娴", "永远是你的朋友", 300000)
        entry = build_entry(
            song(title="千千阙歌", artists=["陈慧娴"], album="永远是你的朋友", duration_ms=300000),
            [mandarin],
        )
        self.assertNotEqual(entry["status"], "matched")
        self.assertIn("alternate_vocal", entry["candidates"][0]["signals"]["version_mismatches"])

        original = apple("2", "野狼Disco", "宝石Gem", "野狼Disco", 240000)
        dj = build_entry(
            song(title="野狼Disco (DJ版)", artists=["宝石Gem"], album="野狼Disco", duration_ms=240000),
            [original],
        )
        self.assertNotEqual(dj["status"], "matched")
        self.assertIn("remix", dj["candidates"][0]["signals"]["version_mismatches"])

    def test_part_numbers_do_not_cross_match(self):
        src = song(title="故事 (Pt. 1)", artists=["歌手A"], album="专辑", duration_ms=200000)
        part2 = apple("1", "故事 (Pt. 2)", "歌手A", "专辑", 200000)
        part1 = apple("2", "故事 (Pt. 1)", "歌手A", "专辑", 200000)
        entry = build_entry(src, [part2, part1])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "2")
        by_id = {c["id"]: c for c in entry["candidates"]}
        self.assertIn("part", by_id["1"]["signals"]["version_mismatches"])
        self.assertNotEqual(by_id["1"]["confidence"], "high")

        only_part2 = build_entry(src, [part2])
        self.assertNotEqual(only_part2["status"], "matched")
        self.assertIsNone(only_part2["selected_id"])

    def test_chinese_and_english_part_numbers_are_equivalent(self):
        src = song(title="故事 第一部", artists=["歌手A"], album="专辑", duration_ms=200000)
        cand = apple("3", "故事 (Part 1)", "歌手A", "专辑", 200000)
        entry = build_entry(src, [cand])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "3")
        self.assertIn("部分编号一致", entry["candidates"][0]["reasons"])

    def test_remastered_candidate_is_not_penalized(self):
        track = song(title="Hotel California", artists=["Eagles"], album="Hotel California", duration_ms=391000)
        remaster = apple("10", "Hotel California (2013 Remaster)", "Eagles", "Hotel California (2013 Remaster)", 391376)
        entry = build_entry(track, [remaster])
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["selected_id"], "10")
        self.assertEqual(entry["candidates"][0]["breakdown"]["version"], 0.0)
        self.assertIn("候选为重制版（不扣分）", entry["candidates"][0]["reasons"])

    def test_collaboration_artist_order_and_separators(self):
        track = song(title="借过一下 (Live)", artists=["胡彦斌", "Jony J"], album="歌手2026 第3期", duration_ms=285800)
        cand = apple("30", "借过一下 (Live)", "胡彦斌 & Jony J", "歌手2026 (第3期 Live) - EP", 285829)
        entry = build_entry(track, [cand])
        self.assertEqual(entry["status"], "matched")
        self.assertIn("艺人一致", entry["candidates"][0]["reasons"])

    def test_rank_candidates_sorted_limited_and_deduplicated(self):
        cands = [apple(str(i), "晴天", "周杰伦", "叶惠美", 269747 + i * 10000) for i in range(8)]
        cands.append(apple("0", "晴天", "周杰伦", "叶惠美", 269747))
        cands.append(apple("0", "晴天", "周杰伦", "叶惠美", 269747))
        ranked = rank_candidates(song(), cands)
        self.assertEqual(len(ranked), 5)
        self.assertEqual(ranked[0]["id"], "0")
        scores = [c["score"] for c in ranked]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_zero_candidates_entry(self):
        entry = build_entry(song(), [])
        self.assertEqual(entry["status"], "unmatched")
        self.assertEqual(entry["candidates"], [])
        self.assertIsNone(entry["selected_id"])
        self.assertIn("未搜索到", entry["reason"])

    def test_manual_search_never_auto_selects(self):
        entry = build_entry(song(), [apple()], query="晴天 周杰伦", auto=False)
        self.assertEqual(entry["status"], "review")
        self.assertIsNone(entry["selected_id"])
        self.assertEqual(entry["suggested_id"], "100")
        self.assertEqual(entry["candidates"][0]["confidence"], "high")


class PlanSummaryTests(unittest.TestCase):
    def test_accept_review_and_summary(self):
        entries = [
            build_entry(song(1), [apple("10")]),
            build_entry(song(2, title="晴天", duration_ms=299360, album="演唱会"), [apple("11", "晴天 (Live)", "周杰伦", "演唱会", 299360)]),
            build_entry(song(3), []),
        ]
        # The second entry above has a studio-like NetEase label but a Live
        # candidate, so make it a genuine review case with an exact-title cover.
        entries[1] = build_entry(song(2), [apple("11", "晴天", "翻唱歌手", "新专辑", 269500)])
        self.assertEqual(entries[1]["status"], "review")
        plan = {"songs": [e["netease"] for e in entries], "entries": entries}
        before = summarize_plan(plan)
        self.assertEqual((before["matched"], before["review"], before["unmatched"]), (1, 1, 1))
        self.assertEqual((before["review_pending"], before["unmatched_pending"]), (1, 1))
        self.assertEqual(before["selected"], 1)
        changed = apply_accept_review(plan)
        self.assertEqual(changed, 1)
        after = summarize_plan(plan)
        self.assertEqual(after["selected"], 2)
        self.assertEqual((after["review_pending"], after["unmatched_pending"]), (0, 1))
        self.assertTrue(plan["entries"][1]["manual"])
        # A second call must not override the user's confirmed or skipped choices.
        self.assertEqual(apply_accept_review(plan), 0)


if __name__ == "__main__":
    unittest.main()
