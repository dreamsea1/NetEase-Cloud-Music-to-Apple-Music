"""Deterministic, explainable song matching between NetEase and Apple Music.

Every candidate gets a 0-100 score assembled from five transparent parts:
title (max 60), artist (max 28), duration (max 15), album (max 8) and
version tags (bonus / penalty). Version tags such as Live, Remix, 伴奏,
Acoustic, Demo and Cover are treated as hard constraints so a studio track is
never silently replaced by a live recording.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Iterable

from .apple import AppleSong
from .netease import NeteaseSong

MAX_CANDIDATES = 5

# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

_BRACKET_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|【[^【】]*】|\{[^{}]*\}")
_TRAILING_SPLIT_RE = re.compile(r"\s+[-–—]\s+")
_FEAT_RE = re.compile(r"\b(?:feat\.?|ft\.?|featuring|with)\b", re.I)
_DECORATIVE_RE = re.compile(
    r"\b(?:version|ver\.?|mix|edit|remix|live|acoustic|instrumental|demo|remaster(?:ed)?|"
    r"mono|stereo|bonus|explicit|clean|from| soundtrack|ost)\b|版|现场|伴奏|混音|重制|翻唱|纯音乐|电影|电视剧|主题曲|插曲|片尾曲|片头曲",
    re.I,
)


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _fold(text: str) -> str:
    """Case-fold and strip Latin diacritics while keeping CJK characters."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.casefold()


def _alnum_only(text: str) -> str:
    return "".join(ch for ch in _fold(text) if ch.isalnum())


def _strip_brackets(text: str) -> str:
    previous = None
    while previous != text:
        previous = text
        text = _BRACKET_RE.sub(" ", text)
    return text


# ---------------------------------------------------------------------------
# Version tags
# ---------------------------------------------------------------------------

_VERSION_PATTERNS: dict[str, tuple[str, ...]] = {
    "live": (
        # A bare "Live" at the very start is usually part of the title
        # ("Live Forever", "Live a Life"); version markers have text before
        # them ("(Live)", "Song Live") or use an explicit "Live at ..." form.
        r".\blive\b",
        r"^live$",
        r"\blive\s+(?:at|in|from|version|session|concert|tour)\b",
        r"\bunplugged\b",
        r"现场",
        r"演唱会",
        r"巡演",
        r"音乐会",
        r"不插电",
    ),
    "remix": (
        r"\bremix(?:ed|es)?\b",
        r"\bmashup\b",
        r"\bbootleg\b",
        r"dj\s*版",
        r"\bdj\s*(?:mix|remix)\b",
        r"混音",
        r"串烧",
    ),
    "instrumental": (
        r"\binstrumental\b",
        r"伴奏",
        r"纯音乐",
        r"\bkaraoke\b",
        r"\bktv\b",
        r"\boff[\s-]?vocal\b",
        r"\binst\.?\b",
        r"消音",
    ),
    "acoustic": (
        r"\bacoustic\b",
        r"木吉他版",
        r"吉他版",
        r"钢琴版",
    ),
    "demo": (r"\bdemo\b", r"小样"),
    "cover": (r"\bcover\b", r"翻唱"),
    "alternate_vocal": (
        r"(?:粤语|国语|普通话|英文|英语|中文|日文|日语|韩文|韩语|女声|男声|童声|合唱|对唱|重唱)版",
        r"\b(?:cantonese|mandarin|english|japanese|korean|chinese|female|male|kids|duet)\s+version\b",
    ),
    "slowed": (
        r"\bslowed\b",
        r"\bsped[\s-]?up\b",
        r"\bspeed[\s-]?up\b",
        r"\bnightcore\b",
        r"加速版",
        r"降速版",
        r"变速版",
        r"\b\d(?:\.\d+)?x\b",
    ),
    "piano": (r"\bpiano\s+(?:version|ver\.?|arrangement)\b",),
    "extended": (r"\bextended\b", r"加长版", r"完整版", r"\blong\s+version\b"),
    "edit": (
        r"\bradio\s+edit\b",
        r"\bshort\s+edit\b",
        r"\balbum\s+edit\b",
        r"\bedit\b",
    ),
    "taylors_version": (r"taylor(?:'|’)?s\s+version",),
    "remaster": (r"remaster(?:ed)?", r"重制", r"母带"),
}

# Album titles are scanned with stricter patterns to avoid false positives
# such as a studio album literally called "Live a Life".
_ALBUM_VERSION_PATTERNS: dict[str, tuple[str, ...]] = {
    "live": (
        r"\(live\)",
        r"\[live\]",
        r"\blive\s+(?:at|in|from|on|tour|concert|session)\b",
        r"演唱会",
        r"现场",
        r"音乐会",
        r"巡演",
        r"\bunplugged\b",
    ),
    "remix": (r"\bremix(?:ed|es)?\b", r"混音"),
    "instrumental": (r"\binstrumental\b", r"伴奏", r"纯音乐", r"\bkaraoke\b"),
    "acoustic": (r"\bacoustic\b",),
    "demo": (r"\bdemo\b", r"小样"),
    "cover": (r"\bcover\s+(?:album|version|songs?)\b", r"翻唱"),
    "remaster": (r"remaster(?:ed)?", r"重制"),
}

_HARD_TAGS = (
    "live",
    "instrumental",
    "remix",
    "acoustic",
    "demo",
    "cover",
    "alternate_vocal",
    "taylors_version",
    "slowed",
    "piano",
    "extended",
    "edit",
)
_VERSION_WEIGHTS = {
    "live": 24,
    "instrumental": 24,
    "remix": 20,
    "acoustic": 20,
    "demo": 20,
    "cover": 20,
    "alternate_vocal": 18,
    "taylors_version": 18,
    "slowed": 16,
    "piano": 14,
    "extended": 10,
    "edit": 8,
}
_VERSION_LABELS = {
    "live": "Live/现场版",
    "instrumental": "伴奏/纯音乐版",
    "remix": "Remix/混音版",
    "acoustic": "Acoustic/不插电版",
    "demo": "Demo 版",
    "cover": "翻唱版",
    "alternate_vocal": "其他语言/人声版",
    "taylors_version": "Taylor's Version",
    "slowed": "加速/降速版",
    "piano": "钢琴版",
    "extended": "加长版",
    "edit": "剪辑版",
    "remaster": "重制版",
}


def _matches_any(text: str, patterns: Iterable[str]) -> bool:
    return any(re.search(pattern, text, re.I) for pattern in patterns)


def version_tags(title: str, album: str = "") -> set[str]:
    """Return version tags present in a title and (carefully) in its album."""
    t = _nfkc(title)
    a = _nfkc(album)
    tags = {tag for tag, pats in _VERSION_PATTERNS.items() if _matches_any(t, pats)}
    for tag, pats in _ALBUM_VERSION_PATTERNS.items():
        if _matches_any(a, pats):
            tags.add(tag)
    return tags


def _has_version_marker(text: str) -> bool:
    return bool(version_tags(text))


_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(text: str) -> str:
    """Convert simple Chinese numerals (一 … 九十九) to digits."""
    if text.isdigit():
        return str(int(text))
    if text == "十":
        return "10"
    if "十" in text:
        left, right = text.split("十", 1)
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return str(tens * 10 + ones)
    return str(_CN_DIGITS.get(text, text))


_PART_EN_RE = re.compile(r"\b(?:pt\.?|part)\s*(\d+)\b", re.I)
_PART_CN_RE = re.compile(r"第\s*([0-9一二三四五六七八九十]+)\s*(?:部|章|篇|幕|部分)")


def part_markers(text: str) -> set[str]:
    """Extract Part/Pt./第 N 部 numbers so 'Pt. 1' and 'Pt. 2' are not merged."""
    norm = _nfkc(text)
    found = set(_PART_EN_RE.findall(norm))
    for raw in _PART_CN_RE.findall(norm):
        found.add(_cn_to_int(raw))
    return found


def core_text(text: str) -> str:
    """Normalised comparison form of a title or album name.

    Removes bracketed additions, trailing '- Live' style suffixes, spaces and
    punctuation, so '晴天 (Live)' and '晴天【Live】' share the core '晴天'.
    """
    s = _nfkc(text).strip()
    s = _strip_brackets(s)
    parts = _TRAILING_SPLIT_RE.split(s)
    while len(parts) > 1 and (_has_version_marker(parts[-1]) or _FEAT_RE.search(parts[-1])):
        parts.pop()
    s = " ".join(parts)
    # Part numbers are compared separately, so remove them from the core title.
    s = _PART_EN_RE.sub(" ", s)
    s = _PART_CN_RE.sub(" ", s)
    return _alnum_only(s)


def base_title_for_query(title: str) -> tuple[str, list[str]]:
    """Remove decorative brackets from a title but keep real title parts.

    '(Live)', '(Remastered 2011)', '(feat. X)' are moved to extras; content
    such as '(Everything I Do)' or '(电影主题曲)' stays in the search phrase.
    """
    s = _nfkc(title).strip()

    extras: list[str] = []

    def repl(match: re.Match[str]) -> str:
        content = match.group(0)[1:-1].strip()
        if version_tags(content) or _FEAT_RE.search(content) or _DECORATIVE_RE.search(content):
            if content:
                extras.append(content)
            return " "
        return match.group(0)

    s = _BRACKET_RE.sub(repl, s)
    parts = _TRAILING_SPLIT_RE.split(s)
    while len(parts) > 1 and (_has_version_marker(parts[-1]) or _FEAT_RE.search(parts[-1])):
        tail = parts.pop()
        extras.insert(0, tail.strip())

    base = " ".join(" ".join(parts).replace("(", " ").replace(")", " ").split())
    # Drop empty brackets left behind after removing nested content.
    base = re.sub(r"[\(\)\[\]【】\{\}]", " ", base)
    base = " ".join(base.split())
    return base, extras


def build_search_query(song: NeteaseSong) -> str:
    """Build a search phrase without ' - ' separators (which hurt Apple search)."""
    base, extras = base_title_for_query(song.title)
    if not base:
        base = _strip_brackets(_nfkc(song.title)).strip()
    parts = [base]
    for extra in extras:
        # Only version keywords such as "Live" / "伴奏" help the search;
        # long soundtrack descriptions usually hurt it.
        if not version_tags(extra):
            continue
        cleaned = re.sub(r"[\(\)\[\]【】\{\}]", " ", extra)
        cleaned = " ".join(cleaned.split())
        if cleaned and cleaned.casefold() not in base.casefold():
            parts.append(cleaned)
            break
    if song.artists:
        parts.append(song.artists[0])
    return " ".join(" ".join(parts).split())


def build_fallback_query(song: NeteaseSong) -> str:
    """A shorter query used only when the first search returned nothing."""
    base, _ = base_title_for_query(song.title)
    if not base:
        base = _strip_brackets(_nfkc(song.title)).strip()
    parts = [base] if base else []
    if song.artists:
        parts.append(song.artists[0])
    return " ".join(" ".join(parts).split()) or song.title


def _norm_artist(text: str) -> str:
    return _alnum_only(text)


def _split_artists(text: str) -> list[str]:
    s = _nfkc(text)
    parts = re.split(
        r"\s*(?:,|;|、|/|&|＆|\+|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b|×)\s*",
        s,
        flags=re.I,
    )
    result: list[str] = []
    for part in parts:
        norm = _norm_artist(part)
        if norm and norm not in result:
            result.append(norm)
    return result


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def _score_title(song: NeteaseSong, cand: AppleSong) -> tuple[float, float, bool, str]:
    cand_core = core_text(cand.title)
    if not cand_core:
        return 0.0, 0.0, False, "none"

    variants: list[tuple[str, str]] = []
    primary = core_text(song.title)
    if primary:
        variants.append((primary, "exact"))
    for alias in song.aliases:
        alias_core = core_text(alias)
        if alias_core and all(alias_core != v for v, _ in variants):
            variants.append((alias_core, "alias"))
    if not variants:
        return 0.0, 0.0, False, "none"

    for value, kind in variants:
        if value == cand_core:
            return 60.0, 1.0, True, kind

    best_sim = max(_ratio(value, cand_core) for value, _ in variants)
    return round(best_sim * 52.0, 2), round(best_sim, 4), False, "sim"


def _score_artist(song: NeteaseSong, cand: AppleSong) -> tuple[float, float, str]:
    src = [_norm_artist(a) for a in song.artists]
    src = [a for a in src if a]
    if not src:
        return 0.0, 0.0, "unknown"
    cand_parts_raw = _split_artists(cand.artist)
    cand_full = _norm_artist(cand.artist)
    if not cand_full:
        return 0.0, 0.0, "unknown"
    cand_parts = list(cand_parts_raw)
    if cand_full not in cand_parts:
        cand_parts.append(cand_full)

    src_set = set(src)
    cand_set = set(cand_parts)
    common = src_set & cand_set
    primary_exact = bool(cand_parts_raw and src[0] == cand_parts_raw[0])
    any_exact = bool(common) or src[0] == cand_full

    sims = [_ratio(s, c) for s in src for c in cand_parts]
    best_sim = max(sims) if sims else 0.0

    if any_exact or primary_exact:
        score = 24.0
        extra = sum(1 for name in common if name != src[0])
        score += min(4.0, extra * 2.0)
        return score, best_sim, "exact"
    if best_sim >= 0.85:
        return 14.0, best_sim, "sim"
    if best_sim >= 0.65:
        return 6.0, best_sim, "partial"
    return -8.0, best_sim, "none"


def _score_duration(src_ms: int, cand_ms: int) -> tuple[float, float | None]:
    if src_ms <= 0 or cand_ms <= 0:
        return 0.0, None
    diff = abs(src_ms - cand_ms) / 1000.0
    if diff <= 1.5:
        score = 15.0
    elif diff <= 3.0:
        score = 13.0
    elif diff <= 6.0:
        score = 9.0
    elif diff <= 10.0:
        score = 4.0
    elif diff <= 15.0:
        score = -4.0
    elif diff <= 25.0:
        score = -12.0
    elif diff <= 40.0:
        score = -22.0
    else:
        score = -30.0
    return score, round(diff, 1)


def _score_album(song: NeteaseSong, cand: AppleSong) -> tuple[float, str]:
    a = core_text(song.album)
    b = core_text(cand.album)
    if not a or not b:
        return 0.0, "none"
    if a == b:
        return 8.0, "exact"
    if len(a) >= 2 and len(b) >= 2 and (a in b or b in a):
        return 4.0, "partial"
    if _ratio(a, b) >= 0.82:
        return 3.0, "partial"
    return 0.0, "none"


def _score_version(song: NeteaseSong, cand: AppleSong) -> tuple[float, list[str], list[str]]:
    src_tags = version_tags(song.title, song.album)
    cand_tags = version_tags(cand.title, cand.album)
    delta = 0.0
    mismatches: list[str] = []
    notes: list[str] = []

    for tag in _HARD_TAGS:
        in_src = tag in src_tags
        in_cand = tag in cand_tags
        label = _VERSION_LABELS[tag]
        if in_src and in_cand:
            delta += 3.0
            notes.append(f"同为{label}")
        elif in_cand and not in_src:
            delta -= _VERSION_WEIGHTS[tag]
            mismatches.append(tag)
            notes.append(f"候选是{label}")
        elif in_src and not in_cand:
            delta -= _VERSION_WEIGHTS[tag]
            mismatches.append(tag)
            notes.append(f"候选缺少{label}标记")

    src_remaster = "remaster" in src_tags
    cand_remaster = "remaster" in cand_tags
    if src_remaster and cand_remaster:
        delta += 2.0
        notes.append("同为重制版")
    elif src_remaster and not cand_remaster:
        delta -= 5.0
        notes.append("候选缺少重制版标记")
    elif cand_remaster and not src_remaster:
        notes.append("候选为重制版（不扣分）")

    # Sequels: "Song (Pt. 1)" vs "Song (Pt. 2)" share the same core title.
    src_parts = part_markers(song.title)
    cand_parts = part_markers(cand.title)
    if src_parts and cand_parts:
        if src_parts & cand_parts:
            delta += 2.0
            notes.append("部分编号一致")
        else:
            delta -= 20.0
            mismatches.append("part")
            notes.append("Part/篇章编号不同")
    elif src_parts and not cand_parts:
        delta -= 8.0
        mismatches.append("part")
        notes.append("候选缺少 Part/篇章编号")
    elif cand_parts and not src_parts:
        delta -= 10.0
        mismatches.append("part")
        notes.append(f"候选是第 {'/'.join(sorted(cand_parts))} 部分")

    return delta, mismatches, notes


@dataclass
class _Scored:
    candidate: dict[str, Any]
    sort_key: tuple[float, float, str]

    @property
    def score(self) -> float:
        return float(self.candidate["score"])


def _score_candidate(song: NeteaseSong, cand: AppleSong) -> _Scored:
    title_score, title_sim, title_exact, title_signal = _score_title(song, cand)
    artist_score, artist_sim, artist_signal = _score_artist(song, cand)
    dur_score, dur_diff = _score_duration(song.duration_ms, cand.duration_ms)
    album_score, album_signal = _score_album(song, cand)
    version_delta, version_mismatches, version_notes = _score_version(song, cand)

    total = title_score + artist_score + dur_score + album_score + version_delta
    total = round(max(0.0, min(100.0, total)), 1)

    artist_ok = artist_signal == "exact" or artist_sim >= 0.85
    hard_mismatch = bool(version_mismatches)

    high = (
        title_exact
        and artist_ok
        and dur_diff is not None
        and dur_diff <= 8.0
        and not hard_mismatch
        and total >= 80.0
    )
    medium = False
    if not high:
        first_review = (
            title_sim >= 0.82
            and total >= 55.0
            and dur_diff is not None
            and dur_diff <= 20.0
            and artist_score >= 0.0
        )
        second_review = (
            title_exact
            and total >= 65.0
            and dur_diff is not None
            and dur_diff <= 6.0
        )
        medium = first_review or second_review
    confidence = "high" if high else ("medium" if medium else "low")

    reasons: list[str] = []
    if title_exact:
        reasons.append("译名/别名一致" if title_signal == "alias" else "标题一致")
    elif title_sim >= 0.82:
        reasons.append(f"标题相似 {round(title_sim * 100)}%")
    else:
        reasons.append(f"标题相似度仅 {round(title_sim * 100)}%")

    if artist_signal == "exact":
        reasons.append("艺人一致")
    elif artist_signal == "sim":
        reasons.append(f"艺人相似 {round(artist_sim * 100)}%")
    elif artist_signal == "partial":
        reasons.append(f"艺人仅部分相似 {round(artist_sim * 100)}%")
    elif artist_signal == "unknown":
        pass
    else:
        reasons.append("艺人不同")

    if dur_diff is not None:
        if dur_diff <= 3.0:
            reasons.append(f"时长差 {dur_diff:.1f} 秒")
        else:
            reasons.append(f"时长相差 {dur_diff:.1f} 秒")

    if album_signal == "exact":
        reasons.append("专辑一致")
    elif album_signal == "partial":
        reasons.append("专辑相近")

    reasons.extend(version_notes)

    payload = cand.to_dict()
    payload.update(
        {
            "score": total,
            "confidence": confidence,
            "reasons": reasons,
            "breakdown": {
                "title": round(title_score, 1),
                "artist": round(artist_score, 1),
                "duration": round(dur_score, 1),
                "album": round(album_score, 1),
                "version": round(version_delta, 1),
            },
            "signals": {
                "title_sim": title_sim,
                "title_exact": title_exact,
                "artist_sim": round(artist_sim, 4),
                "artist_signal": artist_signal,
                "duration_diff": dur_diff,
                "version_mismatches": version_mismatches,
                "album_signal": album_signal,
            },
        }
    )
    sort_key = (-total, dur_diff if dur_diff is not None else 10_000.0, cand.id)
    return _Scored(candidate=payload, sort_key=sort_key)


def rank_candidates(song: NeteaseSong, candidates: Iterable[AppleSong]) -> list[dict[str, Any]]:
    """Score all candidates, best first. Duplicate Apple IDs are ignored."""
    seen: set[str] = set()
    scored: list[_Scored] = []
    for cand in candidates:
        if not cand.id or cand.id in seen:
            continue
        seen.add(cand.id)
        scored.append(_score_candidate(song, cand))
    scored.sort(key=lambda item: item.sort_key)
    return [item.candidate for item in scored[:MAX_CANDIDATES]]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_entry(
    song: NeteaseSong,
    candidates: Iterable[AppleSong],
    *,
    query: str = "",
    auto: bool = True,
) -> dict[str, Any]:
    """Create one plan entry from raw Apple search results."""
    ranked = rank_candidates(song, candidates)
    best = ranked[0] if ranked else None

    if best is None:
        status = "unmatched"
        selected_id = None
        suggested_id = None
        reason = "Apple Music 未搜索到候选歌曲，可手动搜索"
    elif not auto:
        status = "review"
        selected_id = None
        suggested_id = best["id"]
        reason = "待确认（手动搜索）：" + " · ".join(best["reasons"])
    elif best["confidence"] == "high":
        status = "matched"
        selected_id = best["id"]
        suggested_id = best["id"]
        reason = "自动匹配：" + " · ".join(best["reasons"])
    elif best["confidence"] == "medium":
        status = "review"
        selected_id = None
        suggested_id = best["id"]
        reason = "需确认：" + " · ".join(best["reasons"])
    else:
        status = "unmatched"
        selected_id = None
        suggested_id = None
        reason = "未找到可靠匹配：" + " · ".join(best["reasons"])

    return {
        "netease": song.to_dict(),
        "status": status,
        "selected_id": selected_id,
        "suggested_id": suggested_id,
        "reason": reason,
        "query": query,
        "candidates": ranked,
        "manual": False,
        "queried_at": _now_iso(),
    }


def summarize_plan(plan: dict[str, Any] | None) -> dict[str, int]:
    """Counts used by both the web UI and CLI."""
    entries = (plan or {}).get("entries") or []
    matched = sum(1 for e in entries if e.get("status") == "matched")
    review = sum(1 for e in entries if e.get("status") == "review")
    unmatched = sum(1 for e in entries if e.get("status") == "unmatched")
    selected = sum(1 for e in entries if e.get("selected_id"))
    pending_review = sum(1 for e in entries if e.get("status") == "review" and not e.get("selected_id"))
    pending_unmatched = sum(1 for e in entries if e.get("status") == "unmatched" and not e.get("selected_id"))
    return {
        "total": len(entries),
        "songs_total": int((plan or {}).get("songs_total") or len(entries)),
        "matched": matched,
        "review": review,
        "unmatched": unmatched,
        "review_pending": pending_review,
        "unmatched_pending": pending_unmatched,
        "selected": selected,
    }


def apply_accept_review(plan: dict[str, Any]) -> int:
    """Select the suggested candidate for every still-unconfirmed review entry.

    Entries the user already confirmed (or deliberately skipped) are left alone.
    Returns the number of entries whose selection changed.
    """
    changed = 0
    for entry in plan.get("entries") or []:
        if entry.get("status") != "review" or entry.get("selected_id"):
            continue
        suggested = entry.get("suggested_id")
        if suggested and any(c.get("id") == suggested for c in entry.get("candidates") or []):
            if entry.get("selected_id") != suggested:
                entry["selected_id"] = suggested
                entry["manual"] = True
                changed += 1
    return changed
