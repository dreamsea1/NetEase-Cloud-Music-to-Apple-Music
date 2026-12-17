"""Command line entry points.

Running without a subcommand starts the local web interface, which is the
recommended way to use the tool. Headless users can use ``plan`` / ``apply``.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from .apple import AppleClient, DeveloperTokenSource, library_playlist_url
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
from .matching import apply_accept_review, summarize_plan
from .netease import NeteaseClient, NeteaseSong
from .transfer import (
    apply_plan,
    create_plan,
    load_plan_file,
    match_plan,
    resume_compatible,
    save_plan_file,
)

DEFAULT_PLAN_FILE = "transfer-plan.json"
DEFAULT_PLAYLIST_NAME = "网易云红心歌曲"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _cfg_value(cfg: dict[str, Any], key: str) -> str:
    value = cfg.get(key)
    return str(value).strip() if value else ""


def _resolve_netease(args: argparse.Namespace, cfg: dict[str, Any]) -> tuple[str, str | None]:
    arg_cookie = (getattr(args, "netease_cookie", None) or "").strip()
    env_cookie = (os.environ.get(ENV_NETEASE_COOKIE) or "").strip()
    if arg_cookie:
        raw, source = arg_cookie, "arg"
    elif env_cookie:
        raw, source = env_cookie, "env"
    elif _cfg_value(cfg, "netease_cookie"):
        raw, source = _cfg_value(cfg, "netease_cookie"), "config"
    else:
        raise AuthError(
            "缺少网易云 Cookie。请通过 --netease-cookie 传入，"
            "或设置环境变量 NTA_NETEASE_COOKIE，或先在网页界面中保存。"
        )
    cookie = normalize_netease_cookie(raw)

    uid = (getattr(args, "uid", None) or "").strip() or None
    if not uid and source == "env":
        uid = (os.environ.get(ENV_NETEASE_UID) or "").strip() or None
    if not uid and source == "config":
        uid = _cfg_value(cfg, "netease_uid") or None
    if uid and not uid.isdigit():
        raise AuthError("--uid 应为纯数字，或留空由 Cookie 自动识别。")
    return cookie, uid


def _resolve_apple_token(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    raw = (
        (getattr(args, "apple_token", None) or "").strip()
        or (os.environ.get(ENV_APPLE_USER_TOKEN) or "").strip()
        or _cfg_value(cfg, "apple_user_token")
    )
    if not raw:
        raise AuthError(
            "缺少 Apple Music 登录凭证（media-user-token）。请通过 --apple-token 传入，"
            "或设置环境变量 NTA_APPLE_MUSIC_USER_TOKEN，或先在网页界面中保存。"
        )
    return normalize_apple_user_token(raw)


def _make_token_source(args: argparse.Namespace, cfg: dict[str, Any]) -> DeveloperTokenSource:
    manual = (
        (getattr(args, "developer_token", None) or "").strip()
        or (os.environ.get(ENV_APPLE_DEVELOPER_TOKEN) or "").strip()
        or None
    )

    def on_update(token: str, exp: int) -> None:
        cfg["apple_developer_token"] = token
        cfg["apple_developer_token_exp"] = int(exp or 0)
        try:
            save_config(cfg)
        except OSError:
            pass

    return DeveloperTokenSource(
        manual_token=manual,
        cached_token=_cfg_value(cfg, "apple_developer_token"),
        cached_exp=int(cfg.get("apple_developer_token_exp") or 0),
        on_update=on_update,
    )


def _print_plan_command(plan_file: str, name: str) -> str:
    return f'python run.py apply --plan "{plan_file}" --name "{name}" --yes'


# ---------------------------------------------------------------------------
# web
# ---------------------------------------------------------------------------


def cmd_web(args: argparse.Namespace) -> int:
    from .web import serve

    serve(port=args.port, open_browser=not args.no_open)
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    path = config_path()
    print(f"配置文件：{path}（{'存在' if path.exists() else '尚未创建'}）")
    print(f"记住登录凭证：{'是' if cfg.get('remember', True) else '否'}")

    env_cookie = bool(os.environ.get(ENV_NETEASE_COOKIE))
    has_cookie = bool(_cfg_value(cfg, "netease_cookie")) or env_cookie
    if env_cookie:
        print("网易云 Cookie：由环境变量 NTA_NETEASE_COOKIE 提供")
    elif _cfg_value(cfg, "netease_cookie"):
        uid = _cfg_value(cfg, "netease_uid")
        nick = _cfg_value(cfg, "netease_nickname")
        extra = "，".join(x for x in (nick, f"UID {uid}" if uid else "") if x)
        print(f"网易云 Cookie：已保存{f'（{extra}）' if extra else ''}")
    else:
        print("网易云 Cookie：未配置")

    env_apple = bool(os.environ.get(ENV_APPLE_USER_TOKEN))
    if env_apple:
        print("Apple media-user-token：由环境变量 NTA_APPLE_MUSIC_USER_TOKEN 提供")
    elif _cfg_value(cfg, "apple_user_token"):
        print("Apple media-user-token：已保存")
    else:
        print("Apple media-user-token：未配置")
    print(f"商店地区：{_cfg_value(cfg, 'storefront') or 'cn'}")

    manual = (os.environ.get(ENV_APPLE_DEVELOPER_TOKEN) or "").strip()
    if manual:
        source = DeveloperTokenSource(manual_token=manual)
    else:
        source = DeveloperTokenSource(
            cached_token=_cfg_value(cfg, "apple_developer_token"),
            cached_exp=int(cfg.get("apple_developer_token_exp") or 0),
        )
    info = source.status()
    if info["source"] == "manual":
        print(f"开发者令牌：环境变量提供，{'有效' if info['valid'] else '无效或已过期'}（到期 {info['expires_text']}）")
    elif info["valid"]:
        print(f"开发者令牌：已缓存，有效（到期 {info['expires_text']}）")
    else:
        print("开发者令牌：尚未缓存；首次联网时会自动从 music.apple.com 获取")
    return 0


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def cmd_plan(args: argparse.Namespace) -> int:
    cfg = load_config()
    cookie, uid = _resolve_netease(args, cfg)
    apple_token = _resolve_apple_token(args, cfg)
    plan_path = Path(args.out or DEFAULT_PLAN_FILE)
    storefront_hint = _cfg_value(cfg, "storefront") or "cn"

    print("[1/3] 验证网易云登录并读取红心歌曲…", flush=True)
    netease = NeteaseClient(cookie)

    def detail(done: int, total: int) -> None:
        if done == total or done % 400 == 0:
            print(f"      读取歌曲详情 {done}/{total}", flush=True)

    fetched = netease.fetch_liked_songs(
        uid,
        progress=lambda message: print(f"      {message}", flush=True),
        detail_progress=detail,
    )
    who = fetched.nickname or f"UID {fetched.uid}"
    print(f"      网易云账号：{who}，歌单「{fetched.playlist_name}」，共 {len(fetched.songs)} 首")
    if fetched.missing_ids:
        print(f"      注意：有 {len(fetched.missing_ids)} 首歌曲未返回详情，已跳过（ID: {fetched.missing_ids[:5]}…）")
    if not fetched.songs:
        raise AppError("没有读取到红心歌曲，无法生成计划。")

    print("[2/3] 验证 Apple Music 登录凭证并识别商店地区…", flush=True)
    tokens = _make_token_source(args, cfg)
    apple = AppleClient(apple_token, storefront_hint, tokens=tokens)
    info = apple.verify()
    storefront = info["storefront"]
    print(f"      Apple Music 账号地区：{info.get('name') or storefront}（{storefront}）")

    if args.save:
        cfg["remember"] = True
        cfg["netease_cookie"] = cookie
        cfg["netease_uid"] = fetched.uid
        cfg["netease_nickname"] = fetched.nickname
        cfg["apple_user_token"] = apple_token
        cfg["storefront"] = storefront
        save_config(cfg)
        print(f"      已将登录凭证保存到 {config_path()}（仅当前用户可读）")

    plan: dict[str, Any] | None = None
    if plan_path.exists() and not args.refresh:
        try:
            loaded = load_plan_file(plan_path)
            if resume_compatible(loaded, fetched.songs, storefront):
                plan = loaded
        except AppError:
            plan = None

    if plan is None:
        plan = create_plan(
            fetched.songs,
            storefront,
            {
                "uid": fetched.uid,
                "nickname": fetched.nickname,
                "playlist_name": fetched.playlist_name,
                "playlist_id": fetched.playlist_id,
            },
        )
        save_plan_file(plan, plan_path)
        print(f"      新建匹配计划：{plan_path}")
    else:
        print(
            f"      继续已有计划：{plan_path}（已完成 {len(plan.get('entries') or [])}/{len(fetched.songs)} 首，"
            "已有结果和手动选择会保留；如需从头开始请加 --refresh）"
        )

    print(f"[3/3] 逐首匹配 {len(fetched.songs)} 首歌曲（每次请求间隔 {args.delay:g} 秒）…", flush=True)

    def on_progress(done: int, total: int, song: NeteaseSong, stage: str) -> None:
        if stage == "searching":
            print(f"      [{done + 1}/{total}] {song.title} — {' / '.join(song.artists)}", flush=True)
            return
        entry = next(
            (e for e in plan.get("entries") or [] if str((e.get("netease") or {}).get("id")) == str(song.id)),
            None,
        )
        if not entry:
            return
        best = entry["candidates"][0] if entry.get("candidates") else None
        label = {"matched": "自动匹配", "review": "待确认　", "unmatched": "未匹配　"}.get(
            entry.get("status", ""), str(entry.get("status", ""))
        )
        target = (
            f"{best['title']} — {best['artist']}（{round(best['score'])} 分）" if best else "无候选"
        )
        print(f"                 → {label}：{target}", flush=True)

    try:
        match_plan(
            apple,
            plan,
            fetched.songs,
            refresh=bool(args.refresh),
            delay=max(0.0, float(args.delay)),
            progress=on_progress,
            save=lambda p: save_plan_file(p, plan_path),
        )
    except KeyboardInterrupt:
        save_plan_file(plan, plan_path)
        print(f"\n已中断。进度已保存到 {plan_path}，重新运行同一命令可继续。", file=sys.stderr)
        return 130
    except RateLimitError as exc:
        save_plan_file(plan, plan_path)
        print(f"\n匹配中断：{exc}", file=sys.stderr)
        print(f"进度已保存到 {plan_path}。稍后重新运行同一命令会从断点继续。", file=sys.stderr)
        return 2
    except AppError as exc:
        save_plan_file(plan, plan_path)
        print(f"\n匹配中断：{exc}", file=sys.stderr)
        print(f"已完成的部分已保存到 {plan_path}，重新运行同一命令会从断点继续。", file=sys.stderr)
        return 2

    summary = summarize_plan(plan)
    print(
        f"\n匹配完成：共 {summary['songs_total']} 首，已分析 {summary['total']} 首；"
        f"自动匹配 {summary['matched']} 首，待确认 {summary['review']} 首，未匹配 {summary['unmatched']} 首。"
    )
    print(f"当前已选择 {summary['selected']} 首（待确认歌曲默认不选中）。")
    if summary["unmatched"]:
        print("未匹配的歌曲可以在网页界面中手动搜索，或直接在 apply 前用界面选择候选。")
    print(f"计划文件：{plan_path}")
    print("预览匹配结果：")
    for entry in (plan.get("entries") or [])[:20]:
        net = entry["netease"]
        best = entry["candidates"][0] if entry.get("candidates") else None
        label = {"matched": "自动", "review": "待确认", "unmatched": "未匹配"}.get(entry["status"], entry["status"])
        target = f"{best['title']} — {best['artist']}" if best else "—"
        selected = "✓" if entry.get("selected_id") else " "
        print(f"  {selected} [{label}] {net['title']} → {target}")
    if len(plan.get("entries") or []) > 20:
        print(f"  … 其余 {len(plan['entries']) - 20} 首请在 apply 前查看计划文件或使用网页界面。")
    print("\n下一步：写入 Apple Music 歌单（可替换歌单名称；加 --accept-review 可自动采纳待确认歌曲）：")
    print("  " + _print_plan_command(str(plan_path), DEFAULT_PLAYLIST_NAME) + (" --accept-review" if summary["review"] else ""))
    return 0


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def cmd_apply(args: argparse.Namespace) -> int:
    cfg = load_config()
    plan_path = Path(args.plan or DEFAULT_PLAN_FILE)
    plan = load_plan_file(plan_path)
    apple_token = _resolve_apple_token(args, cfg)

    if args.accept_review:
        changed = apply_accept_review(plan)
        if changed:
            save_plan_file(plan, plan_path)
            print(f"已为 {changed} 首待确认歌曲采纳建议版本，并更新了计划文件。")

    summary = summarize_plan(plan)
    name = " ".join((args.name or DEFAULT_PLAYLIST_NAME).split())
    if summary["selected"] <= 0:
        raise AppError(
            "计划中没有任何已选中的歌曲。请先在网页界面中选择候选，或运行 apply 时加 --accept-review 采纳待确认建议。"
        )

    print(f"计划文件：{plan_path}（商店地区 {plan.get('storefront', 'cn')}）")
    print(
        f"歌曲：共 {summary['songs_total']} 首；已选择 {summary['selected']} 首，"
        f"未选择/跳过 {max(0, summary['songs_total'] - summary['selected'])} 首。"
    )
    mode = f"追加到已有歌单 {args.playlist_id}（自动跳过已存在的歌曲）" if args.playlist_id else "创建新的 Apple Music 资料库歌单"
    print(f"动作：{mode}，名称「{name}」。")

    if not args.yes:
        if not sys.stdin.isatty():
            raise AppError("当前不是交互式终端，无法确认写入。请加上 --yes 明确同意写入 Apple Music。")
        answer = input("确认写入 Apple Music？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消，未写入任何内容。")
            return 1

    tokens = _make_token_source(args, cfg)
    storefront_hint = str(plan.get("storefront") or _cfg_value(cfg, "storefront") or "cn").lower()
    apple = AppleClient(apple_token, storefront_hint, tokens=tokens)
    info = apple.verify()
    actual = info["storefront"]
    if actual != storefront_hint:
        print(
            f"注意：你的 Apple Music 账号地区为 {actual}，而计划按 {storefront_hint} 匹配。"
            "歌曲 ID 仍会按计划写入；若发现部分歌曲不可播放，请重新运行 plan。"
        )

    def on_progress(added: int, total: int) -> None:
        print(f"      写入进度：{added}/{total} 首", flush=True)

    try:
        result = apply_plan(
            apple,
            plan,
            name,
            args.description or "",
            playlist_id=args.playlist_id,
            progress=on_progress,
        )
    except PartialApplyError as exc:
        print(f"\n写入中断：{exc}", file=sys.stderr)
        url = library_playlist_url(storefront_hint, exc.playlist_id)
        print(f"已创建/更新的歌单：{exc.playlist_id}（{url}）", file=sys.stderr)
        print("不要重复创建新歌单。稍后运行下面的命令继续写入剩余歌曲，已写入的会自动跳过：", file=sys.stderr)
        resume = (
            f'python run.py apply --plan "{plan_path}" --name "{name}" '
            f'--playlist-id "{exc.playlist_id}" --yes'
        )
        print("  " + resume, file=sys.stderr)
        return 2

    print()
    if result["added"] == 0:
        print(f"歌单中已包含全部 {result['selected']} 首歌曲，无需重复写入。")
    else:
        print(f"完成：已向歌单「{result['name']}」写入 {result['added']} 首歌曲。")
    if result["already_present"]:
        print(f"      其中 {result['already_present']} 首此前已存在，已自动跳过。")
    print(f"      歌单 ID：{result['playlist_id']}")
    print(f"      打开链接：{result['playlist_url']}")
    print(f"      未选择/跳过：{result['not_selected']} 首")
    print("      新歌单同步到设备可能需要几十秒到几分钟。")
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netease-to-apple",
        description="把网易云音乐「我喜欢的音乐」迁移到 Apple Music 歌单。不带子命令运行时启动本机网页界面。",
    )
    sub = parser.add_subparsers(dest="command")

    p_web = sub.add_parser("web", help="启动本机网页界面（推荐）")
    p_web.add_argument("--port", type=int, default=8765, help="起始端口，默认 8765；被占用时自动尝试后续端口")
    p_web.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    p_web.set_defaults(func=cmd_web)

    p_status = sub.add_parser("status", help="查看本机保存的凭证与令牌状态（不显示密钥）")
    p_status.set_defaults(func=cmd_status)

    p_plan = sub.add_parser("plan", help="读取红心歌曲并匹配 Apple Music，生成计划文件（不写入歌单）")
    p_plan.add_argument("--out", default=DEFAULT_PLAN_FILE, help=f"计划文件路径，默认 {DEFAULT_PLAN_FILE}")
    p_plan.add_argument("--netease-cookie", help="网易云 Cookie（含 MUSIC_U）；默认读取 NTA_NETEASE_COOKIE 或已保存配置")
    p_plan.add_argument("--uid", help="网易云 UID；通常留空，由 Cookie 自动识别")
    p_plan.add_argument("--apple-token", help="Apple media-user-token；默认读取 NTA_APPLE_MUSIC_USER_TOKEN 或已保存配置")
    p_plan.add_argument("--developer-token", help="自定义 Apple 开发者令牌；默认自动从 music.apple.com 获取网页令牌")
    p_plan.add_argument("--delay", type=float, default=0.3, help="每两次 Apple 搜索之间的间隔秒数，默认 0.3")
    p_plan.add_argument("--refresh", action="store_true", help="忽略已有计划，从头重新匹配")
    p_plan.add_argument("--save", action="store_true", help="把本次使用的登录凭证保存到本机配置文件")
    p_plan.set_defaults(func=cmd_plan)

    p_apply = sub.add_parser("apply", help="按计划文件创建 Apple Music 歌单并写入已选歌曲")
    p_apply.add_argument("--plan", default=DEFAULT_PLAN_FILE, help=f"计划文件路径，默认 {DEFAULT_PLAN_FILE}")
    p_apply.add_argument("--name", default=DEFAULT_PLAYLIST_NAME, help=f"新歌单名称，默认「{DEFAULT_PLAYLIST_NAME}」")
    p_apply.add_argument("--description", default="", help="新歌单描述（可选）")
    p_apply.add_argument("--playlist-id", help="追加到已有歌单 ID（p.xxx），自动跳过已有歌曲；用于断点续写")
    p_apply.add_argument("--accept-review", action="store_true", help="写入前把所有“待确认”歌曲按建议版本选中，并写回计划文件")
    p_apply.add_argument("--apple-token", help="Apple media-user-token；默认读取环境变量或已保存配置")
    p_apply.add_argument("--developer-token", help="自定义 Apple 开发者令牌")
    p_apply.add_argument("-y", "--yes", action="store_true", help="不再询问确认，直接写入")
    p_apply.set_defaults(func=cmd_apply)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        raw_args = ["web"]
    args = parser.parse_args(raw_args)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except AppError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
