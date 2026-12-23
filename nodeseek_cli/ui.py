"""Terminal formatting utilities with CJK-aware width calculation."""

from __future__ import annotations

import os
import shutil
import sys
import textwrap
import unicodedata
from typing import Callable, Iterable

from nodeseek_cli.client import CheckinResult
from nodeseek_cli.markdown_render import (
    CLI_PALETTE_COLOR,
    CLI_PALETTE_PLAIN,
    render_markdown_lines,
)
from nodeseek_cli.parsers import (
    AccountDashboard,
    LotteryInfo,
    MessageConversation,
    MessageThread,
    NotificationItem,
    PostDetail,
    PostImage,
    PostSummary,
    UnreadCounts,
    UserComment,
    UserDiscussion,
    UserProfile,
    category_short,
    format_count,
    format_relative_time,
)


def use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return sys.stdout.isatty()


class Style:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    GRAY = "\033[90m"


CATEGORY_COLORS: dict[str, str] = {
    "daily": Style.CYAN,
    "tech": Style.BLUE,
    "info": Style.MAGENTA,
    "review": Style.GREEN,
    "trade": Style.YELLOW,
    "inside": Style.MAGENTA,
    "carpool": Style.YELLOW,
    "life": Style.GREEN,
    "dev": Style.BLUE,
    "photo-share": Style.MAGENTA,
    "expose": Style.RED,
    "promotion": Style.YELLOW,
    "sandbox": Style.GRAY,
    "meaningless": Style.GRAY,
}


def paint(text: str, *codes: str) -> str:
    if not codes or not use_color():
        return text
    return "".join(codes) + text + Style.RESET


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("F", "W") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate_display(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"
    out: list[str] = []
    width = 0
    for ch in text:
        cw = char_width(ch)
        if width + cw > max_width - 1:
            break
        out.append(ch)
        width += cw
    return "".join(out) + "…"


def pad_display(text: str, width: int, align: str = "left") -> str:
    trimmed = truncate_display(text, width)
    pad = max(0, width - display_width(trimmed))
    if align == "right":
        return " " * pad + trimmed
    return trimmed + " " * pad


def term_width() -> int:
    return max(60, min(140, shutil.get_terminal_size((100, 24)).columns))


def render_post_list(
    posts: list[PostSummary],
    *,
    show_snippet: bool = False,
    start_index: int = 1,
    header: str | None = None,
) -> str:
    width = term_width()
    lines: list[str] = []

    if header:
        lines.append(paint(header, Style.BOLD, Style.CYAN))

    if not posts:
        lines.append(paint("（没有符合条件的帖子）", Style.DIM))
        return "\n".join(lines)

    has_stats = any(p.comments_count is not None or p.views is not None for p in posts)
    idx_w = 4
    cat_w = 6
    stats_w = 11 if has_stats else 0
    author_w = 13
    time_w = 9
    sep_total = (5 if has_stats else 4) * 2
    title_w = max(22, width - idx_w - cat_w - stats_w - author_w - time_w - sep_total)

    if has_stats:
        header_row = (
            f"{pad_display('#', idx_w, 'right')}  "
            f"{pad_display('分类', cat_w)}  "
            f"{pad_display('标题', title_w)}  "
            f"{pad_display('回/阅', stats_w, 'right')}  "
            f"{pad_display('作者', author_w)}  "
            f"{pad_display('活跃', time_w, 'right')}"
        )
    else:
        header_row = (
            f"{pad_display('#', idx_w, 'right')}  "
            f"{pad_display('分类', cat_w)}  "
            f"{pad_display('标题', title_w)}  "
            f"{pad_display('作者', author_w)}  "
            f"{pad_display('时间', time_w, 'right')}"
        )
    lines.append(paint(header_row, Style.BOLD, Style.GRAY))
    lines.append(paint("─" * min(width, idx_w + cat_w + title_w + stats_w + author_w + time_w + sep_total), Style.GRAY))

    for offset, post in enumerate(posts):
        num = start_index + offset
        cat_label = category_short(post.category)
        cat_color = CATEGORY_COLORS.get(post.category.lower(), Style.CYAN)
        rel_time = format_relative_time(post.pub_timestamp) or post.pub_date[:10]
        title_display = f"[顶] {post.title}" if post.pinned else post.title

        idx_str = paint(pad_display(str(num), idx_w, "right"), Style.DIM)
        cat_str = paint(pad_display(f"[{cat_label}]", cat_w), cat_color)
        title_str = paint(pad_display(title_display, title_w), Style.BOLD)
        author_str = paint(pad_display(post.author, author_w), Style.GREEN)
        time_str = paint(pad_display(rel_time, time_w, "right"), Style.DIM)

        if has_stats:
            c_txt = format_count(post.comments_count) or "0"
            v_txt = format_count(post.views) or "-"
            stats_str = paint(pad_display(f"{c_txt}/{v_txt}", stats_w, "right"), Style.DIM)
            lines.append(f"{idx_str}  {cat_str}  {title_str}  {stats_str}  {author_str}  {time_str}")
        else:
            lines.append(f"{idx_str}  {cat_str}  {title_str}  {author_str}  {time_str}")

        if show_snippet:
            if post.description:
                snippet = truncate_display(post.description.replace("\n", " "), max(30, width - 10))
                lines.append(" " * 6 + paint(f"↳ {snippet}", Style.DIM))
            extra = f"  ID: {post.post_id}  {post.link}"
            if post.last_commenter:
                extra += f"  最后回复: {post.last_commenter}"
            lines.append(" " * 6 + paint(extra, Style.GRAY))

    lines.append("")
    lines.append(
        paint(
            "提示: 运行 `nodeseek post <编号或帖子ID>` 查看帖子详情（例如 `nodeseek post 1`）",
            Style.DIM,
        )
    )
    return "\n".join(lines)


def _wrap_body(
    text: str,
    width: int,
    indent: str = "  ",
    *,
    images: list[PostImage] | None = None,
) -> list[str]:
    palette = CLI_PALETTE_COLOR if use_color() else CLI_PALETTE_PLAIN
    rendered = render_markdown_lines(text, width, palette=palette, indent=indent, images=images)
    return [rl.text for rl in rendered]


def format_lottery_my_status(lt: LotteryInfo, *, logged_in: bool) -> tuple[str, str]:
    """Return (text, level) describing current user's participation/win status for a lottery.

    level is one of 'win', 'ok', 'warn', 'muted'.
    """
    if not lt.status_loaded:
        return ("正在检测参与状态...", "muted")
    if not logged_in:
        return ("登录后可检测是否已参与", "muted")
    if lt.is_revealed():
        if lt.my_won is True:
            won_fls = [f"#{w.floor_id}" for w in lt.valid_winners() if w.floor_id in lt.my_floors]
            fl_txt = f"（{'/'.join(won_fls)} 楼）" if won_fls else ""
            return (f"🎁 恭喜中奖{fl_txt}！", "win")
        if lt.my_floors:
            fl_s = "/".join(f"#{f}" for f in lt.my_floors[:3])
            return (f"已参与（{fl_s} 楼），未中奖", "muted")
        if lt.my_early_floors:
            return (f"仅在 #{lt.start_floor} 楼前回复，未计入抽奖", "warn")
        return ("未参与", "muted")
    if lt.my_floors:
        fl_s = "/".join(f"#{f}" for f in lt.my_floors[:3])
        extra = f" 等{len(lt.my_floors)}楼" if len(lt.my_floors) > 3 else ""
        return (f"✓ 已参与（{fl_s}{extra}）", "ok")
    if lt.my_early_floors:
        fl_s = "/".join(f"#{f}" for f in lt.my_early_floors[:2])
        return (f"▲ 仅在起始楼层前回复（{fl_s}），未计入抽奖", "warn")
    return ("○ 尚未参与（回复帖子即可参与）", "warn")


def render_lottery_cards_cli(
    lotteries: list[LotteryInfo],
    *,
    width: int,
    logged_in: bool,
) -> list[str]:
    """Render concise lottery status box(es) for CLI output."""
    lines: list[str] = []
    for idx, lt in enumerate(lotteries):
        revealed = lt.is_revealed()
        tag_prefix = f"🎁 官方抽奖 #{idx + 1}" if len(lotteries) > 1 else "🎁 官方抽奖"
        if revealed:
            head_txt = f"{tag_prefix} · 已开奖（{lt.countdown_text()}）"
            head_color = Style.MAGENTA
        else:
            head_txt = f"{tag_prefix} · 进行中（{lt.countdown_text()}）"
            head_color = Style.YELLOW
        lines.append(paint(head_txt, Style.BOLD, head_color))

        dup_txt = "允许重复" if lt.duplicate else "不可重复"
        lines.append(
            f"  开奖时间: {paint(lt.reveal_time_bjt() + ' (UTC+8)', Style.CYAN)}  "
            f"奖品: {paint(f'{lt.count} 份', Style.BOLD)}  "
            f"起始: {paint(f'#{lt.start_floor} 楼', Style.MAGENTA)}  "
            f"规则: {dup_txt}"
        )

        if lt.status_loaded:
            my_txt, my_lvl = format_lottery_my_status(lt, logged_in=logged_in)
            lvl_style = {
                "win": (Style.GREEN, Style.BOLD),
                "ok": (Style.GREEN, Style.BOLD),
                "warn": (Style.YELLOW,),
                "muted": (Style.DIM,),
            }.get(my_lvl, (Style.DIM,))
            prob = lt.win_probability()
            prob_txt = f" · 约 {prob:.1f}% 中奖" if (prob is not None and not revealed) else ""
            users_cnt = lt.eligible_users or 0
            floors_cnt = lt.eligible_floors or 0
            lines.append(
                f"  参与统计: {paint(f'{users_cnt} 人', Style.BOLD)}（{floors_cnt} 有效楼层{prob_txt}）  "
                f"我的状态: {paint(my_txt, *lvl_style)}"
            )
            winners = lt.valid_winners()
            if revealed and winners:
                w_items = [f"#{w.floor_id} {w.member_name}" for w in winners]
                joined = ", ".join(w_items)
                lines.append(f"  中奖名单: {paint(joined, Style.GREEN, Style.BOLD)}")
            elif revealed and not lt.status_error:
                lines.append(f"  中奖名单: {paint('（无有效中奖楼层）', Style.DIM)}")
        if lt.status_error:
            lines.append(f"  状态提示: {paint(lt.status_error, Style.YELLOW)}")
    return lines


def render_post_detail(
    detail: PostDetail,
    *,
    show_comments: bool = True,
    only_op: bool = False,
    target_floor: int | None = None,
    fallback_note: str | None = None,
    image_renderer: Callable[[PostImage, int], tuple[str | None, str | None]] | None = None,
) -> str:
    width = term_width()
    sep = paint("═" * width, Style.CYAN)
    thin = paint("─" * width, Style.GRAY)
    palette = CLI_PALETTE_COLOR if use_color() else CLI_PALETTE_PLAIN
    lines: list[str] = [sep]

    cat_badge = f"[{category_short(detail.category)}]" if detail.category else ""
    lines.append(paint(f"{cat_badge} {detail.title}".strip(), Style.BOLD, Style.CYAN))

    meta_parts = [f"ID: {detail.post_id}", f"作者: {detail.author}"]
    if detail.pub_date:
        meta_parts.append(f"时间: {detail.pub_date}")
    if detail.total_pages > 1:
        meta_parts.append(f"页码: {detail.page}/{detail.total_pages}")
    all_imgs = detail.all_images()
    if all_imgs:
        meta_parts.append(f"图片: {len(all_imgs)} 张")
    if only_op:
        op_cnt = sum(1 for fl in detail.floors if fl.is_op)
        meta_parts.append(f"仅看楼主 ({op_cnt}/{len(detail.floors)} 楼)")
    if target_floor is not None:
        meta_parts.append(f"目标楼层: #{target_floor}")
    lines.append(paint("  ".join(meta_parts), Style.DIM))
    lines.append(paint(f"链接: {detail.link}", Style.BLUE))
    lines.append(sep)

    if fallback_note:
        lines.append(paint(f"提示: {fallback_note}", Style.YELLOW))
        lines.append(thin)

    if detail.lotteries:
        lines.extend(
            render_lottery_cards_cli(
                detail.lotteries,
                width=width,
                logged_in=detail.current_user is not None,
            )
        )
        lines.append(thin)

    if not detail.floors:
        lines.append(paint("（未能解析到正文内容，可能是页面结构变化或需要登录权限）", Style.YELLOW))
        return "\n".join(lines)

    rendered_img_ids: set[int] = set()
    floors_to_show = detail.floors if show_comments else detail.floors[:1]
    if only_op:
        floors_to_show = [fl for fl in floors_to_show if fl.is_op]

    target_tag = f"#{target_floor}" if target_floor is not None else None
    found_target = False

    if not floors_to_show:
        lines.append(
            paint(
                f"（第 {detail.page}/{detail.total_pages} 页暂无楼主发言，可翻页或移除 --only-op 查看全部回复）",
                Style.YELLOW,
            )
        )
        lines.append("")

    for idx, floor in enumerate(floors_to_show):
        if idx > 0:
            lines.append(thin)
        is_target = bool(target_tag and floor.floor == target_tag)
        if is_target:
            found_target = True
        prefix = paint("▸ ", Style.CYAN, Style.BOLD) if is_target else ""
        op_tag = paint(" [楼主]", Style.YELLOW, Style.BOLD) if floor.is_op else ""
        target_badge = paint(" [目标楼层]", Style.CYAN, Style.BOLD) if is_target else ""
        like_tag = ""
        if floor.like_count > 0 or floor.liked:
            liked_mark = " 已投喂" if floor.liked else ""
            like_tag = "  " + paint(f"🍗 {floor.like_count}{liked_mark}", Style.YELLOW)
        floor_header = (
            f"{prefix}{paint(floor.floor, Style.BOLD, Style.MAGENTA)} "
            f"{paint(floor.author, Style.GREEN, Style.BOLD)}{op_tag}{target_badge}"
        )
        if floor.time_str:
            floor_header += "  " + paint(floor.time_str, Style.DIM)
        if like_tag:
            floor_header += like_tag
        lines.append(floor_header)
        lines.append("")
        if floor.content:
            md_lines = render_markdown_lines(
                floor.content,
                width,
                palette=palette,
                indent="  ",
                images=floor.images,
            )
            for m_i, rl in enumerate(md_lines):
                lines.append(rl.text)
                if rl.image is not None and image_renderer is not None:
                    # Emit native terminal image right after the last line of this image's card
                    is_last_card_line = (
                        m_i + 1 >= len(md_lines) or md_lines[m_i + 1].image is not rl.image
                    )
                    if is_last_card_line and rl.image.index not in rendered_img_ids:
                        rendered_img_ids.add(rl.image.index)
                        seq, err_note = image_renderer(rl.image, max(24, width - 4))
                        if seq:
                            lines.append("  " + seq)
                        elif err_note:
                            lines.append("     " + paint(f"({err_note})", Style.DIM))
        else:
            lines.append("  " + paint("（无文字内容）", Style.DIM))
        lines.append("")

    if target_tag and not found_target:
        lines.append(
            paint(
                f"提示: 第 {detail.page} 页未找到 {target_tag}（可能已被删除、尚未达到该楼层或被 --only-op 过滤）",
                Style.YELLOW,
            )
        )

    if not show_comments and len(detail.floors) > 1:
        lines.append(paint(f"（已隐藏 {len(detail.floors) - 1} 条回复，移除 --no-comments 可查看）", Style.DIM))
    elif detail.page < detail.total_pages:
        lines.append(
            paint(
                f"下一页: nodeseek post {detail.post_id} -p {detail.page + 1} (共 {detail.total_pages} 页)",
                Style.DIM,
            )
        )

    return "\n".join(lines)


def render_checkin_result(result: CheckinResult) -> str:
    mode_label = "随机鸡腿" if result.random_mode else "固定 5 鸡腿"
    lines: list[str] = []

    if result.status == "success":
        lines.append(paint(f"✓ NodeSeek 签到成功！（模式: {mode_label}）", Style.GREEN, Style.BOLD))
        if result.gain is not None:
            lines.append(f"  本次获得: {paint(f'+{result.gain} 鸡腿', Style.YELLOW, Style.BOLD)}")
        if result.current is not None:
            lines.append(f"  当前总计: {paint(f'{result.current} 鸡腿', Style.CYAN, Style.BOLD)}")
        if result.message:
            lines.append(f"  返回信息: {result.message}")
    elif result.status == "already":
        lines.append(paint(f"ℹ 今日已签到（模式: {mode_label}）", Style.CYAN, Style.BOLD))
        if result.message:
            lines.append(f"  返回信息: {result.message}")
    elif result.status == "unauthorized":
        lines.append(paint("✗ 签到失败: Cookie 无效或已过期", Style.RED, Style.BOLD))
        lines.append(f"  详情: {result.message}")
        lines.append("  请重新运行 `nodeseek config import-curl` 更新 Cookie。")
    else:
        lines.append(paint(f"✗ 签到失败（HTTP {result.http_status}）", Style.RED, Style.BOLD))
        lines.append(f"  详情: {result.message}")

    return "\n".join(lines)


def render_categories(counts: dict[str, int], labels: dict[str, str]) -> str:
    lines = [paint("NodeSeek 板块分类（当前 RSS 统计）", Style.BOLD, Style.CYAN)]
    lines.append(paint("─" * 44, Style.GRAY))
    all_keys = list(labels.keys()) + [k for k in counts if k not in labels]
    for slug in all_keys:
        cn = labels.get(slug, slug)
        cnt = counts.get(slug, 0)
        color = CATEGORY_COLORS.get(slug, Style.CYAN)
        lines.append(f"  {paint(pad_display(slug, 14), color)} {pad_display(cn, 8)} {paint(f'{cnt} 篇', Style.DIM)}")
    lines.append("")
    lines.append(paint("用法示例: nodeseek list -c tech  或  nodeseek list -c 交易", Style.DIM))
    return "\n".join(lines)


def render_account_dashboard(dash: AccountDashboard, *, max_entries: int = 20) -> str:
    width = term_width()
    sep = paint("═" * width, Style.CYAN)
    thin = paint("─" * width, Style.GRAY)
    u = dash.user
    lines: list[str] = [sep]

    head = f"● {u.username} (UID: {u.member_id})  Lv.{u.rank}"
    if u.coin is not None:
        head += f"  鸡腿: {u.coin}"
    if u.stardust is not None:
        head += f"  星尘: {u.stardust}"
    if u.unread_count:
        detail_parts = u.unread_counts.summary_parts()
        unread_suffix = f" ({' · '.join(detail_parts)})" if detail_parts else ""
        head += f"  🔔 未读: {u.unread_count}{unread_suffix}"
    lines.append(paint(head, Style.GREEN, Style.BOLD))

    meta_parts: list[str] = []
    if u.n_post is not None:
        meta_parts.append(f"累计发帖: {u.n_post}")
    if u.n_comment is not None:
        meta_parts.append(f"累计评论: {u.n_comment}")
    if u.follows is not None and u.fans is not None:
        meta_parts.append(f"关注/粉丝: {u.follows}/{u.fans}")
    if u.collection_count is not None:
        meta_parts.append(f"收藏: {u.collection_count}")
    if u.created_at_str:
        meta_parts.append(f"注册: {u.created_at_str}")
    if meta_parts:
        lines.append(paint("  ".join(meta_parts), Style.DIM))

    lp = dash.level_progress
    if lp is not None:
        if lp.is_max:
            lines.append(
                f"升级进度: {paint(f'Lv.{lp.current_level}', Style.GREEN, Style.BOLD)}"
                f"{paint(f'（已达最高等级 · 当前 {lp.coin} 鸡腿）', Style.DIM)}"
            )
        else:
            pct = f"{lp.progress_ratio * 100:.1f}%"
            bar_w = 10
            filled = min(bar_w, max(0, int(lp.progress_ratio * bar_w)))
            bar = f"[{'█' * filled}{'░' * (bar_w - filled)}]"
            need_part = (
                f"还差 {paint(str(lp.coins_needed), Style.YELLOW, Style.BOLD)} 鸡腿"
                if lp.coins_needed > 0
                else paint("已达升级门槛", Style.GREEN, Style.BOLD)
            )
            lines.append(
                f"升级进度: {paint(f'Lv.{lp.current_level} → Lv.{lp.next_level}', Style.CYAN, Style.BOLD)}"
                f"  {paint(f'{lp.coin}/{lp.next_threshold}', Style.BOLD)} 鸡腿"
                f"  {need_part}"
                f"  {paint(bar, Style.CYAN)} {paint(pct, Style.DIM)}"
            )
    lines.append(sep)

    # Today's summary
    lines.append(paint(f"今日统计（{dash.date_bjt} · 北京时间）", Style.BOLD, Style.CYAN))
    lines.append(thin)
    net_sign = "+" if dash.today_net >= 0 else ""
    spend_str = f" / 支出 -{dash.today_spend}" if dash.today_spend else ""
    checkin_str = (
        paint(f"✓ 已签到 (+{dash.today_checkin_gain} 鸡腿)", Style.GREEN, Style.BOLD)
        if dash.today_checked_in
        else paint("○ 今日未签到（可运行 nodeseek checkin）", Style.YELLOW)
    )
    lines.append(
        f"  今日获取鸡腿 : {paint(f'+{dash.today_gain} 鸡腿', Style.YELLOW, Style.BOLD)}"
        f"（净变动 {net_sign}{dash.today_net}{spend_str}）"
    )
    lines.append(f"  今日签到     : {checkin_str}")
    post_full = dash.today_post_gain >= dash.post_coin_limit or dash.today_posts >= dash.post_reward_limit
    post_tag = f" {paint('✓已达上限', Style.GREEN, Style.BOLD)}" if post_full else ""
    cmt_full = dash.today_comment_gain >= dash.comment_coin_limit or dash.today_comments >= dash.comment_reward_limit
    cmt_tag = f" {paint('✓已达上限', Style.GREEN, Style.BOLD)}" if cmt_full else ""
    lines.append(
        f"  今日发帖     : {paint(f'{dash.today_posts}/{dash.post_reward_limit} 篇', Style.GREEN if post_full else Style.CYAN, Style.BOLD)}"
        f"（+{dash.today_post_gain}/{dash.post_coin_limit} 鸡腿）{post_tag}"
    )
    lines.append(
        f"  今日评论     : {paint(f'{dash.today_comments}/{dash.comment_reward_limit} 条', Style.GREEN if cmt_full else Style.BLUE, Style.BOLD)}"
        f"（+{dash.today_comment_gain}/{dash.comment_coin_limit} 鸡腿）{cmt_tag}"
    )
    if dash.today_other_gain:
        lines.append(f"  今日其他收益 : {paint(f'+{dash.today_other_gain} 鸡腿', Style.MAGENTA)}")

    lines.append("")
    entries_to_show = dash.today_entries if dash.today_entries else dash.recent_entries[:10]
    section_title = (
        f"今日鸡腿明细（共 {len(dash.today_entries)} 条 · 同 /credit 页面）"
        if dash.today_entries
        else "近期鸡腿明细（今日暂无变动 · 同 /credit 页面）"
    )
    lines.append(paint(section_title, Style.BOLD, Style.CYAN))
    lines.append(thin)

    if not entries_to_show:
        lines.append(paint("  （暂无鸡腿变动记录）", Style.DIM))
    else:
        for entry in entries_to_show[:max_entries]:
            t_disp = entry.time_local[11:] if (dash.today_entries and len(entry.time_local) >= 19) else entry.time_local
            delta_str = f"+{entry.delta}" if entry.delta >= 0 else str(entry.delta)
            d_color = Style.GREEN if entry.delta > 0 else (Style.RED if entry.delta < 0 else Style.DIM)
            lines.append(
                f"  {paint(pad_display(t_disp, 19 if not dash.today_entries else 8), Style.DIM)}  "
                f"{paint(pad_display(delta_str, 5, 'right'), d_color, Style.BOLD)}  "
                f"{paint(pad_display(f'余额 {entry.balance}', 11), Style.DIM)}  "
                f"{entry.reason}"
            )
        if len(entries_to_show) > max_entries:
            lines.append(paint(f"  ... 还有 {len(entries_to_show) - max_entries} 条记录", Style.DIM))

    lines.append("")
    lines.append(paint("注: 今日发帖/评论数基于 NodeSeek /credit 鸡腿流水统计（超出每日奖励上限的发帖/回帖不计入流水）。", Style.DIM))
    return "\n".join(lines)


def render_notifications_overview(
    counts: UnreadCounts,
    *,
    at_me: list[NotificationItem] | None = None,
    replies: list[NotificationItem] | None = None,
    conversations: list[MessageConversation] | None = None,
    unread_only: bool = False,
    limit: int = 15,
    base_url: str = "https://www.nodeseek.com",
) -> str:
    width = term_width()
    sep = paint("═" * width, Style.CYAN)
    thin = paint("─" * width, Style.GRAY)
    lines: list[str] = [sep]

    if counts.total > 0:
        badge = paint(f"● 未读 {counts.total} 条（{counts.summary_text()}）", Style.YELLOW, Style.BOLD)
    else:
        badge = paint("✓ 当前全部已读", Style.GREEN)
    lines.append(f"{paint('🔔 NodeSeek 通知中心', Style.BOLD, Style.CYAN)}  {badge}")
    lines.append(sep)

    def _slice(seq: list) -> tuple[list, int]:
        if limit and limit > 0 and len(seq) > limit:
            return seq[:limit], len(seq) - limit
        return seq, 0

    if at_me is not None:
        items = [x for x in at_me if not x.viewed] if unread_only else at_me
        shown, hidden = _slice(items)
        lines.append(paint(f"@我（未读 {counts.at_me} · 共 {len(items)} 条）", Style.BOLD, Style.MAGENTA))
        lines.append(thin)
        if not shown:
            lines.append(paint("  （暂无 @我 通知）", Style.DIM))
        else:
            for item in shown:
                dot = paint("●", Style.YELLOW, Style.BOLD) if not item.viewed else paint("○", Style.DIM)
                rel = format_relative_time(item.created_ts) or item.time_local[:16]
                floor_s = f"#{item.floor_id}" if item.floor_id else ""
                title_s = truncate_display(item.title, max(20, width - 36))
                who = paint(item.commenter_name, Style.GREEN, Style.BOLD if not item.viewed else "")
                title_p = paint(title_s, Style.BOLD) if not item.viewed else title_s
                lines.append(
                    f"  {dot} {who} 在《{title_p}》{paint(floor_s, Style.MAGENTA)} @了你  "
                    f"{paint(rel, Style.DIM)}"
                )
                lines.append(f"    {paint(f'ID:{item.id}  {item.link(base_url)}', Style.GRAY)}")
            if hidden:
                lines.append(paint(f"  ... 还有 {hidden} 条（使用 -n 0 显示全部）", Style.DIM))
        lines.append("")

    if replies is not None:
        items = [x for x in replies if not x.viewed] if unread_only else replies
        shown, hidden = _slice(items)
        lines.append(paint(f"主题回复（未读 {counts.reply} · 共 {len(items)} 条）", Style.BOLD, Style.CYAN))
        lines.append(thin)
        if not shown:
            lines.append(paint("  （暂无主题回复通知）", Style.DIM))
        else:
            for item in shown:
                dot = paint("●", Style.YELLOW, Style.BOLD) if not item.viewed else paint("○", Style.DIM)
                rel = format_relative_time(item.created_ts) or item.time_local[:16]
                floor_s = f"#{item.floor_id}" if item.floor_id else ""
                title_s = truncate_display(item.title, max(20, width - 36))
                who = paint(item.commenter_name, Style.GREEN, Style.BOLD if not item.viewed else "")
                title_p = paint(title_s, Style.BOLD) if not item.viewed else title_s
                lines.append(
                    f"  {dot} {who} 回复了《{title_p}》{paint(floor_s, Style.MAGENTA)}  "
                    f"{paint(rel, Style.DIM)}"
                )
                lines.append(f"    {paint(f'ID:{item.id}  {item.link(base_url)}', Style.GRAY)}")
            if hidden:
                lines.append(paint(f"  ... 还有 {hidden} 条（使用 -n 0 显示全部）", Style.DIM))
        lines.append("")

    if conversations is not None:
        convs = [c for c in conversations if not c.viewed] if unread_only else conversations
        shown, hidden = _slice(convs)
        lines.append(paint(f"私信 / 系统通知（未读 {counts.message} · 共 {len(convs)} 个会话）", Style.BOLD, Style.BLUE))
        lines.append(thin)
        if not shown:
            lines.append(paint("  （暂无私信或系统通知）", Style.DIM))
        else:
            for conv in shown:
                dot = paint("●", Style.YELLOW, Style.BOLD) if not conv.viewed else paint("○", Style.DIM)
                rel = format_relative_time(conv.latest_ts) or conv.time_local[:16]
                who_color = Style.YELLOW if conv.peer_id == 5230 or conv.peer_name == "系统通知" else Style.GREEN
                who = paint(conv.peer_name, who_color, Style.BOLD if not conv.viewed else "")
                uid_tag = paint(f"(UID:{conv.peer_id})", Style.DIM)
                dir_tag = paint("[我] ", Style.DIM) if conv.last_from_me else ""
                preview = truncate_display(conv.latest_preview or "（空消息）", max(20, width - 12))
                lines.append(f"  {dot} {who} {uid_tag}  {paint(rel, Style.DIM)}")
                lines.append(f"    {dir_tag}{paint(preview, Style.BOLD) if not conv.viewed else preview}")
            if hidden:
                lines.append(paint(f"  ... 还有 {hidden} 个会话（使用 -n 0 显示全部）", Style.DIM))
        lines.append("")

    lines.append(
        paint(
            "提示: `nodeseek notify talk <UID>` 查看私信对话 · `nodeseek notify read all` 全部已读 · `nodeseek notify watch` 实时提醒",
            Style.DIM,
        )
    )
    return "\n".join(lines)


def render_message_thread(
    thread: MessageThread,
    *,
    my_uid: int | None = None,
    limit: int = 30,
) -> str:
    width = term_width()
    sep = paint("═" * width, Style.CYAN)
    thin = paint("─" * width, Style.GRAY)
    lines: list[str] = [sep]

    rank_s = f"  Lv.{thread.peer_rank}" if thread.peer_rank else ""
    lines.append(
        paint(f"💬 与 {thread.peer_name} (UID: {thread.peer_id}{rank_s}) 的对话", Style.BOLD, Style.CYAN)
    )
    lines.append(sep)

    msgs = thread.messages[-limit:] if (limit and limit > 0 and len(thread.messages) > limit) else thread.messages
    if len(thread.messages) > len(msgs):
        lines.append(paint(f"  （已折叠更早的 {len(thread.messages) - len(msgs)} 条消息，使用 -n 0 查看全部）", Style.DIM))
        lines.append(thin)

    if not msgs:
        lines.append(paint("  （暂无消息记录）", Style.DIM))
    else:
        for idx, msg in enumerate(msgs):
            if idx > 0:
                lines.append(thin)
            is_me = my_uid is not None and msg.sender_id == my_uid
            sender_label = paint("我", Style.CYAN, Style.BOLD) if is_me else paint(thread.peer_name, Style.GREEN, Style.BOLD)
            unread_tag = paint(" [未读]", Style.YELLOW, Style.BOLD) if (not msg.viewed and not is_me) else ""
            time_s = paint(msg.time_local or msg.created_at, Style.DIM)
            lines.append(f"  {sender_label}{unread_tag}  {time_s}")
            lines.extend(_wrap_body(msg.content or "（空消息）", width, indent="    "))

    lines.append("")
    if thread.peer_id and thread.peer_id != 5230:
        lines.append(paint(f"回复私信: nodeseek notify send {thread.peer_id} <消息内容>", Style.DIM))
    return "\n".join(lines)


def render_user_space(
    profile: UserProfile | None,
    *,
    uid: int,
    tab: str = "posts",
    page: int = 1,
    total_pages: int = 1,
    discussions: list[UserDiscussion] | None = None,
    comments: list[UserComment] | None = None,
    list_notice: str = "",
    base_url: str = "https://www.nodeseek.com",
) -> str:
    """Render a user's profile and past posts or comments for CLI mode."""
    width = term_width()
    bar = paint("═" * width, Style.DIM)
    thin = paint("─" * width, Style.DIM)
    lines: list[str] = [bar]

    uname = profile.username if profile and profile.username else f"UID:{uid}"
    rank_s = f"Lv.{profile.rank}" if profile else ""
    lines.append(paint(f"👤 {uname} (UID:{uid}) {rank_s}".strip(), Style.BOLD, Style.CYAN))
    if profile is not None:
        meta: list[str] = []
        if profile.coin is not None:
            meta.append(f"鸡腿: {profile.coin}")
        if profile.stardust is not None:
            meta.append(f"星尘: {profile.stardust}")
        if profile.n_post is not None:
            meta.append(f"发帖: {profile.n_post}")
        if profile.n_comment is not None:
            meta.append(f"评论: {profile.n_comment}")
        if profile.follows is not None and profile.fans is not None:
            meta.append(f"关注/粉丝: {profile.follows}/{profile.fans}")
        if profile.created_at_str or profile.created_at:
            meta.append(f"注册: {profile.created_at_str or profile.created_at[:10]}")
        if meta:
            lines.append("  " + "  ·  ".join(meta))
        if profile.bio:
            lines.append(paint(f"  简介: {profile.bio}", Style.DIM))
    lines.append(paint(f"  主页: {base_url.rstrip('/')}/space/{uid}", Style.BLUE))
    lines.append(bar)

    base_idx = (max(1, page) - 1) * 15
    if tab == "comments":
        cmts = comments or []
        lines.append(paint(f"历史评论（第 {page}/{total_pages} 页 · 本页 {len(cmts)} 条）", Style.BOLD, Style.CYAN))
        lines.append(thin)
        if not cmts:
            if list_notice:
                lines.append(paint(f"  {list_notice}", Style.YELLOW))
            else:
                lines.append(paint("  （暂无公开评论）", Style.DIM))
        else:
            for i, c in enumerate(cmts, start=1):
                fl_s = f"#{c.floor_id}" if c.floor_id > 0 else "#0"
                lines.append(
                    f"  {paint(f'{base_idx + i:>3}.', Style.DIM)} "
                    f"{paint(fl_s, Style.MAGENTA, Style.BOLD)} "
                    f"{paint(c.title, Style.BOLD)} {paint(f'(#{c.post_id})', Style.DIM)}"
                )
                if c.text:
                    lines.append(f"       {paint('↳ ' + truncate_display(c.text, max(20, width - 10)), Style.DIM)}")
    else:
        discs = discussions or []
        lines.append(paint(f"过往发帖（第 {page}/{total_pages} 页 · 本页 {len(discs)} 篇）", Style.BOLD, Style.CYAN))
        lines.append(thin)
        if not discs:
            if list_notice:
                lines.append(paint(f"  {list_notice}", Style.YELLOW))
            else:
                lines.append(paint("  （暂无公开帖子）", Style.DIM))
        else:
            for i, d in enumerate(discs, start=1):
                rk = f" [Lv.{d.rank}]" if 1 <= d.rank <= 6 else (" [私有]" if d.rank == 255 else "")
                lines.append(
                    f"  {paint(f'{base_idx + i:>3}.', Style.DIM)} "
                    f"{paint(d.title, Style.BOLD)}"
                    f"{paint(rk, Style.YELLOW) if rk else ''}  "
                    f"{paint(d.link(base_url), Style.BLUE)}"
                )

    lines.append("")
    other_tab = "posts" if tab == "comments" else "comments"
    lines.append(
        paint(f"提示: nodeseek user {uid} --tab {other_tab} -p 1  ·  nodeseek post <帖子ID>", Style.DIM)
    )
    return "\n".join(lines)
