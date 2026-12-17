"""Plan generation, matching orchestration, and writing playlists to Apple Music."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .apple import BATCH_LIMIT, AppleClient, library_playlist_url
from .errors import AppError, PartialApplyError
from .matching import build_entry, build_fallback_query, build_search_query, summarize_plan
from .netease import NeteaseSong

PLAN_SCHEMA = 1
SEARCH_LIMIT = 15


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def create_plan(
    songs: list[NeteaseSong],
    storefront: str,
    netease_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": PLAN_SCHEMA,
        "created_at": _now_iso(),
        "storefront": (storefront or "cn").strip().lower(),
        "netease": dict(netease_info or {}),
        "songs": [song.to_dict() for song in songs],
        "entries": [],
    }


def plan_songs(plan: dict[str, Any]) -> list[NeteaseSong]:
    return [NeteaseSong.from_dict(item) for item in plan.get("songs") or []]


def match_plan(
    client: AppleClient,
    plan: dict[str, Any],
    songs: list[NeteaseSong] | None = None,
    *,
    refresh: bool = False,
    delay: float = 0.3,
    progress: Callable[[int, int, NeteaseSong, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_entry: Callable[[dict[str, Any]], None] | None = None,
    save: Callable[[dict[str, Any]], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Resolve every not-yet-matched song in ``plan`` against Apple Music.

    The plan is updated in place after every song and ``save(plan)`` is invoked
    as a checkpoint. Re-running with the same plan resumes where it stopped.
    Songs already present in the plan are kept, including manual selections.
    """
    if songs is None:
        songs = plan_songs(plan)
    storefront = (plan.get("storefront") or client.storefront or "cn").strip().lower()
    plan["storefront"] = storefront
    plan["schema"] = PLAN_SCHEMA
    plan["songs"] = [song.to_dict() for song in songs]

    if refresh:
        plan["entries"] = []

    order = {str(song.id): index for index, song in enumerate(songs)}
    existing: dict[str, dict[str, Any]] = {}
    for entry in plan.get("entries") or []:
        try:
            key = str(entry["netease"]["id"])
        except (KeyError, TypeError):
            continue
        if key in order:
            existing[key] = entry
    # Drop stale entries that no longer belong to the current liked-song list.
    plan["entries"] = sorted(existing.values(), key=lambda e: order[str(e["netease"]["id"])])

    total = len(songs)
    searches = 0
    cancelled = False

    def run_search(term: str) -> list:
        nonlocal searches
        if searches > 0 and delay > 0:
            sleep(delay)
        searches += 1
        return client.search_songs(term, limit=SEARCH_LIMIT, storefront=storefront)

    for song in songs:
        key = str(song.id)
        if key in existing and existing[key].get("queried_at"):
            continue
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break

        if progress:
            progress(len(existing), total, song, "searching")

        query = build_search_query(song)
        candidates = run_search(query)
        used_query = query
        if not candidates:
            fallback = build_fallback_query(song)
            if fallback and fallback != query:
                candidates = run_search(fallback)
                used_query = fallback

        entry = build_entry(song, candidates, query=used_query)
        existing[key] = entry
        plan["entries"] = sorted(existing.values(), key=lambda e: order[str(e["netease"]["id"])])
        if on_entry:
            on_entry(entry)
        if save:
            save(plan)
        if progress:
            progress(len(existing), total, song, "done")

    summary = summarize_plan(plan)
    summary["completed"] = len(existing)
    summary["cancelled"] = cancelled
    return summary


def extract_selected_tracks(plan: dict[str, Any]) -> tuple[list[dict[str, str]], int, int]:
    """Return (tracks, entry_selected_count, not_selected_count)."""
    tracks: list[dict[str, str]] = []
    seen: set[str] = set()
    entry_selected = 0
    for index, entry in enumerate(plan.get("entries") or [], start=1):
        selected = entry.get("selected_id")
        if not selected:
            continue
        selected = str(selected)
        match = next(
            (c for c in entry.get("candidates") or [] if str(c.get("id")) == selected),
            None,
        )
        if match is None:
            title = (entry.get("netease") or {}).get("title") or f"第 {index} 首"
            raise AppError(
                f"计划中《{title}》选择的歌曲不在候选列表里，请重新匹配或在界面中重新选择。"
            )
        entry_selected += 1
        if selected in seen:
            continue
        seen.add(selected)
        tracks.append(
            {
                "id": selected,
                "title": str(match.get("title") or ""),
                "artist": str(match.get("artist") or ""),
            }
        )
    songs_total = int(plan.get("total_songs") or len(plan.get("songs") or []) or len(plan.get("entries") or []))
    return tracks, entry_selected, max(0, songs_total - entry_selected)


def apply_plan(
    client: AppleClient,
    plan: dict[str, Any],
    name: str,
    description: str = "",
    *,
    playlist_id: str | None = None,
    is_public: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Create a library playlist (or append to one) with the selected tracks.

    Batches are written in order. If a batch fails after the playlist already
    exists, PartialApplyError carries the playlist ID and progress so the caller
    can resume without duplicating songs.
    """
    clean_name = " ".join((name or "").split())
    if not clean_name:
        raise AppError("请填写 Apple Music 歌单名称。")
    if len(clean_name) > 200:
        raise AppError("歌单名称过长（最多 200 个字符）。")

    tracks, entry_selected, not_selected = extract_selected_tracks(plan)
    track_ids = [track["id"] for track in tracks]
    if not track_ids:
        raise AppError("还没有选中任何歌曲。请先在匹配结果中为歌曲选择候选，再写入歌单。")

    storefront = (plan.get("storefront") or client.storefront or "cn").strip().lower()
    selected_total = len(track_ids)
    added = 0
    already_present = 0
    created = False
    pid = (playlist_id or "").strip() or None

    if pid:
        # Appending: read current tracks first so retries never create duplicates.
        existing_ids = client.get_playlist_catalog_ids(pid)
        remaining = [tid for tid in track_ids if tid not in existing_ids]
        already_present = selected_total - len(remaining)
        if not remaining:
            result = _apply_result(
                pid,
                clean_name,
                storefront,
                created=False,
                added=0,
                already_present=already_present,
                selected_total=selected_total,
                entry_selected=entry_selected,
                not_selected=not_selected,
                batches=0,
            )
            if progress:
                progress(0, selected_total)
            return result
        batches = _chunks(remaining, BATCH_LIMIT)
        for batch_index, batch in enumerate(batches, start=1):
            try:
                client.add_tracks(pid, batch)
            except AppError as exc:
                raise PartialApplyError(
                    f"已写入 {added}/{selected_total} 首，第 {batch_index} 批追加失败：{exc}",
                    playlist_id=pid,
                    added=added,
                    total=selected_total,
                    original=exc,
                ) from exc
            added += len(batch)
            if progress:
                progress(added, selected_total)
    else:
        batches = _chunks(track_ids, BATCH_LIMIT)
        first = batches[0]
        pid = client.create_playlist(clean_name, description.strip(), first, is_public=is_public)
        created = True
        added = len(first)
        if progress:
            progress(added, selected_total)
        for batch_index, batch in enumerate(batches[1:], start=2):
            try:
                client.add_tracks(pid, batch)
            except AppError as exc:
                raise PartialApplyError(
                    f"歌单已创建（{pid}），已写入 {added}/{selected_total} 首，"
                    f"第 {batch_index} 批写入失败：{exc}",
                    playlist_id=pid,
                    added=added,
                    total=selected_total,
                    original=exc,
                ) from exc
            added += len(batch)
            if progress:
                progress(added, selected_total)

    assert pid is not None
    return _apply_result(
        pid,
        clean_name,
        storefront,
        created=created,
        added=added,
        already_present=already_present,
        selected_total=selected_total,
        entry_selected=entry_selected,
        not_selected=not_selected,
        batches=len(batches),
    )


def _apply_result(
    playlist_id: str,
    name: str,
    storefront: str,
    *,
    created: bool,
    added: int,
    already_present: int,
    selected_total: int,
    entry_selected: int,
    not_selected: int,
    batches: int,
) -> dict[str, Any]:
    return {
        "playlist_id": playlist_id,
        "playlist_url": library_playlist_url(storefront, playlist_id),
        "name": name,
        "storefront": storefront,
        "created": created,
        "added": added,
        "already_present": already_present,
        "selected": selected_total,
        "entry_selected": entry_selected,
        "not_selected": not_selected,
        "batches": batches,
    }


# ---------------------------------------------------------------------------
# Plan files (used by the command line interface and checkpoints)
# ---------------------------------------------------------------------------


def save_plan_file(plan: dict[str, Any], path: str | os.PathLike[str]) -> None:
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def load_plan_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AppError(f"找不到计划文件：{target}。请先运行 plan 命令生成它。") from exc
    except (OSError, ValueError) as exc:
        raise AppError(f"无法读取计划文件 {target}：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise AppError(f"计划文件格式不正确：{target}")
    return data


def resume_compatible(plan: dict[str, Any], songs: list[NeteaseSong], storefront: str) -> bool:
    """Whether an existing plan can be resumed for this song list and storefront."""
    if (plan.get("storefront") or "").strip().lower() != storefront.strip().lower():
        return False
    old_ids = [str(s.get("id")) for s in plan.get("songs") or []]
    new_ids = [str(s.id) for s in songs]
    return old_ids == new_ids
