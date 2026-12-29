"""Command-line interface for NodeSeek forum."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import time
from collections import Counter
from pathlib import Path
from typing import Sequence

from nodeseek_cli import __version__
from nodeseek_cli.autocheckin import (
    DEFAULT_AUTO_TIME,
    DEFAULT_RANDOM_DELAY_MINUTES,
    AutoCheckinError,
    AutoCheckinStatus,
    disable_auto_checkin,
    enable_auto_checkin,
    get_auto_checkin_logs,
    get_auto_checkin_status,
    run_auto_checkin_now,
)
from nodeseek_cli.client import (
    AuthRequiredError,
    CloudflareChallengeError,
    NodeSeekClient,
    NodeSeekError,
)
from nodeseek_cli.config import (
    DEFAULT_BASE_URL,
    DEFAULT_RSS_URL,
    DEFAULT_USER_AGENT,
    MAX_TOTAL_LOG_BYTES,
    append_checkin_history,
    append_cli_log,
    clear_config,
    extract_headers_from_curl,
    format_byte_size,
    get_config_path,
    get_log_path,
    get_total_log_bytes,
    load_checkin_history,
    load_config,
    load_list_cache,
    mask_cookie,
    mask_url,
    parse_cookie_map,
    save_config,
    save_list_cache,
    valid_cookie,
)
from nodeseek_cli.images import (
    ImageRenderError,
    SUPPORTED_PROTOCOLS,
    detect_image_protocol,
    encode_image_for_protocol,
    fetch_image,
    probe_terminal_image_protocol,
)
from nodeseek_cli.parsers import (
    CATEGORY_LABELS,
    POSTABLE_CATEGORIES,
    PostDetail,
    PostFloor,
    PostImage,
    PostSummary,
    UnreadCounts,
    category_short,
    extract_post_id,
    extract_post_target_floor,
    floor_to_page,
    normalize_category,
    normalize_post_rank,
    normalize_sort_by,
    post_rank_label,
    sort_label,
)
from nodeseek_cli.transport import http_origin, valid_header_value
from nodeseek_cli.ui import (
    Style,
    paint,
    render_account_dashboard,
    render_categories,
    render_checkin_result,
    render_message_thread,
    render_notifications_overview,
    render_post_detail,
    render_post_list,
    render_user_space,
)
from nodeseek_cli.updater import (
    UpdateError,
    check_for_updates,
    perform_update,
)


def _filter_posts(
    posts: list[PostSummary],
    *,
    category: str = "",
    keyword: str = "",
    author: str = "",
) -> list[PostSummary]:
    cat_norm = normalize_category(category) if category else ""
    kw_low = keyword.strip().lower()
    author_low = author.strip().lower()

    out: list[PostSummary] = []
    for p in posts:
        if cat_norm and p.category.lower() != cat_norm:
            continue
        if kw_low:
            hay = f"{p.title}\n{p.description}".lower()
            if kw_low not in hay:
                continue
        if author_low and author_low not in p.author.lower():
            continue
        out.append(p)
    return out


def _post_detail_from_summary(summary: PostSummary) -> PostDetail:
    body = summary.description or "（RSS 中未包含正文预览，请打开原帖查看完整内容）"
    return PostDetail(
        post_id=summary.post_id,
        page=1,
        title=summary.title,
        author=summary.author or "未知用户",
        category=summary.category,
        link=summary.link,
        pub_date=summary.pub_date,
        total_pages=1,
        floors=[
            PostFloor(
                floor="#0 (RSS 摘要)",
                author=summary.author or "未知用户",
                time_str=summary.pub_date,
                content=body,
                is_op=True,
            )
        ],
        source="rss",
    )


def _resolve_target(target: str) -> tuple[int | None, int | None, PostSummary | None]:
    """Resolve list index (#1 or 1), post ID, or URL into (post_id, page, cached_summary)."""
    raw = target.strip()
    cache = load_list_cache()

    # Explicit index like #1
    if raw.startswith("#") and raw[1:].isdigit():
        idx = int(raw[1:])
        if 1 <= idx <= len(cache):
            item = cache[idx - 1]
            summary = _dict_to_summary(item)
            return summary.post_id, None, summary
        return None, None, None

    # Small integer matching current cached list index
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(cache):
            item = cache[num - 1]
            summary = _dict_to_summary(item)
            return summary.post_id, None, summary
        # Also search cache by post_id
        for item in cache:
            if item.get("post_id") == num:
                return num, None, _dict_to_summary(item)
        return num, None, None

    pid, page = extract_post_id(raw)
    if pid is not None:
        for item in cache:
            if item.get("post_id") == pid:
                return pid, page, _dict_to_summary(item)
        return pid, page, None

    return None, None, None


def _dict_to_summary(item: dict) -> PostSummary:
    return PostSummary(
        post_id=int(item.get("post_id", 0)),
        title=str(item.get("title", "")),
        author=str(item.get("author", "")),
        category=str(item.get("category", "")),
        link=str(item.get("link", "")),
        pub_date=str(item.get("pub_date", "")),
        pub_timestamp=float(item.get("pub_timestamp", 0.0)),
        description=str(item.get("description", "")),
    )


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    cat_norm = normalize_category(args.category) if args.category else ""
    keyword = (args.keyword or "").strip()
    sort_req = normalize_sort_by(args.sort) if args.sort else None
    if args.sort and sort_req is None:
        print(
            paint(
                f"错误: 不支持的排序方式 '{args.sort}'，可选: post(最新发布/新帖子) 或 reply(最新更新/新评论)。",
                Style.RED,
            ),
            file=sys.stderr,
        )
        return 1
    sort_used = sort_req or cfg.effective_sort_by()
    page_num = max(1, args.page)
    total_pages = 1
    source = "web"
    fallback_note = ""
    current_user = None

    if args.rss or args.rss_url:
        source = "rss"
        try:
            posts = client.fetch_rss(rss_url=args.rss_url)
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    elif keyword:
        try:
            page_data = client.search_posts(
                keyword,
                category=cat_norm,
                page=page_num,
                sort_by=sort_used,
            )
            posts = page_data.posts
            total_pages = page_data.total_pages
            sort_used = page_data.sort_by
            current_user = page_data.current_user
            source = "search"
        except AuthRequiredError as exc:
            # Graceful fallback to current-page local filtering when not logged in
            try:
                page_data = client.fetch_post_list(category=cat_norm, page=page_num, sort_by=sort_used)
                posts = page_data.posts
                total_pages = page_data.total_pages
                sort_used = page_data.sort_by
                current_user = page_data.current_user
                source = "web"
                fallback_note = f"{exc} 已回退为仅筛选当前页（登录后启用官方全站搜索）。"
            except CloudflareChallengeError as cf_exc:
                try:
                    posts = client.fetch_rss()
                    source = "rss"
                    fallback_note = f"{cf_exc} 已自动回退至官方 RSS 本地筛选。"
                except NodeSeekError:
                    print(paint(f"错误: {cf_exc}", Style.YELLOW), file=sys.stderr)
                    return 3
            except NodeSeekError as exc2:
                print(paint(f"错误: {exc2}", Style.RED), file=sys.stderr)
                return 1
        except CloudflareChallengeError as exc:
            try:
                posts = client.fetch_rss()
                source = "rss"
                fallback_note = f"{exc} 已自动回退至官方 RSS 本地筛选。"
            except NodeSeekError:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
                return 3
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    else:
        try:
            page_data = client.fetch_post_list(category=cat_norm, page=page_num, sort_by=sort_used)
            posts = page_data.posts
            total_pages = page_data.total_pages
            sort_used = page_data.sort_by
            current_user = page_data.current_user
        except CloudflareChallengeError as exc:
            # Graceful fallback to RSS if main site challenges
            try:
                posts = client.fetch_rss()
                source = "rss"
                fallback_note = f"{exc} 已自动回退至官方 RSS。"
            except NodeSeekError:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
                return 3
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

    filtered = _filter_posts(
        posts,
        category=cat_norm if source == "rss" else "",
        keyword="" if source == "search" else keyword,
        author=args.author or "",
    )
    if args.limit and args.limit > 0:
        filtered = filtered[: args.limit]

    items = [p.to_dict() for p in filtered]
    if not save_list_cache(items):
        print("警告：列表缓存未更新，编号可能已过期，请用帖子链接或 ID。", file=sys.stderr)

    if args.json:
        payload = {
            "source": source,
            "sort_by": sort_used,
            "page": page_num,
            "total_pages": total_pages,
            "count": len(filtered),
            "posts": items,
        }
        if keyword:
            payload["keyword"] = keyword
        if fallback_note:
            payload["note"] = fallback_note
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if source == "search":
        src_label = f"官方全站搜索第 {page_num}/{total_pages} 页 · {sort_label(sort_used)}"
    elif source == "web":
        src_label = f"主站第 {page_num}/{total_pages} 页 · {sort_label(sort_used)}"
    else:
        src_label = "RSS"
    title_parts = [f"NodeSeek 帖子列表（{src_label} · 共 {len(filtered)} 篇）"]
    if cat_norm:
        title_parts.append(f"分类: {category_short(cat_norm)}")
    if keyword:
        title_parts.append(f"关键词: {keyword}")
    if args.author:
        title_parts.append(f"作者: {args.author}")

    if fallback_note:
        print(paint(f"提示: {fallback_note}", Style.YELLOW))
    if current_user is not None and current_user.unread_count > 0:
        unread_summary = current_user.unread_counts.summary_text()
        print(
            paint(
                f"🔔 提醒: 你有 {current_user.unread_count} 条未读通知（{unread_summary}），运行 `nodeseek notify` 查看",
                Style.YELLOW,
                Style.BOLD,
            )
        )

    print(
        render_post_list(
            filtered,
            show_snippet=args.snippet,
            header=" | ".join(title_parts),
        )
    )
    if source in ("web", "search") and page_num < total_pages:
        cat_arg = f" -c {cat_norm}" if cat_norm else ""
        if source == "search" and getattr(args, "_from_search_cmd", False):
            print(paint(f"下一页: nodeseek search {shlex.quote(keyword)}{cat_arg} -p {page_num + 1}", Style.DIM))
        elif keyword:
            print(paint(f"下一页: nodeseek list{cat_arg} -k {shlex.quote(keyword)} -p {page_num + 1}", Style.DIM))
        else:
            print(paint(f"下一页: nodeseek list{cat_arg} -p {page_num + 1}", Style.DIM))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    kw = " ".join(args.keyword).strip()
    if not kw:
        print(paint("错误: 请输入要搜索的关键词。", Style.RED), file=sys.stderr)
        return 1
    args.keyword = kw
    args.rss = False
    args.rss_url = None
    args._from_search_cmd = True
    return cmd_list(args)


def cmd_post(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)

    post_id, url_page, cached_summary = _resolve_target(args.target)
    if post_id is None:
        print(paint(f"错误: 无法识别帖子编号或链接 '{args.target}'。", Style.RED), file=sys.stderr)
        print("示例: nodeseek post 1  或  nodeseek post 1147531  或  nodeseek post https://www.nodeseek.com/post-1147531-1", file=sys.stderr)
        return 1

    url_floor = extract_post_target_floor(args.target)
    raw_floor = getattr(args, "floor", None)
    target_floor: int | None = None
    if raw_floor is not None:
        cleaned_fl = str(raw_floor).strip().lstrip("#")
        if not cleaned_fl.isdigit():
            print(paint(f"错误: 无效的楼层号 '{raw_floor}'，请传入非负整数（如 0 或 88）。", Style.RED), file=sys.stderr)
            return 1
        target_floor = int(cleaned_fl)
    elif url_floor is not None:
        target_floor = url_floor

    go_last = bool(getattr(args, "last", False))
    only_op = bool(getattr(args, "only_op", False))

    if args.page is not None:
        page = max(1, int(args.page))
    elif target_floor is not None:
        page = floor_to_page(target_floor)
    else:
        page = url_page or 1

    if args.rss_only:
        summary = cached_summary
        if summary is None:
            try:
                for p in client.fetch_rss():
                    if p.post_id == post_id:
                        summary = p
                        break
            except NodeSeekError:
                pass
        if summary is None:
            print(paint(f"错误: RSS 中未找到帖子 #{post_id}（可能已不在最新 RSS 列表中）。", Style.YELLOW), file=sys.stderr)
            return 1
        detail = _post_detail_from_summary(summary)
        if args.json:
            out = detail.to_dict()
            if only_op:
                out["only_op"] = True
                out["floors"] = [fl for fl in out["floors"] if fl.get("is_op")]
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(
                render_post_detail(
                    detail,
                    show_comments=not args.no_comments,
                    only_op=only_op,
                    target_floor=target_floor,
                )
            )
        return 0

    fallback_note: str | None = None
    try:
        detail = client.fetch_post(post_id, page=page)
        first_page_lotteries = list(detail.lotteries)
        if go_last and detail.total_pages > detail.page:
            detail = client.fetch_post(post_id, page=detail.total_pages)
        elif target_floor is not None and detail.page > detail.total_pages:
            detail = client.fetch_post(post_id, page=detail.total_pages)
        if not detail.lotteries and first_page_lotteries:
            detail.lotteries = first_page_lotteries
        if detail.lotteries:
            my_uid = detail.current_user.member_id if detail.current_user is not None else None
            for lt in detail.lotteries:
                client.resolve_lottery_status(lt, my_uid=my_uid)
    except (CloudflareChallengeError, AuthRequiredError) as exc:
        summary = cached_summary
        if summary is None:
            try:
                for p in client.fetch_rss():
                    if p.post_id == post_id:
                        summary = p
                        break
            except NodeSeekError:
                pass
        if summary is not None:
            detail = _post_detail_from_summary(summary)
            fallback_note = (
                f"{exc} 当前仅展示 RSS 摘要；导入有效 Cookie 后可查看完整正文与回复。"
            )
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            print(paint(f"帖子链接: {cfg.base_url}/post-{post_id}-{page}", Style.BLUE), file=sys.stderr)
            return 3
    except NodeSeekError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        out = detail.to_dict()
        if only_op:
            out["only_op"] = True
            out["floors"] = [fl for fl in out["floors"] if fl.get("is_op")]
        if target_floor is not None:
            out["target_floor"] = target_floor
        if fallback_note:
            out["note"] = fallback_note
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    img_renderer = None
    proto_mode = "off" if getattr(args, "no_images", False) else (
        getattr(args, "image_protocol", None) or cfg.effective_image_protocol()
    )
    if detail.all_images() and proto_mode != "off":
        proto = detect_image_protocol(proto_mode)
        if proto == "none" and proto_mode == "auto":
            probed = probe_terminal_image_protocol()
            if probed:
                proto = probed
        if proto != "none":
            max_imgs = max(0, int(getattr(args, "max_images", 8)))
            shown_count = 0

            def _render_cli_image(img: PostImage, avail_cols: int) -> tuple[str | None, str | None]:
                nonlocal shown_count
                if max_imgs > 0 and shown_count >= max_imgs:
                    return None, f"已达单页内联图片上限 {max_imgs} 张，可用 --max-images 调整"
                shown_count += 1
                try:
                    fetched = fetch_image(img.url, cfg, timeout=args.timeout)
                    seq = encode_image_for_protocol(
                        fetched,
                        proto,
                        max_cols=min(76, avail_cols),
                        max_rows=22,
                        filename=img.label(),
                    )
                    return seq, None
                except ImageRenderError as exc:
                    return None, str(exc)

            img_renderer = _render_cli_image

    print(
        render_post_detail(
            detail,
            show_comments=not args.no_comments,
            only_op=only_op,
            target_floor=target_floor,
            fallback_note=fallback_note,
            image_renderer=img_renderer,
        )
    )
    return 0


def cmd_checkin(args: argparse.Namespace) -> int:
    if args.history:
        history = load_checkin_history()
        if args.json:
            print(json.dumps(history, ensure_ascii=False, indent=2))
            return 0
        if not history:
            print(paint("暂无本地签到记录。", Style.DIM))
            return 0
        print(paint("最近签到记录", Style.BOLD, Style.CYAN))
        print(paint("─" * 60, Style.GRAY))
        for row in history[:20]:
            ts = row.get("timestamp", "")
            status = row.get("status", "")
            gain = row.get("gain")
            msg = row.get("message", "")
            gain_str = f" +{gain}鸡腿" if gain is not None else ""
            color = Style.GREEN if status == "success" else (Style.CYAN if status == "already" else Style.RED)
            print(f"  {paint(ts, Style.DIM)}  {paint(f'[{status}]', color)}{gain_str}  {msg}")
        return 0

    cfg = load_config()
    random_mode = cfg.random_checkin
    if args.fixed:
        random_mode = False
    elif args.random:
        random_mode = True

    source = getattr(args, "source", "manual") or "manual"
    log_cat = "auto-checkin" if source == "auto" else "checkin"

    client = NodeSeekClient(cfg, timeout=args.timeout)
    try:
        result = client.checkin(random_mode=random_mode)
    except AuthRequiredError as exc:
        append_cli_log(log_cat, "unauthorized", str(exc))
        if source == "auto":
            append_checkin_history(
                {
                    "status": "unauthorized",
                    "gain": None,
                    "current": None,
                    "random_mode": random_mode,
                    "source": source,
                    "message": str(exc),
                }
            )
        if args.json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        append_cli_log(log_cat, "cloudflare", str(exc))
        if source == "auto":
            append_checkin_history(
                {
                    "status": "cloudflare",
                    "gain": None,
                    "current": None,
                    "random_mode": random_mode,
                    "source": source,
                    "message": str(exc),
                }
            )
        if args.json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        append_cli_log(log_cat, "error", str(exc))
        if source == "auto":
            append_checkin_history(
                {
                    "status": "error",
                    "gain": None,
                    "current": None,
                    "random_mode": random_mode,
                    "source": source,
                    "message": str(exc),
                }
            )
        if args.json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    append_checkin_history(
        {
            "status": result.status,
            "gain": result.gain,
            "current": result.current,
            "random_mode": result.random_mode,
            "source": source,
            "message": result.message,
        }
    )
    gain_note = f" +{result.gain}鸡腿" if result.gain is not None else ""
    cur_note = f" (当前 {result.current})" if result.current is not None else ""
    append_cli_log(log_cat, result.status, f"{result.message}{gain_note}{cur_note}".strip())

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(render_checkin_result(result))

    if result.status in ("success", "already"):
        return 0
    if result.status == "unauthorized":
        return 2
    return 1


def _print_auto_checkin_status(st: AutoCheckinStatus, *, cfg=None) -> None:
    if cfg is None:
        cfg = load_config()
    print(paint("NodeSeek 后台定时自动签到", Style.BOLD, Style.CYAN))
    print(paint("─" * 56, Style.GRAY))
    if not st.supported:
        print(f"  当前状态  : {paint('不可用', Style.RED)} ({st.message})")
        return
    state_txt = paint("● 已开启（后台定时运行中）", Style.GREEN, Style.BOLD) if st.is_on else paint("○ 未开启", Style.YELLOW)
    print(f"  当前状态  : {state_txt}")
    print(f"  定时计划  : {st.schedule_summary()}")
    print(f"  签到模式  : {st.mode_label(cfg)}")
    if st.is_on and st.next_run:
        rel = f" ({st.next_run_relative})" if st.next_run_relative else ""
        print(f"  下次执行  : {paint(st.next_run + ' 北京时间', Style.CYAN)}{rel}")
    if st.last_run or st.last_result:
        last_str = " ".join(p for p in (st.last_run, st.last_result) if p)
        print(f"  上次执行  : {last_str}")
    cookie_ok = bool(cfg.effective_cookie())
    cookie_txt = paint("已配置", Style.GREEN) if cookie_ok else paint("未配置（请先用 nodeseek config import-curl 或 /login 导入）", Style.YELLOW)
    print(f"  登录凭证  : {cookie_txt}")
    print(f"  本地日志  : {st.log_path} ({format_byte_size(st.total_log_bytes)} / {format_byte_size(st.max_log_bytes)})")
    print(f"  调度方式  : systemd timer ({st.scope})")


def cmd_auto_checkin(args: argparse.Namespace) -> int:
    action = getattr(args, "auto_action", None) or "status"
    cfg = load_config()

    if action == "status":
        st = get_auto_checkin_status(cfg)
        if getattr(args, "json", False):
            print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
            return 0 if st.supported else 1
        _print_auto_checkin_status(st, cfg=cfg)
        return 0 if st.supported else 1

    if action == "enable":
        mode: str | None = None
        if getattr(args, "fixed", False):
            mode = "fixed"
        elif getattr(args, "random", False):
            mode = "random"
        try:
            st = enable_auto_checkin(
                time_str=getattr(args, "time", None),
                random_delay_minutes=getattr(args, "delay", None),
                mode=mode,
                cfg=cfg,
            )
        except (AutoCheckinError, ValueError) as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        append_cli_log("auto-checkin", "enabled", f"已开启后台定时签到：{st.schedule_summary()}，模式：{st.mode_label(cfg)}")
        if getattr(args, "json", False):
            print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
            return 0
        print(paint("✓ 已开启后台定时自动签到！", Style.GREEN, Style.BOLD))
        _print_auto_checkin_status(st, cfg=cfg)
        return 0

    if action == "disable":
        try:
            st = disable_auto_checkin(cfg=cfg)
        except AutoCheckinError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        append_cli_log("auto-checkin", "disabled", "已关闭后台定时自动签到")
        if getattr(args, "json", False):
            print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
            return 0
        print(paint("✓ 已关闭并移除后台定时自动签到任务。", Style.GREEN))
        return 0

    if action == "logs":
        n = max(1, getattr(args, "lines", 20))
        logs = get_auto_checkin_logs(lines=n)
        total_b = get_total_log_bytes()
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "log_path": str(get_log_path()),
                        "total_log_bytes": total_b,
                        "max_log_bytes": MAX_TOTAL_LOG_BYTES,
                        "lines": logs,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(
            paint(
                f"本地签到日志（最近 {n} 条 · 总占用 {format_byte_size(total_b)} / {format_byte_size(MAX_TOTAL_LOG_BYTES)}）",
                Style.BOLD,
                Style.CYAN,
            )
        )
        print(paint("─" * 64, Style.GRAY))
        if not logs:
            print(paint("暂无本地日志记录。", Style.DIM))
            return 0
        for ln in logs:
            print(f"  {ln}")
        return 0

    if action == "run":
        try:
            ok, msg = run_auto_checkin_now()
        except AutoCheckinError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        if ok:
            print(paint(f"✓ {msg}", Style.GREEN))
            recent = get_auto_checkin_logs(lines=3)
            if recent:
                print(paint(f"  最新日志: {recent[-1]}", Style.DIM))
            return 0
        print(paint(f"✗ {msg}", Style.RED), file=sys.stderr)
        return 1

    print(paint(f"未知子命令: {action}", Style.RED), file=sys.stderr)
    return 1


def cmd_update(args: argparse.Namespace) -> int:
    cfg = load_config()
    check_only = bool(getattr(args, "check", False))
    force = bool(getattr(args, "force", False))
    as_json = bool(getattr(args, "json", False))

    if check_only:
        try:
            info = check_for_updates(cfg=cfg, use_cache=False, timeout=args.timeout)
        except UpdateError as exc:
            if as_json:
                print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"检查更新失败: {exc}", Style.RED), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(info.to_dict(), ensure_ascii=False, indent=2))
            return 0
        print(paint("NodeSeek CLI 版本更新检查", Style.BOLD, Style.CYAN))
        print(paint("─" * 52, Style.GRAY))
        print(f"  当前版本  : {info.current_label()}")
        print(f"  最新版本  : {info.latest_label()}")
        if info.latest_commit_message:
            print(f"  最新提交  : {info.latest_commit_message}")
        print(f"  安装目录  : {info.install_dir} ({info.install_method})")
        if info.has_update:
            print(paint(f"  状态      : ▲ 发现新版本，{info.upgrade_hint()}", Style.YELLOW, Style.BOLD))
        else:
            print(paint("  状态      : ✓ 当前已是最新版本", Style.GREEN))
        return 0

    try:
        updated, msg, info = perform_update(cfg=cfg, force=force, timeout=max(20, args.timeout))
    except UpdateError as exc:
        if as_json:
            print(json.dumps({"ok": False, "updated": False, "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"更新失败: {exc}", Style.RED), file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps({"ok": True, "updated": updated, "message": msg, **info.to_dict()}, ensure_ascii=False, indent=2))
        return 0

    if updated:
        print(paint(f"✓ {msg}", Style.GREEN, Style.BOLD))
        if info.latest_commit_message:
            print(f"  最新提交: {info.latest_commit_message}")
    else:
        print(paint(f"✓ {msg}", Style.GREEN))
    return 0


def cmd_categories(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    counts: dict[str, int] = {}
    try:
        posts = client.fetch_rss()
        counts = dict(Counter(p.category.lower() for p in posts if p.category))
    except NodeSeekError:
        pass

    if args.json:
        data = {
            slug: {"label": CATEGORY_LABELS.get(slug, slug), "rss_count": counts.get(slug, 0)}
            for slug in list(CATEGORY_LABELS.keys()) + [k for k in counts if k not in CATEGORY_LABELS]
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(render_categories(counts, CATEGORY_LABELS))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    interval = max(15, args.interval)
    seen_ids: set[int] = set()

    print(
        paint(
            f"开始监听 NodeSeek 新帖（每 {interval} 秒刷新一次，按 Ctrl+C 退出）",
            Style.CYAN,
            Style.BOLD,
        )
    )
    if args.category or args.keyword or args.author:
        print(
            paint(
                f"过滤条件: 分类={args.category or '全部'}  关键词={args.keyword or '无'}  作者={args.author or '全部'}",
                Style.DIM,
            )
        )

    first_round = True
    try:
        while True:
            try:
                posts = client.fetch_rss()
                filtered = _filter_posts(
                    posts,
                    category=args.category or "",
                    keyword=args.keyword or "",
                    author=args.author or "",
                )
                if first_round:
                    for p in posts:
                        seen_ids.add(p.post_id)
                    initial = filtered[: args.initial]
                    if initial:
                        print(render_post_list(initial, header=f"当前最新匹配（展示前 {len(initial)} 篇）"))
                    first_round = False
                else:
                    new_posts = [p for p in filtered if p.post_id not in seen_ids]
                    for p in posts:
                        seen_ids.add(p.post_id)
                    for p in reversed(new_posts):
                        cat = paint(f"[{category_short(p.category)}]", Style.YELLOW)
                        print(
                            f"{paint(p.pub_date or 'NEW', Style.DIM)} {cat} "
                            f"{paint(p.title, Style.BOLD)} "
                            f"{paint(f'by {p.author}', Style.GREEN)} "
                            f"{paint(p.link, Style.BLUE)}"
                        )
            except NodeSeekError as exc:
                print(paint(f"[警告] 拉取失败: {exc}", Style.YELLOW), file=sys.stderr)

            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监听。")
        return 0


def cmd_browse(args: argparse.Namespace) -> int:
    from nodeseek_cli.tui import NodeSeekTUI

    tui_app = NodeSeekTUI(
        initial_category=getattr(args, "category", None) or "",
        initial_keyword=getattr(args, "keyword", None) or "",
        theme_override=getattr(args, "theme", None) or "",
        sort_override=getattr(args, "sort", None) or "",
        timeout=args.timeout,
    )
    return tui_app.run()


def cmd_comment(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)

    post_id, _, _ = _resolve_target(args.target)
    if post_id is None:
        print(paint(f"错误: 无法识别帖子编号或链接 '{args.target}'。", Style.RED), file=sys.stderr)
        return 1

    content = " ".join(args.content).strip()
    if not content:
        print(paint("错误: 评论内容不能为空。", Style.RED), file=sys.stderr)
        return 1

    if args.floor is not None:
        floor_tag = f"#{args.floor}"
        if args.at:
            content = f"@{args.at.lstrip('@')} {floor_tag} {content}"
        else:
            # Try to look up author of that floor automatically
            try:
                detail = client.fetch_post(post_id, page=1)
                found = next((f for f in detail.floors if f.floor == floor_tag), None)
                if found and found.author and found.author != "未知用户":
                    content = f"@{found.author} {floor_tag} {content}"
                else:
                    content = f"{floor_tag} {content}"
            except NodeSeekError:
                content = f"{floor_tag} {content}"

    try:
        res = client.post_comment(post_id, content)
    except AuthRequiredError as exc:
        if args.json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if args.json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if args.json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    elif res.status == "success":
        loc = f"{cfg.base_url}{res.redirect}{res.redirect_hash}" if res.redirect else f"{cfg.base_url}/post-{post_id}-1"
        print(paint("✓ 评论发布成功！", Style.GREEN, Style.BOLD))
        print(f"  链接: {paint(loc, Style.BLUE)}")
    elif res.status == "unauthorized":
        print(paint(f"✗ 评论失败: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
    else:
        print(paint(f"✗ 评论失败（HTTP {res.http_status}）: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)

    if res.status == "success":
        return 0
    if res.status == "unauthorized":
        return 2
    return 1


def _launch_external_editor(initial_text: str = "") -> str | None:
    """Open $VISUAL / $EDITOR / nano / vi on a temporary Markdown file and return edited text."""
    editor_cmd = (
        os.environ.get("VISUAL", "").strip()
        or os.environ.get("EDITOR", "").strip()
    )
    if editor_cmd:
        cmd_parts = shlex.split(editor_cmd)
    else:
        for candidate in ("nano", "vim", "vi"):
            found = shutil.which(candidate)
            if found:
                cmd_parts = [found]
                break
        else:
            return None

    fd, tmp_path = tempfile.mkstemp(prefix="nodeseek-post-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(initial_text)
        proc = subprocess.run(cmd_parts + [tmp_path], check=False)
        if proc.returncode != 0:
            return None
        return Path(tmp_path).read_text(encoding="utf-8")
    except OSError:
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def cmd_new(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    as_json = bool(getattr(args, "json", False))
    valid_cats = {k for k, _ in POSTABLE_CATEGORIES}
    cat_choices_text = " / ".join(f"{k}({cn})" for k, cn in POSTABLE_CATEGORIES)

    # 1. Resolve category
    raw_cat = (getattr(args, "category", None) or "").strip()
    if not raw_cat:
        if sys.stdin.isatty() and not as_json:
            print(paint(f"可选板块: {cat_choices_text}", Style.DIM))
            try:
                raw_cat = input("请输入发帖板块（如 daily / tech / trade）: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消。")
                return 1
        if not raw_cat:
            print(paint(f"错误: 请使用 -c/--category 指定发帖板块（可选: {', '.join(k for k, _ in POSTABLE_CATEGORIES)}）。", Style.RED), file=sys.stderr)
            return 1
    cat_slug = normalize_category(raw_cat)
    if cat_slug not in valid_cats:
        print(paint(f"错误: 不支持的板块 '{raw_cat}'，可选: {cat_choices_text}", Style.RED), file=sys.stderr)
        return 1

    # 2. Resolve visibility rank
    raw_rank = getattr(args, "rank", None)
    rank = 0
    if raw_rank is not None:
        parsed_rank = normalize_post_rank(raw_rank)
        if parsed_rank is None:
            print(paint(f"错误: 不支持的权限等级 '{raw_rank}'，可选: 0(公开) / 1~6(Lv1~Lv6) / 255(私有)。", Style.RED), file=sys.stderr)
            return 1
        rank = parsed_rank

    # 3. Resolve title
    title = (getattr(args, "title", None) or "").strip()
    if not title and sys.stdin.isatty() and not as_json:
        try:
            title = input("帖子标题: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return 1
    if not title:
        print(paint("错误: 帖子标题不能为空，请使用 -t/--title 指定标题。", Style.RED), file=sys.stderr)
        return 1

    # 4. Resolve content (priority: -f file > --editor > positional args > piped stdin > interactive)
    content = ""
    file_arg = getattr(args, "file", None)
    use_editor = bool(getattr(args, "editor", False))
    pos_content = " ".join(getattr(args, "content", None) or []).strip()

    if file_arg:
        if file_arg == "-":
            content = sys.stdin.read()
        else:
            try:
                content = Path(file_arg).read_text(encoding="utf-8")
            except OSError as exc:
                print(paint(f"错误: 读取正文文件失败: {exc}", Style.RED), file=sys.stderr)
                return 1
    elif use_editor:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(paint("错误: --editor 需要在交互终端中使用。", Style.RED), file=sys.stderr)
            return 1
        template = pos_content or ""
        edited = _launch_external_editor(template)
        if edited is None:
            print(paint("错误: 未找到可用编辑器（请设置 $EDITOR）或已取消编辑。", Style.RED), file=sys.stderr)
            return 1
        content = edited
    elif pos_content:
        content = pos_content
    elif not sys.stdin.isatty():
        content = sys.stdin.read()
    elif not as_json:
        print(paint("请输入帖子正文（支持 Markdown，输入完成后按 Ctrl+D 提交，Ctrl+C 取消）：", Style.DIM))
        try:
            content = sys.stdin.read()
        except KeyboardInterrupt:
            print("\n已取消。")
            return 1

    content = content.strip()
    if not content:
        print(paint("错误: 帖子正文不能为空。", Style.RED), file=sys.stderr)
        return 1

    # 5. Inside category costs 5 drumsticks — confirm unless --yes
    if cat_slug == "inside" and not getattr(args, "yes", False):
        if sys.stdin.isatty() and not as_json:
            try:
                ans = input(paint("注意: 发「内版」帖子将扣除 5 鸡腿手续费，是否继续？[y/N]: ", Style.YELLOW)).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消。")
                return 1
            if ans not in ("y", "yes"):
                print("已取消发帖。")
                return 0
        else:
            print(paint("错误: 发「内版」帖子需扣除 5 鸡腿手续费，非交互模式下请添加 --yes 确认。", Style.YELLOW), file=sys.stderr)
            return 1

    try:
        res = client.create_post(title=title, content=content, category=cat_slug, rank=rank)
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if as_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    elif res.status == "success":
        loc = f"{cfg.base_url}{res.redirect}{res.redirect_hash}" if res.redirect else (
            f"{cfg.base_url}/post-{res.post_id}-1" if res.post_id else cfg.base_url
        )
        print(paint("✓ 帖子发布成功！", Style.GREEN, Style.BOLD))
        print(f"  板块: [{category_short(cat_slug)}]  权限: {post_rank_label(rank)}")
        print(f"  标题: {title}")
        print(f"  链接: {paint(loc, Style.BLUE)}")
    elif res.status == "unauthorized":
        print(paint(f"✗ 发帖失败: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
    else:
        print(paint(f"✗ 发帖失败（HTTP {res.http_status}）: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)

    if res.status == "success":
        return 0
    if res.status == "unauthorized":
        return 2
    return 1


def _read_edit_content(
    args: argparse.Namespace,
    *,
    initial_text: str = "",
    allow_keep_original: bool = False,
    label: str = "正文",
) -> tuple[str | None, str | None]:
    """Resolve edited content from --file / --editor / positional / stdin. Returns (content, err_msg)."""
    file_arg = getattr(args, "file", None)
    use_editor = bool(getattr(args, "editor", False))
    pos_content = " ".join(getattr(args, "content", None) or []).strip()

    if file_arg:
        if file_arg == "-":
            return sys.stdin.read().strip(), None
        try:
            return Path(file_arg).read_text(encoding="utf-8").strip(), None
        except OSError as exc:
            return None, f"读取{label}文件失败: {exc}"
    if use_editor:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None, "--editor 需要在交互终端中使用。"
        edited = _launch_external_editor(pos_content or initial_text)
        if edited is None:
            return None, "未找到可用编辑器（请设置 $EDITOR）或已取消编辑。"
        return edited.strip(), None
    if pos_content:
        return pos_content, None
    if not sys.stdin.isatty():
        return sys.stdin.read().strip(), None
    if allow_keep_original and initial_text:
        return initial_text.strip(), None
    if sys.stdin.isatty() and sys.stdout.isatty():
        edited = _launch_external_editor(initial_text)
        if edited is None:
            return None, "未找到可用编辑器（请设置 $EDITOR）或已取消编辑。"
        return edited.strip(), None
    return None, f"{label}不能为空。"


def cmd_edit(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    as_json = bool(getattr(args, "json", False))

    post_id, parsed_page, _ = _resolve_target(args.target)
    if post_id is None:
        print(paint(f"错误: 无法识别帖子编号或链接 '{args.target}'。", Style.RED), file=sys.stderr)
        return 1

    raw_floor = getattr(args, "floor", None)
    raw_cid = getattr(args, "comment_id", None)
    is_comment_edit = (raw_cid is not None) or (raw_floor is not None and int(raw_floor) > 0)

    if is_comment_edit:
        target_floor_num = int(raw_floor) if raw_floor is not None else None
        page_num = floor_to_page(target_floor_num) if target_floor_num is not None else max(1, parsed_page or 1)
        comment_id: int | None = int(raw_cid) if raw_cid is not None else None
        initial_md = ""

        if comment_id is None or getattr(args, "editor", False) or (
            not getattr(args, "file", None)
            and not (getattr(args, "content", None) or [])
            and sys.stdin.isatty()
        ):
            try:
                detail = client.fetch_post(post_id, page=page_num)
            except AuthRequiredError as exc:
                if as_json:
                    print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
                else:
                    print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
                return 2
            except CloudflareChallengeError as exc:
                if as_json:
                    print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
                else:
                    print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
                return 3
            except NodeSeekError as exc:
                if as_json:
                    print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
                else:
                    print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
                return 1

            found_floor: PostFloor | None = None
            if comment_id is not None:
                found_floor = next((f for f in detail.floors if f.comment_id == comment_id), None)
            elif target_floor_num is not None:
                tag = f"#{target_floor_num}"
                found_floor = next((f for f in detail.floors if f.floor == tag), None)

            if found_floor is None and comment_id is None:
                print(
                    paint(f"错误: 在帖子 #{post_id} 第 {page_num} 页未找到 #{target_floor_num} 楼。", Style.RED),
                    file=sys.stderr,
                )
                return 1
            if found_floor is not None:
                if comment_id is None:
                    comment_id = found_floor.comment_id
                initial_md = found_floor.editable_markdown()

        if comment_id is None:
            print(
                paint(f"错误: 无法获取 #{target_floor_num} 楼的 commentId，请确认已登录且该楼层存在。", Style.RED),
                file=sys.stderr,
            )
            return 1

        new_content, err_msg = _read_edit_content(args, initial_text=initial_md, label="评论内容")
        if err_msg or not new_content:
            print(paint(f"错误: {err_msg or '评论内容不能为空。'}", Style.RED), file=sys.stderr)
            return 1

        try:
            res = client.edit_comment(comment_id=comment_id, content=new_content, post_id=post_id, page=page_num)
        except AuthRequiredError as exc:
            if as_json:
                print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            if as_json:
                print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            if as_json:
                print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        elif res.status == "success":
            anchor = f"#{target_floor_num}" if target_floor_num else ""
            loc = f"{cfg.base_url}/post-{post_id}-{page_num}{anchor}"
            print(paint("✓ 评论修改成功！", Style.GREEN, Style.BOLD))
            print(f"  链接: {paint(loc, Style.BLUE)}")
        elif res.status == "unauthorized":
            print(paint(f"✗ 修改失败: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
        else:
            print(paint(f"✗ 修改失败（HTTP {res.http_status}）: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
        return 0 if res.status == "success" else (2 if res.status == "unauthorized" else 1)

    # Editing post (#0)
    try:
        detail = client.fetch_post(post_id, page=1)
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if as_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    op_floor = detail.floors[0] if detail.floors else None
    orig_title = detail.title
    orig_rank = detail.rank
    orig_md = op_floor.editable_markdown() if op_floor is not None else ""

    title_arg = getattr(args, "title", None)
    rank_arg = getattr(args, "rank", None)
    new_title = title_arg.strip() if isinstance(title_arg, str) and title_arg.strip() else orig_title
    if rank_arg is not None:
        parsed_rank = normalize_post_rank(rank_arg)
        if parsed_rank is None:
            print(paint(f"错误: 不支持的权限等级 '{rank_arg}'，可选: 0(公开) / 1~6(Lv1~Lv6) / 255(私有)。", Style.RED), file=sys.stderr)
            return 1
        new_rank = parsed_rank
    else:
        new_rank = orig_rank

    meta_changed = (title_arg is not None) or (rank_arg is not None)
    new_content, err_msg = _read_edit_content(
        args,
        initial_text=orig_md,
        allow_keep_original=meta_changed,
        label="帖子正文",
    )
    if err_msg or not new_content:
        print(paint(f"错误: {err_msg or '帖子正文不能为空。'}", Style.RED), file=sys.stderr)
        return 1

    # Public -> Private (rank 255) costs 10 drumsticks on NodeSeek
    if new_rank == 255 and orig_rank != 255 and not getattr(args, "yes", False):
        if sys.stdin.isatty() and not as_json:
            try:
                ans = input(
                    paint("注意: 公开帖子设为「私有」将扣除 10 鸡腿手续费，是否继续？[y/N]: ", Style.YELLOW)
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消。")
                return 1
            if ans not in ("y", "yes"):
                print("已取消编辑。")
                return 0
        else:
            print(
                paint("错误: 公开帖子设为私有需扣除 10 鸡腿手续费，非交互模式下请添加 --yes 确认。", Style.YELLOW),
                file=sys.stderr,
            )
            return 1

    try:
        res = client.edit_post(post_id=post_id, title=new_title, content=new_content, rank=new_rank)
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if as_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    elif res.status == "success":
        loc = f"{cfg.base_url}/post-{post_id}-1"
        print(paint("✓ 帖子修改成功！", Style.GREEN, Style.BOLD))
        print(f"  标题: {new_title}")
        print(f"  权限: {post_rank_label(new_rank)}")
        print(f"  链接: {paint(loc, Style.BLUE)}")
    elif res.status == "unauthorized":
        print(paint(f"✗ 修改失败: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
    else:
        print(paint(f"✗ 修改失败（HTTP {res.http_status}）: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
    return 0 if res.status == "success" else (2 if res.status == "unauthorized" else 1)


def cmd_like(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    as_json = bool(getattr(args, "json", False))
    check_quota_only = bool(getattr(args, "quota", False))
    raw_target = getattr(args, "target", None)
    raw_cid = getattr(args, "comment_id", None)

    if check_quota_only and not raw_target and raw_cid is None:
        try:
            quota = client.fetch_free_like_quota()
        except AuthRequiredError as exc:
            if as_json:
                print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            if as_json:
                print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            if as_json:
                print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            print(json.dumps({"status": "ok", "quota": quota.to_dict()}, ensure_ascii=False, indent=2))
        else:
            if quota.is_free:
                print(
                    paint(
                        f"🍗 今日免费投喂鸡腿额度: 剩余 {quota.remaining} / {quota.max_free_like} 次（已用 {quota.free_like_used} 次）",
                        Style.GREEN,
                        Style.BOLD,
                    )
                )
            else:
                print(
                    paint(
                        f"🍗 今日免费投喂鸡腿额度已用完（{quota.free_like_used} / {quota.max_free_like}），后续投喂每次消耗 1 个鸡腿。",
                        Style.YELLOW,
                        Style.BOLD,
                    )
                )
        return 0

    if not raw_target and raw_cid is None:
        print(
            paint("错误: 请指定要投喂鸡腿的帖子编号/ID/链接（或使用 --comment-id / --quota）。", Style.RED),
            file=sys.stderr,
        )
        return 1

    post_id: int | None = None
    parsed_page: int | None = None
    anchor_floor: int | None = None
    if raw_target:
        m_anchor = re.search(r"#(\d+)\s*$", raw_target.strip())
        if m_anchor and ("post-" in raw_target or "http" in raw_target):
            anchor_floor = int(m_anchor.group(1))
        post_id, parsed_page, _ = _resolve_target(raw_target)
        if post_id is None and raw_cid is None:
            print(paint(f"错误: 无法识别帖子编号或链接 '{raw_target}'。", Style.RED), file=sys.stderr)
            return 1

    raw_floor = getattr(args, "floor", None)
    if raw_floor is not None:
        target_floor_num = max(0, int(raw_floor))
    elif anchor_floor is not None:
        target_floor_num = max(0, anchor_floor)
    else:
        target_floor_num = 0

    page_num = (
        floor_to_page(target_floor_num)
        if target_floor_num > 0
        else max(1, parsed_page or 1)
    )
    comment_id: int | None = int(raw_cid) if raw_cid is not None else None
    target_author = ""
    target_floor_label = f"#{target_floor_num}"

    if comment_id is None:
        if post_id is None:
            print(paint("错误: 无法确定目标帖子 ID。", Style.RED), file=sys.stderr)
            return 1
        try:
            detail = client.fetch_post(post_id, page=page_num)
        except AuthRequiredError as exc:
            if as_json:
                print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            if as_json:
                print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            if as_json:
                print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        found_floor = next((f for f in detail.floors if f.floor == target_floor_label), None)
        if found_floor is None and target_floor_num == 0 and detail.floors and page_num == 1:
            found_floor = detail.floors[0]
        if found_floor is None:
            msg = f"在帖子 #{post_id} 第 {page_num} 页未找到 {target_floor_label} 楼。"
            if as_json:
                print(json.dumps({"status": "error", "message": msg}, ensure_ascii=False))
            else:
                print(paint(f"错误: {msg}", Style.RED), file=sys.stderr)
            return 1

        target_author = found_floor.author
        target_floor_label = found_floor.floor
        if found_floor.is_me:
            msg = f"不能给自己发表的 {target_floor_label} 楼投喂鸡腿。"
            if as_json:
                print(json.dumps({"status": "error", "message": msg}, ensure_ascii=False))
            else:
                print(paint(f"提示: {msg}", Style.YELLOW), file=sys.stderr)
            return 1
        if found_floor.liked:
            msg = f"已经给帖子 #{post_id} 的 {target_floor_label} 楼（{target_author}）投喂过鸡腿了。"
            if as_json:
                print(
                    json.dumps(
                        {
                            "status": "already",
                            "message": msg,
                            "post_id": post_id,
                            "comment_id": found_floor.comment_id,
                            "current": found_floor.like_count,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(paint(f"• {msg}", Style.YELLOW))
            return 0
        comment_id = found_floor.comment_id
        if comment_id is None:
            msg = f"无法获取帖子 #{post_id} {target_floor_label} 楼的 commentId，请确认已登录且页面完整。"
            if as_json:
                print(json.dumps({"status": "error", "message": msg}, ensure_ascii=False))
            else:
                print(paint(f"错误: {msg}", Style.RED), file=sys.stderr)
            return 1

    quota = None
    try:
        quota = client.fetch_free_like_quota(post_id=post_id)
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError:
        quota = None

    was_free: bool | None = quota.is_free if quota is not None else None
    if was_free is not True and not getattr(args, "yes", False):
        if quota is not None:
            prompt_msg = (
                f"注意: 今日免费投喂额度已用完（{quota.free_like_used}/{quota.max_free_like}），"
                f"本次投喂将消耗 1 个鸡腿，是否继续？[y/N]: "
            )
            non_tty_msg = (
                f"今日免费投喂额度已用完（{quota.free_like_used}/{quota.max_free_like}），"
                "本次投喂将消耗 1 个鸡腿；非交互模式下请添加 -y/--yes 确认。"
            )
        else:
            prompt_msg = "注意: 无法确认今日免费投喂额度，本次投喂可能消耗 1 个鸡腿，是否继续？[y/N]: "
            non_tty_msg = "无法确认今日免费投喂额度，本次投喂可能消耗 1 个鸡腿；非交互模式下请添加 -y/--yes 确认。"

        if sys.stdin.isatty() and not as_json:
            try:
                ans = input(paint(prompt_msg, Style.YELLOW)).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消。")
                return 1
            if ans not in ("y", "yes"):
                print("已取消投喂。")
                return 0
        else:
            if as_json:
                print(
                    json.dumps(
                        {
                            "status": "confirm_required",
                            "message": non_tty_msg,
                            "quota": quota.to_dict() if quota else None,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(paint(f"错误: {non_tty_msg}", Style.YELLOW), file=sys.stderr)
            return 1

    try:
        res = client.give_drumstick(
            comment_id=comment_id,
            post_id=post_id,
            page=page_num,
            was_free=was_free,
        )
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if as_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if as_json:
        out = res.to_dict()
        if quota is not None:
            out["quota_before"] = quota.to_dict()
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif res.status == "success":
        cost_note = (
            f"本次免费，今日剩余 {max(0, quota.remaining - 1)}/{quota.max_free_like} 次"
            if (quota is not None and quota.is_free)
            else "消耗 1 鸡腿"
        )
        who = f"（{target_author}）" if target_author else ""
        print(paint(f"✓ 投喂鸡腿成功！({cost_note})", Style.GREEN, Style.BOLD))
        details: list[str] = []
        if post_id is not None:
            details.append(f"目标: #{post_id} {target_floor_label}{who}")
        else:
            details.append(f"commentId: {comment_id}")
        if res.current is not None:
            details.append(f"该楼鸡腿: 🍗 {res.current}")
        if res.coin is not None:
            details.append(f"我的鸡腿余额: {res.coin}")
        if details:
            print("  " + " · ".join(details))
        if post_id is not None:
            anchor = f"#{target_floor_num}" if target_floor_num > 0 else ""
            loc = f"{cfg.base_url}/post-{post_id}-{page_num}{anchor}"
            print(f"  链接: {paint(loc, Style.BLUE)}")
    elif res.status == "already":
        print(paint(f"• {res.message}", Style.YELLOW, Style.BOLD))
    elif res.status == "unauthorized":
        print(paint(f"✗ 投喂失败: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)
    else:
        print(paint(f"✗ 投喂失败（HTTP {res.http_status}）: {res.message}", Style.RED, Style.BOLD), file=sys.stderr)

    if res.status in ("success", "already"):
        return 0
    return 2 if res.status == "unauthorized" else 1


def cmd_user(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    as_json = bool(getattr(args, "json", False))
    target = str(getattr(args, "target", "") or "").strip()
    tab = str(getattr(args, "tab", "posts") or "posts").strip().lower()
    if tab in ("comment", "comments", "reply", "c"):
        tab = "comments"
    else:
        tab = "posts"
    page = max(1, int(getattr(args, "page", 1) or 1))

    list_notice = ""
    auth_required_for_list = False
    try:
        if target.lower() in ("me", "self", "my", "我", "自己"):
            uid = _resolve_my_uid(client)
            if uid is None:
                print(paint("错误: 无法识别当前登录账号，请先配置 Cookie（nodeseek config import-curl）。", Style.RED), file=sys.stderr)
                return 2
        else:
            uid = client.resolve_user_uid(target)
        if uid is None:
            print(paint(f"错误: 未找到用户 '{target}'（可传入 UID 或准确用户名）。", Style.RED), file=sys.stderr)
            return 1
        profile = client.fetch_user_info(uid, include_readme=True)
        discussions = None
        comments = None
        total_cnt = None
        cur_len = 0
        try:
            if tab == "comments":
                comments = client.fetch_user_comments(uid, page=page)
                total_cnt = profile.n_comment if (profile and profile.n_comment is not None) else None
                cur_len = len(comments)
            else:
                discussions = client.fetch_user_discussions(uid, page=page)
                total_cnt = profile.n_post if (profile and profile.n_post is not None) else None
                cur_len = len(discussions)
        except AuthRequiredError as list_auth_exc:
            if profile is None:
                raise
            auth_required_for_list = True
            list_notice = f"🔒 {list_auth_exc}（可用 nodeseek config import-curl 导入 Cookie）"
    except AuthRequiredError as exc:
        if as_json:
            print(json.dumps({"status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 2
    except CloudflareChallengeError as exc:
        if as_json:
            print(json.dumps({"status": "cloudflare_challenge", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
        return 3
    except NodeSeekError as exc:
        if as_json:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if auth_required_for_list:
        total_pages = 1
    elif total_cnt is not None and total_cnt > 0:
        total_pages = max(page, (total_cnt + 14) // 15)
    else:
        total_pages = max(1, page + (1 if cur_len >= 15 else 0))

    if as_json:
        payload = {
            "uid": uid,
            "tab": tab,
            "page": page,
            "total_pages": total_pages,
            "profile": profile.to_dict() if profile else None,
            "discussions": [d.to_dict() for d in (discussions or [])],
            "comments": [c.to_dict() for c in (comments or [])],
        }
        if auth_required_for_list:
            payload["auth_required"] = True
            payload["list_message"] = list_notice
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            render_user_space(
                profile,
                uid=uid,
                tab=tab,
                page=page,
                total_pages=total_pages,
                discussions=discussions,
                comments=comments,
                list_notice=list_notice,
                base_url=cfg.base_url,
            )
        )
    return 0


def _send_desktop_alert(title: str, body: str) -> None:
    """Best-effort OS desktop notification (Linux notify-send / macOS osascript)."""
    try:
        if shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", "-a", "NodeSeek CLI", title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        elif sys.platform == "darwin" and shutil.which("osascript"):
            safe_t = title.replace('"', '\\"')
            safe_b = body.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe_b}" with title "{safe_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
    except Exception:
        pass


def _resolve_my_uid(client: NodeSeekClient) -> int | None:
    cache = load_list_cache()
    sample_id = int(cache[0]["post_id"]) if cache and cache[0].get("post_id") else None
    try:
        st = client.fetch_login_status(sample_post_id=sample_id)
        if st.logged_in and st.user and st.user.member_id:
            return st.user.member_id
    except NodeSeekError:
        pass
    return None


def _unread_sources(counts: UnreadCounts) -> tuple[bool, bool, bool]:
    # Legacy responses report only a total. Check all categories if it is incomplete.
    unknown = counts.total > counts.at_me + counts.reply + counts.message
    return counts.at_me > 0 or unknown, counts.reply > 0 or unknown, counts.message > 0 or unknown


def cmd_notify(args: argparse.Namespace) -> int:
    action = getattr(args, "notify_action", None) or "list"
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)

    if action == "list":
        kind = (getattr(args, "type", None) or "all").lower()
        unread_only = bool(getattr(args, "unread", False))
        limit = int(getattr(args, "limit", 15))
        as_json = bool(getattr(args, "json", False))
        try:
            counts = client.fetch_unread_counts()
            need_at, need_reply, need_msg = _unread_sources(counts) if unread_only else (True, True, True)
            at_me = replies = convs = None
            if kind in ("all", "at", "at_me"):
                at_me = client.fetch_at_me_notifications() if need_at else []
            if kind in ("all", "reply"):
                replies = client.fetch_reply_notifications() if need_reply else []
            if kind in ("all", "message", "msg"):
                convs = client.fetch_message_conversations(my_uid=_resolve_my_uid(client)) if need_msg else []
        except AuthRequiredError as exc:
            if as_json:
                print(json.dumps({"ok": False, "status": "unauthorized", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            if as_json:
                print(json.dumps({"ok": False, "status": "cloudflare", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            if as_json:
                print(json.dumps({"ok": False, "status": "error", "message": str(exc)}, ensure_ascii=False))
            else:
                print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            payload: dict[str, object] = {"unread": counts.to_dict()}
            if at_me is not None:
                items = [x for x in at_me if not x.viewed] if unread_only else at_me
                payload["at_me"] = [x.to_dict() for x in (items[:limit] if limit > 0 else items)]
            if replies is not None:
                items = [x for x in replies if not x.viewed] if unread_only else replies
                payload["reply"] = [x.to_dict() for x in (items[:limit] if limit > 0 else items)]
            if convs is not None:
                items_c = [x for x in convs if not x.viewed] if unread_only else convs
                payload["message"] = [x.to_dict() for x in (items_c[:limit] if limit > 0 else items_c)]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        print(
            render_notifications_overview(
                counts,
                at_me=at_me,
                replies=replies,
                conversations=convs,
                unread_only=unread_only,
                limit=limit,
                base_url=cfg.base_url,
            )
        )
        return 0

    if action == "talk":
        peer_uid = int(args.uid)
        limit = int(getattr(args, "limit", 30))
        no_mark = bool(getattr(args, "no_mark_read", False))
        as_json = bool(getattr(args, "json", False))
        try:
            my_uid = _resolve_my_uid(client)
            thread = client.fetch_message_thread(peer_uid)
            if not no_mark and my_uid:
                unread_ids = [m.id for m in thread.messages if (not m.viewed and m.receiver_id == my_uid)]
                if unread_ids:
                    try:
                        client.mark_notifications_read("message", ids=unread_ids)
                    except NodeSeekError:
                        pass
        except AuthRequiredError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            print(json.dumps(thread.to_dict(), ensure_ascii=False, indent=2))
            return 0
        print(render_message_thread(thread, my_uid=my_uid, limit=limit))
        return 0

    if action == "send":
        peer_uid = int(args.uid)
        content = " ".join(args.content).strip()
        markdown = not bool(getattr(args, "plain", False))
        as_json = bool(getattr(args, "json", False))
        try:
            ok, msg = client.send_private_message(peer_uid, content, markdown=markdown)
        except AuthRequiredError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            print(json.dumps({"ok": ok, "receiver_uid": peer_uid, "message": msg}, ensure_ascii=False, indent=2))
            return 0
        print(paint(f"✓ 私信已发送给 UID:{peer_uid}（{msg}）", Style.GREEN, Style.BOLD))
        return 0

    if action == "read":
        target = (getattr(args, "target", None) or "all").lower()
        specific_id = getattr(args, "id", None)
        as_json = bool(getattr(args, "json", False))
        kind_map = {
            "all": "all",
            "at": "at_me",
            "at_me": "at_me",
            "reply": "reply",
            "message": "message",
            "msg": "message",
        }
        kind = kind_map.get(target)
        if not kind:
            print(paint(f"错误: 不支持的通知类型 '{target}'，可选: all / at / reply / message。", Style.RED), file=sys.stderr)
            return 1
        try:
            if specific_id is not None:
                if kind == "all":
                    print(paint("错误: 指定 --id 时请同时指定具体类型（at / reply / message）。", Style.RED), file=sys.stderr)
                    return 1
                client.mark_notifications_read(kind, ids=[int(specific_id)])
                label = f"已将 {kind} 通知 #{specific_id} 标记为已读"
            else:
                client.mark_notifications_read(kind, mark_all=True)
                label_map = {"all": "全部通知", "at_me": "@我 通知", "reply": "主题回复通知", "message": "私信通知"}
                label = f"已将{label_map[kind]}全部标记为已读"
        except AuthRequiredError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 2
        except CloudflareChallengeError as exc:
            print(paint(f"错误: {exc}", Style.YELLOW), file=sys.stderr)
            return 3
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1

        if as_json:
            print(json.dumps({"ok": True, "target": kind, "id": specific_id, "message": label}, ensure_ascii=False))
            return 0
        print(paint(f"✓ {label}", Style.GREEN, Style.BOLD))
        return 0

    if action == "watch":
        interval = max(15, int(getattr(args, "interval", 60)))
        bell_flag = getattr(args, "bell", None)
        use_bell = cfg.effective_notify_bell() if bell_flag is None else bool(bell_flag)
        use_desktop = bool(getattr(args, "desktop", False))

        print(
            paint(
                f"🔔 开始监听 NodeSeek 通知提醒（每 {interval} 秒检测一次，响铃={'开' if use_bell else '关'}，按 Ctrl+C 退出）",
                Style.CYAN,
                Style.BOLD,
            )
        )
        seen_at: set[int] = set()
        seen_reply: set[int] = set()
        seen_msg: dict[int, int] = {}
        my_uid = None
        uid_checked = False
        first_round = True

        try:
            while True:
                try:
                    counts = client.fetch_unread_counts()
                    need_at, need_reply, need_msg = _unread_sources(counts)
                    if need_msg and not uid_checked:
                        my_uid = _resolve_my_uid(client)
                        uid_checked = True
                    at_items = client.fetch_at_me_notifications() if need_at else []
                    rp_items = client.fetch_reply_notifications() if need_reply else []
                    cv_items = client.fetch_message_conversations(my_uid=my_uid) if need_msg else []
                    if first_round:
                        seen_at.update(i.id for i in at_items)
                        seen_reply.update(i.id for i in rp_items)
                        for c in cv_items:
                            seen_msg[c.peer_id] = c.latest_id
                        if counts.total > 0:
                            print(
                                render_notifications_overview(
                                    counts,
                                    at_me=[i for i in at_items if not i.viewed],
                                    replies=[i for i in rp_items if not i.viewed],
                                    conversations=[c for c in cv_items if not c.viewed],
                                    unread_only=True,
                                    limit=10,
                                    base_url=cfg.base_url,
                                )
                            )
                            if use_bell:
                                sys.stdout.write("\a")
                                sys.stdout.flush()
                        else:
                            print(paint("  当前暂无未读通知，正在后台等待新通知...", Style.DIM))
                        first_round = False
                    else:
                        new_lines: list[str] = []
                        for item in reversed(at_items):
                            if not item.viewed and item.id not in seen_at:
                                seen_at.add(item.id)
                                ts_s = item.time_local[11:] if len(item.time_local) >= 19 else "刚刚"
                                print(
                                    f"{paint(ts_s, Style.DIM)} {paint('[@我]', Style.MAGENTA, Style.BOLD)} "
                                    f"{paint(item.commenter_name, Style.GREEN)} 在《{paint(item.title, Style.BOLD)}》#{item.floor_id} @了你 "
                                    f"{paint(item.link(cfg.base_url), Style.BLUE)}"
                                )
                                new_lines.append(f"{item.commenter_name} 在《{item.title}》@了你")
                        for item in reversed(rp_items):
                            if not item.viewed and item.id not in seen_reply:
                                seen_reply.add(item.id)
                                ts_s = item.time_local[11:] if len(item.time_local) >= 19 else "刚刚"
                                print(
                                    f"{paint(ts_s, Style.DIM)} {paint('[回复]', Style.CYAN, Style.BOLD)} "
                                    f"{paint(item.commenter_name, Style.GREEN)} 回复了《{paint(item.title, Style.BOLD)}》#{item.floor_id} "
                                    f"{paint(item.link(cfg.base_url), Style.BLUE)}"
                                )
                                new_lines.append(f"{item.commenter_name} 回复了《{item.title}》")
                        for conv in reversed(cv_items):
                            if not conv.viewed and seen_msg.get(conv.peer_id, 0) < conv.latest_id:
                                seen_msg[conv.peer_id] = conv.latest_id
                                ts_s = conv.time_local[11:] if len(conv.time_local) >= 19 else "刚刚"
                                print(
                                    f"{paint(ts_s, Style.DIM)} {paint('[私信]', Style.YELLOW, Style.BOLD)} "
                                    f"{paint(conv.peer_name, Style.GREEN)}(UID:{conv.peer_id}): {conv.latest_preview}"
                                )
                                new_lines.append(f"私信 {conv.peer_name}: {conv.latest_preview[:60]}")
                        if new_lines:
                            if use_bell:
                                sys.stdout.write("\a")
                                sys.stdout.flush()
                            if use_desktop:
                                _send_desktop_alert(
                                    f"NodeSeek 新通知（未读 {counts.total}）",
                                    "\n".join(new_lines[:3]),
                                )
                except AuthRequiredError as exc:
                    print(paint(f"[错误] {exc}", Style.RED), file=sys.stderr)
                    return 2
                except CloudflareChallengeError as exc:
                    print(paint(f"[暂停] {exc}", Style.YELLOW), file=sys.stderr)
                    return 3
                except NodeSeekError as exc:
                    print(paint(f"[警告] 检测通知失败: {exc}", Style.YELLOW), file=sys.stderr)

                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n已停止通知监听。")
            return 0

    print(paint(f"未知子命令: {action}", Style.RED), file=sys.stderr)
    return 1


def cmd_whoami(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)
    cache = load_list_cache()
    sample_id = int(cache[0]["post_id"]) if cache and cache[0].get("post_id") else None
    try:
        st, dash = client.fetch_account_dashboard(sample_post_id=sample_id)
    except AuthRequiredError as exc:
        if args.json:
            print(json.dumps({"logged_in": False, "state": "expired", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"○ 未登录: {exc}", Style.YELLOW))
        return 2
    except CloudflareChallengeError as exc:
        if args.json:
            print(json.dumps({"logged_in": False, "state": "cloudflare", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"▲ {exc}", Style.YELLOW))
        return 3
    except NodeSeekError as exc:
        if args.json:
            print(json.dumps({"logged_in": False, "state": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        if dash is not None:
            print(json.dumps({"logged_in": True, **dash.to_dict()}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
        return 2 if st.state in ("unconfigured", "expired") else 3

    if dash is not None:
        print(render_account_dashboard(dash))
        return 0

    color = Style.YELLOW if st.state in ("unconfigured", "cloudflare") else Style.RED
    print(paint(f"○ 未登录 ({st.state}): {st.message}", color))
    return 2 if st.state in ("unconfigured", "expired") else 3


def cmd_config_set(args: argparse.Namespace) -> int:
    cfg = load_config()
    old_base_url = cfg.base_url
    changed = False

    has_explicit_flag = any(
        [
            args.cookie is not None,
            args.ua is not None,
            args.proxy is not None,
            args.random,
            args.fixed,
            args.rss_url is not None,
            args.base_url is not None,
            getattr(args, "bell", False),
            getattr(args, "no_bell", False),
            getattr(args, "notify_interval", None) is not None,
            args.image_protocol is not None,
            args.update_check is not None,
        ]
    )

    if not has_explicit_flag:
        print("交互式配置 NodeSeek CLI（留空则保持当前值）:")
        try:
            cookie_in = getpass.getpass("Cookie（输入时隐藏）: ").strip()
            ua_in = input("User-Agent（可选，建议与浏览器一致）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return 1
        if cookie_in:
            cfg.cookie = cookie_in
            changed = True
        if ua_in:
            cfg.user_agent = ua_in
            changed = True
    else:
        if args.cookie is not None:
            cfg.cookie = args.cookie.strip()
            changed = True
        if args.ua is not None:
            cfg.user_agent = args.ua.strip() or DEFAULT_USER_AGENT
            changed = True
        if args.proxy is not None:
            cfg.proxy = args.proxy.strip()
            changed = True
        if args.random:
            cfg.random_checkin = True
            changed = True
        if args.fixed:
            cfg.random_checkin = False
            changed = True
        if args.rss_url is not None:
            cfg.rss_url = args.rss_url.strip() or DEFAULT_RSS_URL
            changed = True
        if args.base_url is not None:
            cfg.base_url = (args.base_url.strip() or DEFAULT_BASE_URL).rstrip("/")
            changed = True
        if getattr(args, "bell", False):
            cfg.notify_bell = True
            changed = True
        if getattr(args, "no_bell", False):
            cfg.notify_bell = False
            changed = True
        if getattr(args, "notify_interval", None) is not None:
            val = int(args.notify_interval)
            cfg.notify_interval = 0 if val <= 0 else max(15, min(3600, val))
            changed = True
        if args.image_protocol is not None:
            cfg.image_protocol = args.image_protocol
            changed = True
        if args.update_check is not None:
            cfg.update_check = args.update_check
            changed = True

    if not changed:
        print(paint("未做任何修改。", Style.DIM))
        return 0

    if (cfg.cookie and not valid_cookie(cfg.cookie)) or not valid_header_value(cfg.user_agent):
        print("错误：Cookie 或 User-Agent 格式异常，请重新输入。", file=sys.stderr)
        return 1
    try:
        destination = http_origin(cfg.base_url)
        http_origin(cfg.rss_url)
        if "?" in cfg.base_url or "#" in cfg.base_url:
            raise ValueError
        if args.base_url is not None and cfg.effective_cookie() and http_origin(old_base_url) != destination:
            if os.environ.get("NODESEEK_COOKIE", "").strip():
                print("错误：切换主站前请先取消 NODESEEK_COOKIE 环境变量。", file=sys.stderr)
                return 1
            if args.cookie is None:
                print("错误：不能把现有 Cookie 转给不同来源的主站。请同时指定 --cookie '' 清除旧凭证。", file=sys.stderr)
                return 1
    except ValueError:
        print("错误：请使用有效的 HTTP(S) 地址，主站地址不能带账号密码、查询参数或片段。", file=sys.stderr)
        return 1

    try:
        path = save_config(cfg)
    except OSError:
        print("错误：无法保存配置，请检查目录权限和剩余空间。", file=sys.stderr)
        return 1
    print(paint(f"✓ 配置已保存到 {path}（权限 600）", Style.GREEN))
    if args.cookie is not None or not has_explicit_flag:
        _print_cookie_diagnostics(cfg.cookie)
    return 0


def _read_curl_input() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.read()
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    hidden = original.copy()
    hidden[3] &= ~termios.ECHO
    try:
        termios.tcsetattr(fd, termios.TCSANOW, hidden)
        print("请在浏览器登录，复制主站请求为 cURL (bash)，粘贴后按 Ctrl+D 提交（输入已隐藏）。", flush=True)
        return sys.stdin.read()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, original)
        print()


def cmd_config_import_curl(args: argparse.Namespace) -> int:
    if args.file:
        try:
            curl_text = Path(args.file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(paint(f"错误: 读取文件失败: {exc}", Style.RED), file=sys.stderr)
            return 1
    else:
        try:
            curl_text = _read_curl_input()
        except KeyboardInterrupt:
            print("\n已取消。")
            return 1
        except (OSError, termios.error):
            print("错误：无法安全读取终端输入，可改用文件或标准输入管道。", file=sys.stderr)
            return 1

    cfg = load_config()
    cookie, ua = extract_headers_from_curl(curl_text, base_url=cfg.base_url)
    if not cookie:
        print(paint("错误: 请确认 cURL 地址与配置的主站同源，并包含有效的 Cookie。", Style.RED), file=sys.stderr)
        print("请确认粘贴的是完整的「Copy as cURL」命令，且包含 `-H 'cookie: ...'` 或 `-b '...'`。", file=sys.stderr)
        return 1

    cfg.cookie = cookie
    if ua:
        cfg.user_agent = ua
    try:
        path = save_config(cfg)
    except OSError:
        print("错误：无法保存登录信息，请检查目录权限和剩余空间。", file=sys.stderr)
        return 1

    print(paint(f"✓ 已从 cURL 导入配置并保存到 {path}", Style.GREEN))
    _print_cookie_diagnostics(cookie)
    if ua:
        print("  User-Agent 已导入")
    return 0


def _print_cookie_diagnostics(cookie: str) -> None:
    cmap = parse_cookie_map(cookie)
    keys = list(cmap.keys())
    print(f"  Cookie 摘要: {mask_cookie(cookie)}")
    has_session = "session" in cmap
    has_cf = "cf_clearance" in cmap
    status_parts = [
        f"session={'✓' if has_session else '✗'}",
        f"cf_clearance={'✓' if has_cf else '✗'}",
        f"共 {len(keys)} 个字段",
    ]
    print("  字段检查: " + ", ".join(status_parts))
    if not has_session:
        print(paint("  注意: 未检测到 `session` 字段，可能尚未登录 NodeSeek。", Style.YELLOW))


def cmd_config_show(args: argparse.Namespace) -> int:
    cfg = load_config()
    path = get_config_path()
    env_cookie = bool(os.environ.get("NODESEEK_COOKIE", "").strip())
    eff_cookie = cfg.effective_cookie()
    ua = cfg.effective_user_agent()

    data = {
        "config_path": str(path),
        "exists": path.exists(),
        "cookie_masked": mask_cookie(eff_cookie),
        "cookie_source": "env:NODESEEK_COOKIE" if env_cookie else ("config" if cfg.cookie else "none"),
        "user_agent": ua if valid_header_value(ua) else "(格式异常)",
        "proxy": mask_url(cfg.effective_proxy(), proxy=True),
        "random_checkin": cfg.random_checkin,
        "sort_by": cfg.effective_sort_by(),
        "theme": cfg.effective_theme(),
        "image_protocol": cfg.effective_image_protocol(),
        "notify_bell": cfg.effective_notify_bell(),
        "notify_interval": cfg.effective_notify_interval(),
        "update_check": cfg.effective_update_check(),
        "rss_url": mask_url(cfg.rss_url),
        "base_url": mask_url(cfg.base_url),
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(paint("NodeSeek CLI 配置", Style.BOLD, Style.CYAN))
    print(paint("─" * 52, Style.GRAY))
    print(f"  配置文件  : {data['config_path']} ({'已存在' if data['exists'] else '未创建'})")
    print(f"  Cookie    : {data['cookie_masked']} [{data['cookie_source']}]")
    print(f"  User-Agent: {data['user_agent']}")
    print(f"  代理      : {data['proxy']}")
    print(f"  默认签到  : {'随机鸡腿 (?random=true)' if cfg.random_checkin else '固定 5 鸡腿 (?random=false)'}")
    print(f"  默认排序  : {sort_label(data['sort_by'])} ({data['sort_by']})")
    print(f"  界面主题  : {data['theme']}")
    print(f"  图片协议  : {data['image_protocol']}")
    print(f"  启动查更新: {'开' if data['update_check'] else '关'}")
    ni = data["notify_interval"]
    ni_txt = f"每 {ni} 秒" if ni > 0 else "已关闭"
    print(f"  通知提醒  : 响铃={'开' if data['notify_bell'] else '关'} · 自动检测={ni_txt}")
    print(f"  RSS 地址  : {data['rss_url']}")
    print(f"  主站地址  : {data['base_url']}")
    return 0


def cmd_config_clear(args: argparse.Namespace) -> int:
    if clear_config():
        print(paint(f"✓ 已清除配置文件 {get_config_path()}", Style.GREEN))
    else:
        print(paint("配置文件不存在，无需清除。", Style.DIM))
    return 0


def cmd_config_path(args: argparse.Namespace) -> int:
    print(get_config_path())
    return 0


class _CommandParser(argparse.ArgumentParser):
    """Allow options within a multi-word body on all supported Python versions."""

    def __init__(self, *args, intermix_text: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._intermix_text = intermix_text

    def parse_known_args(self, args=None, namespace=None):
        parsed, extra = super().parse_known_args(args, namespace)
        if not extra or not self._intermix_text:
            return parsed, extra
        # In Python 3.10/3.11 even 'edit ID -t TITLE BODY' leaves BODY
        # unparsed. Their intermixed parser calls parse_known_args twice.
        self._intermix_text = False
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._intermix_text = True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nodeseek",
        description="NodeSeek 论坛命令行工具：看最新帖子、阅读帖子详情、每日签到。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "常用示例:\n"
            "  nodeseek                        # 启动全屏交互界面（输入框 + 上下左右浏览 + 斜杠命令）\n"
            "  nodeseek list                   # 查看主站最新帖子列表（支持 --rss 免登录）\n"
            "  nodeseek search vps -c trade    # 官方全站搜索交易区包含 vps 的帖子（支持翻页）\n"
            "  nodeseek list -c tech -k vps    # 按关键词搜索技术版帖子（已登录自动走官方全站搜索）\n"
            "  nodeseek post 1                 # 查看列表中第 1 篇帖子详情与评论\n"
            "  nodeseek new -c tech -t 标题 正文 # 发布新帖子（支持 -f 文件 / --editor）\n"
            "  nodeseek comment 1147531 前排支持 # 对指定帖子发表评论\n"
            "  nodeseek like 1147531           # 给指定帖子主楼投喂鸡腿（-f 2 给 #2 楼）\n"
            "  nodeseek notify                 # 查看未读通知（@我 / 主题回复 / 私信）\n"
            "  nodeseek notify watch           # 后台实时监听新通知并响铃提醒\n"
            "  nodeseek whoami                 # 查看当前账号登录状态与鸡腿\n"
            "  nodeseek config import-curl     # 从浏览器 Copy as cURL 导入 Cookie\n"
            "  nodeseek checkin                # 执行每日签到（默认随机鸡腿）\n"
            "  nodeseek checkin --fixed        # 执行每日签到（固定 5 鸡腿）\n"
        ),
    )
    parser.add_argument("-V", "--version", action="version", version=f"nodeseek-cli {__version__}")
    parser.add_argument("--timeout", type=int, default=15, help="HTTP 请求超时秒数（默认 15）")
    parser.add_argument(
        "--theme",
        choices=("auto", "light", "dark"),
        help="界面主题（auto 自动检测浅色/深色背景，light 白底高对比，dark 黑底）",
    )
    parser.add_argument(
        "--sort",
        help="默认排序方式：post/最新发布(新帖子) 或 reply/最新更新(新评论)",
    )

    sub = parser.add_subparsers(dest="command", parser_class=_CommandParser)

    # list
    p_list = sub.add_parser("list", aliases=["ls", "posts"], help="查看帖子列表（默认主站全量分页，支持 --rss）")
    p_list.add_argument("-c", "--category", help="按板块筛选（如 daily/tech/trade/review 或 日常/技术/交易）")
    p_list.add_argument("-p", "--page", type=int, default=1, help="页码（默认第 1 页）")
    p_list.add_argument("--sort", help="排序方式：post(最新发布/新帖子) 或 reply(最新更新/新评论)")
    p_list.add_argument("-k", "--keyword", help="关键词搜索（已登录自动调用官方全站 /search，未登录回退当前页筛选）")
    p_list.add_argument("-a", "--author", help="按作者用户名过滤")
    p_list.add_argument("-n", "--limit", type=int, default=30, help="最多显示条数（默认 30，传 0 显示整页全部）")
    p_list.add_argument("-s", "--snippet", action="store_true", help="显示摘要、最后回复和帖子链接")
    p_list.add_argument("--rss", action="store_true", help="使用官方 RSS 源代替主站全量列表")
    p_list.add_argument("--rss-url", help="自定义 RSS 地址")
    p_list.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_list.set_defaults(func=cmd_list)

    # search
    p_search = sub.add_parser("search", aliases=["find", "s"], intermix_text=True, help="调用 NodeSeek 官方 /search 全站搜索帖子（支持板块、排序与翻页）")
    p_search.add_argument("keyword", nargs="+", help="搜索关键词")
    p_search.add_argument("-c", "--category", help="限定板块（如 daily/tech/trade/review 或 日常/技术/交易）")
    p_search.add_argument("-p", "--page", type=int, default=1, help="页码（默认第 1 页）")
    p_search.add_argument("--sort", help="排序方式：post(最新发布/新帖子) 或 reply(最新更新/新评论)")
    p_search.add_argument("-a", "--author", help="在搜索结果中再按作者用户名过滤")
    p_search.add_argument("-n", "--limit", type=int, default=30, help="最多显示条数（默认 30，传 0 显示整页全部）")
    p_search.add_argument("-s", "--snippet", action="store_true", help="显示摘要、最后回复和帖子链接")
    p_search.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_search.set_defaults(func=cmd_search)

    # post
    p_post = sub.add_parser("post", aliases=["show", "view", "read"], help="查看帖子详情与回复")
    p_post.add_argument("target", help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接（支持 #楼层）")
    p_post.add_argument("-p", "--page", type=int, help="页码（默认第 1 页）")
    p_post.add_argument("-f", "--floor", help="直达指定楼层所在页（如 88 或 #88）")
    p_post.add_argument("--last", action="store_true", help="直达帖子最后一页")
    p_post.add_argument("--only-op", "--op", dest="only_op", action="store_true", help="只看楼主发言")
    p_post.add_argument("--rss-only", action="store_true", help="仅查看 RSS 摘要，不请求主站页面")
    p_post.add_argument("--no-comments", action="store_true", help="只看主楼，隐藏回复")
    p_post.add_argument(
        "--image-protocol",
        choices=SUPPORTED_PROTOCOLS,
        help="原生终端图片协议：auto（自动检测）/ kitty / iterm2 / sixel / off（关闭）",
    )
    p_post.add_argument("--no-images", action="store_true", help="不渲染原生图片，仅展示图片链接")
    p_post.add_argument("--max-images", type=int, default=8, help="单页最多内联渲染图片数量（默认 8，0 为不限）")
    p_post.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_post.set_defaults(func=cmd_post)

    # checkin
    p_checkin = sub.add_parser("checkin", aliases=["signin", "sign", "qd"], help="每日签到领鸡腿")
    mode_group = p_checkin.add_mutually_exclusive_group()
    mode_group.add_argument("--random", action="store_true", help="随机鸡腿模式 (?random=true)")
    mode_group.add_argument("--fixed", action="store_true", help="固定 5 鸡腿模式 (?random=false)")
    p_checkin.add_argument("--history", action="store_true", help="查看本地签到记录")
    p_checkin.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_checkin.add_argument("--source", choices=("manual", "auto"), default="manual", help=argparse.SUPPRESS)
    p_checkin.set_defaults(func=cmd_checkin)

    # auto-checkin
    p_auto = sub.add_parser(
        "auto-checkin",
        aliases=["autocheckin", "auto"],
        help=f"管理后台定时自动签到（默认每天北京时间 {DEFAULT_AUTO_TIME} + 0~{DEFAULT_RANDOM_DELAY_MINUTES} 分钟随机延迟）",
    )
    p_auto.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_auto.set_defaults(func=cmd_auto_checkin, auto_action="status")
    auto_sub = p_auto.add_subparsers(dest="auto_action")

    p_auto_st = auto_sub.add_parser("status", help="查看后台自动签到状态与下次执行时间")
    p_auto_st.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_auto_st.set_defaults(func=cmd_auto_checkin, auto_action="status")

    p_auto_en = auto_sub.add_parser("enable", aliases=["on"], help="开启后台定时自动签到")
    p_auto_en.add_argument("--time", help=f"每天开始时间（北京时间 HH:MM，默认 {DEFAULT_AUTO_TIME}）")
    p_auto_en.add_argument(
        "--delay",
        type=int,
        help=f"随机延迟范围（分钟，默认 {DEFAULT_RANDOM_DELAY_MINUTES}，即 0~{DEFAULT_RANDOM_DELAY_MINUTES} 分钟随机）",
    )
    auto_mode = p_auto_en.add_mutually_exclusive_group()
    auto_mode.add_argument("--random", action="store_true", help="随机鸡腿签到 (?random=true)")
    auto_mode.add_argument("--fixed", action="store_true", help="固定 5 鸡腿签到 (?random=false)")
    p_auto_en.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_auto_en.set_defaults(func=cmd_auto_checkin, auto_action="enable")

    p_auto_dis = auto_sub.add_parser("disable", aliases=["off"], help="关闭并移除后台定时自动签到")
    p_auto_dis.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_auto_dis.set_defaults(func=cmd_auto_checkin, auto_action="disable")

    p_auto_logs = auto_sub.add_parser("logs", help="查看本地签到日志（总日志限制 20MB）")
    p_auto_logs.add_argument("-n", "--lines", type=int, default=20, help="显示最近条数（默认 20）")
    p_auto_logs.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_auto_logs.set_defaults(func=cmd_auto_checkin, auto_action="logs")

    p_auto_run = auto_sub.add_parser("run", help="立即手动触发一次后台签到任务")
    p_auto_run.set_defaults(func=cmd_auto_checkin, auto_action="run")

    # update / upgrade
    p_upd = sub.add_parser("update", aliases=["upgrade"], help="检查并一键更新 nodeseek-cli 到最新版本")
    p_upd.add_argument("-c", "--check", action="store_true", help="仅检查是否有新版本，不执行更新")
    p_upd.add_argument("-f", "--force", action="store_true", help="版本相同且安装文件未改动时也重新安装")
    p_upd.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_upd.set_defaults(func=cmd_update)

    # browse / tui
    p_browse = sub.add_parser("browse", aliases=["tui", "i"], help="全屏交互式看帖、评论与签到界面")
    p_browse.add_argument("-c", "--category", help="初始分类筛选")
    p_browse.add_argument("-k", "--keyword", help="初始关键词筛选")
    p_browse.set_defaults(func=cmd_browse)

    # comment / reply
    p_comment = sub.add_parser("comment", aliases=["reply"], intermix_text=True, help="在指定帖子发表评论/回复")
    p_comment.add_argument("target", help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接")
    p_comment.add_argument("content", nargs="+", help="评论正文内容")
    p_comment.add_argument("-f", "--floor", type=int, help="回复指定楼层号（例如 -f 2 自动 @对应作者 #2）")
    p_comment.add_argument("--at", help="手动指定 @ 的用户名（配合 --floor 使用）")
    p_comment.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_comment.set_defaults(func=cmd_comment)

    # new / publish
    p_new = sub.add_parser("new", aliases=["publish", "create", "compose"], intermix_text=True, help="发布新帖子（支持 Markdown、文件或外部编辑器）")
    p_new.add_argument("-c", "--category", help="发帖板块（如 daily/tech/trade/review/info 或 日常/技术/交易）")
    p_new.add_argument("-t", "--title", help="帖子标题")
    p_new.add_argument("content", nargs="*", help="帖子正文内容（留空则可配合 -f / --editor / 标准输入编写）")
    p_new.add_argument("-f", "--file", help="从指定文件读取 Markdown 正文（传 - 表示从标准输入读取）")
    p_new.add_argument("-e", "--editor", action="store_true", help="使用外部编辑器（$EDITOR / nano / vi）编写正文")
    p_new.add_argument("-r", "--rank", default="0", help="可见权限等级：0/公开（默认）、1~6(Lv1~Lv6)、255/私有")
    p_new.add_argument("-y", "--yes", action="store_true", help="跳过交互确认（如内版扣 5 鸡腿提示）")
    p_new.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_new.set_defaults(func=cmd_new)

    # edit / modify
    p_edit = sub.add_parser("edit", aliases=["modify"], intermix_text=True, help="编辑自己的帖子或修改指定楼层评论")
    p_edit.add_argument("target", help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接")
    p_edit.add_argument("content", nargs="*", help="新的正文/评论内容（留空配合 -e/--editor 打开外部编辑器并预填原 Markdown）")
    p_edit.add_argument("-f", "--floor", type=int, help="修改指定楼层评论（如 -f 2；省略或 0 表示编辑主楼帖子）")
    p_edit.add_argument("--comment-id", type=int, help="直接指定要修改的 commentId")
    p_edit.add_argument("-t", "--title", help="修改帖子标题（仅编辑主楼时有效）")
    p_edit.add_argument("-r", "--rank", help="修改帖子可见权限：0/公开、1~6(Lv1~Lv6)、255/私有（仅编辑主楼时有效）")
    p_edit.add_argument("--file", help="从指定文件读取新的 Markdown 正文（传 - 表示从标准输入读取）")
    p_edit.add_argument("-e", "--editor", action="store_true", help="使用外部编辑器（$EDITOR / nano / vi）修改（自动预填原 Markdown）")
    p_edit.add_argument("-y", "--yes", action="store_true", help="跳过交互确认（如公开帖改为私有扣 10 鸡腿提示）")
    p_edit.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_edit.set_defaults(func=cmd_edit)

    # like / tip / feed (投喂鸡腿)
    p_like = sub.add_parser(
        "like",
        aliases=["tip", "feed", "chicken", "jt"],
        help="给帖子或指定楼层投喂鸡腿（加鸡腿，支持免费额度查询）",
    )
    p_like.add_argument(
        "target",
        nargs="?",
        help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接（支持 #楼层 锚点）",
    )
    p_like.add_argument(
        "-f",
        "--floor",
        type=int,
        help="投喂指定楼层（如 -f 2；省略或 0 表示主楼 #0）",
    )
    p_like.add_argument("--comment-id", type=int, help="直接指定目标楼层的 commentId")
    p_like.add_argument(
        "-q",
        "--quota",
        action="store_true",
        help="仅查询今日剩余免费投喂鸡腿次数",
    )
    p_like.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="免费额度用完后跳过消耗 1 鸡腿的确认提示",
    )
    p_like.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_like.set_defaults(func=cmd_like)

    # whoami / status
    p_whoami = sub.add_parser("whoami", aliases=["me", "status"], help="查看当前登录账号状态、等级与鸡腿")
    p_whoami.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_whoami.set_defaults(func=cmd_whoami)

    # user / space / profile
    p_user = sub.add_parser("user", aliases=["space", "profile", "u"], help="查看指定用户资料、过往发帖与历史评论")
    p_user.add_argument("target", help="用户 UID（如 56346）、用户名或 /space/UID 链接")
    p_user.add_argument("-t", "--tab", choices=("posts", "comments"), default="posts", help="查看过往发帖(posts)或历史评论(comments)")
    p_user.add_argument("-p", "--page", type=int, default=1, help="页码（默认 1，每页 15 条）")
    p_user.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_user.set_defaults(func=cmd_user)

    # notify / notifications
    p_notify = sub.add_parser(
        "notify",
        aliases=["notifications", "notif", "inbox", "msg"],
        help="查看通知（@我 / 主题回复 / 私信与系统通知）、标记已读或实时监听提醒",
    )
    p_notify.add_argument(
        "-t",
        "--type",
        choices=("all", "at", "reply", "message"),
        default="all",
        help="筛选通知分类（默认 all）",
    )
    p_notify.add_argument("-u", "--unread", action="store_true", help="仅显示未读通知")
    p_notify.add_argument("-n", "--limit", type=int, default=15, help="每个分类最多显示条数（默认 15，0 为全部）")
    p_notify.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_notify.set_defaults(func=cmd_notify, notify_action="list")
    notify_sub = p_notify.add_subparsers(dest="notify_action")

    p_n_list = notify_sub.add_parser("list", aliases=["ls"], help="列出 @我 / 主题回复 / 私信通知")
    p_n_list.add_argument("-t", "--type", choices=("all", "at", "reply", "message"), default="all", help="筛选通知分类")
    p_n_list.add_argument("-u", "--unread", action="store_true", help="仅显示未读通知")
    p_n_list.add_argument("-n", "--limit", type=int, default=15, help="每个分类最多显示条数（0 为全部）")
    p_n_list.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_n_list.set_defaults(func=cmd_notify, notify_action="list")

    p_n_talk = notify_sub.add_parser("talk", aliases=["chat", "dm"], help="查看与指定用户的私信/系统通知对话")
    p_n_talk.add_argument("uid", type=int, help="对方 UID（如系统通知为 5230）")
    p_n_talk.add_argument("-n", "--limit", type=int, default=30, help="显示最近条数（默认 30，0 为全部）")
    p_n_talk.add_argument("--no-mark-read", action="store_true", help="查看时不自动标记已读")
    p_n_talk.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_n_talk.set_defaults(func=cmd_notify, notify_action="talk")

    p_n_send = notify_sub.add_parser("send", intermix_text=True, help="向指定 UID 发送私信")
    p_n_send.add_argument("uid", type=int, help="对方 UID")
    p_n_send.add_argument("content", nargs="+", help="私信正文内容")
    p_n_send.add_argument("--plain", action="store_true", help="按纯文本发送（关闭 Markdown）")
    p_n_send.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_n_send.set_defaults(func=cmd_notify, notify_action="send")

    p_n_read = notify_sub.add_parser("read", aliases=["mark"], help="将通知标记为已读")
    p_n_read.add_argument(
        "target",
        nargs="?",
        default="all",
        choices=("all", "at", "reply", "message"),
        help="要标记已读的通知分类（默认 all）",
    )
    p_n_read.add_argument("--id", type=int, help="仅标记单条指定通知 ID（需指定具体分类）")
    p_n_read.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_n_read.set_defaults(func=cmd_notify, notify_action="read")

    p_n_watch = notify_sub.add_parser("watch", help="实时监听新通知并在到达时提醒（支持终端响铃与桌面通知）")
    p_n_watch.add_argument("-i", "--interval", type=int, default=60, help="轮询间隔秒数（默认 60，最小 15）")
    bell_group = p_n_watch.add_mutually_exclusive_group()
    bell_group.add_argument("--bell", dest="bell", action="store_true", default=None, help="新通知到达时响铃提醒")
    bell_group.add_argument("--no-bell", dest="bell", action="store_false", help="关闭终端响铃")
    p_n_watch.add_argument("--desktop", action="store_true", help="同时发送系统桌面通知（notify-send / osascript）")
    p_n_watch.set_defaults(func=cmd_notify, notify_action="watch")

    # watch
    p_watch = sub.add_parser("watch", help="持续监控新帖（按分类/关键词）")
    p_watch.add_argument("-c", "--category", help="按分类过滤")
    p_watch.add_argument("-k", "--keyword", help="按关键词过滤")
    p_watch.add_argument("-a", "--author", help="按作者过滤")
    p_watch.add_argument("-i", "--interval", type=int, default=60, help="轮询间隔秒数（默认 60，最小 15）")
    p_watch.add_argument("--initial", type=int, default=5, help="启动时展示的初始条数（默认 5）")
    p_watch.set_defaults(func=cmd_watch)

    # categories
    p_cats = sub.add_parser("categories", aliases=["cats"], help="查看所有板块分类与当前帖子数")
    p_cats.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_cats.set_defaults(func=cmd_categories)

    # config
    p_cfg = sub.add_parser("config", help="管理 Cookie、User-Agent 与偏好设置")
    cfg_sub = p_cfg.add_subparsers(dest="config_action")

    p_cfg_set = cfg_sub.add_parser("set", help="设置 Cookie / User-Agent / 代理 / 签到模式")
    p_cfg_set.add_argument("--cookie", help="NodeSeek 浏览器 Cookie")
    p_cfg_set.add_argument("--ua", help="与浏览器一致的 User-Agent")
    p_cfg_set.add_argument("--proxy", help="HTTP/HTTPS 代理地址（如 http://127.0.0.1:7890）")
    cfg_mode = p_cfg_set.add_mutually_exclusive_group()
    cfg_mode.add_argument("--random", action="store_true", help="默认使用随机鸡腿签到")
    cfg_mode.add_argument("--fixed", action="store_true", help="默认使用固定 5 鸡腿签到")
    p_cfg_set.add_argument("--rss-url", help="自定义 RSS 地址")
    p_cfg_set.add_argument("--base-url", help="自定义主站地址")
    bell_cfg = p_cfg_set.add_mutually_exclusive_group()
    bell_cfg.add_argument("--bell", action="store_true", help="开启新通知终端响铃提醒")
    bell_cfg.add_argument("--no-bell", action="store_true", help="关闭新通知终端响铃提醒")
    p_cfg_set.add_argument("--notify-interval", type=int, help="TUI 后台检测未读通知间隔秒数（0 关闭，最小 15）")
    p_cfg_set.add_argument(
        "--update-check", action=argparse.BooleanOptionalAction,
        help="启动 TUI 时是否在后台访问 GitHub 检查更新（默认关闭）",
    )
    p_cfg_set.add_argument(
        "--image-protocol",
        choices=SUPPORTED_PROTOCOLS,
        help="默认终端原生图片协议：auto / kitty / iterm2 / sixel / off",
    )
    p_cfg_set.set_defaults(func=cmd_config_set)

    p_cfg_curl = cfg_sub.add_parser("import-curl", help="从浏览器「复制为 cURL」一键导入 Cookie 和 UA")
    p_cfg_curl.add_argument("-f", "--file", help="包含 cURL 命令的文本文件路径（不指定则从标准输入读取）")
    p_cfg_curl.set_defaults(func=cmd_config_import_curl)

    p_cfg_show = cfg_sub.add_parser("show", help="查看当前配置（Cookie 自动脱敏）")
    p_cfg_show.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_cfg_show.set_defaults(func=cmd_config_show)

    p_cfg_path = cfg_sub.add_parser("path", help="输出配置文件路径")
    p_cfg_path.set_defaults(func=cmd_config_path)

    p_cfg_clear = cfg_sub.add_parser("clear", help="清除本地配置文件")
    p_cfg_clear.set_defaults(func=cmd_config_clear)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        if args.command == "config":
            parser.parse_args(["config", "--help"])
            return 0
        # Like Codex / Antigravity: running `nodeseek` directly in a TTY launches the full-screen TUI!
        if sys.stdin.isatty() and sys.stdout.isatty():
            return cmd_browse(args)
        parser.print_help()
        return 0
    return int(args.func(args))
