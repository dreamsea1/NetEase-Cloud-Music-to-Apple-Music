"""NetEase Cloud Music client for the logged-in user's liked songs.

Only read-only web endpoints that the official web player itself uses are
called. Authentication is the user's own MUSIC_U cookie.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Iterable, Iterator, TypeVar

from .errors import AppError, AuthError, NetworkError, UpstreamError
from .http import HttpResponse, request

BASE_URL = "https://music.163.com"
_WEB_HEADERS = {
    "Referer": "https://music.163.com/",
    "Origin": "https://music.163.com",
    "Accept": "application/json, text/plain, */*",
}
DETAIL_BATCH_SIZE = 200
PLAYLIST_PAGE_SIZE = 30

T = TypeVar("T")


def _chunks(items: list[T], size: int) -> Iterator[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


@dataclass
class NeteaseSong:
    id: int
    title: str
    artists: list[str] = field(default_factory=list)
    album: str = ""
    duration_ms: int = 0
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NeteaseSong":
        return cls(
            id=int(data["id"]),
            title=str(data.get("title", "")),
            artists=[str(a) for a in data.get("artists") or []],
            album=str(data.get("album", "")),
            duration_ms=int(data.get("duration_ms") or 0),
            aliases=[str(a) for a in data.get("aliases") or []],
        )


@dataclass
class Account:
    uid: str
    nickname: str = ""


@dataclass
class FetchResult:
    uid: str
    nickname: str
    playlist_id: int | None
    playlist_name: str
    source: str
    songs: list[NeteaseSong]
    missing_ids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "nickname": self.nickname,
            "playlist_id": self.playlist_id,
            "playlist_name": self.playlist_name,
            "source": self.source,
            "songs": [s.to_dict() for s in self.songs],
            "missing_ids": list(self.missing_ids),
        }


def parse_song(raw: dict[str, Any]) -> NeteaseSong:
    """Convert one song object from /api/v3/song/detail into NeteaseSong."""
    aliases: list[str] = []
    for key in ("alia", "tns"):
        for name in raw.get(key) or []:
            if isinstance(name, str) and name.strip() and name.strip() not in aliases:
                aliases.append(name.strip())

    artists = [
        str(artist.get("name")).strip()
        for artist in (raw.get("ar") or [])
        if isinstance(artist, dict) and str(artist.get("name") or "").strip()
    ]
    album = raw.get("al") or {}
    return NeteaseSong(
        id=int(raw["id"]),
        title=str(raw.get("name") or "").strip(),
        artists=artists,
        album=str(album.get("name") or "").strip() if isinstance(album, dict) else "",
        duration_ms=int(raw.get("dt") or raw.get("duration") or 0),
        aliases=aliases,
    )


class NeteaseClient:
    def __init__(
        self,
        cookie: str,
        *,
        timeout: float = 25.0,
        http: Callable[..., HttpResponse] = request,
    ) -> None:
        if not cookie or not cookie.strip():
            raise AuthError("缺少网易云 Cookie。")
        self.cookie = cookie
        self.timeout = timeout
        self._http = http

    # ------------------------------------------------------------------ HTTP
    def _post(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = dict(_WEB_HEADERS)
        headers["Cookie"] = self.cookie
        try:
            resp = self._http(
                "POST",
                f"{BASE_URL}{path}",
                headers=headers,
                form=data or {},
                timeout=self.timeout,
            )
        except NetworkError:
            raise
        except AppError:
            raise
        except Exception as exc:  # defensive: custom http functions in tests
            raise NetworkError(f"请求网易云失败：{exc}") from exc

        if resp.status != 200:
            raise UpstreamError(
                f"网易云接口返回 HTTP {resp.status}（{path}）。稍后重试；"
                "如果持续失败，可能是登录态失效或触发了风控。"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise UpstreamError(
                "网易云接口返回了非 JSON 内容，可能触发了风控或被重定向。"
                "请稍后重试，并确认 Cookie 仍然有效。"
            ) from exc
        if not isinstance(payload, dict):
            raise UpstreamError("网易云接口返回了无法识别的数据。")
        return payload

    # -------------------------------------------------------------- account
    def get_account(self) -> Account:
        payload = self._post("/api/nuser/account/get")
        code = payload.get("code")
        profile = payload.get("profile") or (payload.get("data") or {}).get("profile") or {}
        account = payload.get("account") or (payload.get("data") or {}).get("account") or {}
        uid = str(profile.get("userId") or account.get("id") or "").strip()
        if code not in (200, None) or not uid:
            raise AuthError(
                "网易云 Cookie 无效或已过期（接口提示需要重新登录）。"
                "请重新登录 music.163.com 并复制包含 MUSIC_U 的 Cookie。"
            )
        nickname = str(profile.get("nickname") or account.get("userName") or "").strip()
        return Account(uid=uid, nickname=nickname)

    # -------------------------------------------------------------- helpers
    def _find_liked_playlist(self, uid: str) -> tuple[int | None, str]:
        offset = 0
        for _ in range(24):  # up to 720 playlists
            payload = self._post(
                "/api/user/playlist",
                {"uid": uid, "limit": PLAYLIST_PAGE_SIZE, "offset": offset, "includeVideo": "true"},
            )
            if payload.get("code") != 200:
                break
            playlists = payload.get("playlist") or []
            if not isinstance(playlists, list):
                break
            for playlist in playlists:
                if not isinstance(playlist, dict):
                    continue
                if playlist.get("specialType") == 5:
                    return int(playlist["id"]), str(playlist.get("name") or "我喜欢的音乐")
            if len(playlists) < PLAYLIST_PAGE_SIZE:
                break
            offset += PLAYLIST_PAGE_SIZE
        return None, ""

    def _liked_ids_from_playlist(self, playlist_id: int) -> tuple[list[int], str] | None:
        try:
            payload = self._post(
                "/api/v6/playlist/detail",
                {"id": playlist_id, "n": 100000, "s": 8},
            )
        except AppError:
            return None
        if payload.get("code") != 200:
            return None
        playlist = payload.get("playlist")
        if not isinstance(playlist, dict):
            return None
        name = str(playlist.get("name") or "我喜欢的音乐")
        ids: list[int] = []
        for item in playlist.get("trackIds") or []:
            try:
                ids.append(int(item["id"] if isinstance(item, dict) else item))
            except (KeyError, TypeError, ValueError):
                continue
        if not ids:
            for track in playlist.get("tracks") or []:
                try:
                    ids.append(int(track["id"]))
                except (KeyError, TypeError, ValueError):
                    continue
        # An empty "liked" playlist legitimately has no trackIds.
        if not ids and int(playlist.get("trackCount") or 0) > 0:
            return None
        return list(dict.fromkeys(ids)), name

    def _liked_ids_from_likelist(self, uid: str) -> list[int]:
        payload = self._post("/api/song/like/get", {"uid": uid})
        code = payload.get("code")
        if code in (301, 302):
            raise AuthError("网易云登录态已失效，请重新获取 Cookie。")
        if code != 200:
            raise UpstreamError(f"获取网易云红心列表失败（code={code}）。")
        ids: list[int] = []
        for value in payload.get("ids") or []:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        return list(dict.fromkeys(ids))

    def _fetch_details(
        self,
        ids: list[int],
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[int, NeteaseSong]:
        details: dict[int, NeteaseSong] = {}
        done = 0
        for chunk in _chunks(ids, DETAIL_BATCH_SIZE):
            payload = self._post(
                "/api/v3/song/detail",
                {"c": json.dumps([{"id": song_id} for song_id in chunk], separators=(",", ":"))},
            )
            if payload.get("code") != 200:
                raise UpstreamError(f"获取网易云歌曲详情失败（code={payload.get('code')}）。")
            for raw in payload.get("songs") or []:
                try:
                    song = parse_song(raw)
                except (KeyError, TypeError, ValueError):
                    continue
                details[song.id] = song
            done += len(chunk)
            if progress:
                progress(done, len(ids))
            if done < len(ids):
                time.sleep(0.12)
        return details

    # --------------------------------------------------------------- public
    def fetch_liked_songs(
        self,
        uid: str | None = None,
        *,
        progress: Callable[[str], None] | None = None,
        detail_progress: Callable[[int, int], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> FetchResult:
        """Return every liked song in the same order as "我喜欢的音乐"."""
        account = self.get_account()
        if uid is not None and str(uid).strip() and str(uid).strip() != account.uid:
            raise AuthError(
                f"填写的 UID 与 Cookie 所属账号不一致（该 Cookie 属于 UID {account.uid}）。"
                "请使用同一账号的 UID 和 Cookie，或把 UID 留空。"
            )

        ids: list[int] = []
        playlist_id: int | None = None
        playlist_name = "我喜欢的音乐"
        source = "playlist"

        if progress:
            progress("正在定位「我喜欢的音乐」歌单…")
        playlist_id, playlist_name = self._find_liked_playlist(account.uid)
        found = None
        if playlist_id is not None:
            found = self._liked_ids_from_playlist(playlist_id)
        if found is not None:
            ids, playlist_name = found
        else:
            if progress:
                progress("歌单详情不可用，改用红心 ID 接口…")
            ids = self._liked_ids_from_likelist(account.uid)
            playlist_id = None
            playlist_name = "我喜欢的音乐"
            source = "likelist"

        if not ids:
            return FetchResult(
                uid=account.uid,
                nickname=account.nickname,
                playlist_id=playlist_id,
                playlist_name=playlist_name,
                source=source,
                songs=[],
                missing_ids=[],
            )

        if progress:
            progress(f"正在读取 {len(ids)} 首歌曲的详细信息…")
        details = self._fetch_details(ids, detail_progress)
        songs: list[NeteaseSong] = []
        missing: list[int] = []
        for song_id in ids:
            song = details.get(song_id)
            if song is None:
                missing.append(song_id)
            else:
                songs.append(song)

        return FetchResult(
            uid=account.uid,
            nickname=account.nickname,
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            source=source,
            songs=songs,
            missing_ids=missing,
        )
