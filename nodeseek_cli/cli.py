"""Command-line interface for NodeSeek forum."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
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
    parse_cookie_map,
    save_config,
    save_list_cache,
)
from nodeseek_cli.parsers import (
    CATEGORY_LABELS,
    PostDetail,
    PostFloor,
    PostSummary,
    category_short,
    extract_post_id,
    normalize_category,
    normalize_sort_by,
    sort_label,
)
from nodeseek_cli.ui import (
    Style,
    paint,
    render_account_dashboard,
    render_categories,
    render_checkin_result,
    render_post_detail,
    render_post_list,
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

    if args.rss or args.rss_url:
        source = "rss"
        try:
            posts = client.fetch_rss(rss_url=args.rss_url)
        except NodeSeekError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    else:
        try:
            page_data = client.fetch_post_list(category=cat_norm, page=page_num, sort_by=sort_used)
            posts = page_data.posts
            total_pages = page_data.total_pages
            sort_used = page_data.sort_by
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
        keyword=args.keyword or "",
        author=args.author or "",
    )
    if args.limit and args.limit > 0:
        filtered = filtered[: args.limit]

    save_list_cache([p.to_dict() for p in filtered])

    if args.json:
        print(
            json.dumps(
                {
                    "source": source,
                    "sort_by": sort_used,
                    "page": page_num,
                    "total_pages": total_pages,
                    "count": len(filtered),
                    "posts": [p.to_dict() for p in filtered],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    src_label = f"主站第 {page_num}/{total_pages} 页 · {sort_label(sort_used)}" if source == "web" else "RSS"
    title_parts = [f"NodeSeek 帖子列表（{src_label} · 共 {len(filtered)} 篇）"]
    if cat_norm:
        title_parts.append(f"分类: {category_short(cat_norm)}")
    if args.keyword:
        title_parts.append(f"关键词: {args.keyword}")
    if args.author:
        title_parts.append(f"作者: {args.author}")

    if fallback_note:
        print(paint(f"提示: {fallback_note}", Style.YELLOW))

    print(
        render_post_list(
            filtered,
            show_snippet=args.snippet,
            header=" | ".join(title_parts),
        )
    )
    if source == "web" and page_num < total_pages:
        cat_arg = f" -c {cat_norm}" if cat_norm else ""
        print(paint(f"下一页: nodeseek list{cat_arg} -p {page_num + 1}", Style.DIM))
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = NodeSeekClient(cfg, timeout=args.timeout)

    post_id, url_page, cached_summary = _resolve_target(args.target)
    if post_id is None:
        print(paint(f"错误: 无法识别帖子编号或链接 '{args.target}'。", Style.RED), file=sys.stderr)
        print("示例: nodeseek post 1  或  nodeseek post 1147531  或  nodeseek post https://www.nodeseek.com/post-1147531-1", file=sys.stderr)
        return 1

    page = args.page if args.page is not None else (url_page or 1)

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
            print(json.dumps(detail.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(render_post_detail(detail, show_comments=not args.no_comments))
        return 0

    fallback_note: str | None = None
    try:
        detail = client.fetch_post(post_id, page=page)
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
        if fallback_note:
            out["note"] = fallback_note
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(render_post_detail(detail, show_comments=not args.no_comments, fallback_note=fallback_note))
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
            print(paint("  状态      : ▲ 发现新版本，运行 `nodeseek update` 即可一键更新", Style.YELLOW, Style.BOLD))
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
        print(paint(f"✓ 评论发布成功！", Style.GREEN, Style.BOLD))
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

    if not changed:
        print(paint("未做任何修改。", Style.DIM))
        return 0

    path = save_config(cfg)
    print(paint(f"✓ 配置已保存到 {path}（权限 600）", Style.GREEN))
    _print_cookie_diagnostics(cfg.cookie)
    return 0


def cmd_config_import_curl(args: argparse.Namespace) -> int:
    if args.file:
        try:
            curl_text = Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print(paint(f"错误: 读取文件失败: {exc}", Style.RED), file=sys.stderr)
            return 1
    else:
        if sys.stdin.isatty():
            print("请在浏览器打开 https://www.nodeseek.com 登录后，按 F12 -> Network，")
            print("右键任意 nodeseek.com 请求 ->「复制为 cURL (bash)」，然后粘贴到下方，最后按 Ctrl+D 提交：")
        try:
            curl_text = sys.stdin.read()
        except KeyboardInterrupt:
            print("\n已取消。")
            return 1

    cookie, ua = extract_headers_from_curl(curl_text)
    if not cookie:
        print(paint("错误: 未能从输入内容中解析到 Cookie 请求头。", Style.RED), file=sys.stderr)
        print("请确认粘贴的是完整的「Copy as cURL」命令，且包含 `-H 'cookie: ...'` 或 `-b '...'`。", file=sys.stderr)
        return 1

    cfg = load_config()
    cfg.cookie = cookie
    if ua:
        cfg.user_agent = ua
    path = save_config(cfg)

    print(paint(f"✓ 已从 cURL 导入配置并保存到 {path}", Style.GREEN))
    _print_cookie_diagnostics(cookie)
    if ua:
        print(f"  User-Agent: {ua[:80]}{'...' if len(ua) > 80 else ''}")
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
    env_cookie = bool(os.environ.get("NODESEEK_COOKIE"))
    eff_cookie = cfg.effective_cookie()

    data = {
        "config_path": str(path),
        "exists": path.exists(),
        "cookie_masked": mask_cookie(eff_cookie),
        "cookie_source": "env:NODESEEK_COOKIE" if env_cookie else ("config" if cfg.cookie else "none"),
        "user_agent": cfg.effective_user_agent(),
        "proxy": cfg.effective_proxy() or "(未设置)",
        "random_checkin": cfg.random_checkin,
        "sort_by": cfg.effective_sort_by(),
        "theme": cfg.effective_theme(),
        "rss_url": cfg.rss_url,
        "base_url": cfg.base_url,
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nodeseek",
        description="NodeSeek 论坛命令行工具：看最新帖子、阅读帖子详情、每日签到。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "常用示例:\n"
            "  nodeseek                        # 启动全屏交互界面（输入框 + 上下左右浏览 + 斜杠命令）\n"
            "  nodeseek list                   # 查看最新帖子列表（走官方 RSS，免登录）\n"
            "  nodeseek list -c tech -k vps    # 筛选技术版包含 vps 的帖子\n"
            "  nodeseek post 1                 # 查看列表中第 1 篇帖子详情与评论\n"
            "  nodeseek comment 1147531 前排支持 # 对指定帖子发表评论\n"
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

    sub = parser.add_subparsers(dest="command")

    # list
    p_list = sub.add_parser("list", aliases=["ls", "posts"], help="查看帖子列表（默认主站全量分页，支持 --rss）")
    p_list.add_argument("-c", "--category", help="按板块筛选（如 daily/tech/trade/review 或 日常/技术/交易）")
    p_list.add_argument("-p", "--page", type=int, default=1, help="页码（默认第 1 页）")
    p_list.add_argument("--sort", help="排序方式：post(最新发布/新帖子) 或 reply(最新更新/新评论)")
    p_list.add_argument("-k", "--keyword", help="按标题或摘要关键词过滤")
    p_list.add_argument("-a", "--author", help="按作者用户名过滤")
    p_list.add_argument("-n", "--limit", type=int, default=30, help="最多显示条数（默认 30，传 0 显示整页全部）")
    p_list.add_argument("-s", "--snippet", action="store_true", help="显示摘要、最后回复和帖子链接")
    p_list.add_argument("--rss", action="store_true", help="使用官方 RSS 源代替主站全量列表")
    p_list.add_argument("--rss-url", help="自定义 RSS 地址")
    p_list.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_list.set_defaults(func=cmd_list)

    # post
    p_post = sub.add_parser("post", aliases=["show", "view", "read"], help="查看帖子详情与回复")
    p_post.add_argument("target", help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接")
    p_post.add_argument("-p", "--page", type=int, help="页码（默认第 1 页）")
    p_post.add_argument("--rss-only", action="store_true", help="仅查看 RSS 摘要，不请求主站页面")
    p_post.add_argument("--no-comments", action="store_true", help="只看主楼，隐藏回复")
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
    p_upd.add_argument("-f", "--force", action="store_true", help="强制覆盖更新（即使版本相同或有本地改动）")
    p_upd.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_upd.set_defaults(func=cmd_update)

    # browse / tui
    p_browse = sub.add_parser("browse", aliases=["tui", "i"], help="全屏交互式看帖、评论与签到界面")
    p_browse.add_argument("-c", "--category", help="初始分类筛选")
    p_browse.add_argument("-k", "--keyword", help="初始关键词筛选")
    p_browse.set_defaults(func=cmd_browse)

    # comment / reply
    p_comment = sub.add_parser("comment", aliases=["reply"], help="在指定帖子发表评论/回复")
    p_comment.add_argument("target", help="列表编号（如 1）、帖子 ID（如 1147531）或帖子链接")
    p_comment.add_argument("content", nargs="+", help="评论正文内容")
    p_comment.add_argument("-f", "--floor", type=int, help="回复指定楼层号（例如 -f 2 自动 @对应作者 #2）")
    p_comment.add_argument("--at", help="手动指定 @ 的用户名（配合 --floor 使用）")
    p_comment.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_comment.set_defaults(func=cmd_comment)

    # whoami / status
    p_whoami = sub.add_parser("whoami", aliases=["me", "status"], help="查看当前登录账号状态、等级与鸡腿")
    p_whoami.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_whoami.set_defaults(func=cmd_whoami)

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
