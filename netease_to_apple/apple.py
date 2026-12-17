"""Apple Music client using the MusicKit web-player API.

Authentication has two layers:
1. A developer token (JWT). By default it is read from the public music.apple.com
   web player bundle ("AMPWebPlay" token), so no paid Apple Developer account is
   required. A custom token can be supplied through AppleDeveloperToken.
2. A music user token, copied by the user from their logged-in music.apple.com
   session (the ``media-user-token`` cookie). It is required for /v1/me/* calls.

This is the same approach used by open-source web clients; it is unofficial and
may need updating if Apple changes its web bundle.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import AppError, AuthError, NetworkError, RateLimitError, UpstreamError
from .http import HttpResponse, request

API_BASE = "https://amp-api.music.apple.com"
WEB_BASE = "https://music.apple.com"
WEB_ORIGIN = "https://music.apple.com"
BATCH_LIMIT = 100
MAX_SEARCH_LIMIT = 25

_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
_ASSET_RE = re.compile(r"""["']([^"']*?/assets/[^"'#]+?\.js)["']""")
_SCRIPT_SRC_RE = re.compile(r"""<script[^>]+src=["']([^"']+)["']""", re.I)


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying its signature."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except Exception as exc:  # noqa: BLE001 - malformed tokens are expected input
        raise ValueError("不是有效的 JWT") from exc
    if not isinstance(payload, dict):
        raise ValueError("JWT 载荷不是对象")
    return payload


def _expiry_text(exp: int | float) -> str:
    if not exp:
        return "未知"
    dt = datetime.fromtimestamp(float(exp), tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M")


def extract_developer_tokens(data: bytes) -> list[tuple[str, dict[str, Any]]]:
    """Find JWT-looking strings in a JS bundle and return decodable ones."""
    found: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for raw in _JWT_RE.findall(data):
        try:
            token = raw.decode("ascii")
        except UnicodeDecodeError:
            continue
        if token in seen:
            continue
        seen.add(token)
        try:
            payload = decode_jwt_payload(token)
        except ValueError:
            continue
        found.append((token, payload))
    return found


def _asset_urls(html: str) -> list[str]:
    urls: list[str] = []
    for url in _ASSET_RE.findall(html):
        if url not in urls and "/assets/" in url:
            urls.append(url)
    for url in _SCRIPT_SRC_RE.findall(html):
        if "/assets/" in url and url.endswith(".js") and url not in urls:
            urls.append(url)
    # Index bundles carry the web player token; try them first.
    urls.sort(key=lambda u: (0 if "index" in u.rsplit("/", 1)[-1] else 1))
    return urls


def _absolute_web_url(url: str) -> str:
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if url.startswith("//"):
        return "https:" + url
    return urllib.parse.urljoin(WEB_BASE + "/", url)


def fetch_web_developer_token(
    *,
    http: Callable[..., HttpResponse] = request,
    timeout: float = 30.0,
) -> tuple[str, int]:
    """Fetch the current AMPWebPlay developer token from music.apple.com."""
    now = time.time()
    pages = [f"{WEB_BASE}/us/browse", f"{WEB_BASE}/us/new", f"{WEB_BASE}/cn/new"]
    errors: list[str] = []
    page_html = ""
    page_url = ""

    for page in pages:
        try:
            resp = http(
                "GET",
                page,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
                },
                timeout=timeout,
            )
        except NetworkError as exc:
            errors.append(str(exc))
            continue
        if resp.status != 200:
            errors.append(f"{page} 返回 HTTP {resp.status}")
            continue
        html = resp.text
        if _asset_urls(html):
            page_html = html
            page_url = page
            break
        # Maybe the token is inline in the HTML itself.
        inline = _best_web_token(extract_developer_tokens(resp.body), now)
        if inline:
            payload = decode_jwt_payload(inline[0])
            return inline[0], int(payload.get("exp") or 0)

    if not page_html:
        detail = errors[-1] if errors else "页面中没有找到脚本资源"
        raise AuthError(
            f"无法从 music.apple.com 获取网页播放器令牌：{detail}。"
            "请检查网络，或设置环境变量 NTA_APPLE_DEVELOPER_TOKEN 使用自定义开发者令牌。"
        )

    asset_urls = _asset_urls(page_html)
    candidates: list[tuple[str, dict[str, Any]]] = []
    for asset in asset_urls[:6]:
        url = _absolute_web_url(asset)
        try:
            resp = http(
                "GET",
                url,
                headers={"Accept": "*/*", "Referer": page_url},
                timeout=max(timeout, 40.0),
            )
        except NetworkError as exc:
            errors.append(str(exc))
            continue
        if resp.status != 200:
            errors.append(f"{url} 返回 HTTP {resp.status}")
            continue
        candidates.extend(extract_developer_tokens(resp.body))
        best = _best_web_token(candidates, now)
        if best:
            payload = decode_jwt_payload(best[0])
            return best[0], int(payload.get("exp") or 0)

    if candidates:
        raise AuthError(
            "已读取 Apple 网页脚本，但没有找到仍在有效期内的 AMPWebPlay 令牌。"
            "Apple 可能调整了前端结构；请稍后重试，"
            "或设置环境变量 NTA_APPLE_DEVELOPER_TOKEN 使用自定义开发者令牌。"
        )
    detail = errors[-1] if errors else "脚本中没有 JWT"
    raise AuthError(
        f"未能从 Apple 网页播放器提取令牌（{detail}）。"
        "请稍后重试，或设置环境变量 NTA_APPLE_DEVELOPER_TOKEN。"
    )


def _best_web_token(
    candidates: list[tuple[str, dict[str, Any]]], now: float
) -> tuple[str, dict[str, Any]] | None:
    valid = [
        (token, payload)
        for token, payload in candidates
        if payload.get("iss") == "AMPWebPlay" and float(payload.get("exp") or 0) > now + 300
    ]
    if not valid:
        return None
    return max(valid, key=lambda item: float(item[1].get("exp") or 0))


class DeveloperTokenSource:
    """Caches and refreshes the developer token used for Authorization."""

    def __init__(
        self,
        manual_token: str | None = None,
        cached_token: str = "",
        cached_exp: int | float = 0,
        *,
        on_update: Callable[[str, int], None] | None = None,
        fetcher: Callable[[], tuple[str, int]] = fetch_web_developer_token,
        min_valid_seconds: int = 600,
    ) -> None:
        self._manual = (manual_token or "").strip() or None
        self._token = (cached_token or "").strip()
        self._exp = int(cached_exp or 0)
        self._on_update = on_update
        self._fetcher = fetcher
        self._min_valid_seconds = min_valid_seconds
        self._lock = threading.Lock()

    @property
    def is_manual(self) -> bool:
        return bool(self._manual)

    def _manual_token(self) -> str:
        token = self._manual
        assert token is not None
        try:
            payload = decode_jwt_payload(token)
        except ValueError as exc:
            raise AuthError("手动配置的 Apple Developer Token 不是有效的 JWT。") from exc
        exp = float(payload.get("exp") or 0)
        if exp and exp <= time.time() + 30:
            raise AuthError(
                "手动配置的 Apple Developer Token 已过期，请更换 NTA_APPLE_DEVELOPER_TOKEN。"
            )
        return token

    def get(self, force: bool = False) -> str:
        if self._manual:
            return self._manual_token()
        now = time.time()
        with self._lock:
            if not force and self._token and self._exp > now + self._min_valid_seconds:
                return self._token
            token, exp = self._fetcher()
            self._token = token
            self._exp = int(exp or 0)
            if self._on_update:
                try:
                    self._on_update(token, self._exp)
                except Exception:  # noqa: BLE001 - cache persistence must not break requests
                    pass
            return token

    def status(self) -> dict[str, Any]:
        if self._manual:
            try:
                payload = decode_jwt_payload(self._manual)
                exp = int(payload.get("exp") or 0)
                return {
                    "source": "manual",
                    "valid": exp > time.time() + 30,
                    "expires_at": exp,
                    "expires_text": _expiry_text(exp),
                }
            except ValueError:
                return {"source": "manual", "valid": False, "expires_at": 0, "expires_text": "无效"}
        valid = bool(self._token) and self._exp > time.time() + 60
        return {
            "source": "web",
            "valid": valid,
            "expires_at": self._exp,
            "expires_text": _expiry_text(self._exp),
        }


@dataclass
class AppleSong:
    id: str
    title: str
    artist: str
    album: str = ""
    duration_ms: int = 0
    artwork_url: str = ""
    url: str = ""
    isrc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppleSong":
        return cls(
            id=str(data.get("id", "")),
            title=str(data.get("title", "")),
            artist=str(data.get("artist", "")),
            album=str(data.get("album", "")),
            duration_ms=int(data.get("duration_ms") or 0),
            artwork_url=str(data.get("artwork_url", "")),
            url=str(data.get("url", "")),
            isrc=str(data.get("isrc", "")),
        )


def thumb_url(template: str, size: int = 160) -> str:
    if not template:
        return ""
    return (
        template.replace("{w}", str(size))
        .replace("{h}", str(size))
        .replace("{f}", "jpg")
        .replace("{c}", "bb")
    )


def parse_catalog_song(raw: dict[str, Any]) -> AppleSong | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    attrs = raw.get("attributes") or {}
    artwork = attrs.get("artwork") or {}
    return AppleSong(
        id=str(raw["id"]),
        title=str(attrs.get("name") or "").strip(),
        artist=str(attrs.get("artistName") or "").strip(),
        album=str(attrs.get("albumName") or "").strip(),
        duration_ms=int(attrs.get("durationInMillis") or 0),
        artwork_url=thumb_url(str(artwork.get("url") or "")),
        url=str(attrs.get("url") or ""),
        isrc=str(attrs.get("isrc") or ""),
    )


def _error_detail(resp: HttpResponse) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text.strip()[:300]
    if isinstance(data, dict):
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            parts: list[str] = []
            for item in errors[:3]:
                if isinstance(item, dict):
                    title = str(item.get("title") or "").strip()
                    detail = str(item.get("detail") or "").strip()
                    code = item.get("status") or item.get("code")
                    text = "：".join(p for p in (title, detail) if p) or str(item)
                    if code is not None and text:
                        text = f"[{code}] {text}"
                    parts.append(text)
                else:
                    parts.append(str(item))
            if parts:
                return "；".join(parts)
        for key in ("message", "error", "errorMessage"):
            if data.get(key):
                return str(data[key])[:300]
    return resp.text.strip()[:300] or "无错误详情"


class AppleClient:
    """Minimal Apple Music API client for catalog search and library playlists."""

    def __init__(
        self,
        user_token: str,
        storefront: str = "cn",
        *,
        tokens: DeveloperTokenSource | None = None,
        timeout: float = 30.0,
        http: Callable[..., HttpResponse] = request,
        min_search_interval: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not user_token or not user_token.strip():
            raise AuthError("缺少 Apple Music 登录凭证（media-user-token）。")
        self.user_token = user_token.strip()
        self.storefront = (storefront or "cn").strip().lower()
        self.tokens = tokens or DeveloperTokenSource()
        self.timeout = timeout
        self._http = http
        self._min_search_interval = max(0.0, min_search_interval)
        self._sleep = sleep
        self._clock = clock
        self._last_search: float | None = None

    # ---------------------------------------------------------------- HTTP
    def _headers(self, *, need_user: bool, force: bool) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.tokens.get(force=force)}",
            "Origin": WEB_ORIGIN,
            "Referer": WEB_ORIGIN + "/",
            "Accept": "application/json",
        }
        if need_user:
            headers["Music-User-Token"] = self.user_token
            # Some web-player endpoints also accept (or expect) this spelling.
            headers["Media-User-Token"] = self.user_token
        return headers

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        need_user: bool = True,
        allow_token_retry: bool = True,
    ) -> HttpResponse:
        url = path if path.startswith("http://") or path.startswith("https://") else API_BASE + path
        resp = self._http(
            method,
            url,
            headers=self._headers(need_user=need_user, force=False),
            params=params,
            json_body=json_body,
            timeout=self.timeout,
        )

        if resp.status == 401 and allow_token_retry and not self.tokens.is_manual:
            # Developer token expired or was rejected: refresh once and retry.
            self._headers(need_user=need_user, force=True)
            return self._send(
                method,
                path,
                params=params,
                json_body=json_body,
                need_user=need_user,
                allow_token_retry=False,
            )

        if resp.status == 401:
            raise AuthError(
                "Apple Music 拒绝了开发者令牌（HTTP 401）。令牌可能刚刚失效，请重试。"
            )
        if resp.status == 403:
            detail = _error_detail(resp)
            if (
                "authentication required" in detail.lower()
                or "40300" in detail
                or "music-user-token" in detail.lower()
                or "media-user-token" in detail.lower()
                or not detail
            ):
                raise AuthError(
                    "Apple Music 登录凭证无效或已过期（media-user-token）。"
                    "请在 music.apple.com 重新登录后，重新复制 media-user-token。"
                )
            raise UpstreamError(f"Apple Music 拒绝了对资料库的写入（HTTP 403）：{detail}")
        if resp.status == 429:
            raise RateLimitError(
                "Apple Music 返回 429 限流。网页播放器令牌的配额是共享的，"
                "请等待约 1 小时后再继续；已完成的匹配进度已保存，不会丢失。"
            )
        if resp.status >= 500:
            raise UpstreamError(
                f"Apple Music 服务暂时不可用（HTTP {resp.status}）：{_error_detail(resp)}。请稍后重试。"
            )
        if resp.status >= 400:
            raise UpstreamError(f"Apple Music 请求失败（HTTP {resp.status}）：{_error_detail(resp)}")
        return resp

    def _json(self, resp: HttpResponse) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpstreamError("Apple Music 返回了无法解析的响应。") from exc
        if not isinstance(data, dict):
            raise UpstreamError("Apple Music 返回了无法识别的响应。")
        return data

    # ------------------------------------------------------------ account
    def verify(self) -> dict[str, Any]:
        """Validate both tokens and detect the account's storefront."""
        resp = self._send("GET", "/v1/me/storefront", need_user=True)
        data = self._json(resp).get("data") or []
        if not data or not isinstance(data[0], dict) or not data[0].get("id"):
            raise UpstreamError("Apple Music 没有返回账号所属的商店地区。")
        sf = str(data[0]["id"]).strip().lower()
        attrs = data[0].get("attributes") or {}
        self.storefront = sf
        return {"storefront": sf, "name": str(attrs.get("name") or sf)}

    # ------------------------------------------------------------- catalog
    def search_songs(
        self,
        term: str,
        *,
        limit: int = 15,
        storefront: str | None = None,
    ) -> list[AppleSong]:
        term = " ".join((term or "").split())
        if not term:
            return []
        if self._min_search_interval > 0:
            now = self._clock()
            if self._last_search is not None:
                wait = self._min_search_interval - (now - self._last_search)
                if wait > 0:
                    self._sleep(wait)
            self._last_search = self._clock()

        sf = (storefront or self.storefront).strip().lower()
        resp = self._send(
            "GET",
            f"/v1/catalog/{urllib.parse.quote(sf, safe='')}/search",
            params={
                "term": term,
                "types": "songs",
                "limit": str(max(1, min(int(limit), MAX_SEARCH_LIMIT))),
            },
            need_user=False,
        )
        results = self._json(resp).get("results") or {}
        songs = (results.get("songs") or {}).get("data") or []
        parsed: list[AppleSong] = []
        seen: set[str] = set()
        for raw in songs:
            song = parse_catalog_song(raw)
            if song and song.id not in seen:
                seen.add(song.id)
                parsed.append(song)
        return parsed

    # ------------------------------------------------------------- library
    @staticmethod
    def _track_refs(track_ids: list[str]) -> list[dict[str, str]]:
        return [{"id": str(track_id), "type": "songs"} for track_id in track_ids]

    @staticmethod
    def _playlist_path(playlist_id: str, suffix: str = "") -> str:
        return f"/v1/me/library/playlists/{urllib.parse.quote(playlist_id, safe='')}{suffix}"

    def create_playlist(
        self,
        name: str,
        description: str = "",
        track_ids: list[str] | None = None,
        *,
        is_public: bool = False,
    ) -> str:
        """Create a library playlist seeded with up to 100 catalog songs."""
        tracks = [str(t) for t in (track_ids or [])]
        if len(tracks) > BATCH_LIMIT:
            raise ValueError(f"创建歌单时最多只能同时写入 {BATCH_LIMIT} 首歌曲")
        attributes: dict[str, Any] = {"name": name, "isPublic": bool(is_public)}
        if description:
            attributes["description"] = description
        body: dict[str, Any] = {"attributes": attributes}
        if tracks:
            body["relationships"] = {"tracks": {"data": self._track_refs(tracks)}}

        resp = self._send("POST", "/v1/me/library/playlists", json_body=body, need_user=True)
        data = self._json(resp).get("data") or []
        if not data or not isinstance(data[0], dict) or not data[0].get("id"):
            raise UpstreamError(
                "Apple Music 返回了成功状态，但响应中没有新歌单的 ID。"
                "请到 Apple Music 中确认歌单是否已创建。"
            )
        return str(data[0]["id"])

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        """Append up to 100 catalog songs to an existing library playlist."""
        tracks = [str(t) for t in track_ids]
        if not tracks:
            return
        if len(tracks) > BATCH_LIMIT:
            raise ValueError(f"每次最多追加 {BATCH_LIMIT} 首歌曲")
        self._send(
            "POST",
            self._playlist_path(playlist_id, "/tracks"),
            json_body={"data": self._track_refs(tracks)},
            need_user=True,
        )

    def get_playlist_catalog_ids(self, playlist_id: str, *, max_pages: int = 50) -> set[str]:
        """Read catalog IDs already present in a library playlist (for resume dedupe)."""
        base = self._playlist_path(playlist_id, "/tracks")
        found: set[str] = set()
        next_path: str | None = None
        offset = 0
        for _ in range(max_pages):
            if next_path:
                resp = self._send("GET", next_path, need_user=True)
            else:
                resp = self._send(
                    "GET",
                    base,
                    params={"limit": "100", "offset": str(offset), "include": "catalog"},
                    need_user=True,
                )
            payload = self._json(resp)
            data = payload.get("data") or []
            if not isinstance(data, list):
                break
            for track in data:
                if not isinstance(track, dict):
                    continue
                rel = track.get("relationships") or {}
                catalog = ((rel.get("catalog") or {}).get("data") or []) if isinstance(rel, dict) else []
                if catalog and isinstance(catalog[0], dict) and catalog[0].get("id"):
                    found.add(str(catalog[0]["id"]))
                attrs = track.get("attributes") or {}
                play_params = attrs.get("playParams") or {}
                if isinstance(play_params, dict) and play_params.get("catalogId"):
                    found.add(str(play_params["catalogId"]))
                track_id = str(track.get("id") or "")
                if track_id.isdigit():
                    found.add(track_id)
            next_value = payload.get("next")
            if isinstance(next_value, str) and next_value:
                next_path = next_value
            else:
                next_path = None
                if len(data) < 100:
                    break
                offset += len(data)
        return found


def library_playlist_url(storefront: str, playlist_id: str) -> str:
    sf = (storefront or "cn").strip().lower() or "cn"
    return f"{WEB_BASE}/{sf}/library/playlist/{urllib.parse.quote(playlist_id, safe='')}"
