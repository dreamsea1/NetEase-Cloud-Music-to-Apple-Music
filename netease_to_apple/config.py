"""Local configuration and credential normalization.

Credentials live in a per-user config file, never in the project directory:
  Windows: %APPDATA%\\netease-to-apple\\config.json
  macOS/Linux: ~/.config/netease-to-apple/config.json
Set NTA_CONFIG_DIR to override the directory (useful for tests).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from .errors import AuthError

APP_DIR_NAME = "netease-to-apple"

ENV_NETEASE_COOKIE = "NTA_NETEASE_COOKIE"
ENV_NETEASE_UID = "NTA_NETEASE_UID"
ENV_APPLE_USER_TOKEN = "NTA_APPLE_MUSIC_USER_TOKEN"
ENV_APPLE_DEVELOPER_TOKEN = "NTA_APPLE_DEVELOPER_TOKEN"

DEFAULTS: dict[str, Any] = {
    "remember": True,
    "netease_cookie": "",
    "netease_uid": "",
    "netease_nickname": "",
    "apple_user_token": "",
    "apple_developer_token": "",
    "apple_developer_token_exp": 0,
    "storefront": "cn",
}


def config_dir() -> Path:
    override = os.environ.get("NTA_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_DIR_NAME


def config_path() -> Path:
    return config_dir() / "config.json"


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in DEFAULTS:
                if key in raw:
                    cfg[key] = raw[key]
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        # A corrupted config should not make the app unusable; keep defaults.
        pass
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {key: cfg.get(key, DEFAULTS[key]) for key in DEFAULTS}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def normalize_netease_cookie(raw: str) -> str:
    """Accept a full Cookie header, a single MUSIC_U pair, or a raw MUSIC_U value."""
    if not raw or not raw.strip():
        raise AuthError("请填写网易云 Cookie（其中必须包含 MUSIC_U）。")

    text = raw.strip().strip("\"'").replace("\r", "; ").replace("\n", "; ")
    text = re.sub(r"(?is)^cookie\s*:\s*", "", text)
    text = re.sub(r"\s*;\s*", "; ", text).strip(" ;")

    if "MUSIC_U=" not in text:
        # A bare token has no cookie separators. Wrap it so users can paste
        # only the MUSIC_U value copied from the browser's cookie table.
        if ";" not in text and " " not in text and "=" not in text:
            text = f"MUSIC_U={text}"
        else:
            raise AuthError(
                "Cookie 中没有找到 MUSIC_U。请复制请求头里完整的 Cookie，"
                "或只复制名为 MUSIC_U 的那一项的值。"
            )

    match = re.search(r"(?:^|;\s*)MUSIC_U=([^;]+)", text)
    if not match or not match.group(1).strip():
        raise AuthError("MUSIC_U 的值为空，请重新复制网易云登录后的 Cookie。")

    if not re.search(r"(?:^|;\s*)os=", text):
        text += "; os=pc"
    if not re.search(r"(?:^|;\s*)appver=", text):
        text += "; appver=2.9.7"
    return text


def normalize_apple_user_token(raw: str) -> str:
    """Accept media-user-token value, 'media-user-token=...', or a Cookie header."""
    if not raw or not raw.strip():
        raise AuthError("请填写 Apple Music 的 media-user-token。")

    text = raw.strip().strip("\"'").replace("\r", "; ").replace("\n", "; ")
    text = re.sub(r"(?is)^cookie\s*:\s*", "", text)
    text = re.sub(r"\s*;\s*", "; ", text).strip(" ;")

    lower = text.lower()
    prefix = "media-user-token="
    if prefix in lower:
        idx = lower.index(prefix) + len(prefix)
        token = text[idx:].split(";", 1)[0].strip().strip("\"'")
    elif ";" in text:
        raise AuthError(
            "粘贴的 Cookie 中没有 media-user-token。请确认已在 music.apple.com 登录，"
            "然后复制 media-user-token 这一项的值。"
        )
    else:
        token = text.strip().strip("\"'")

    if len(token) < 20 or any(ch.isspace() for ch in token):
        raise AuthError(
            "media-user-token 看起来不完整。请复制 media-user-token 的完整 Value，"
            "不要复制 devToken 或其它令牌。"
        )
    return token


def mask(value: str, visible: int = 4) -> str:
    """Return a display-safe hint such as 'abcd…wxyz' without revealing the secret."""
    if not value:
        return ""
    if len(value) <= visible * 2:
        return "•" * len(value)
    return f"{value[:visible]}…{value[-visible:]}"
