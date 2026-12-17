"""Local web interface backend (standard library only).

The server binds to 127.0.0.1, requires a random per-launch API token on every
/api/* request, and keeps credentials in memory unless the user opts in to
saving them in the per-user config file.
"""

from __future__ import annotations

import copy
import hmac
import json
import os
import re
import secrets
import threading
import time
import traceback
import urllib.parse
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .apple import AppleClient, DeveloperTokenSource, fetch_web_developer_token
from .config import (
    ENV_APPLE_DEVELOPER_TOKEN,
    ENV_APPLE_USER_TOKEN,
    ENV_NETEASE_COOKIE,
    ENV_NETEASE_UID,
    config_path,
    load_config,
    normalize_apple_user_token,
    normalize_netease_cookie,
    save_config,
)
from .errors import AppError, AuthError, PartialApplyError, RateLimitError
from .matching import (
    apply_accept_review,
    build_entry,
    build_search_query,
    summarize_plan,
)
from .netease import FetchResult, NeteaseClient, NeteaseSong
from .transfer import (
    SEARCH_LIMIT,
    apply_plan,
    create_plan,
    match_plan,
    resume_compatible,
)

DEFAULT_PLAYLIST_NAME = "网易云红心歌曲"
DEFAULT_PLAYLIST_DESCRIPTION = "从网易云音乐「我喜欢的音乐」导入"


def _default_playlist_name() -> str:
    return f"网易云红心 · {datetime.now().strftime('%Y-%m-%d')}"

API_TOKEN_PLACEHOLDER = "__NTA_API_TOKEN__"
WEBUI_PATH = Path(__file__).with_name("webui.html")
MAX_BODY_BYTES = 64 * 1024
_STOREFRONT_RE = re.compile(r"^[a-z]{2}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _epoch_text(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


class Job:
    """A background unit of work whose progress is polled by the UI."""

    def __init__(self, kind: str, title: str) -> None:
        self.id = secrets.token_hex(4)
        self.kind = kind
        self.title = title
        self.status = "running"  # running | done | error | cancelled
        self.done = 0
        self.total = 0
        self.message = title
        self.logs: deque[dict[str, str]] = deque(maxlen=10)
        self.error = ""
        self.result_data: Any = None
        self.cancel_event = threading.Event()
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.thread: threading.Thread | None = None

    def log(self, message: str) -> None:
        message = str(message).strip()
        if not message:
            return
        if self.logs and self.logs[-1]["text"] == message:
            return
        self.logs.append({"time": _epoch_text(time.time()), "text": message})

    def snapshot(self) -> dict[str, Any]:
        if self.status == "done":
            percent = 100
        elif self.total > 0:
            percent = int(round(min(1.0, max(0.0, self.done / self.total)) * 100))
        else:
            percent = 0
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "done": self.done,
            "total": self.total,
            "percent": percent,
            "message": self.message,
            "logs": list(self.logs),
            "error": self.error,
            "result": self.result_data,
            "cancellable": self.kind == "match" and self.status == "running",
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class AppState:
    def __init__(
        self,
        *,
        config_file: bool = True,
        netease_factory: Callable[[str], NeteaseClient] | None = None,
        apple_factory: Callable[[str, str], AppleClient] | None = None,
        token_fetcher: Callable[[], tuple[str, int]] | None = None,
        match_delay: float = 0.3,
    ) -> None:
        self._lock = threading.RLock()
        self._config_file = config_file
        self._match_delay = max(0.0, float(match_delay))
        self._netease_factory = netease_factory or (lambda cookie: NeteaseClient(cookie))
        self._apple_factory_override = apple_factory
        self._config_warning = ""
        self._sync_busy = False

        cfg = load_config()
        self.cfg = cfg

        env_cookie = (os.environ.get(ENV_NETEASE_COOKIE) or "").strip()
        env_uid = (os.environ.get(ENV_NETEASE_UID) or "").strip()
        env_apple = (os.environ.get(ENV_APPLE_USER_TOKEN) or "").strip()
        manual_dev = (os.environ.get(ENV_APPLE_DEVELOPER_TOKEN) or "").strip() or None

        self._env_netease_cookie = bool(env_cookie)
        self._env_netease_uid = bool(env_uid)
        self._env_apple_token = bool(env_apple)
        self._env_dev_token = bool(manual_dev)

        self._netease_cookie = env_cookie or str(cfg.get("netease_cookie") or "")
        self._netease_uid = env_uid or str(cfg.get("netease_uid") or "")
        self._netease_nickname = "" if env_cookie else str(cfg.get("netease_nickname") or "")
        self._apple_user_token = env_apple or str(cfg.get("apple_user_token") or "")
        self.remember = bool(cfg.get("remember", True))
        self.storefront = str(cfg.get("storefront") or "cn").strip().lower() or "cn"

        self._dev_cached_token = str(cfg.get("apple_developer_token") or "")
        self._dev_cached_exp = int(cfg.get("apple_developer_token_exp") or 0)
        self.dev_source = DeveloperTokenSource(
            manual_token=manual_dev,
            cached_token=self._dev_cached_token,
            cached_exp=self._dev_cached_exp,
            on_update=self._on_dev_update,
            fetcher=token_fetcher or fetch_web_developer_token,
        )

        self.songs: list[NeteaseSong] = []
        self.songs_meta: dict[str, Any] | None = None
        self.plan: dict[str, Any] | None = None
        self.plan_rev = 0
        self.job: Job | None = None
        self.result: dict[str, Any] | None = None
        self.pending: dict[str, Any] | None = None

    # ------------------------------------------------------------ helpers
    def _apple_factory(self, token: str, storefront: str) -> AppleClient:
        if self._apple_factory_override:
            return self._apple_factory_override(token, storefront)
        return AppleClient(token, storefront, tokens=self.dev_source)

    def _on_dev_update(self, token: str, exp: int) -> None:
        with self._lock:
            self._dev_cached_token = token
            self._dev_cached_exp = int(exp or 0)
            self._persist_config_locked()

    def _persist_config_locked(self) -> None:
        if not self._config_file:
            return
        data = dict(self.cfg)
        data["remember"] = bool(self.remember)
        data["storefront"] = self.storefront
        data["apple_developer_token"] = self._dev_cached_token
        data["apple_developer_token_exp"] = self._dev_cached_exp
        if self.remember:
            data["netease_cookie"] = "" if self._env_netease_cookie else self._netease_cookie
            if self._env_netease_cookie:
                data["netease_uid"] = ""
                data["netease_nickname"] = ""
            else:
                data["netease_uid"] = self._netease_uid
                data["netease_nickname"] = self._netease_nickname
            data["apple_user_token"] = "" if self._env_apple_token else self._apple_user_token
        else:
            data["netease_cookie"] = ""
            data["netease_uid"] = ""
            data["netease_nickname"] = ""
            data["apple_user_token"] = ""
        try:
            save_config(data)
            self.cfg = data
            self._config_warning = ""
        except OSError as exc:
            self._config_warning = f"无法保存本机配置文件：{exc}"

    def _job_running_locked(self) -> bool:
        return bool(self.job and self.job.status == "running")

    def _ensure_idle_locked(self) -> None:
        if self._job_running_locked():
            raise AppError("已有任务正在运行，请等待完成或先取消。")
        if self._sync_busy:
            raise AppError("正在执行搜索，请稍候。")

    def _ensure_editable_locked(self) -> None:
        self._ensure_idle_locked()
        if self.result is not None:
            raise AppError("本次歌单已创建完成。如需重新开始，请重新读取红心歌曲。")

    def _clear_transfer_locked(self) -> None:
        self.songs = []
        self.songs_meta = None
        self.plan = None
        self.plan_rev += 1
        self.result = None
        self.pending = None

    # -------------------------------------------------------- credentials
    def update_credentials(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._ensure_idle_locked()

            raw_cookie = payload.get("netease_cookie")
            if isinstance(raw_cookie, str) and raw_cookie.strip():
                new_cookie = normalize_netease_cookie(raw_cookie)
                if new_cookie != self._netease_cookie:
                    self._netease_cookie = new_cookie
                    self._env_netease_cookie = False
                    self._netease_uid = ""
                    self._netease_nickname = ""
                    self._clear_transfer_locked()

            if "netease_uid" in payload:
                uid = str(payload.get("netease_uid") or "").strip()
                if uid and not uid.isdigit():
                    raise AuthError("网易云 UID 应为纯数字，或留空由 Cookie 自动识别。")
                if uid != self._netease_uid:
                    self._netease_uid = uid
                    self._env_netease_uid = False

            raw_apple = payload.get("apple_user_token")
            if isinstance(raw_apple, str) and raw_apple.strip():
                new_token = normalize_apple_user_token(raw_apple)
                if new_token != self._apple_user_token:
                    self._apple_user_token = new_token
                    self._env_apple_token = False
                    self.pending = None
                    self.result = None

            if "storefront" in payload and payload.get("storefront") not in (None, ""):
                sf = str(payload.get("storefront")).strip().lower()
                if not _STOREFRONT_RE.match(sf):
                    raise AppError("商店地区代码应为两个字母，例如 cn、us、jp。")
                if sf != self.storefront:
                    self.storefront = sf
                    if self.plan is not None:
                        self.plan = None
                        self.plan_rev += 1
                    self.pending = None
                    self.result = None

            if "remember" in payload:
                self.remember = bool(payload.get("remember"))

            self._persist_config_locked()
            return self.snapshot_locked()

    def forget_all(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_idle_locked()
            self._netease_cookie = ""
            self._netease_uid = ""
            self._netease_nickname = ""
            self._apple_user_token = ""
            self._env_netease_cookie = False
            self._env_netease_uid = False
            self._env_apple_token = False
            self.remember = True
            self._clear_transfer_locked()
            self._persist_config_locked()
            return self.snapshot_locked()

    # --------------------------------------------------------------- jobs
    def _start_job(self, kind: str, title: str, target: Callable[[Job], None]) -> dict[str, Any]:
        with self._lock:
            self._ensure_idle_locked()
            job = Job(kind, title)
            self.job = job
            thread = threading.Thread(target=self._run_job, args=(job, target), daemon=True, name=f"nta-{kind}")
            job.thread = thread
        thread.start()
        return job.snapshot()

    def _run_job(self, job: Job, target: Callable[[Job], None]) -> None:
        try:
            target(job)
        except AppError as exc:
            with self._lock:
                job.status = "error"
                job.error = str(exc)
                job.message = str(exc)
                job.log(str(exc))
                job.finished_at = time.time()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            with self._lock:
                job.status = "error"
                job.error = f"内部错误：{type(exc).__name__}: {exc}"
                job.message = job.error
                job.log(job.error)
                job.finished_at = time.time()
        else:
            with self._lock:
                if job.status == "running":
                    job.status = "done"
                if job.finished_at is None:
                    job.finished_at = time.time()

    def _job_log(self, job: Job, message: str) -> None:
        with self._lock:
            job.log(message)

    def _job_progress(self, job: Job, done: int, total: int, message: str) -> None:
        with self._lock:
            job.done = done
            job.total = total
            job.message = message

    def start_fetch(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_idle_locked()
            if not self._netease_cookie:
                raise AuthError("请先填写并保存网易云 Cookie。")
        return self._start_job("fetch", "读取网易云红心歌曲", self._job_fetch)

    def _job_fetch(self, job: Job) -> None:
        with self._lock:
            cookie = self._netease_cookie
            uid = self._netease_uid or None
        if not cookie:
            raise AuthError("请先填写并保存网易云 Cookie。")

        client = self._netease_factory(cookie)
        job.message = "正在验证网易云登录状态…"

        def on_progress(message: str) -> None:
            self._job_log(job, message)

        def on_detail(done: int, total: int) -> None:
            self._job_progress(job, done, total, f"正在读取歌曲详情 {done}/{total}")

        result: FetchResult = client.fetch_liked_songs(uid, progress=on_progress, detail_progress=on_detail)

        with self._lock:
            self.songs = list(result.songs)
            self.songs_meta = {
                "uid": result.uid,
                "nickname": result.nickname,
                "playlist_id": result.playlist_id,
                "playlist_name": result.playlist_name,
                "source": result.source,
                "missing_ids": list(result.missing_ids),
                "fetched_at": _now_iso(),
            }
            self._netease_uid = result.uid
            self._netease_nickname = result.nickname
            self.plan = None
            self.plan_rev += 1
            self.result = None
            self.pending = None
            self._persist_config_locked()

            job.done = 1
            job.total = 1
            missing = len(result.missing_ids)
            text = f"已读取 {len(result.songs)} 首红心歌曲"
            if missing:
                text += f"，另有 {missing} 首未返回详情已跳过"
            job.message = text
            job.log(text)
            job.result_data = {
                "count": len(result.songs),
                "missing": missing,
                "playlist_name": result.playlist_name,
            }

    def start_match(self, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            self._ensure_editable_locked()
            if not self.songs:
                raise AppError("还没有读取到红心歌曲，请先点击“读取红心歌曲”。")
            if not self._apple_user_token:
                raise AuthError("请先填写并保存 Apple Music 的 media-user-token。")
        return self._start_job("match", "匹配 Apple Music 歌曲", lambda job: self._job_match(job, refresh))

    def _job_match(self, job: Job, refresh: bool) -> None:
        with self._lock:
            songs = list(self.songs)
            token = self._apple_user_token
            self.pending = None
        if not songs:
            raise AppError("还没有读取到红心歌曲，请先点击“读取红心歌曲”。")
        if not token:
            raise AuthError("请先填写并保存 Apple Music 的 media-user-token。")

        client = self._apple_factory(token, self.storefront)
        job.message = "正在验证 Apple Music 登录状态…"
        info = client.verify()
        actual_storefront = str(info.get("storefront") or self.storefront).strip().lower()

        with self._lock:
            storefront_changed = actual_storefront != self.storefront
            self.storefront = actual_storefront
            self._persist_config_locked()
            if self.plan is not None and (
                not resume_compatible(self.plan, songs, actual_storefront) or storefront_changed
            ):
                self.plan = None
                self.plan_rev += 1
            if self.plan is None:
                self.plan = create_plan(
                    songs,
                    actual_storefront,
                    {
                        "uid": self._netease_uid,
                        "playlist_name": (self.songs_meta or {}).get("playlist_name", "我喜欢的音乐"),
                        "playlist_id": (self.songs_meta or {}).get("playlist_id"),
                    },
                )
                self.plan_rev += 1
            plan = self.plan
            already = 0 if refresh else len(plan.get("entries") or [])
            job.total = len(songs)
            job.done = already
        self._job_log(job, f"Apple Music 账号地区：{info.get('name') or actual_storefront}（{actual_storefront}）")

        def on_progress(done: int, total: int, song: NeteaseSong, stage: str) -> None:
            if stage == "searching":
                artists = " / ".join(song.artists)
                message = f"正在匹配 {done + 1}/{total}：{song.title} — {artists}"
                with self._lock:
                    job.done = done
                    job.total = total
                    job.message = message
                    job.log(message)
            else:
                with self._lock:
                    job.done = done
                    job.total = total

        def on_entry(_entry: dict[str, Any]) -> None:
            with self._lock:
                self.plan_rev += 1

        summary = match_plan(
            client,
            plan,
            songs,
            refresh=refresh,
            delay=self._match_delay,
            progress=on_progress,
            cancel_event=job.cancel_event,
            on_entry=on_entry,
        )

        with self._lock:
            self.plan_rev += 1
            job.done = len(plan.get("entries") or [])
            job.total = len(songs)
            job.result_data = summary
            if summary.get("cancelled"):
                job.status = "cancelled"
                job.message = f"已取消匹配：已完成 {job.done}/{job.total} 首，可稍后继续"
            else:
                job.message = (
                    f"匹配完成：自动匹配 {summary['matched']} 首，"
                    f"待确认 {summary['review']} 首，未匹配 {summary['unmatched']} 首"
                )
            job.log(job.message)

    def start_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = " ".join(str(payload.get("name") or DEFAULT_PLAYLIST_NAME).split()) or DEFAULT_PLAYLIST_NAME
        description = str(payload.get("description") or DEFAULT_PLAYLIST_DESCRIPTION).strip()
        playlist_id = str(payload.get("playlist_id") or "").strip() or None
        with self._lock:
            self._ensure_editable_locked()
            if self.plan is None:
                raise AppError("还没有匹配结果，请先完成歌曲匹配。")
            if not self._apple_user_token:
                raise AuthError("请先填写并保存 Apple Music 的 media-user-token。")
            summary = summarize_plan(self.plan)
            if summary["selected"] <= 0:
                raise AppError("还没有选中任何歌曲。请在匹配结果中为歌曲选择候选，或点击“全部采纳建议”。")
        title = "写入 Apple Music 歌单"
        return self._start_job(
            "apply",
            title,
            lambda job: self._job_apply(job, name, description, playlist_id),
        )

    def _job_apply(self, job: Job, name: str, description: str, playlist_id: str | None) -> None:
        with self._lock:
            if self.plan is None:
                raise AppError("还没有匹配结果，请先完成歌曲匹配。")
            token = self._apple_user_token
            plan = self.plan
            selected = summarize_plan(plan)["selected"]
        if not token:
            raise AuthError("请先填写并保存 Apple Music 的 media-user-token。")
        if selected <= 0:
            raise AppError("还没有选中任何歌曲。")

        client = self._apple_factory(token, self.storefront)
        job.total = selected
        job.done = 0
        job.message = f"正在写入 Apple Music 歌单（0/{selected}）…"

        def on_progress(added: int, total: int) -> None:
            with self._lock:
                job.done = added
                job.total = total
                job.message = f"正在写入 Apple Music 歌单（{added}/{total}）…"

        try:
            result = apply_plan(
                client,
                plan,
                name,
                description,
                playlist_id=playlist_id,
                progress=on_progress,
            )
        except PartialApplyError as exc:
            with self._lock:
                self.pending = {
                    "playlist_id": exc.playlist_id,
                    "added": exc.added,
                    "total": exc.total,
                    "name": " ".join(name.split()),
                    "description": description,
                }
            raise

        with self._lock:
            self.result = dict(result)
            self.pending = None
            job.done = result["selected"]
            job.total = result["selected"]
            job.result_data = dict(result)
            if result["added"] == 0:
                message = f"目标歌单中已包含全部 {result['selected']} 首歌曲，无需重复写入"
            else:
                extra = f"（已有 {result['already_present']} 首，已跳过）" if result["already_present"] else ""
                message = f"已写入 {result['added']} 首歌曲到歌单「{result['name']}」{extra}"
            job.message = message
            job.log(message)

    def cancel_job(self) -> dict[str, Any]:
        with self._lock:
            if not self.job or self.job.status != "running":
                return {"cancelled": False}
            self.job.cancel_event.set()
            if self.job.kind == "match":
                self.job.message = "正在取消匹配（当前歌曲完成后停止）…"
                self.job.log(self.job.message)
                return {"cancelled": True}
            return {"cancelled": False, "message": "写入任务会在当前批次完成后停止。"}

    # ------------------------------------------------------- plan editing
    def _find_entry_locked(self, netease_id: Any) -> tuple[int, dict[str, Any]]:
        if self.plan is None:
            raise AppError("还没有匹配结果。")
        key = str(netease_id)
        for index, entry in enumerate(self.plan.get("entries") or []):
            if str((entry.get("netease") or {}).get("id")) == key:
                return index, entry
        raise AppError("在匹配结果中找不到这首歌。")

    def select_candidate(self, netease_id: Any, selected_id: Any) -> dict[str, Any]:
        with self._lock:
            self._ensure_editable_locked()
            _, entry = self._find_entry_locked(netease_id)
            if selected_id in (None, ""):
                entry["selected_id"] = None
                entry["manual"] = True
            else:
                chosen = str(selected_id)
                if not any(str(c.get("id")) == chosen for c in entry.get("candidates") or []):
                    raise AppError("选择的歌曲不在候选列表中，请重新搜索。")
                entry["selected_id"] = chosen
                entry["manual"] = True
            self.pending = None
            self.plan_rev += 1
            return copy.deepcopy(entry)

    def accept_review(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_editable_locked()
            if self.plan is None:
                raise AppError("还没有匹配结果。")
            changed = apply_accept_review(self.plan)
            if changed:
                self.pending = None
                self.plan_rev += 1
            return {"changed": changed, "summary": summarize_plan(self.plan)}

    def search_custom(self, netease_id: Any, query: Any) -> dict[str, Any]:
        with self._lock:
            self._ensure_editable_locked()
            _, entry = self._find_entry_locked(netease_id)
            if not self._apple_user_token:
                raise AuthError("请先填写并保存 Apple Music 的 media-user-token。")
            assert self.plan is not None
            storefront = str(self.plan.get("storefront") or self.storefront).lower()
            song = NeteaseSong.from_dict(entry["netease"])
            token = self._apple_user_token
            self._sync_busy = True

        term = " ".join(str(query or "").split())
        if not term:
            term = build_search_query(song)
        if len(term) > 160:
            term = term[:160]

        try:
            client = self._apple_factory(token, storefront)
            candidates = client.search_songs(term, limit=SEARCH_LIMIT, storefront=storefront)
            fresh = build_entry(song, candidates, query=term, auto=False)
            fresh["custom_search"] = True
            with self._lock:
                if self.result is not None or self.plan is None:
                    raise AppError("匹配结果已变化，请重新读取红心歌曲后再搜索。")
                index, _ = self._find_entry_locked(netease_id)
                # Keep an existing manual selection only if it is still offered.
                fresh["netease"] = self.plan["entries"][index]["netease"]
                self.plan["entries"][index] = fresh
                self.pending = None
                self.plan_rev += 1
                return copy.deepcopy(fresh)
        finally:
            with self._lock:
                self._sync_busy = False

    # ------------------------------------------------------------ snapshots
    def snapshot_locked(self) -> dict[str, Any]:
        def source(flag: bool, value: str) -> str:
            if flag:
                return "env"
            if not value:
                return "none"
            return "saved" if self.remember else "session"

        plan_summary = summarize_plan(self.plan) if self.plan is not None else None
        plan_stale = bool(
            self.plan is not None and (self.plan.get("storefront") or "").lower() != self.storefront
        )
        return {
            "credentials": {
                "has_netease": bool(self._netease_cookie),
                "netease_uid": self._netease_uid,
                "netease_nickname": self._netease_nickname,
                "netease_source": source(self._env_netease_cookie, self._netease_cookie),
                "has_apple": bool(self._apple_user_token),
                "apple_source": source(self._env_apple_token, self._apple_user_token),
                "storefront": self.storefront,
                "remember": self.remember,
                "config_path": str(config_path()),
                "config_warning": self._config_warning,
                "dev_token": self.dev_source.status(),
            },
            "songs": (
                {
                    "count": len(self.songs),
                    "nickname": self._netease_nickname,
                    "uid": self._netease_uid,
                    **(self.songs_meta or {}),
                }
                if self.songs_meta is not None
                else None
            ),
            "plan": (
                {
                    "exists": True,
                    "rev": self.plan_rev,
                    "storefront": self.plan.get("storefront"),
                    "stale": plan_stale,
                    **plan_summary,
                }
                if self.plan is not None and plan_summary is not None
                else {"exists": False, "rev": self.plan_rev}
            ),
            "job": self.job.snapshot() if self.job is not None else None,
            "result": dict(self.result) if self.result else None,
            "pending": dict(self.pending) if self.pending else None,
            "defaults": {
                "playlist_name": _default_playlist_name(),
                "playlist_description": DEFAULT_PLAYLIST_DESCRIPTION,
            },
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self.snapshot_locked()

    def plan_payload(self) -> dict[str, Any]:
        with self._lock:
            if self.plan is None:
                return {"exists": False, "rev": self.plan_rev}
            data = copy.deepcopy(self.plan)
            data["exists"] = True
            data["rev"] = self.plan_rev
            data["summary"] = summarize_plan(self.plan)
            data["stale"] = (self.plan.get("storefront") or "").lower() != self.storefront
            data.pop("schema", None)
            return data


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


def _read_index_html(api_token: str) -> bytes:
    template = WEBUI_PATH.read_text(encoding="utf-8")
    return template.replace(API_TOKEN_PLACEHOLDER, api_token).encode("utf-8")


def make_handler(state: AppState, api_token: str) -> type[BaseHTTPRequestHandler]:
    html = _read_index_html(api_token)

    class Handler(BaseHTTPRequestHandler):
        server_version = "NeteaseToApple/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _common_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' https://*.mzstatic.com data:; "
                "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self._common_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _error(self, message: str, status: int = 400) -> None:
            self._send_json({"ok": False, "error": message}, status=status)

        def _has_token(self) -> bool:
            supplied = self.headers.get("X-API-Token", "")
            return hmac.compare_digest(supplied, api_token)

        def _read_json(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                raise AppError("请求格式不正确。")
            if length < 0 or length > MAX_BODY_BYTES:
                raise AppError("请求内容过大。")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise AppError("请求不是有效的 JSON。")
            if not isinstance(data, dict):
                raise AppError("请求内容应为 JSON 对象。")
            return data

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/", "/index.html"):
                self._send_bytes(200, html, "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return
            if path == "/api/state":
                if not self._has_token():
                    self._error("未授权的本机请求。", 401)
                    return
                self._send_json({"ok": True, "state": state.snapshot()})
                return
            if path == "/api/plan":
                if not self._has_token():
                    self._error("未授权的本机请求。", 401)
                    return
                self._send_json({"ok": True, "plan": state.plan_payload()})
                return
            self._error("未找到该页面。", 404)

        def do_POST(self) -> None:  # noqa: N802
            if not self._has_token():
                self._error("未授权的本机请求。", 401)
                return
            path = urllib.parse.urlsplit(self.path).path
            try:
                payload = self._read_json()
                if path == "/api/credentials":
                    snapshot = state.update_credentials(payload)
                elif path == "/api/forget":
                    snapshot = state.forget_all()
                elif path == "/api/fetch":
                    state.start_fetch()
                    snapshot = state.snapshot()
                elif path == "/api/match":
                    state.start_match(refresh=bool(payload.get("refresh")))
                    snapshot = state.snapshot()
                elif path == "/api/plan/entry":
                    state.select_candidate(payload.get("netease_id"), payload.get("selected_id"))
                    snapshot = state.snapshot()
                elif path == "/api/plan/accept-review":
                    result = state.accept_review()
                    snapshot = state.snapshot()
                    snapshot["changed"] = result["changed"]
                elif path == "/api/search":
                    entry = state.search_custom(payload.get("netease_id"), payload.get("query"))
                    self._send_json({"ok": True, "entry": entry, "state": state.snapshot()})
                    return
                elif path == "/api/apply":
                    state.start_apply(payload)
                    snapshot = state.snapshot()
                elif path == "/api/job/cancel":
                    result = state.cancel_job()
                    snapshot = state.snapshot()
                    snapshot["cancel_result"] = result
                else:
                    self._error("未找到该接口。", 404)
                    return
                self._send_json({"ok": True, "state": snapshot})
            except RateLimitError as exc:
                self._error(str(exc), 429)
            except AuthError as exc:
                self._error(str(exc), 400)
            except AppError as exc:
                self._error(str(exc), 400)
            except BrokenPipeError:
                return
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                self._error(f"内部错误：{type(exc).__name__}: {exc}", 500)

    return Handler


def create_server(
    state: AppState,
    *,
    port: int = 8765,
    api_token: str | None = None,
    attempts: int = 11,
) -> ThreadingHTTPServer:
    token = api_token or secrets.token_urlsafe(24)
    handler = make_handler(state, token)
    last_error: OSError | None = None
    ports = [0] if port == 0 else list(range(port, port + attempts))
    for candidate in ports:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            server.daemon_threads = True
            server.api_token = token  # type: ignore[attr-defined]
            return server
        except OSError as exc:
            last_error = exc
            continue
    raise AppError(f"无法在本机端口 {port}–{port + attempts - 1} 上启动界面：{last_error}")


def serve(port: int = 8765, *, open_browser: bool = True, state: AppState | None = None) -> None:
    st = state or AppState()
    server = create_server(st, port=port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"红心搬运已启动：{url}")
    print("仅监听本机 127.0.0.1；关闭此窗口或按 Ctrl+C 退出。")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        server.server_close()
