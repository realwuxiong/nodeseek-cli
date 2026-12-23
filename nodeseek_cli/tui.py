"""Full-screen Codex/Antigravity-style interactive TUI for NodeSeek."""

from __future__ import annotations

import codecs
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from nodeseek_cli.autocheckin import (
    AutoCheckinError,
    AutoCheckinStatus,
    disable_auto_checkin,
    enable_auto_checkin,
    get_auto_checkin_logs,
    get_auto_checkin_status,
    normalize_delay_minutes,
    normalize_time_str,
    toggle_auto_checkin,
)
from nodeseek_cli.client import (
    AuthRequiredError,
    CloudflareChallengeError,
    LoginStatus,
    NodeSeekClient,
    NodeSeekError,
)
from nodeseek_cli.config import (
    MAX_TOTAL_LOG_BYTES,
    append_checkin_history,
    append_cli_log,
    clear_config,
    extract_headers_from_curl,
    format_byte_size,
    load_checkin_history,
    load_config,
    mask_cookie,
    save_config,
    save_list_cache,
)
from nodeseek_cli.images import (
    EncodedImage,
    ImageRenderError,
    SUPPORTED_PROTOCOLS,
    clear_kitty_images,
    detect_image_protocol,
    encode_image_for_protocol,
    encode_image_with_metrics,
    fetch_image,
    has_pillow,
    parse_image_probe_reply,
    protocol_display_name,
    terminal_probe_sequences,
)
from nodeseek_cli.markdown_render import (
    MarkdownPalette,
    render_markdown_lines,
)
from nodeseek_cli.parsers import (
    CATEGORY_LABELS,
    POSTABLE_CATEGORIES,
    POST_RANK_OPTIONS,
    AccountDashboard,
    LotteryInfo,
    MessageConversation,
    MessageThread,
    NotificationItem,
    PostDetail,
    PostFloor,
    PostImage,
    PostSummary,
    UnreadCounts,
    UserComment,
    UserDiscussion,
    UserProfile,
    category_short,
    extract_post_id,
    extract_post_target_floor,
    floor_to_page,
    format_count,
    format_relative_time,
    normalize_category,
    normalize_post_rank,
    normalize_sort_by,
    post_rank_label,
    sort_label,
)
from nodeseek_cli.ui import (
    char_width,
    display_width,
    format_lottery_my_status,
    pad_display,
    truncate_display,
)
from nodeseek_cli.updater import (
    UpdateError,
    UpdateInfo,
    check_for_updates,
    perform_update,
)


# ANSI Styling & Adaptive Light/Dark Theme Palettes
ESC = "\x1b"
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REVERSE = "\x1b[7m"


@dataclass(frozen=True)
class ThemePalette:
    name: str
    text: str          # Primary text (always "" = terminal default foreground!)
    muted: str         # Secondary / metadata text
    divider: str       # Subtle horizontal separator
    accent: str        # Borders / primary highlight
    blue: str          # Links / tech / popup border
    green: str         # Author / success / logged-in
    yellow: str        # Commands / warnings / trade
    magenta: str       # Floor numbers / info
    red: str           # Error / expose
    sel_bg: str        # Selected list row highlight
    tab_active: str    # Active category tab pill
    popup_bg: str      # Slash command popup row background
    popup_sel: str     # Slash command popup selected row
    sel_uses_reverse: bool = False

    def cat_color(self, slug: str) -> str:
        mapping = {
            "daily": self.accent,
            "tech": self.blue,
            "info": self.magenta,
            "review": self.green,
            "trade": self.yellow,
            "inside": self.magenta,
            "carpool": self.yellow,
            "life": self.green,
            "dev": self.blue,
            "photo-share": self.magenta,
            "expose": self.red,
            "promotion": self.yellow,
            "sandbox": self.muted,
            "meaningless": self.muted,
        }
        return mapping.get(slug.lower(), self.accent)


# Tailored for white / light terminal backgrounds (deep, crisp contrast)
LIGHT_THEME = ThemePalette(
    name="light",
    text="",                       # Terminal default foreground (black/dark ink)
    muted="\x1b[38;5;241m",        # Dark neutral gray
    divider="\x1b[38;5;249m",      # Soft gray line
    accent="\x1b[38;5;24m",        # Deep teal-blue
    blue="\x1b[38;5;25m",          # Deep blue
    green="\x1b[38;5;28m",         # Forest green
    yellow="\x1b[38;5;130m",       # Rich ochre / amber (legible on white!)
    magenta="\x1b[38;5;90m",       # Deep plum
    red="\x1b[38;5;160m",          # Deep crimson
    sel_bg="\x1b[48;5;254m",       # Soft light gray highlight
    tab_active="\x1b[48;5;25m\x1b[97m\x1b[1m",
    popup_bg="\x1b[48;5;255m",     # Very light gray card
    popup_sel="\x1b[48;5;25m\x1b[97m",
    sel_uses_reverse=False,
)

# Tailored for black / dark terminal backgrounds
DARK_THEME = ThemePalette(
    name="dark",
    text="",                       # Terminal default foreground (white/light ink)
    muted="\x1b[38;5;245m",
    divider="\x1b[38;5;239m",
    accent="\x1b[38;5;81m",
    blue="\x1b[38;5;75m",
    green="\x1b[38;5;114m",
    yellow="\x1b[38;5;221m",
    magenta="\x1b[38;5;176m",
    red="\x1b[38;5;203m",
    sel_bg="\x1b[48;5;237m",
    tab_active="\x1b[48;5;31m\x1b[97m\x1b[1m",
    popup_bg="\x1b[48;5;235m",
    popup_sel="\x1b[48;5;24m\x1b[97m",
    sel_uses_reverse=False,
)

# Terminal-native fallback when background color cannot be probed (works on BOTH light & dark!)
ADAPTIVE_THEME = ThemePalette(
    name="adaptive",
    text="",                       # Terminal default foreground
    muted="\x1b[2m",               # Terminal dim
    divider="\x1b[2m",
    accent="\x1b[36m",             # Standard ANSI cyan (tuned by user's terminal theme)
    blue="\x1b[34m",               # Standard ANSI blue
    green="\x1b[32m",              # Standard ANSI green
    yellow="\x1b[33m",             # Standard ANSI yellow
    magenta="\x1b[35m",            # Standard ANSI magenta
    red="\x1b[31m",                # Standard ANSI red
    sel_bg=REVERSE,                # Reverse video guarantees contrast on any background!
    tab_active=f"{REVERSE}{BOLD}",
    popup_bg="",
    popup_sel=f"{REVERSE}{BOLD}",
    sel_uses_reverse=True,
)


def parse_osc11_theme(response: str) -> str | None:
    """Parse terminal OSC 11 background color reply (`rgb:RRRR/GGGG/BBBB`) into 'light' or 'dark'."""
    m = re.search(r"rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})", response)
    if not m:
        return None
    vals: list[float] = []
    for comp in m.groups():
        max_v = float((1 << (4 * len(comp))) - 1)
        vals.append(int(comp, 16) / max_v)
    # Perceived relative luminance (ITU-R BT.709)
    lum = 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
    return "light" if lum >= 0.5 else "dark"


def detect_env_theme(env: dict[str, str] | None = None) -> str | None:
    """Detect light/dark theme from COLORFGBG environment variable if present."""
    environ = env if env is not None else os.environ
    colorfgbg = environ.get("COLORFGBG", "").strip()
    if not colorfgbg or ";" not in colorfgbg:
        return None
    try:
        bg_idx = int(colorfgbg.split(";")[-1])
    except ValueError:
        return None
    # ANSI 0-6, 8 are dark; 7 (white/light gray), 15 (bright white) are light
    if bg_idx in (7, 15) or (9 <= bg_idx <= 14):
        return "light"
    if 0 <= bg_idx <= 8:
        return "dark"
    return None


def query_osc11_theme(fd: int, timeout: float = 0.08) -> str | None:
    """Query terminal background color via OSC 11 while stdin is in raw mode."""
    try:
        os.write(sys.stdout.fileno(), b"\x1b]11;?\x07")
    except OSError:
        return None
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rem = max(0.005, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            break
        try:
            chunk = os.read(fd, 256)
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
        if b"\x07" in buf or b"\x1b\\" in buf:
            break
    if not buf:
        return None
    return parse_osc11_theme(buf.decode("ascii", errors="ignore"))


def resolve_theme(mode: str, detected: str | None = None) -> ThemePalette:
    m = (mode or "auto").lower()
    if m == "light":
        return LIGHT_THEME
    if m == "dark":
        return DARK_THEME
    if detected == "light":
        return LIGHT_THEME
    if detected == "dark":
        return DARK_THEME
    return ADAPTIVE_THEME


def theme_to_markdown_palette(t: ThemePalette) -> MarkdownPalette:
    """Build a MarkdownPalette harmonized with the active light/dark/adaptive TUI theme."""
    return MarkdownPalette(
        enabled=True,
        text=t.text,
        muted=t.muted,
        divider=t.divider,
        heading1=f"{BOLD}{t.accent}",
        heading2=f"{BOLD}{t.accent}",
        heading3=f"{BOLD}{t.blue}",
        heading4=f"{BOLD}{t.magenta}",
        link=t.blue,
        code_inline=t.yellow,
        code_block=t.accent,
        code_border=t.divider,
        quote_bar=t.accent,
        quote_text=t.muted,
        list_bullet=t.accent,
        table_border=t.divider,
        table_header=f"{BOLD}{t.accent}",
        mention=t.green,
        sticker=t.yellow,
        image_badge=f"{BOLD}{t.magenta}",
        image_hint=t.accent,
    )


CATEGORY_TABS: list[tuple[str, str]] = [
    ("", "全部"),
    ("daily", "日常"),
    ("tech", "技术"),
    ("trade", "交易"),
    ("review", "测评"),
    ("info", "情报"),
    ("inside", "内版"),
    ("carpool", "拼车"),
    ("life", "生活"),
    ("dev", "开发"),
    ("photo-share", "贴图"),
    ("expose", "曝光"),
    # Folded by default behind '»'; accessible via Right arrow, horizontal scroll, clicking '»', or /cat
    ("promotion", "推广"),
    ("sandbox", "沙盒"),
    ("meaningless", "水贴"),
]

COLLAPSED_CATEGORY_SLUGS: frozenset[str] = frozenset({"promotion", "sandbox", "meaningless"})


def compute_visible_tab_window(
    tabs: list[tuple[str, str]],
    active_idx: int,
    scroll: int,
    avail_w: int,
    collapsed_slugs: frozenset[str] | set[str] | None = None,
) -> tuple[int, int]:
    """Compute [start, end) slice of category tabs fitting in avail_w while keeping active_idx visible.

    Trailing tabs whose slugs are in collapsed_slugs remain hidden behind the right '»' indicator
    unless one of them is currently active.
    """
    n = len(tabs)
    if n == 0:
        return 0, 0
    active = max(0, min(active_idx, n - 1))
    collapsed = COLLAPSED_CATEGORY_SLUGS if collapsed_slugs is None else collapsed_slugs

    primary_end = n
    while primary_end > 0 and tabs[primary_end - 1][0] in collapsed:
        primary_end -= 1
    limit = primary_end if (primary_end > 0 and active < primary_end) else n

    widths = [display_width(f" {label} ") for _, label in tabs]

    def _window_width(s: int, e: int) -> int:
        if e <= s:
            return 0
        total = sum(widths[s:e]) + (e - s - 1)
        if s > 0:
            total += 2  # "« "
        if e < n:
            total += 2  # " »"
        return total

    if _window_width(0, limit) <= avail_w:
        return 0, limit

    def _max_end(s: int) -> int:
        e = s + 1
        while e < limit and _window_width(s, e + 1) <= avail_w:
            e += 1
        return e

    s = min(max(0, scroll), active)
    e = _max_end(s)
    while active >= e and s < active:
        s += 1
        e = _max_end(s)

    # If anchored at the right edge of the visible range, pull start left as far as fits
    if e == limit:
        while s > 0 and _window_width(s - 1, limit) <= avail_w:
            s -= 1

    return s, e

NOTIFY_TABS: list[tuple[str, str]] = [
    ("at_me", "@我"),
    ("reply", "主题回复"),
    ("message", "私信/系统"),
]

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


@dataclass(frozen=True)
class SlashCommand:
    name: str
    usage: str
    desc: str
    needs_arg: bool = False
    aliases: tuple[str, ...] = ()


SLASH_COMMANDS: list[SlashCommand] = [
    SlashCommand("/new", "/new [板块]", "发布新帖子（支持 Markdown、多行输入、选板块/权限与 $EDITOR）", aliases=("/post", "/compose", "/publish")),
    SlashCommand("/edit", "/edit [#楼层] [新内容]", "编辑自己的帖子或修改指定楼层评论（在帖子页使用）", aliases=("/modify",)),
    SlashCommand("/like", "/like [#楼层] [y|quota]", "投喂鸡腿给当前帖子或指定楼层（/like quota 查免费额度）", aliases=("/tip", "/feed", "/jt", "/加鸡腿")),
    SlashCommand("/user", "/user [用户名或UID]", "查看用户主页、过往发帖与历史评论（也可直接点击用户名）", aliases=("/u", "/space", "/profile")),
    SlashCommand("/notify", "/notify [at|reply|msg|read|bell]", "查看通知中心（@我/回复/私信），支持未读实时提醒与标记已读", aliases=("/notif", "/inbox", "/msg", "/bell")),
    SlashCommand("/checkin", "/checkin", "每日签到（默认随机鸡腿；/checkin fixed 为固定 5 鸡腿）", aliases=("/qd", "/signin")),
    SlashCommand("/autocheckin", "/autocheckin [on|off|HH:MM]", "后台自动签到快捷查看与开关（默认每天 00:00 + 0~30分随机）", aliases=("/auto", "/ac")),
    SlashCommand("/reply", "/reply [#楼层] <内容>", "在当前帖子发表评论（帖子页也可直接输入发送）", needs_arg=True, aliases=("/r", "/comment")),
    SlashCommand("/image", "/image [编号|kitty|iterm2|sixel|auto|off]", "原生协议高清查看帖子图片（或切换图片协议）", aliases=("/img",)),
    SlashCommand("/login", "/login [Cookie或cURL]", "登录配置：粘贴 Cookie 或浏览器 Copy as cURL", aliases=("/auth",)),
    SlashCommand("/status", "/status", "账号状态、今日发帖/评论数与鸡腿收益明细（同 /credit）", aliases=("/me", "/whoami", "/credit")),
    SlashCommand("/cat", "/cat <分类>", "按板块筛选（如 /cat tech、/cat 交易、/cat all）", needs_arg=True, aliases=("/c",)),
    SlashCommand("/sort", "/sort [post|reply]", "切换排序：最新发布(post/新帖子) 或 最新更新(reply/新评论)", aliases=("/so",)),
    SlashCommand("/search", "/search [关键词]", "官方全站搜索帖子（支持当前板块、排序与翻页；留空清除）", needs_arg=True, aliases=("/s",)),
    SlashCommand("/open", "/open <帖子ID[#楼层]> [页码|last]", "直接打开指定帖子 ID 或链接（支持 #楼层 或 last 尾页）", needs_arg=True, aliases=("/o",)),
    SlashCommand("/op", "/op [on|off|next|prev]", "只看楼主开关（/op next 查找下一处楼主回复，帖子页也可点 [只看楼主]）", aliases=("/lz", "/onlyop", "/author")),
    SlashCommand("/floor", "/floor <#楼层|0|last>", "直达当前帖指定楼层（如 /f 88、/f #0、/f last）", needs_arg=True, aliases=("/f", "/fl", "/goto", "/g")),
    SlashCommand("/last", "/last", "直达最后一页（帖子页自动滚到最新楼层；列表/主页亦可直达尾页）", aliases=("/end", "/tail")),
    SlashCommand("/first", "/first", "直达第 1 页顶部（帖子页回到 #0 主楼）", aliases=("/top",)),
    SlashCommand("/lottery", "/lottery", "查看/刷新当前抽奖贴的开奖时间、参与人数、是否已参与及中奖名单", aliases=("/lucky", "/抽奖")),
    SlashCommand("/page", "/page <页码>", "跳转到指定页（首页列表翻页 / 帖子评论翻页）", needs_arg=True, aliases=("/p",)),
    SlashCommand("/next", "/next", "下一页（首页列表下一页 / 帖子评论下一页）", aliases=("/n",)),
    SlashCommand("/prev", "/prev", "上一页（首页列表上一页 / 帖子评论上一页）", aliases=("/pr",)),
    SlashCommand("/refresh", "/refresh", "刷新当前帖子列表或评论内容", aliases=("/rf",)),
    SlashCommand("/theme", "/theme [light|dark|auto]", "切换界面配色（白底用 light，黑底用 dark，自动检测用 auto）", aliases=("/t",)),
    SlashCommand("/mouse", "/mouse", "开关鼠标点击与滚轮捕获（关闭后可直接拖选复制文字）", aliases=("/m",)),
    SlashCommand("/history", "/history", "查看本地签到历史记录"),
    SlashCommand("/update", "/update [now]", "检查版本更新（/update now 一键更新到最新版）", aliases=("/upgrade",)),
    SlashCommand("/back", "/back", "返回上一级页面", aliases=("/b",)),
    SlashCommand("/home", "/home [all]", "一键直接回到主页帖子列表（加 all 重置分类与搜索回第 1 页）", aliases=("/index", "/main", "/首页")),
    SlashCommand("/logout", "/logout", "退出并清除本地保存的 Cookie"),
    SlashCommand("/help", "/help", "显示快捷键与全部命令帮助", aliases=("/h",)),
    SlashCommand("/exit", "/exit | /quit", "退出 NodeSeek CLI", aliases=("/quit", "/q")),
]


COMPOSE_SLASH_COMMANDS: list[SlashCommand] = [
    SlashCommand("/send", "/send", "立即发布当前帖子草稿", aliases=("/publish", "/submit")),
    SlashCommand("/editor", "/editor", "打开外部编辑器（$EDITOR / nano / vi）编写长文", aliases=("/edit",)),
    SlashCommand("/title", "/title [新标题]", "修改或聚焦帖子标题", aliases=("/t",)),
    SlashCommand("/cat", "/cat <板块>", "切换发帖板块（如 /cat tech、/cat 交易、/cat inside）", needs_arg=True, aliases=("/c",)),
    SlashCommand("/rank", "/rank [0|1..6|255]", "切换可见权限（公开 / Lv1~6 / 私有）", aliases=("/perm",)),
    SlashCommand("/undo", "/undo", "删除正文最后一行", aliases=("/del",)),
    SlashCommand("/clear", "/clear", "清空当前标题与正文草稿", aliases=("/reset",)),
    SlashCommand("/back", "/back", "返回上一页面（草稿保留）", aliases=("/b",)),
    SlashCommand("/home", "/home", "一键直接回到主页帖子列表（草稿保留）", aliases=("/index", "/main", "/首页")),
]


def match_slash_commands(text: str, commands: list[SlashCommand] | None = None) -> list[SlashCommand]:
    """Return slash commands matching the current input buffer."""
    if not text.startswith("/"):
        return []
    pool = commands if commands is not None else SLASH_COMMANDS
    head = text.split(" ", 1)[0].lower()
    if " " in text:
        # Already typing arguments; only show exact matching command as hint
        exact = [c for c in pool if c.name == head or head in c.aliases]
        return exact
    if head == "/":
        return list(pool)
    exact_matches: list[SlashCommand] = []
    prefix_matches: list[SlashCommand] = []
    for cmd in pool:
        if cmd.name == head or head in cmd.aliases:
            exact_matches.append(cmd)
        elif cmd.name.startswith(head) or any(a.startswith(head) for a in cmd.aliases):
            prefix_matches.append(cmd)
    return exact_matches + prefix_matches


def _wrap_text_cjk(text: str, max_width: int) -> list[str]:
    """Wrap text respecting CJK double-width characters and existing newlines."""
    avail = max(12, max_width)
    out: list[str] = []
    for raw_line in text.splitlines() or [""]:
        if not raw_line:
            out.append("")
            continue
        cur = ""
        cur_w = 0
        for ch in raw_line:
            cw = char_width(ch)
            if cur_w + cw > avail and cur:
                out.append(cur)
                cur = ch
                cur_w = cw
            else:
                cur += ch
                cur_w += cw
        if cur:
            out.append(cur)
    return out


class KeyReader:
    """Incremental non-blocking UTF-8 + ANSI escape sequence key decoder."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._buf = bytearray()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._in_paste = False
        self._paste_buf: list[str] = []
        self._in_osc = False
        self._osc_buf = bytearray()
        self._osc_started_at = 0.0

    def read_events(self, timeout: float = 0.06) -> list[tuple[str, Any]]:
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if ready:
            try:
                chunk = os.read(self.fd, 4096)
                if chunk:
                    self._buf.extend(chunk)
            except OSError:
                pass
        return self._drain()

    def _drain(self) -> list[tuple[str, Any]]:
        events: list[tuple[str, Any]] = []
        while self._buf:
            # Handle OSC sequence (e.g. terminal OSC 11 background color reply: ESC ] 11;rgb:... BEL/ST)
            if self._in_osc:
                term_idx = -1
                term_len = 0
                for i in range(len(self._buf)):
                    if self._buf[i] == 0x07:  # BEL
                        term_idx = i
                        term_len = 1
                        break
                    if self._buf[i] == 0x1B and i + 1 < len(self._buf) and self._buf[i + 1] == ord("\\"):  # ST
                        term_idx = i
                        term_len = 2
                        break
                if term_idx != -1:
                    self._osc_buf.extend(self._buf[:term_idx])
                    del self._buf[: term_idx + term_len]
                    body = self._osc_buf.decode("ascii", errors="ignore")
                    self._osc_buf.clear()
                    self._in_osc = False
                    events.append(("osc", body))
                    continue
                # Hold trailing ESC in case ST (`ESC \`) is split across reads
                if self._buf.endswith(b"\x1b"):
                    if len(self._buf) > 1:
                        self._osc_buf.extend(self._buf[:-1])
                        del self._buf[:-1]
                else:
                    self._osc_buf.extend(self._buf)
                    self._buf.clear()
                # Safety cap so a malformed unterminated OSC can never stall input
                if len(self._osc_buf) > 512 or (time.monotonic() - self._osc_started_at) > 1.0:
                    self._osc_buf.clear()
                    self._in_osc = False
                break

            # Handle bracketed paste buffer
            if self._in_paste:
                end_idx = self._buf.find(b"\x1b[201~")
                if end_idx != -1:
                    data = bytes(self._buf[:end_idx])
                    del self._buf[: end_idx + 6]
                    self._paste_buf.append(data.decode("utf-8", errors="replace"))
                    pasted = "".join(self._paste_buf)
                    self._paste_buf.clear()
                    self._in_paste = False
                    events.append(("paste", pasted))
                    continue
                # Wait briefly if escape tail could be split
                if len(self._buf) > 6:
                    keep = 6
                    data = bytes(self._buf[:-keep])
                    del self._buf[:-keep]
                    self._paste_buf.append(data.decode("utf-8", errors="replace"))
                break

            b0 = self._buf[0]
            if b0 == 0x1B:  # ESC
                if len(self._buf) == 1:
                    # Wait briefly to distinguish standalone ESC from CSI sequence
                    r, _, _ = select.select([self.fd], [], [], 0.02)
                    if r:
                        try:
                            more = os.read(self.fd, 4096)
                            if more:
                                self._buf.extend(more)
                                continue
                        except OSError:
                            pass
                    del self._buf[0]
                    events.append(("key", "ESC"))
                    continue

                if self._buf.startswith(b"\x1b[200~"):
                    del self._buf[:6]
                    self._in_paste = True
                    self._paste_buf.clear()
                    continue

                if len(self._buf) >= 2 and self._buf[1] in (ord("]"), ord("P"), ord("_"), ord("^"), ord("X")):
                    del self._buf[:2]
                    self._in_osc = True
                    self._osc_buf.clear()
                    self._osc_started_at = time.monotonic()
                    continue

                if len(self._buf) >= 2 and self._buf[1] in (ord("["), ord("O")):
                    seq = self._consume_escape_seq()
                    if seq is None:
                        break
                    evt = self._map_escape_seq(seq)
                    if evt is not None:
                        events.append(evt)
                    continue

                # Alt+key or unknown escape
                del self._buf[:2]
                continue

            if b0 == 0x03:  # Ctrl+C
                del self._buf[0]
                events.append(("key", "CTRL_C"))
            elif b0 == 0x04:  # Ctrl+D
                del self._buf[0]
                events.append(("key", "CTRL_D"))
            elif b0 == 0x15:  # Ctrl+U (clear line)
                del self._buf[0]
                events.append(("key", "CTRL_U"))
            elif b0 == 0x12:  # Ctrl+R (refresh)
                del self._buf[0]
                events.append(("key", "CTRL_R"))
            elif b0 == 0x01:  # Ctrl+A (home)
                del self._buf[0]
                events.append(("key", "HOME"))
            elif b0 == 0x05:  # Ctrl+E (end)
                del self._buf[0]
                events.append(("key", "END"))
            elif b0 in (0x0D, 0x0A):
                del self._buf[0]
                events.append(("key", "ENTER"))
            elif b0 == 0x09:
                del self._buf[0]
                events.append(("key", "TAB"))
            elif b0 in (0x7F, 0x08):
                del self._buf[0]
                events.append(("key", "BACKSPACE"))
            elif b0 < 0x20:
                del self._buf[0]
            else:
                # UTF-8 character
                char_len = self._utf8_len(b0)
                if len(self._buf) < char_len:
                    break
                raw = bytes(self._buf[:char_len])
                del self._buf[:char_len]
                ch = raw.decode("utf-8", errors="replace")
                if ch:
                    events.append(("char", ch))
        return events

    @staticmethod
    def _utf8_len(first_byte: int) -> int:
        if first_byte < 0x80:
            return 1
        if (first_byte & 0xE0) == 0xC0:
            return 2
        if (first_byte & 0xF0) == 0xE0:
            return 3
        if (first_byte & 0xF8) == 0xF0:
            return 4
        return 1

    def _consume_escape_seq(self) -> bytes | None:
        # CSI: ESC [ params final (0x40..0x7E), SS3: ESC O final
        if len(self._buf) < 3:
            return None
        if self._buf[1] == ord("O"):
            seq = bytes(self._buf[:3])
            del self._buf[:3]
            return seq
        for i in range(2, min(len(self._buf), 32)):
            if 0x40 <= self._buf[i] <= 0x7E:
                seq = bytes(self._buf[: i + 1])
                del self._buf[: i + 1]
                return seq
        if len(self._buf) >= 32:
            seq = bytes(self._buf[:32])
            del self._buf[:32]
            return seq
        return None

    @staticmethod
    def _map_escape_seq(seq: bytes) -> tuple[str, Any] | None:
        # Primary Device Attributes (DA1) reply: \x1b[?...c (used to detect Sixel support)
        if seq.startswith(b"\x1b[?") and seq.endswith(b"c"):
            return ("da1", seq.decode("ascii", errors="ignore"))

        # SGR mouse events: \x1b[<btn;col;rowM (press/wheel) / \x1b[<btn;col;rowm (release)
        if seq.startswith(b"\x1b[<"):
            try:
                is_press = seq.endswith(b"M")
                inner = seq[3:-1].decode("ascii")
                parts = inner.split(";")
                btn = int(parts[0])
                col = int(parts[1]) if len(parts) > 1 else 1
                row = int(parts[2]) if len(parts) > 2 else 1
                if btn == 64:
                    return ("key", "WHEEL_UP")
                if btn == 65:
                    return ("key", "WHEEL_DOWN")
                if btn == 66:
                    return ("key", "WHEEL_LEFT")
                if btn == 67:
                    return ("key", "WHEEL_RIGHT")
                if is_press and (btn & 0x63) == 0:  # Left mouse button click (ignore motion/drag bit 32)
                    return ("mouse_click", (col, row))
                if is_press and (btn & 0x63) == 2:  # Right mouse button click
                    return ("mouse_right_click", (col, row))
            except Exception:
                return None
            return None

        mapping = {
            b"\x1b[A": "UP",
            b"\x1bOA": "UP",
            b"\x1b[B": "DOWN",
            b"\x1bOB": "DOWN",
            b"\x1b[C": "RIGHT",
            b"\x1bOC": "RIGHT",
            b"\x1b[D": "LEFT",
            b"\x1bOD": "LEFT",
            b"\x1b[H": "HOME",
            b"\x1bOH": "HOME",
            b"\x1b[1~": "HOME",
            b"\x1b[F": "END",
            b"\x1bOF": "END",
            b"\x1b[4~": "END",
            b"\x1b[3~": "DELETE",
            b"\x1b[5~": "PGUP",
            b"\x1b[6~": "PGDN",
            b"\x1b[Z": "SHIFT_TAB",
        }
        name = mapping.get(seq)
        return ("key", name) if name else None


class NodeSeekTUI:
    """Interactive full-screen NodeSeek terminal client."""

    def __init__(
        self,
        *,
        initial_category: str = "",
        initial_keyword: str = "",
        theme_override: str = "",
        sort_override: str = "",
        timeout: int = 15,
    ) -> None:
        self.timeout = timeout
        self.cfg = load_config()
        self.client = NodeSeekClient(self.cfg, timeout=self.timeout)
        self.theme_mode: str = (theme_override or self.cfg.effective_theme()).lower()
        self._detected_bg: str | None = detect_env_theme()
        self.theme: ThemePalette = resolve_theme(self.theme_mode, self._detected_bg)
        norm_sort = normalize_sort_by(sort_override) if sort_override else None
        self.sort_by: str = norm_sort or self.cfg.effective_sort_by()

        # Navigation & data state
        self.view: str = "list"  # "list" | "post" | "notifications" | "message_thread" | "help" | "history" | "login" | "status" | "autocheckin"
        self.prev_view: str = "list"
        self._post_return_view: str = "list"
        self._pending_target_floor: int | None = None
        self.all_posts: list[PostSummary] = []
        self.posts: list[PostSummary] = []
        self.tab_index: int = 0
        self.tab_scroll: int = 0
        if initial_category:
            norm = normalize_category(initial_category)
            for idx, (slug, _) in enumerate(CATEGORY_TABS):
                if slug == norm:
                    self.tab_index = idx
                    break
        self.search_keyword: str = initial_keyword.strip()
        self.selected_idx: int = 0
        self.list_scroll: int = 0
        self.list_page: int = 1
        self.list_total_pages: int = 1
        self.list_source: str = "web"  # "web" | "search" | "rss"
        self._list_req_id: int = 0

        # Post detail view state
        self.current_post: PostDetail | None = None
        self.post_scroll: int = 0
        self.post_only_op: bool = False
        self._pending_scroll_to_last_floor: bool = False
        self._op_scan_req_id: int = 0
        self._post_lotteries_cache: dict[int, list[LotteryInfo]] = {}
        self._lottery_req_id: int = 0
        self.post_rendered_lines: list[str] = []
        self.post_floor_line_starts: list[tuple[int, PostFloor]] = []
        self.post_line_floor_map: list[int] = []
        self.post_line_image_map: list[PostImage | None] = []
        self.post_line_author_map: list[tuple[int, int, int | None, str] | None] = []
        self.post_render_width: int = 0
        self.selected_floor_idx: int = -1  # -1 means no specific floor selected

        # Native terminal image viewer & inline post image state
        self.image_protocol_mode: str = self.cfg.effective_image_protocol()
        self._probed_image_protocol: str | None = None
        self._inline_images: dict[tuple[str, str, int, int], EncodedImage] = {}
        self._inline_image_errors: dict[tuple[str, str], str] = {}
        self._inline_image_loading: set[tuple[str, str, int, int]] = set()
        self._inline_img_sem = threading.Semaphore(3)
        self._post_inline_placements: list[tuple[int, int, PostImage, EncodedImage]] = []
        self._post_inline_box: tuple[int, int] = (0, 0)
        self._frame_graphics: list[tuple[int, int, str, str]] = []  # (row, col, key, payload)
        self._last_body_signature: tuple[Any, ...] | None = None
        self._had_graphics_last_frame: bool = False
        self.image_viewer_list: list[PostImage] = []
        self.image_viewer_idx: int = 0
        self.image_viewer_payload: str = ""
        self.image_viewer_payload_key: tuple[str, str, int, int] | None = None
        self.image_viewer_error: str = ""
        self._image_req_id: int = 0
        self._clear_graphics_next_frame: bool = False

        # Mouse click hit-regions (rebuilt on every frame render)
        self.mouse_enabled: bool = True
        self._hit_regions: list[tuple[int, int, int, str, Any]] = []  # (row, col_start, col_end, action, data)
        self._last_click_post: tuple[int, float] = (-1, 0.0)
        self._last_click_notify: tuple[int, float] = (-1, 0.0)
        self._last_click_user_item: tuple[int, float] = (-1, 0.0)

        # User space (profile + past posts/comments) state
        self.user_space_uid: int | None = None
        self.user_space_name: str = ""
        self.user_space_profile: UserProfile | None = None
        self.user_space_tab: str = "posts"  # "posts" | "comments"
        self.user_space_page: int = 1
        self.user_space_total_pages: int = 1
        self.user_space_posts: list[UserDiscussion] = []
        self.user_space_comments: list[UserComment] = []
        self.user_space_selected: int = 0
        self.user_space_scroll: int = 0
        self.user_space_return_view: str = "list"
        self.user_space_notice: str = ""
        self.user_space_notice_level: str = "muted"

        # Auth / Login status & account dashboard
        self.login_status: LoginStatus = LoginStatus(
            logged_in=False,
            state="checking" if self.cfg.effective_cookie() else "unconfigured",
            message="正在检测登录状态..." if self.cfg.effective_cookie() else "未登录",
        )
        self.dashboard: AccountDashboard | None = None
        self.status_scroll: int = 0
        self.help_scroll: int = 0
        self._help_total_lines: int = 0
        self.auto_checkin_status: AutoCheckinStatus | None = None
        self.auto_checkin_logs: list[str] = []
        self.update_info: UpdateInfo | None = None

        # Notifications & live unread reminders
        self.unread_counts: UnreadCounts = UnreadCounts()
        self._unread_initialized: bool = False
        self._last_unread_poll: float = 0.0
        self._unread_poll_inflight: bool = False
        self._pending_bell: bool = False
        self.notify_tab_idx: int = 0
        self.notify_at_me: list[NotificationItem] = []
        self.notify_replies: list[NotificationItem] = []
        self.notify_conversations: list[MessageConversation] = []
        self.notify_selected_idx: int = 0
        self.notify_scroll: int = 0
        self.current_thread: MessageThread | None = None
        self.thread_scroll: int = 0
        self.thread_rendered_lines: list[str] = []
        self.thread_render_width: int = 0

        # New post composer state
        # Compose / Edit state
        self.compose_mode: str = "new"  # "new" | "edit_post" | "edit_comment"
        self.compose_edit_post_id: int | None = None
        self.compose_edit_page: int = 1
        self.compose_edit_comment_id: int | None = None
        self.compose_edit_floor: str = ""
        self.compose_orig_rank: int = 0
        self.compose_cat_idx: int = 0
        self.compose_rank_idx: int = 0
        self.compose_title: str = ""
        self.compose_body_lines: list[str] = []
        self.compose_focus: str = "title"  # "title" | "body"
        self.compose_scroll: int = 0
        self.compose_confirm_inside: bool = False
        self.compose_confirm_private: bool = False
        self._like_confirm_cid: int | None = None
        self._pending_editor_launch: bool = False

        # Input box state
        self.input_text: str = ""
        self.cursor_pos: int = 0
        self.cmd_popup_idx: int = 0
        self.input_history: list[str] = []

        # Status / toast / async spinner
        self.status_msg: str = "正在加载最新帖子..."
        self.status_level: str = "info"  # "info" | "ok" | "warn" | "err"
        self.busy_count: int = 0
        self.busy_label: str = ""
        self._spinner_tick: int = 0
        self._lock = threading.RLock()
        self._pending_inline_prefetch: PostDetail | None = None
        self._pending_viewer_reload: bool = False
        self._dirty = True
        self._running = True
        self._last_ctrl_c: float = 0.0

        # Terminal size
        self.cols, self.rows = self._get_size()

    @staticmethod
    def _get_size() -> tuple[int, int]:
        sz = shutil.get_terminal_size((100, 30))
        return max(60, sz.columns), max(16, sz.lines)

    def _set_status(self, msg: str, level: str = "info") -> None:
        with self._lock:
            self.status_msg = msg
            self.status_level = level
            self._dirty = True

    def _run_async(self, label: str, fn: Callable[[], None]) -> None:
        with self._lock:
            self.busy_count += 1
            self.busy_label = label
            self._dirty = True

        def worker() -> None:
            try:
                fn()
            finally:
                with self._lock:
                    self.busy_count = max(0, self.busy_count - 1)
                    if self.busy_count == 0:
                        self.busy_label = ""
                    self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    # ── Data Operations ──────────────────────────────────────────

    def _apply_filters(self) -> None:
        cat_slug = CATEGORY_TABS[self.tab_index][0]
        kw = self.search_keyword.lower()
        filtered: list[PostSummary] = []
        for p in self.all_posts:
            if self.list_source == "rss" and cat_slug and p.category.lower() != cat_slug:
                continue
            # Official /search already matches full-text content + title + category on the server
            if self.list_source != "search" and kw and kw not in f"{p.title}\n{p.description}\n{p.author}".lower():
                continue
            filtered.append(p)
        self.posts = filtered
        if self.posts:
            self.selected_idx = max(0, min(self.selected_idx, len(self.posts) - 1))
        else:
            self.selected_idx = 0
            self.list_scroll = 0
        save_list_cache([p.to_dict() for p in self.posts])

    def load_list_async(self, *, page: int | None = None, reset_cursor: bool = False) -> None:
        target_page = max(1, page if page is not None else self.list_page)
        cat_slug, cat_label = CATEGORY_TABS[self.tab_index]
        with self._lock:
            self._list_req_id += 1
            req_id = self._list_req_id
            kw = self.search_keyword.strip()
            self.list_page = target_page
            if reset_cursor:
                self.selected_idx = 0
                self.list_scroll = 0

        def _fallback_rss_locked(req_id_local: int, warn_prefix: str) -> None:
            fetched = self.client.fetch_rss()
            with self._lock:
                if req_id_local != self._list_req_id:
                    return
                self.all_posts = fetched
                self.list_page = 1
                self.list_total_pages = 1
                self.list_source = "rss"
                self._apply_filters()
                if self.cfg.effective_cookie():
                    self.login_status = LoginStatus(
                        logged_in=False,
                        state="cloudflare",
                        message="触发 Cloudflare 验证，请用 /login 更新 Cookie",
                    )
                self.status_msg = f"{warn_prefix}（当前展示 {len(self.posts)} 篇）；输入 /login 更新 Cookie 恢复主站全量"
                self.status_level = "warn"
                self._dirty = True

        def task() -> None:
            if kw:
                try:
                    page_data = self.client.search_posts(
                        kw,
                        category=cat_slug,
                        page=target_page,
                        sort_by=self.sort_by,
                    )
                    with self._lock:
                        if req_id != self._list_req_id:
                            return
                        self.all_posts = page_data.posts
                        self.list_page = page_data.page
                        self.list_total_pages = page_data.total_pages
                        self.list_source = "search"
                        self.sort_by = page_data.sort_by
                        self._apply_filters()
                        alerted = False
                        if page_data.current_user is not None:
                            self.login_status = LoginStatus(
                                logged_in=True,
                                state="logged_in",
                                user=page_data.current_user,
                                message=f"已登录: {page_data.current_user.username}",
                            )
                            alerted = self._apply_unread_counts_locked(
                                page_data.current_user.unread_counts,
                                notify_user=True,
                            )
                        if not alerted:
                            if self.posts:
                                self.status_msg = (
                                    f"官方全站搜索「{kw}」({cat_label}) · {sort_label(self.sort_by)} · "
                                    f"第 {page_data.page}/{page_data.total_pages} 页（本页 {len(self.posts)} 篇，按 Esc 清除）"
                                )
                                self.status_level = "ok"
                            else:
                                self.status_msg = (
                                    f"官方全站搜索「{kw}」({cat_label}) 未找到相关帖子（按 Esc 或 /search 清除）"
                                )
                                self.status_level = "info"
                        self._dirty = True
                    return
                except AuthRequiredError:
                    # Fall back to current-page local filtering when not logged in / cookie expired
                    try:
                        page_data = self.client.fetch_post_list(
                            category=cat_slug,
                            page=target_page,
                            sort_by=self.sort_by,
                        )
                        with self._lock:
                            if req_id != self._list_req_id:
                                return
                            self.all_posts = page_data.posts
                            self.list_page = page_data.page
                            self.list_total_pages = page_data.total_pages
                            self.list_source = "web"
                            self.sort_by = page_data.sort_by
                            self._apply_filters()
                            if self.cfg.effective_cookie():
                                self.login_status = LoginStatus(
                                    logged_in=False,
                                    state="expired",
                                    message="Cookie 已失效或未登录",
                                )
                            self.status_msg = (
                                f"未登录无法调用官方全站搜索，已回退为仅筛选当前页「{kw}」（找到 {len(self.posts)} 篇）；/login 登录后可搜全站"
                            )
                            self.status_level = "warn"
                            self._dirty = True
                    except CloudflareChallengeError:
                        try:
                            _fallback_rss_locked(req_id, f"未登录且主站触发 Cloudflare，已回退 RSS 本地筛选「{kw}」")
                        except NodeSeekError as exc2:
                            self._set_status(f"拉取列表失败: {exc2}", "err")
                    except NodeSeekError as exc2:
                        self._set_status(f"回退拉取列表失败: {exc2}", "err")
                    return
                except CloudflareChallengeError:
                    try:
                        _fallback_rss_locked(req_id, f"官方搜索触发 Cloudflare 验证，已临时回退 RSS 本地筛选「{kw}」")
                    except NodeSeekError as exc2:
                        self._set_status(f"拉取列表失败: {exc2}", "err")
                    return
                except NodeSeekError as exc:
                    self._set_status(f"官方全站搜索失败: {exc}", "err")
                    return

            try:
                page_data = self.client.fetch_post_list(
                    category=cat_slug,
                    page=target_page,
                    sort_by=self.sort_by,
                )
                with self._lock:
                    if req_id != self._list_req_id:
                        return  # Newer request already issued
                    self.all_posts = page_data.posts
                    self.list_page = page_data.page
                    self.list_total_pages = page_data.total_pages
                    self.list_source = "web"
                    self.sort_by = page_data.sort_by
                    self._apply_filters()
                    alerted = False
                    if page_data.current_user is not None:
                        self.login_status = LoginStatus(
                            logged_in=True,
                            state="logged_in",
                            user=page_data.current_user,
                            message=f"已登录: {page_data.current_user.username}",
                        )
                        alerted = self._apply_unread_counts_locked(
                            page_data.current_user.unread_counts,
                            notify_user=True,
                        )
                    elif self.cfg.effective_cookie():
                        self.login_status = LoginStatus(
                            logged_in=False,
                            state="expired",
                            message="Cookie 已失效或未登录",
                        )
                    if not alerted:
                        self.status_msg = (
                            f"已加载「{cat_label}」· {sort_label(self.sort_by)} · "
                            f"第 {page_data.page}/{page_data.total_pages} 页（共 {len(self.posts)} 篇）"
                        )
                        self.status_level = "ok"
                    self._dirty = True
            except CloudflareChallengeError:
                # Graceful fallback to RSS if main site triggers Cloudflare verification
                try:
                    _fallback_rss_locked(req_id, "主站触发 Cloudflare 验证，已临时回退 RSS")
                except NodeSeekError as exc2:
                    self._set_status(f"拉取列表失败: {exc2}", "err")
            except NodeSeekError as exc:
                self._set_status(f"拉取主站列表失败: {exc}", "err")

        busy_msg = (
            f"正在全站搜索「{kw}」({cat_label}) 第 {target_page} 页..."
            if kw
            else f"正在加载主站「{cat_label}」第 {target_page} 页..."
        )
        self._run_async(busy_msg, task)

    def _apply_unread_counts_locked(self, counts: UnreadCounts, *, notify_user: bool = True) -> bool:
        """Update cached unread counts (caller must hold self._lock). Returns True if a reminder toast was emitted."""
        prev_total = self.unread_counts.total
        first_seen = not self._unread_initialized
        self.unread_counts = counts
        self._unread_initialized = True
        if self.login_status.user is not None:
            self.login_status.user.unread_counts = counts
            self.login_status.user.unread_count = counts.total

        if not notify_user:
            return False

        if first_seen and counts.total > 0:
            self.status_msg = (
                f"🔔 你有 {counts.total} 条未读通知（{counts.summary_text()}），"
                "输入 /notify 或点击顶部 🔔 查看"
            )
            self.status_level = "warn"
            if self.cfg.effective_notify_bell():
                self._pending_bell = True
            return True

        if not first_seen and counts.total > prev_total:
            diff = counts.total - prev_total
            self.status_msg = (
                f"🔔 收到 {diff} 条新通知（共 {counts.total} 条未读：{counts.summary_text()}），"
                "输入 /notify 或点击顶部 🔔 查看"
            )
            self.status_level = "warn"
            if self.cfg.effective_notify_bell():
                self._pending_bell = True
            return True

        return False

    def poll_unread_async(self) -> None:
        """Lightweight background unread-count poll for live notification reminders."""
        if not self.cfg.effective_cookie():
            return
        with self._lock:
            if self._unread_poll_inflight:
                return
            self._unread_poll_inflight = True
            self._last_unread_poll = time.monotonic()

        def worker() -> None:
            refresh_view = False
            try:
                counts = self.client.fetch_unread_counts()
                with self._lock:
                    prev_total = self.unread_counts.total
                    alerted = self._apply_unread_counts_locked(counts, notify_user=True)
                    if alerted or counts.total != prev_total:
                        self._dirty = True
                        if alerted and self.view == "notifications":
                            refresh_view = True
            except Exception:
                pass
            finally:
                with self._lock:
                    self._unread_poll_inflight = False
            if refresh_view:
                self.open_notifications_async(open_view=False, auto_pick_unread=False)

        threading.Thread(target=worker, daemon=True).start()

    def _active_notify_items(self) -> list[Any]:
        slug = NOTIFY_TABS[self.notify_tab_idx][0]
        if slug == "at_me":
            return self.notify_at_me
        if slug == "reply":
            return self.notify_replies
        return self.notify_conversations

    def _clamp_notify_selection(self) -> None:
        items = self._active_notify_items()
        if items:
            self.notify_selected_idx = max(0, min(self.notify_selected_idx, len(items) - 1))
        else:
            self.notify_selected_idx = 0
            self.notify_scroll = 0

    def open_notifications_async(
        self,
        *,
        tab: str | None = None,
        open_view: bool = True,
        auto_pick_unread: bool = True,
    ) -> None:
        if not self.cfg.effective_cookie():
            self._set_status("请先使用 /login 配置登录 Cookie 后再查看通知。", "warn")
            return

        tab_idx_override: int | None = None
        if tab:
            low = tab.lower().strip()
            if low in ("at", "at_me", "@", "@我"):
                tab_idx_override = 0
            elif low in ("reply", "replies", "回复", "主题回复"):
                tab_idx_override = 1
            elif low in ("msg", "message", "messages", "dm", "私信", "系统"):
                tab_idx_override = 2

        if open_view:
            if self.view not in ("help", "history", "login", "status", "autocheckin", "notifications", "message_thread"):
                self.prev_view = self.view
            self.view = "notifications"
            if tab_idx_override is not None:
                self.notify_tab_idx = tab_idx_override
                self.notify_selected_idx = 0
                self.notify_scroll = 0
            elif auto_pick_unread and self.unread_counts.total > 0:
                if self.unread_counts.at_me > 0:
                    self.notify_tab_idx = 0
                elif self.unread_counts.reply > 0:
                    self.notify_tab_idx = 1
                elif self.unread_counts.message > 0:
                    self.notify_tab_idx = 2
                self.notify_selected_idx = 0
                self.notify_scroll = 0

        def task() -> None:
            try:
                counts = self.client.fetch_unread_counts()
                at_me = self.client.fetch_at_me_notifications()
                replies = self.client.fetch_reply_notifications()
                my_uid = self.login_status.user.member_id if self.login_status.user else None
                convs = self.client.fetch_message_conversations(my_uid=my_uid)
                with self._lock:
                    self.notify_at_me = at_me
                    self.notify_replies = replies
                    self.notify_conversations = convs
                    self._apply_unread_counts_locked(counts, notify_user=False)
                    if open_view and tab_idx_override is None and auto_pick_unread and counts.total > 0:
                        if counts.at_me > 0:
                            self.notify_tab_idx = 0
                        elif counts.reply > 0:
                            self.notify_tab_idx = 1
                        elif counts.message > 0:
                            self.notify_tab_idx = 2
                    self._clamp_notify_selection()
                    if counts.total > 0:
                        self.status_msg = f"🔔 未读通知 {counts.total} 条（{counts.summary_text()}）· Enter 打开 · a 本页已读"
                        self.status_level = "warn"
                    else:
                        self.status_msg = f"通知中心已刷新（@我 {len(at_me)} · 回复 {len(replies)} · 私信 {len(convs)}，全部已读）"
                        self.status_level = "ok"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"获取通知失败: {exc}", "err")

        self._run_async("正在加载通知中心...", task)

    def mark_notifications_read_async(
        self,
        *,
        kind: str = "all",
        item_id: int | None = None,
        silent: bool = False,
    ) -> None:
        def task() -> None:
            try:
                if item_id is not None:
                    self.client.mark_notifications_read(kind, ids=[item_id])
                else:
                    self.client.mark_notifications_read(kind, mark_all=True)
                counts = self.client.fetch_unread_counts()
                with self._lock:
                    self._apply_unread_counts_locked(counts, notify_user=False)
                    if kind in ("at_me", "all"):
                        for it in self.notify_at_me:
                            if item_id is None or it.id == item_id:
                                it.viewed = True
                    if kind in ("reply", "all"):
                        for it in self.notify_replies:
                            if item_id is None or it.id == item_id:
                                it.viewed = True
                    if kind in ("message", "all") and item_id is None:
                        for c in self.notify_conversations:
                            c.viewed = True
                    if not silent:
                        if item_id is not None:
                            self.status_msg = f"已标记为已读（剩余未读 {counts.total} 条）"
                        elif kind == "all":
                            self.status_msg = "已将全部通知标记为已读"
                        else:
                            tab_name = {"at_me": "@我", "reply": "主题回复", "message": "私信"}.get(kind, kind)
                            self.status_msg = f"已将「{tab_name}」全部标记为已读（剩余未读 {counts.total} 条）"
                        self.status_level = "ok"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                if not silent:
                    self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                if not silent:
                    self._set_status(f"标记已读失败: {exc}", "err")

        if silent:
            threading.Thread(target=task, daemon=True).start()
        else:
            self._run_async("正在标记通知已读...", task)

    def open_notification_item(self, idx: int) -> None:
        items = self._active_notify_items()
        if not (0 <= idx < len(items)):
            return
        slug = NOTIFY_TABS[self.notify_tab_idx][0]
        if slug in ("at_me", "reply"):
            item: NotificationItem = items[idx]
            if not item.viewed:
                item.viewed = True
                self.mark_notifications_read_async(kind=slug, item_id=item.id, silent=True)
            self._post_return_view = "notifications"
            self._pending_target_floor = item.floor_id if item.floor_id > 0 else None
            self.open_post_async(item.post_id, page=item.page)
        else:
            conv: MessageConversation = items[idx]
            self.open_message_thread_async(conv.peer_id)

    def open_message_thread_async(self, peer_uid: int) -> None:
        def task() -> None:
            try:
                thread = self.client.fetch_message_thread(peer_uid)
                my_uid = self.login_status.user.member_id if self.login_status.user else None
                unread_ids = [
                    m.id
                    for m in thread.messages
                    if (not m.viewed and (my_uid is None or m.receiver_id == my_uid))
                ]
                if unread_ids:
                    try:
                        self.client.mark_notifications_read("message", ids=unread_ids)
                        for m in thread.messages:
                            if m.id in unread_ids:
                                m.viewed = True
                    except NodeSeekError:
                        pass
                counts = None
                try:
                    counts = self.client.fetch_unread_counts()
                except NodeSeekError:
                    pass
                with self._lock:
                    self.current_thread = thread
                    self.view = "message_thread"
                    self.thread_render_width = 0
                    self.thread_scroll = 999999  # Jump to newest messages at bottom
                    for c in self.notify_conversations:
                        if c.peer_id == peer_uid:
                            c.viewed = True
                    if counts is not None:
                        self._apply_unread_counts_locked(counts, notify_user=False)
                    self.status_msg = f"与 {thread.peer_name} (UID:{thread.peer_id}) 的对话（共 {len(thread.messages)} 条消息）"
                    self.status_level = "ok"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"打开私信对话失败: {exc}", "err")

        self._run_async(f"正在加载与 UID:{peer_uid} 的对话...", task)

    def _user_space_active_items(self) -> list[Any]:
        return self.user_space_posts if self.user_space_tab == "posts" else self.user_space_comments

    def open_user_space_async(
        self,
        *,
        uid: int | None = None,
        username: str = "",
        tab: str | None = None,
        page: int = 1,
        open_view: bool = True,
    ) -> None:
        if open_view:
            if self.view not in ("user_space", "help", "history", "login", "autocheckin", "compose"):
                self.user_space_return_view = self.view
            self.view = "user_space"
            self._clear_graphics_next_frame = True

        switching_user = (
            (uid is not None and uid != self.user_space_uid)
            or (uid is None and bool(username) and username != self.user_space_name)
        )
        target_tab = tab if tab in ("posts", "comments") else ("posts" if switching_user else self.user_space_tab)
        target_page = max(1, int(page))

        with self._lock:
            if switching_user:
                self.user_space_uid = uid
                self.user_space_name = username
                self.user_space_profile = None
                self.user_space_posts = []
                self.user_space_comments = []
                self.user_space_total_pages = 1
            self.user_space_tab = target_tab
            self.user_space_page = target_page
            self.user_space_selected = 0
            self.user_space_scroll = 0
            self.user_space_notice = ""
            self.user_space_notice_level = "muted"
            self._dirty = True

        def task() -> None:
            tab_cn = "发帖" if target_tab == "posts" else "评论"
            try:
                resolved_uid = uid if uid is not None else self.user_space_uid
                if resolved_uid is None and username:
                    resolved_uid = self.client.resolve_user_uid(username)
                if resolved_uid is None:
                    msg = f"未找到用户「{username}」（请检查用户名或直接传 UID）。"
                    with self._lock:
                        self.user_space_notice = msg
                        self.user_space_notice_level = "warn"
                        self.status_msg = msg
                        self.status_level = "warn"
                        self._dirty = True
                    return

                prof = self.user_space_profile if (not switching_user and self.user_space_profile and self.user_space_profile.member_id == resolved_uid) else None
                if prof is None:
                    prof = self.client.fetch_user_info(resolved_uid, include_readme=True)

                # Persist profile immediately so basic user info stays visible even if list endpoints require login.
                with self._lock:
                    self.user_space_uid = resolved_uid
                    if prof is not None:
                        self.user_space_profile = prof
                        self.user_space_name = prof.username or username or f"UID:{resolved_uid}"
                    elif username:
                        self.user_space_name = username
                    self._dirty = True

                try:
                    if target_tab == "posts":
                        items_p = self.client.fetch_user_discussions(resolved_uid, page=target_page)
                        items_c = None
                        total_count = prof.n_post if prof is not None and prof.n_post is not None else None
                        cur_len = len(items_p)
                    else:
                        items_p = None
                        items_c = self.client.fetch_user_comments(resolved_uid, page=target_page)
                        total_count = prof.n_comment if prof is not None and prof.n_comment is not None else None
                        cur_len = len(items_c)
                except AuthRequiredError as auth_exc:
                    with self._lock:
                        if target_tab == "posts":
                            self.user_space_posts = []
                        else:
                            self.user_space_comments = []
                        self.user_space_tab = target_tab
                        self.user_space_page = 1
                        self.user_space_total_pages = 1
                        self.user_space_selected = 0
                        self.user_space_scroll = 0
                        self.user_space_notice = (
                            f"🔒 登录后可查看该用户的{tab_cn}列表（输入 /login 或点击右上角配置 Cookie）"
                        )
                        self.user_space_notice_level = "warn"
                        uname = self.user_space_name or f"UID:{resolved_uid}"
                        if prof is not None:
                            self.status_msg = (
                                f"已加载用户 {uname} (UID:{resolved_uid}) 的基本资料；查看{tab_cn}列表需先登录 (/login)"
                            )
                        else:
                            self.status_msg = str(auth_exc)
                        self.status_level = "warn"
                        self._dirty = True
                    return
                except CloudflareChallengeError as cf_exc:
                    with self._lock:
                        self.user_space_notice = str(cf_exc)
                        self.user_space_notice_level = "warn"
                        self.status_msg = str(cf_exc)
                        self.status_level = "warn"
                        self._dirty = True
                    return
                except NodeSeekError as list_exc:
                    with self._lock:
                        self.user_space_notice = f"加载{tab_cn}列表失败：{list_exc}"
                        self.user_space_notice_level = "err"
                        self.status_msg = f"加载用户{tab_cn}列表失败: {list_exc}"
                        self.status_level = "err"
                        self._dirty = True
                    return

                if total_count is not None and total_count > 0:
                    total_pages = max(target_page, (total_count + 14) // 15)
                else:
                    total_pages = target_page + (1 if cur_len >= 15 else 0)
                total_pages = max(1, total_pages)

                with self._lock:
                    self.user_space_uid = resolved_uid
                    if prof is not None:
                        self.user_space_profile = prof
                        self.user_space_name = prof.username or username or f"UID:{resolved_uid}"
                    elif username:
                        self.user_space_name = username
                    if items_p is not None:
                        self.user_space_posts = items_p
                    if items_c is not None:
                        self.user_space_comments = items_c
                    self.user_space_tab = target_tab
                    self.user_space_page = target_page
                    self.user_space_total_pages = total_pages
                    self.user_space_selected = 0
                    self.user_space_scroll = 0
                    self.user_space_notice = ""
                    self.user_space_notice_level = "muted"
                    uname = self.user_space_name or f"UID:{resolved_uid}"
                    self.status_msg = (
                        f"已加载用户 {uname} (UID:{resolved_uid}) 的{tab_cn}列表"
                        f"（第 {target_page}/{total_pages} 页，本页 {cur_len} 条）"
                    )
                    self.status_level = "ok"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                with self._lock:
                    self.user_space_notice = str(exc)
                    self.user_space_notice_level = "warn"
                    self.status_msg = str(exc)
                    self.status_level = "warn"
                    self._dirty = True
            except NodeSeekError as exc:
                with self._lock:
                    self.user_space_notice = f"加载用户主页失败: {exc}"
                    self.user_space_notice_level = "err"
                    self.status_msg = f"加载用户主页失败: {exc}"
                    self.status_level = "err"
                    self._dirty = True

        who = username or (f"UID:{uid}" if uid else "用户")
        self._run_async(f"正在加载 {who} 的主页与动态...", task)

    def open_user_space_item(self, idx: int) -> None:
        items = self._user_space_active_items()
        if not (0 <= idx < len(items)):
            return
        if self.user_space_tab == "posts":
            disc: UserDiscussion = items[idx]
            self._post_return_view = "user_space"
            self._pending_target_floor = None
            self.open_post_async(disc.post_id, page=1)
        else:
            cmt: UserComment = items[idx]
            self._post_return_view = "user_space"
            self._pending_target_floor = cmt.floor_id if cmt.floor_id > 0 else None
            self.open_post_async(cmt.post_id, page=cmt.page)

    def send_dm_async(self, peer_uid: int, content: str) -> None:
        def task() -> None:
            try:
                _, msg = self.client.send_private_message(peer_uid, content, markdown=True)
                self._set_status(f"私信已发送（{msg}），正在刷新对话...", "ok")
                thread = self.client.fetch_message_thread(peer_uid)
                with self._lock:
                    self.current_thread = thread
                    self.thread_render_width = 0
                    self.thread_scroll = 999999
                    self.status_msg = f"私信发送成功！（共 {len(thread.messages)} 条消息）"
                    self.status_level = "ok"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"发送私信失败: {exc}", "err")

        self._run_async("正在发送私信...", task)

    def _check_login_sync(self, sample_post_id: int | None = None) -> None:
        st = self.client.fetch_login_status(sample_post_id=sample_post_id)
        with self._lock:
            self.login_status = st
            if st.logged_in and st.user:
                self._apply_unread_counts_locked(st.user.unread_counts, notify_user=True)
            self._dirty = True

    def check_login_async(self, *, announce: bool = False) -> None:
        def task() -> None:
            sample_id = self.all_posts[0].post_id if self.all_posts else None
            st = self.client.fetch_login_status(sample_post_id=sample_id)
            with self._lock:
                self.login_status = st
                if st.logged_in and st.user:
                    self._apply_unread_counts_locked(st.user.unread_counts, notify_user=not announce)
                if announce:
                    if st.logged_in and st.user:
                        u = st.user
                        coin_txt = f" · 鸡腿 {u.coin}" if u.coin is not None else ""
                        unread_txt = f" · 🔔未读 {u.unread_count}" if u.unread_count else ""
                        self.status_msg = f"已登录: {u.username} (UID {u.member_id} · Lv.{u.rank}{coin_txt}{unread_txt})"
                        self.status_level = "ok"
                    else:
                        self.status_msg = f"登录状态: {st.message}"
                        self.status_level = "warn"
                self._dirty = True

        self._run_async("正在检测账号登录状态...", task)

    def load_dashboard_async(self, *, open_view: bool = True) -> None:
        if open_view:
            if self.view not in ("help", "history", "login", "status", "autocheckin", "notifications", "message_thread"):
                self.prev_view = self.view
            self.view = "status"
            self.status_scroll = 0

        def task() -> None:
            sample_id = self.all_posts[0].post_id if self.all_posts else None
            try:
                st, dash = self.client.fetch_account_dashboard(
                    known_user=self.login_status.user,
                    sample_post_id=sample_id,
                )
                auto_st = get_auto_checkin_status(self.cfg)
                with self._lock:
                    self.login_status = st
                    self.auto_checkin_status = auto_st
                    if st.logged_in and st.user:
                        self._apply_unread_counts_locked(st.user.unread_counts, notify_user=False)
                    if dash is not None:
                        self.dashboard = dash
                        self.status_msg = (
                            f"今日获取 +{dash.today_gain} 鸡腿 · "
                            f"发帖 {dash.today_posts} 篇 · 评论 {dash.today_comments} 条"
                        )
                        self.status_level = "ok"
                    else:
                        self.dashboard = None
                        self.status_msg = f"登录状态: {st.message}"
                        self.status_level = "warn"
                    self._dirty = True
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"获取账号状态失败: {exc}", "err")

        self._run_async("正在拉取账号信息与今日鸡腿收益...", task)

    def open_post_async(
        self,
        post_id: int,
        page: int = 1,
        summary_fallback: PostSummary | None = None,
        *,
        go_last_page: bool = False,
        scroll_to_last_floor: bool = False,
    ) -> None:
        with self._lock:
            is_new_post = self.current_post is None or self.current_post.post_id != post_id
            if is_new_post:
                self.post_only_op = False
            self._op_scan_req_id += 1
            if scroll_to_last_floor:
                self._pending_scroll_to_last_floor = True

        def task() -> None:
            try:
                detail = self.client.fetch_post(post_id, page=page)
                if go_last_page and detail.total_pages > detail.page:
                    detail = self.client.fetch_post(post_id, page=detail.total_pages)
                with self._lock:
                    if detail.lotteries:
                        cached_lts = self._post_lotteries_cache.get(detail.post_id)
                        if cached_lts and len(cached_lts) == len(detail.lotteries):
                            by_url = {lt.url: lt for lt in cached_lts if lt.status_loaded}
                            merged: list[LotteryInfo] = []
                            for lt in detail.lotteries:
                                merged.append(by_url.get(lt.url, lt))
                            detail.lotteries = merged
                        self._post_lotteries_cache[detail.post_id] = list(detail.lotteries)
                    elif detail.post_id in self._post_lotteries_cache:
                        detail.lotteries = list(self._post_lotteries_cache[detail.post_id])

                    self.current_post = detail
                    self.view = "post"
                    self.post_scroll = 0
                    self.selected_floor_idx = -1
                    self.post_render_width = 0  # trigger re-wrap
                    target_floor = self._pending_target_floor
                    target_found = False
                    if target_floor is not None:
                        floor_tag = f"#{target_floor}"
                        for fidx, fl in enumerate(detail.floors):
                            if fl.floor == floor_tag:
                                self.selected_floor_idx = fidx
                                target_found = True
                                if self.post_only_op and not fl.is_op:
                                    self.post_only_op = False
                                break
                    if detail.current_user is not None:
                        self.login_status = LoginStatus(
                            logged_in=True,
                            state="logged_in",
                            user=detail.current_user,
                            message=f"已登录: {detail.current_user.username}",
                        )
                        self._apply_unread_counts_locked(detail.current_user.unread_counts, notify_user=True)
                    elif self.cfg.effective_cookie() and self.login_status.state == "checking":
                        self.login_status = LoginStatus(
                            logged_in=False,
                            state="expired",
                            message="Cookie 已失效或未登录",
                        )
                    op_note = ""
                    if self.post_only_op:
                        op_cnt = sum(1 for fl in detail.floors if fl.is_op)
                        op_note = f" · 只看楼主({op_cnt}/{len(detail.floors)})"
                    if target_floor is not None and not target_found:
                        self.status_msg = (
                            f"第 {detail.page}/{detail.total_pages} 页未找到 #{target_floor}"
                            "（可能已被删除或尚未达到该楼层）"
                        )
                        self.status_level = "warn"
                    else:
                        self.status_msg = (
                            f"已打开 #{post_id}（第 {detail.page}/{detail.total_pages} 页，共 {len(detail.floors)} 条楼层"
                            f"{f' · {len(detail.all_images())} 张图片' if detail.all_images() else ''}{op_note}）"
                        )
                        self.status_level = "ok"
                    self._last_body_signature = None
                    self._dirty = True
                self._prefetch_post_inline_images(detail)
                if detail.lotteries:
                    self._refresh_post_lotteries_async(detail, force=False)
            except (CloudflareChallengeError, AuthRequiredError) as exc:
                if summary_fallback is not None:
                    detail = PostDetail(
                        post_id=summary_fallback.post_id,
                        page=1,
                        title=summary_fallback.title,
                        author=summary_fallback.author or "未知用户",
                        category=summary_fallback.category,
                        link=summary_fallback.link,
                        pub_date=summary_fallback.pub_date,
                        total_pages=1,
                        floors=[
                            PostFloor(
                                floor="#0 (RSS 摘要)",
                                author=summary_fallback.author or "未知用户",
                                time_str=summary_fallback.pub_date,
                                content=summary_fallback.description or "（RSS 中无正文预览）",
                                is_op=True,
                            )
                        ],
                        source="rss",
                    )
                    with self._lock:
                        self.current_post = detail
                        self.view = "post"
                        self.post_scroll = 0
                        self.selected_floor_idx = -1
                        self.post_render_width = 0
                        self._pending_target_floor = None
                        self._pending_scroll_to_last_floor = False
                        self.status_msg = f"主站触发验证，仅显示 RSS 摘要（输入 /login 更新 Cookie 查看完整评论）"
                        self.status_level = "warn"
                        self._dirty = True
                else:
                    with self._lock:
                        self._pending_target_floor = None
                        self._pending_scroll_to_last_floor = False
                    self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                with self._lock:
                    self._pending_target_floor = None
                    self._pending_scroll_to_last_floor = False
                self._set_status(f"打开帖子失败: {exc}", "err")

        label = (
            f"正在直达帖子 #{post_id} 尾页..."
            if go_last_page
            else f"正在加载帖子 #{post_id} 第 {page} 页..."
        )
        self._run_async(label, task)

    def _set_post_only_op(self, enabled: bool | None = None) -> None:
        if self.view != "post" or self.current_post is None:
            self._set_status("请在帖子详情页使用 /op 开启或关闭「只看楼主」", "warn")
            return
        new_val = (not self.post_only_op) if enabled is None else bool(enabled)
        self.post_only_op = new_val
        self.post_scroll = 0
        self.post_render_width = 0
        self._last_body_signature = None
        if new_val and 0 <= self.selected_floor_idx < len(self.current_post.floors):
            if not self.current_post.floors[self.selected_floor_idx].is_op:
                self.selected_floor_idx = -1
        if new_val:
            op_cnt = sum(1 for fl in self.current_post.floors if fl.is_op)
            if op_cnt > 0:
                self._set_status(
                    f"已开启「只看楼主」（本页 {op_cnt}/{len(self.current_post.floors)} 条；/op next 找后续楼主发言，/op 关闭）",
                    "ok",
                )
            else:
                self._set_status(
                    f"已开启「只看楼主」，本页暂无楼主发言（输入 /op next 自动查找后续页，或按 ←/→ 翻页）",
                    "warn",
                )
        else:
            self._set_status(f"已关闭「只看楼主」，恢复显示全部 {len(self.current_post.floors)} 条楼层", "info")

    def find_op_page_async(self, direction: int = 1, max_scan_pages: int = 10) -> None:
        """Scan subsequent/previous pages to jump directly to the next page containing an OP reply."""
        if self.view != "post" or self.current_post is None:
            self._set_status("请在帖子详情页使用 /op next 或 /op prev", "warn")
            return
        detail0 = self.current_post
        step = 1 if direction >= 0 else -1
        start_page = detail0.page + step
        if start_page < 1 or start_page > detail0.total_pages:
            edge = "最后一页" if step > 0 else "第 1 页"
            self._set_status(f"当前已是{edge}（第 {detail0.page}/{detail0.total_pages} 页）", "info")
            return

        with self._lock:
            self.post_only_op = True
            self._op_scan_req_id += 1
            req_id = self._op_scan_req_id

        post_id = detail0.post_id
        total_pages = detail0.total_pages

        def task() -> None:
            last_detail: PostDetail | None = None
            found_detail: PostDetail | None = None
            scanned = 0
            cur_p = start_page
            max_pages = total_pages
            try:
                while 1 <= cur_p <= max_pages and scanned < max_scan_pages:
                    with self._lock:
                        if req_id != self._op_scan_req_id:
                            return
                    d = self.client.fetch_post(post_id, page=cur_p)
                    last_detail = d
                    scanned += 1
                    max_pages = max(max_pages, d.total_pages)
                    if any(fl.is_op for fl in d.floors):
                        found_detail = d
                        break
                    cur_p += step
            except NodeSeekError as exc:
                self._set_status(f"查找楼主发言失败: {exc}", "err")
                return

            target_detail = found_detail or last_detail
            if target_detail is None:
                return
            with self._lock:
                if req_id != self._op_scan_req_id:
                    return
                self.current_post = target_detail
                self.view = "post"
                self.post_only_op = True
                self.post_scroll = 0
                self.selected_floor_idx = -1
                self.post_render_width = 0
                self._last_body_signature = None
                if found_detail is not None:
                    op_cnt = sum(1 for fl in found_detail.floors if fl.is_op)
                    self.status_msg = (
                        f"已找到楼主发言：第 {found_detail.page}/{found_detail.total_pages} 页"
                        f"（本页 {op_cnt} 条楼主楼层）"
                    )
                    self.status_level = "ok"
                else:
                    dir_cmd = "/op next" if step > 0 else "/op prev"
                    more_hint = (
                        f"；再输入 {dir_cmd} 可继续查找"
                        if (step > 0 and target_detail.page < target_detail.total_pages)
                        or (step < 0 and target_detail.page > 1)
                        else "（已到帖子尽头）"
                    )
                    self.status_msg = (
                        f"已连续扫描 {scanned} 页至第 {target_detail.page}/{target_detail.total_pages} 页，"
                        f"暂未找到楼主发言{more_hint}"
                    )
                    self.status_level = "warn"
                self._dirty = True
            self._prefetch_post_inline_images(target_detail)

        dir_txt = "向后" if step > 0 else "向前"
        self._run_async(f"正在{dir_txt}查找楼主发言（最多扫描 {max_scan_pages} 页）...", task)

    def jump_to_floor(self, floor_num: int) -> None:
        """Jump directly to a specific floor number in the current post."""
        if self.view != "post" or self.current_post is None:
            self._set_status("请先打开一个帖子再使用 /floor <楼层号>", "warn")
            return
        d = self.current_post
        if floor_num < 0:
            self._set_status("楼层号必须为非负整数（如 /f 0 或 /f 88）", "warn")
            return
        target_tag = f"#{floor_num}"
        # Fast path: floor already exists on the current page (e.g. #0 or pinned hot comment)
        for fidx, fl in enumerate(d.floors):
            if fl.floor == target_tag:
                turned_off_op = False
                if self.post_only_op and not fl.is_op:
                    self.post_only_op = False
                    turned_off_op = True
                self.selected_floor_idx = fidx
                self._pending_target_floor = floor_num
                self.post_render_width = 0
                self._last_body_signature = None
                for line_start, sfl in self.post_floor_line_starts:
                    if sfl is fl or sfl.floor == target_tag:
                        self.post_scroll = max(0, line_start - 1)
                        break
                note = "（已自动关闭「只看楼主」以显示该楼层）" if turned_off_op else ""
                self._set_status(f"已定位到 {target_tag} ({fl.author}){note}", "ok")
                return

        target_page = 1 if floor_num == 0 else min(floor_to_page(floor_num), max(1, d.total_pages))
        if target_page == d.page:
            self._set_status(
                f"当前第 {d.page}/{d.total_pages} 页未找到 {target_tag}（可能已被删除或尚未达到该楼层）",
                "warn",
            )
            return
        self._pending_target_floor = floor_num
        self._pending_scroll_to_last_floor = False
        self.open_post_async(d.post_id, page=target_page)

    def _refresh_post_lotteries_async(
        self,
        detail: PostDetail,
        *,
        force: bool = False,
        notify: bool = False,
    ) -> None:
        """Resolve lottery participation stats and winners in the background."""
        lotteries = list(detail.lotteries)
        if not lotteries:
            return
        if not force and all(lt.status_loaded and not lt.status_error for lt in lotteries):
            if notify:
                lt0 = lotteries[0]
                logged_in = self.login_status.logged_in or (detail.current_user is not None)
                my_txt, _ = format_lottery_my_status(lt0, logged_in=logged_in)
                self._set_status(f"🎁 抽奖状态：{lt0.countdown_text()} · {my_txt}", "ok")
            return

        with self._lock:
            self._lottery_req_id += 1
            req_id = self._lottery_req_id
            my_uid: int | None = None
            if detail.current_user is not None and detail.current_user.member_id:
                my_uid = detail.current_user.member_id
            elif self.login_status.user is not None and self.login_status.user.member_id:
                my_uid = self.login_status.user.member_id

        post_id = detail.post_id

        def worker() -> None:
            for lt in lotteries:
                self.client.resolve_lottery_status(lt, my_uid=my_uid)
            with self._lock:
                if req_id != self._lottery_req_id:
                    return
                self._post_lotteries_cache[post_id] = list(lotteries)
                if self.current_post is not None and self.current_post.post_id == post_id:
                    self.current_post.lotteries = list(lotteries)
                    self.post_render_width = 0
                    self._last_body_signature = None
                    if notify:
                        lt0 = lotteries[0]
                        logged_in = my_uid is not None
                        my_txt, my_lvl = format_lottery_my_status(lt0, logged_in=logged_in)
                        lvl = "ok" if my_lvl in ("win", "ok") else ("warn" if my_lvl == "warn" else "info")
                        self.status_msg = f"🎁 已刷新抽奖状态：{lt0.countdown_text()} · {my_txt}"
                        self.status_level = lvl
                    self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    def check_update_async(self, *, silent: bool = False) -> None:
        if silent:
            def bg_task() -> None:
                try:
                    info = check_for_updates(cfg=self.cfg, use_cache=True, timeout=6)
                except Exception:
                    return
                with self._lock:
                    self.update_info = info
                    if info.has_update and self.status_level != "err":
                        self.status_msg = f"发现新版本 {info.latest_label()}（输入 /update now 一键更新）"
                        self.status_level = "warn"
                        self._dirty = True

            threading.Thread(target=bg_task, daemon=True).start()
            return

        def task() -> None:
            try:
                info = check_for_updates(cfg=self.cfg, use_cache=False, timeout=self.timeout)
                with self._lock:
                    self.update_info = info
                    if info.has_update:
                        msg_part = f"（{info.latest_commit_message}）" if info.latest_commit_message else ""
                        self.status_msg = (
                            f"发现新版本 {info.latest_label()}{msg_part}，输入 /update now 一键更新"
                        )
                        self.status_level = "warn"
                    else:
                        self.status_msg = f"当前已是最新版本 {info.current_label()}"
                        self.status_level = "ok"
                    self._dirty = True
            except UpdateError as exc:
                self._set_status(f"检查更新失败: {exc}", "err")

        self._run_async("正在检查 GitHub 最新版本...", task)

    def apply_update_async(self, *, force: bool = False) -> None:
        def task() -> None:
            try:
                updated, msg, info = perform_update(
                    cfg=self.cfg,
                    force=force,
                    timeout=max(20, self.timeout),
                )
                with self._lock:
                    self.update_info = info
                    if updated:
                        self.status_msg = f"{msg}（请退出并重新运行 nodeseek 以加载新版本）"
                        self.status_level = "ok"
                    else:
                        self.status_msg = msg
                        self.status_level = "info"
                    self._dirty = True
            except UpdateError as exc:
                self._set_status(f"更新失败: {exc}", "err")

        self._run_async("正在拉取并更新 nodeseek-cli...", task)

    def load_auto_checkin_async(self, *, open_view: bool = False) -> None:
        if open_view:
            if self.view not in ("help", "history", "login", "status", "autocheckin"):
                self.prev_view = self.view
            self.view = "autocheckin"

        def task() -> None:
            st = get_auto_checkin_status(self.cfg)
            logs = get_auto_checkin_logs(lines=12)
            with self._lock:
                self.auto_checkin_status = st
                self.auto_checkin_logs = logs
                if open_view:
                    if not st.supported:
                        self.status_msg = f"后台自动签到不可用: {st.message}"
                        self.status_level = "warn"
                    elif st.is_on:
                        nxt = f" · 下次 {st.next_run}" if st.next_run else ""
                        self.status_msg = f"后台自动签到已开启（{st.schedule_summary()}{nxt}）"
                        self.status_level = "ok"
                    else:
                        self.status_msg = "后台自动签到未开启（按 Space 或点击按钮即可一键开启）"
                        self.status_level = "info"
                self._dirty = True

        self._run_async("正在检查后台自动签到状态...", task)

    def toggle_auto_checkin_async(self) -> None:
        def task() -> None:
            try:
                now_on, st = toggle_auto_checkin(self.cfg)
                if now_on:
                    append_cli_log(
                        "auto-checkin",
                        "enabled",
                        f"TUI 开启后台定时签到：{st.schedule_summary()}，模式：{st.mode_label(self.cfg)}",
                    )
                else:
                    append_cli_log("auto-checkin", "disabled", "TUI 关闭后台定时自动签到")
                logs = get_auto_checkin_logs(lines=12)
                with self._lock:
                    self.auto_checkin_status = st
                    self.auto_checkin_logs = logs
                    if now_on:
                        nxt = f" · 下次 {st.next_run}" if st.next_run else ""
                        self.status_msg = f"已开启后台自动签到（{st.schedule_summary()}{nxt}）"
                        self.status_level = "ok"
                    else:
                        self.status_msg = "已关闭并移除后台定时自动签到任务"
                        self.status_level = "info"
                    self._dirty = True
            except (AutoCheckinError, ValueError) as exc:
                self._set_status(f"切换自动签到失败: {exc}", "err")

        self._run_async("正在切换后台自动签到状态...", task)

    def set_auto_checkin_async(
        self,
        *,
        enabled: bool | None = None,
        time_str: str | None = None,
        delay: int | None = None,
        mode: str | None = None,
    ) -> None:
        def task() -> None:
            try:
                cur = get_auto_checkin_status(self.cfg)
                if enabled is False:
                    st = disable_auto_checkin(cfg=self.cfg)
                    append_cli_log("auto-checkin", "disabled", "TUI 关闭后台定时自动签到")
                    msg = "已关闭并移除后台定时自动签到任务"
                    lvl = "info"
                elif enabled is True or cur.is_on:
                    st = enable_auto_checkin(
                        time_str=time_str,
                        random_delay_minutes=delay,
                        mode=mode,
                        cfg=self.cfg,
                    )
                    append_cli_log(
                        "auto-checkin",
                        "enabled",
                        f"TUI 更新并启用后台定时签到：{st.schedule_summary()}，模式：{st.mode_label(self.cfg)}",
                    )
                    nxt = f" · 下次 {st.next_run}" if st.next_run else ""
                    msg = f"后台自动签到已开启（{st.schedule_summary()}{nxt}）"
                    lvl = "ok"
                else:
                    # Only update saved preferences without enabling yet
                    if time_str is not None:
                        self.cfg.auto_checkin_time = normalize_time_str(time_str)
                    if delay is not None:
                        self.cfg.auto_checkin_delay = normalize_delay_minutes(delay)
                    if mode is not None:
                        self.cfg.auto_checkin_mode = mode
                    save_config(self.cfg)
                    st = get_auto_checkin_status(self.cfg)
                    msg = f"已更新自动签到计划（{st.schedule_summary()}，当前未开启，按 Space 可开启）"
                    lvl = "info"
                logs = get_auto_checkin_logs(lines=12)
                with self._lock:
                    self.auto_checkin_status = st
                    self.auto_checkin_logs = logs
                    self.status_msg = msg
                    self.status_level = lvl
                    self._dirty = True
            except (AutoCheckinError, ValueError) as exc:
                self._set_status(f"设置自动签到失败: {exc}", "err")

        self._run_async("正在更新后台自动签到配置...", task)

    def do_checkin_async(self, *, random_mode: bool | None = None) -> None:
        mode = self.cfg.random_checkin if random_mode is None else random_mode

        def task() -> None:
            try:
                res = self.client.checkin(random_mode=mode)
                append_checkin_history(
                    {
                        "status": res.status,
                        "gain": res.gain,
                        "current": res.current,
                        "random_mode": res.random_mode,
                        "source": "manual",
                        "message": res.message,
                    }
                )
                gain_note = f" +{res.gain}鸡腿" if res.gain is not None else ""
                append_cli_log("checkin", res.status, f"{res.message}{gain_note}".strip())
                with self._lock:
                    if res.status == "success":
                        extra = ""
                        if res.gain is not None:
                            extra += f" +{res.gain} 鸡腿"
                        if res.current is not None:
                            extra += f"（当前 {res.current} 鸡腿）"
                            if self.login_status.user:
                                self.login_status.user.coin = res.current
                        self.status_msg = f"签到成功！{extra} {res.message}".strip()
                        self.status_level = "ok"
                        need_dash_refresh = self.view == "status"
                    elif res.status == "already":
                        self.status_msg = f"今日已签到：{res.message}"
                        self.status_level = "info"
                        need_dash_refresh = False
                    elif res.status == "unauthorized":
                        self.login_status = LoginStatus(
                            logged_in=False, state="expired", message="Cookie 已过期"
                        )
                        self.status_msg = f"签到失败：{res.message}（输入 /login 更新 Cookie）"
                        self.status_level = "err"
                        need_dash_refresh = False
                    else:
                        self.status_msg = f"签到失败（HTTP {res.http_status}）：{res.message}"
                        self.status_level = "err"
                        need_dash_refresh = False
                    self._dirty = True
                if need_dash_refresh:
                    self.load_dashboard_async(open_view=False)
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                append_cli_log("checkin", "warn", str(exc))
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                append_cli_log("checkin", "error", str(exc))
                self._set_status(f"签到出错: {exc}", "err")

        label = "正在执行每日签到（随机鸡腿）..." if mode else "正在执行每日签到（固定 5 鸡腿）..."
        self._run_async(label, task)

    def open_compose_view(self, category_arg: str = "") -> None:
        if not self.cfg.effective_cookie():
            self._set_status("请先使用 /login 配置登录 Cookie 后再发帖。", "warn")
            return
        if self.view not in ("help", "history", "login", "status", "autocheckin", "notifications", "message_thread", "compose"):
            self.prev_view = self.view
        if self.compose_mode != "new":
            # Reset edit leftovers when switching back to creating a new post
            self.compose_title = ""
            self.compose_body_lines = []
            self.compose_scroll = 0
        self.compose_mode = "new"
        self.compose_edit_post_id = None
        self.compose_edit_page = 1
        self.compose_edit_comment_id = None
        self.compose_edit_floor = ""
        self.compose_orig_rank = 0
        self.compose_confirm_private = False
        target_cat = ""
        if category_arg.strip():
            target_cat = normalize_category(category_arg)
        else:
            cur_list_cat = CATEGORY_TABS[self.tab_index][0]
            if cur_list_cat:
                target_cat = cur_list_cat
        if target_cat:
            for idx, (slug, _) in enumerate(POSTABLE_CATEGORIES):
                if slug == target_cat:
                    self.compose_cat_idx = idx
                    break
        self.view = "compose"
        self.compose_confirm_inside = False
        self.compose_focus = "title" if not self.compose_title else "body"
        self.input_text = ""
        self.cursor_pos = 0
        cat_label = POSTABLE_CATEGORIES[self.compose_cat_idx][1]
        self._set_status(
            f"发帖编辑器（板块: {cat_label}）· 输入标题回车 -> 写正文 -> /send 或点击 [立即发布]",
            "info",
        )

    def _is_floor_owned_by_me(self, fl: PostFloor) -> bool:
        if fl.is_me:
            return True
        if self.login_status.logged_in and self.login_status.user is not None:
            if self.login_status.user.is_admin:
                return True
            if self.login_status.user.username and fl.author == self.login_status.user.username:
                return True
        return False

    def open_edit_view(self, arg: str = "") -> None:
        if not self.cfg.effective_cookie():
            self._set_status("请先使用 /login 配置登录 Cookie 后再编辑。", "warn")
            return
        if self.view != "post" or self.current_post is None:
            self._set_status("请先打开要编辑的帖子，再使用 /edit（或 /edit #楼层）。", "warn")
            return
        detail = self.current_post
        def _render_lottery_box(lt: LotteryInfo, lt_idx: int, total_lts: int) -> None:
            box_w = max(28, width - 4)
            inner_w = box_w - 2
            revealed = lt.is_revealed()
            border_c = t.magenta if revealed else t.yellow
            tag_prefix = f"🎁 官方抽奖 #{lt_idx + 1}" if total_lts > 1 else "🎁 官方抽奖"
            state_txt = f"已开奖 · {lt.countdown_text()}" if revealed else f"进行中 · {lt.countdown_text()}"
            top_title = truncate_display(f" {tag_prefix} ({state_txt}) ", max(10, inner_w - 2))
            dash_n = max(1, inner_w - 1 - display_width(top_title))
            add_line(f"  {border_c}╭─{BOLD}{top_title}{RESET}{border_c}{'─' * dash_n}╮{RESET}", -1)

            def _box_row(plain_txt: str, styled_txt: str) -> None:
                pw = display_width(plain_txt)
                if pw > inner_w - 2:
                    clipped = truncate_display(plain_txt, max(4, inner_w - 2))
                    styled_out = f"{t.text}{clipped}{RESET}"
                    pad_n = max(0, inner_w - 2 - display_width(clipped))
                else:
                    styled_out = styled_txt
                    pad_n = max(0, inner_w - 2 - pw)
                add_line(f"  {border_c}│{RESET} {styled_out}{' ' * pad_n} {border_c}│{RESET}", -1)

            dup_txt = "允许重复" if lt.duplicate else "不可重复"
            r1_plain = f"开奖: {lt.reveal_time_bjt()} (UTC+8)  奖品: {lt.count} 份  起始: #{lt.start_floor} 楼  规则: {dup_txt}"
            r1_styled = (
                f"{t.muted}开奖:{RESET} {t.accent}{lt.reveal_time_bjt()} (UTC+8){RESET}  "
                f"{t.muted}奖品:{RESET} {BOLD}{t.text}{lt.count} 份{RESET}  "
                f"{t.muted}起始:{RESET} {t.magenta}#{lt.start_floor} 楼{RESET}  "
                f"{t.muted}规则:{RESET} {t.text}{dup_txt}{RESET}"
            )
            _box_row(r1_plain, r1_styled)

            logged_in = self.login_status.logged_in or (detail.current_user is not None)
            if lt.status_loaded:
                my_txt, my_lvl = format_lottery_my_status(lt, logged_in=logged_in)
                my_color = {
                    "win": f"{t.green}{BOLD}",
                    "ok": f"{t.green}{BOLD}",
                    "warn": t.yellow,
                    "muted": t.muted,
                }.get(my_lvl, t.muted)
                prob = lt.win_probability()
                prob_txt = f" · 约 {prob:.1f}% 中奖" if (prob is not None and not revealed) else ""
                u_cnt = lt.eligible_users or 0
                f_cnt = lt.eligible_floors or 0
                r2_plain = f"参与: {u_cnt} 人 ({f_cnt} 有效楼层{prob_txt})  我的状态: {my_txt}"
                r2_styled = (
                    f"{t.muted}参与:{RESET} {BOLD}{t.text}{u_cnt} 人{RESET} "
                    f"{t.muted}({f_cnt} 有效楼层{prob_txt}){RESET}  "
                    f"{t.muted}我的状态:{RESET} {my_color}{my_txt}{RESET}"
                )
                _box_row(r2_plain, r2_styled)

                winners = lt.valid_winners()
                if revealed and winners:
                    w_tokens = [f"#{w.floor_id} {w.member_name}" for w in winners]
                    prefix_lbl = "中奖名单: "
                    cur_line = prefix_lbl
                    line_cap = max(12, inner_w - 2)
                    winner_lines: list[str] = []
                    for tok in w_tokens:
                        sep = "" if cur_line in (prefix_lbl, "          ") else ", "
                        if display_width(cur_line + sep + tok) > line_cap and cur_line.strip() not in ("", "中奖名单:"):
                            winner_lines.append(cur_line)
                            cur_line = "          " + tok
                        else:
                            cur_line += sep + tok
                    if cur_line.strip():
                        winner_lines.append(cur_line)
                    for wl in winner_lines:
                        if wl.startswith(prefix_lbl):
                            rest = wl[len(prefix_lbl):]
                            _box_row(wl, f"{t.muted}{prefix_lbl}{RESET}{t.green}{BOLD}{rest}{RESET}")
                        else:
                            _box_row(wl, f"{t.green}{BOLD}{wl}{RESET}")
                elif revealed and not lt.status_error:
                    _box_row("中奖名单: （无有效中奖楼层）", f"{t.muted}中奖名单: （无有效中奖楼层）{RESET}")
            elif not lt.status_error:
                load_txt = "◌ 正在获取参与人数、参与状态与开奖结果...（输入 /lottery 可手动刷新）"
                _box_row(load_txt, f"{t.muted}{load_txt}{RESET}")

            if lt.status_error:
                err_txt = f"提示: {lt.status_error}（输入 /lottery 重试）"
                _box_row(err_txt, f"{t.yellow}{err_txt}{RESET}")

            add_line(f"  {border_c}╰{'─' * inner_w}╯{RESET}", -1)

        if detail.lotteries:
            for lt_idx, lt in enumerate(detail.lotteries):
                _render_lottery_box(lt, lt_idx, len(detail.lotteries))
            add_line("", -1)

        if not detail.floors:
            self._set_status("当前帖子暂无可编辑内容。", "warn")
            return

        # Parse optional "#楼层 [新内容]" or "楼层 [新内容]"
        raw_arg = arg.strip()
        target_floor: PostFloor | None = None
        inline_new_content = ""
        if raw_arg:
            m = re.match(r"^#?(\d+)(?:\s+(.*))?$", raw_arg, re.S)
            if m:
                fnum = int(m.group(1))
                inline_new_content = (m.group(2) or "").strip()
                ftag = f"#{fnum}"
                target_floor = next((f for f in detail.floors if f.floor == ftag), None)
                if target_floor is None:
                    self._set_status(f"当前页未找到 {ftag} 楼（请先翻到对应评论页）。", "warn")
                    return
            else:
                self._set_status("用法: /edit（编辑自己的帖子/选中楼层）或 /edit #楼层 [新内容]", "warn")
                return
        else:
            if 0 <= self.selected_floor_idx < len(detail.floors):
                target_floor = detail.floors[self.selected_floor_idx]
            else:
                op_fl = detail.floors[0]
                if op_fl.floor == "#0" and self._is_floor_owned_by_me(op_fl):
                    target_floor = op_fl
                else:
                    # Pick user's own latest floor on the current page
                    my_floors = [f for f in detail.floors if self._is_floor_owned_by_me(f)]
                    if my_floors:
                        target_floor = my_floors[-1]
                    else:
                        self._set_status("当前页未找到你发布的帖子或评论（可用 /edit #楼层 指定）。", "warn")
                        return

        is_post_floor = (target_floor.floor == "#0") or (
            detail.page == 1 and target_floor is detail.floors[0] and not target_floor.floor
        )
        if not self._is_floor_owned_by_me(target_floor):
            who_msg = "帖子" if is_post_floor else f"{target_floor.floor} 评论"
            self._set_status(f"无法编辑他人发表的{who_msg}（作者: {target_floor.author}）。", "warn")
            return

        # One-shot inline comment edit: /edit #2 新内容
        if not is_post_floor and inline_new_content:
            if target_floor.comment_id is None:
                self._set_status(f"无法获取 {target_floor.floor} 的 commentId，请按 Ctrl+R 刷新帖子后重试。", "warn")
                return
            self.do_edit_comment_async(
                comment_id=target_floor.comment_id,
                content=inline_new_content,
                post_id=detail.post_id,
                page=detail.page,
                floor_label=target_floor.floor,
            )
            return

        # Open full-screen editor pre-filled with original Markdown
        self.prev_view = "post"
        self.compose_edit_post_id = detail.post_id
        self.compose_edit_page = detail.page
        self.compose_edit_floor = target_floor.floor
        self.compose_confirm_inside = False
        self.compose_confirm_private = False
        self.compose_scroll = 0
        self.input_text = ""
        self.cursor_pos = 0

        if is_post_floor:
            self.compose_mode = "edit_post"
            self.compose_edit_comment_id = None
            self.compose_title = detail.title
            self.compose_orig_rank = detail.rank
            self.compose_body_lines = (
                inline_new_content.splitlines() if inline_new_content else target_floor.editable_markdown().splitlines()
            )
            for idx, (slug, _) in enumerate(POSTABLE_CATEGORIES):
                if slug == detail.category:
                    self.compose_cat_idx = idx
                    break
            for idx, (val, _) in enumerate(POST_RANK_OPTIONS):
                if val == detail.rank:
                    self.compose_rank_idx = idx
                    break
            self.compose_focus = "body"
            self.view = "compose"
            self._set_status(
                f"正在编辑帖子 #{detail.post_id} · /editor 外部编辑器 · /title 改标题 · /rank 改权限 · /send 保存",
                "info",
            )
        else:
            if target_floor.comment_id is None:
                self._set_status(f"无法获取 {target_floor.floor} 的 commentId，请按 Ctrl+R 刷新帖子后重试。", "warn")
                return
            self.compose_mode = "edit_comment"
            self.compose_edit_comment_id = target_floor.comment_id
            self.compose_title = ""
            self.compose_body_lines = target_floor.editable_markdown().splitlines()
            self.compose_focus = "body"
            self.view = "compose"
            self._set_status(
                f"正在修改 {target_floor.floor} 评论 · /editor 外部编辑器 · /clear 清空重写 · /send 保存修改",
                "info",
            )

    def do_edit_comment_async(
        self,
        *,
        comment_id: int,
        content: str,
        post_id: int,
        page: int,
        floor_label: str = "",
    ) -> None:
        def task() -> None:
            try:
                res = self.client.edit_comment(
                    comment_id=comment_id,
                    content=content,
                    post_id=post_id,
                    page=page,
                )
                if res.status == "success":
                    m_fl = re.search(r"(\d+)", floor_label or "")
                    with self._lock:
                        self.compose_mode = "new"
                        self.compose_title = ""
                        self.compose_body_lines = []
                        self.compose_edit_comment_id = None
                        self.compose_edit_post_id = None
                        self.compose_scroll = 0
                        self.view = "post"
                        if m_fl:
                            self._pending_target_floor = int(m_fl.group(1))
                        self.status_msg = f"✓ {floor_label or '评论'} 修改成功！正在刷新帖子..."
                        self.status_level = "ok"
                        self._dirty = True
                    self.open_post_async(post_id, page=page)
                elif res.status == "unauthorized":
                    self._set_status(f"修改评论失败：{res.message}", "err")
                else:
                    self._set_status(f"修改评论失败（HTTP {res.http_status}）：{res.message}", "err")
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"修改评论失败: {exc}", "err")

        self._run_async(f"正在保存 {floor_label or '评论'} 修改...", task)

    def do_like_floor(self, arg: str = "") -> None:
        if not self.cfg.effective_cookie():
            self._set_status("请先使用 /login 配置登录 Cookie 后再投喂鸡腿。", "warn")
            return

        tokens = [tok.strip() for tok in arg.split() if tok.strip()]
        if tokens and tokens[0].lower() in ("quota", "q", "额度", "免费"):
            def quota_task() -> None:
                try:
                    post_id = self.current_post.post_id if self.current_post is not None else None
                    quota = self.client.fetch_free_like_quota(post_id=post_id)
                    if quota.is_free:
                        self._set_status(
                            f"🍗 今日免费投喂鸡腿额度: 剩余 {quota.remaining}/{quota.max_free_like} 次（已用 {quota.free_like_used} 次）",
                            "ok",
                        )
                    else:
                        self._set_status(
                            f"🍗 今日免费投喂额度已用完（{quota.free_like_used}/{quota.max_free_like}），后续每次消耗 1 鸡腿。",
                            "warn",
                        )
                except (AuthRequiredError, CloudflareChallengeError) as exc:
                    self._set_status(str(exc), "warn")
                except NodeSeekError as exc:
                    self._set_status(f"查询免费投喂额度失败: {exc}", "err")

            self._run_async("正在查询今日免费投喂额度...", quota_task)
            return

        if self.view != "post" or self.current_post is None:
            self._set_status("请先打开帖子，再使用 /like（或 /like #楼层；查额度用 /like quota）。", "warn")
            return
        detail = self.current_post
        def _render_lottery_box(lt: LotteryInfo, lt_idx: int, total_lts: int) -> None:
            box_w = max(28, width - 4)
            inner_w = box_w - 2
            revealed = lt.is_revealed()
            border_c = t.magenta if revealed else t.yellow
            tag_prefix = f"🎁 官方抽奖 #{lt_idx + 1}" if total_lts > 1 else "🎁 官方抽奖"
            state_txt = f"已开奖 · {lt.countdown_text()}" if revealed else f"进行中 · {lt.countdown_text()}"
            top_title = truncate_display(f" {tag_prefix} ({state_txt}) ", max(10, inner_w - 2))
            dash_n = max(1, inner_w - 1 - display_width(top_title))
            add_line(f"  {border_c}╭─{BOLD}{top_title}{RESET}{border_c}{'─' * dash_n}╮{RESET}", -1)

            def _box_row(plain_txt: str, styled_txt: str) -> None:
                pw = display_width(plain_txt)
                if pw > inner_w - 2:
                    clipped = truncate_display(plain_txt, max(4, inner_w - 2))
                    styled_out = f"{t.text}{clipped}{RESET}"
                    pad_n = max(0, inner_w - 2 - display_width(clipped))
                else:
                    styled_out = styled_txt
                    pad_n = max(0, inner_w - 2 - pw)
                add_line(f"  {border_c}│{RESET} {styled_out}{' ' * pad_n} {border_c}│{RESET}", -1)

            dup_txt = "允许重复" if lt.duplicate else "不可重复"
            r1_plain = f"开奖: {lt.reveal_time_bjt()} (UTC+8)  奖品: {lt.count} 份  起始: #{lt.start_floor} 楼  规则: {dup_txt}"
            r1_styled = (
                f"{t.muted}开奖:{RESET} {t.accent}{lt.reveal_time_bjt()} (UTC+8){RESET}  "
                f"{t.muted}奖品:{RESET} {BOLD}{t.text}{lt.count} 份{RESET}  "
                f"{t.muted}起始:{RESET} {t.magenta}#{lt.start_floor} 楼{RESET}  "
                f"{t.muted}规则:{RESET} {t.text}{dup_txt}{RESET}"
            )
            _box_row(r1_plain, r1_styled)

            logged_in = self.login_status.logged_in or (detail.current_user is not None)
            if lt.status_loaded:
                my_txt, my_lvl = format_lottery_my_status(lt, logged_in=logged_in)
                my_color = {
                    "win": f"{t.green}{BOLD}",
                    "ok": f"{t.green}{BOLD}",
                    "warn": t.yellow,
                    "muted": t.muted,
                }.get(my_lvl, t.muted)
                prob = lt.win_probability()
                prob_txt = f" · 约 {prob:.1f}% 中奖" if (prob is not None and not revealed) else ""
                u_cnt = lt.eligible_users or 0
                f_cnt = lt.eligible_floors or 0
                r2_plain = f"参与: {u_cnt} 人 ({f_cnt} 有效楼层{prob_txt})  我的状态: {my_txt}"
                r2_styled = (
                    f"{t.muted}参与:{RESET} {BOLD}{t.text}{u_cnt} 人{RESET} "
                    f"{t.muted}({f_cnt} 有效楼层{prob_txt}){RESET}  "
                    f"{t.muted}我的状态:{RESET} {my_color}{my_txt}{RESET}"
                )
                _box_row(r2_plain, r2_styled)

                winners = lt.valid_winners()
                if revealed and winners:
                    w_tokens = [f"#{w.floor_id} {w.member_name}" for w in winners]
                    prefix_lbl = "中奖名单: "
                    cur_line = prefix_lbl
                    line_cap = max(12, inner_w - 2)
                    winner_lines: list[str] = []
                    for tok in w_tokens:
                        sep = "" if cur_line in (prefix_lbl, "          ") else ", "
                        if display_width(cur_line + sep + tok) > line_cap and cur_line.strip() not in ("", "中奖名单:"):
                            winner_lines.append(cur_line)
                            cur_line = "          " + tok
                        else:
                            cur_line += sep + tok
                    if cur_line.strip():
                        winner_lines.append(cur_line)
                    for wl in winner_lines:
                        if wl.startswith(prefix_lbl):
                            rest = wl[len(prefix_lbl):]
                            _box_row(wl, f"{t.muted}{prefix_lbl}{RESET}{t.green}{BOLD}{rest}{RESET}")
                        else:
                            _box_row(wl, f"{t.green}{BOLD}{wl}{RESET}")
                elif revealed and not lt.status_error:
                    _box_row("中奖名单: （无有效中奖楼层）", f"{t.muted}中奖名单: （无有效中奖楼层）{RESET}")
            elif not lt.status_error:
                load_txt = "◌ 正在获取参与人数、参与状态与开奖结果...（输入 /lottery 可手动刷新）"
                _box_row(load_txt, f"{t.muted}{load_txt}{RESET}")

            if lt.status_error:
                err_txt = f"提示: {lt.status_error}（输入 /lottery 重试）"
                _box_row(err_txt, f"{t.yellow}{err_txt}{RESET}")

            add_line(f"  {border_c}╰{'─' * inner_w}╯{RESET}", -1)

        if detail.lotteries:
            for lt_idx, lt in enumerate(detail.lotteries):
                _render_lottery_box(lt, lt_idx, len(detail.lotteries))
            add_line("", -1)

        if not detail.floors:
            self._set_status("当前帖子暂无可投喂的楼层。", "warn")
            return

        force_yes = False
        floor_token: str | None = None
        for tok in tokens:
            low = tok.lower()
            if low in ("y", "yes", "-y", "--yes", "confirm", "确认"):
                force_yes = True
            elif floor_token is None:
                floor_token = tok

        target_floor: PostFloor | None = None
        if floor_token is not None:
            m_fl = re.match(r"^#?(\d+)$", floor_token)
            if not m_fl:
                self._set_status("用法: /like [#楼层] [y] 或 /like quota", "warn")
                return
            ftag = f"#{int(m_fl.group(1))}"
            target_floor = next((f for f in detail.floors if f.floor == ftag), None)
            if target_floor is None:
                self._set_status(f"当前页未找到 {ftag} 楼（请先翻到对应评论页）。", "warn")
                return
        else:
            if 0 <= self.selected_floor_idx < len(detail.floors):
                target_floor = detail.floors[self.selected_floor_idx]
            else:
                target_floor = detail.floors[0]

        if self._is_floor_owned_by_me(target_floor):
            self._set_status(f"不能给自己发表的 {target_floor.floor} 楼投喂鸡腿。", "warn")
            return
        if target_floor.liked:
            self._set_status(f"已经给 {target_floor.floor}（{target_floor.author}）投喂过鸡腿了。", "warn")
            return
        if target_floor.comment_id is None:
            self._set_status(f"无法获取 {target_floor.floor} 的 commentId，请按 Ctrl+R 刷新帖子后重试。", "warn")
            return

        cid = target_floor.comment_id
        post_id = detail.post_id
        page = detail.page
        floor_label = target_floor.floor
        floor_author = target_floor.author

        def task() -> None:
            try:
                quota = None
                try:
                    quota = self.client.fetch_free_like_quota(post_id=post_id)
                except (AuthRequiredError, CloudflareChallengeError):
                    raise
                except NodeSeekError:
                    quota = None

                is_free = quota.is_free if quota is not None else False
                with self._lock:
                    already_confirmed = force_yes or (self._like_confirm_cid == cid)
                    if not is_free and not already_confirmed:
                        self._like_confirm_cid = cid
                        if quota is not None:
                            self.status_msg = (
                                f"今日免费额度已用完（{quota.free_like_used}/{quota.max_free_like}），"
                                f"给 {floor_label} 投喂将消耗 1 鸡腿；请再输入 /like {floor_label} 确认"
                            )
                        else:
                            self.status_msg = (
                                f"无法确认免费额度，给 {floor_label} 投喂可能消耗 1 鸡腿；"
                                f"请再输入 /like {floor_label} 确认"
                            )
                        self.status_level = "warn"
                        self._dirty = True
                        return
                    self._like_confirm_cid = None

                res = self.client.give_drumstick(
                    comment_id=cid,
                    post_id=post_id,
                    page=page,
                    was_free=is_free if quota is not None else None,
                )
                if res.status == "success":
                    with self._lock:
                        if self.current_post is not None and self.current_post.post_id == post_id:
                            for fl in self.current_post.floors:
                                if fl.comment_id == cid or fl.floor == floor_label:
                                    fl.liked = True
                                    if res.current is not None:
                                        fl.like_count = res.current
                                    else:
                                        fl.like_count += 1
                                    break
                            self.post_render_width = 0
                        if self.login_status.user is not None and res.coin is not None:
                            self.login_status.user.coin = res.coin
                        cost_txt = (
                            f"本次免费，剩 {max(0, quota.remaining - 1)}/{quota.max_free_like}"
                            if (quota is not None and quota.is_free)
                            else "消耗 1 鸡腿"
                        )
                        parts = [f"✓ 已给 {floor_label}({floor_author}) 投喂鸡腿（{cost_txt}）"]
                        if res.current is not None:
                            parts.append(f"🍗 {res.current}")
                        if res.coin is not None:
                            parts.append(f"余额 {res.coin}")
                        self.status_msg = " · ".join(parts)
                        self.status_level = "ok"
                        self._dirty = True
                elif res.status == "already":
                    with self._lock:
                        if self.current_post is not None and self.current_post.post_id == post_id:
                            for fl in self.current_post.floors:
                                if fl.comment_id == cid or fl.floor == floor_label:
                                    fl.liked = True
                                    break
                            self.post_render_width = 0
                        self.status_msg = f"• {res.message}"
                        self.status_level = "warn"
                        self._dirty = True
                elif res.status == "unauthorized":
                    self._set_status(f"投喂失败：{res.message}", "err")
                else:
                    self._set_status(f"投喂失败（HTTP {res.http_status}）：{res.message}", "err")
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"投喂鸡腿失败: {exc}", "err")

        self._run_async(f"正在给 {floor_label} 投喂鸡腿...", task)

    def do_publish_post_async(self) -> None:
        if not self.cfg.effective_cookie():
            self._set_status("请先使用 /login 配置登录 Cookie。", "warn")
            return

        # Edit comment mode
        if self.compose_mode == "edit_comment":
            content = "\n".join(self.compose_body_lines).strip()
            if not content:
                self.compose_focus = "body"
                self._set_status("评论内容不能为空！", "warn")
                return
            if self.compose_edit_comment_id is None or self.compose_edit_post_id is None:
                self._set_status("缺少评论标识，请返回帖子重新进入 /edit。", "err")
                return
            self.do_edit_comment_async(
                comment_id=self.compose_edit_comment_id,
                content=content,
                post_id=self.compose_edit_post_id,
                page=self.compose_edit_page,
                floor_label=self.compose_edit_floor,
            )
            return

        # Edit post mode
        if self.compose_mode == "edit_post":
            title = self.compose_title.strip()
            if not title:
                self.compose_focus = "title"
                self._set_status("帖子标题不能为空！", "warn")
                return
            content = "\n".join(self.compose_body_lines).strip()
            if not content:
                self.compose_focus = "body"
                self._set_status("帖子正文不能为空！", "warn")
                return
            if self.compose_edit_post_id is None:
                self._set_status("缺少帖子 ID，请返回重试。", "err")
                return
            rank_val, _ = POST_RANK_OPTIONS[self.compose_rank_idx]
            if rank_val == 255 and self.compose_orig_rank != 255 and not self.compose_confirm_private:
                self.compose_confirm_private = True
                self._set_status(
                    "注意：公开帖子设为「私有」将扣除 10 鸡腿手续费！再次输入 /send 或点击 [保存修改] 确认。",
                    "warn",
                )
                return
            self.compose_confirm_private = False
            pid = self.compose_edit_post_id

            def edit_post_task() -> None:
                try:
                    res = self.client.edit_post(
                        post_id=pid,
                        title=title,
                        content=content,
                        rank=rank_val,
                    )
                    if res.status == "success":
                        with self._lock:
                            self.compose_mode = "new"
                            self.compose_title = ""
                            self.compose_body_lines = []
                            self.compose_edit_post_id = None
                            self.compose_scroll = 0
                            self.compose_confirm_private = False
                            self.view = "post"
                            self.status_msg = f"✓ 帖子 #{pid} 修改成功！正在刷新..."
                            self.status_level = "ok"
                            self._dirty = True
                        self.open_post_async(pid, page=1)
                    elif res.status == "unauthorized":
                        self._set_status(f"修改帖子失败：{res.message}", "err")
                    else:
                        self._set_status(f"修改帖子失败（HTTP {res.http_status}）：{res.message}", "err")
                except (AuthRequiredError, CloudflareChallengeError) as exc:
                    self._set_status(str(exc), "warn")
                except NodeSeekError as exc:
                    self._set_status(f"修改帖子失败: {exc}", "err")

            self._run_async(f"正在保存帖子 #{pid} 修改...", edit_post_task)
            return

        # New post mode
        title = self.compose_title.strip()
        if not title:
            self.compose_focus = "title"
            self._set_status("请先输入帖子标题后按 Enter！", "warn")
            return
        content = "\n".join(self.compose_body_lines).strip()
        if not content:
            self.compose_focus = "body"
            self._set_status("帖子正文不能为空，请在下方输入内容或点击 [打开 $EDITOR]！", "warn")
            return
        cat_slug, cat_label = POSTABLE_CATEGORIES[self.compose_cat_idx]
        rank_val, _ = POST_RANK_OPTIONS[self.compose_rank_idx]

        if cat_slug == "inside" and not self.compose_confirm_inside:
            self.compose_confirm_inside = True
            self._set_status(
                "注意：发「内版」帖子将扣除 5 鸡腿手续费！再次输入 /send 或点击 [立即发布] 确认发送。",
                "warn",
            )
            return
        self.compose_confirm_inside = False

        def task() -> None:
            try:
                res = self.client.create_post(
                    title=title,
                    content=content,
                    category=cat_slug,
                    rank=rank_val,
                )
                if res.status == "success":
                    with self._lock:
                        self.compose_title = ""
                        self.compose_body_lines = []
                        self.compose_focus = "title"
                        self.compose_scroll = 0
                        self.compose_confirm_inside = False
                        self.status_msg = f"✓ 帖子发布成功！（[{cat_label}] {title}）正在打开新帖..."
                        self.status_level = "ok"
                        self._dirty = True
                    if res.post_id:
                        self._post_return_view = "list"
                        self._pending_target_floor = None
                        self.open_post_async(res.post_id, page=1)
                    else:
                        with self._lock:
                            self.view = "list"
                            self._dirty = True
                        self.load_list_async(page=1, reset_cursor=True)
                elif res.status == "unauthorized":
                    with self._lock:
                        self.login_status = LoginStatus(
                            logged_in=False, state="expired", message="Cookie 已失效"
                        )
                        self.status_msg = f"发帖失败：{res.message}（请用 /login 更新 Cookie）"
                        self.status_level = "err"
                        self._dirty = True
                else:
                    self._set_status(f"发帖失败（HTTP {res.http_status}）：{res.message}", "err")
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"发帖失败: {exc}", "err")

        self._run_async(f"正在发布帖子到「{cat_label}」...", task)

    def _run_compose_external_editor(self, fd: int, old_term: list[Any]) -> None:
        """Suspend TUI raw mode / alternate screen, launch external editor for post body, then resume."""
        editor_cmd = os.environ.get("VISUAL", "").strip() or os.environ.get("EDITOR", "").strip()
        if editor_cmd:
            cmd_parts = shlex.split(editor_cmd)
        else:
            for candidate in ("nano", "vim", "vi"):
                found = shutil.which(candidate)
                if found:
                    cmd_parts = [found]
                    break
            else:
                self._set_status("未找到可用编辑器（请设置 $EDITOR 或安装 nano/vim）", "warn")
                return

        initial = "\n".join(self.compose_body_lines)
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="nodeseek-post-", suffix=".md")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(initial)
            # Leave TUI cleanly
            sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_term)

            proc = subprocess.run(cmd_parts + [tmp_path], check=False)
            if proc.returncode == 0:
                edited = Path(tmp_path).read_text(encoding="utf-8")
                self.compose_body_lines = edited.splitlines()
                self.compose_focus = "body"
                self.compose_scroll = 999999
                self._set_status(f"已从外部编辑器载入正文（共 {len(self.compose_body_lines)} 行），输入 /send 或点击 [立即发布]", "ok")
            else:
                self._set_status("外部编辑器异常退出，已保留原有草稿。", "warn")
        except OSError as exc:
            self._set_status(f"启动外部编辑器失败: {exc}", "err")
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            # Re-enter TUI raw mode & alternate screen
            tty.setraw(fd)
            mouse_seq = "\x1b[?1000h\x1b[?1006h" if self.mouse_enabled else ""
            sys.stdout.write(f"\x1b[?1049h\x1b[?2004h{mouse_seq}\x1b[2J\x1b[H")
            sys.stdout.flush()
            self._dirty = True

    def do_comment_async(self, post_id: int, content: str) -> None:
        def task() -> None:
            try:
                res = self.client.post_comment(post_id, content)
                if res.status == "success":
                    self._set_status(f"评论发布成功！{res.redirect_hash} 正在刷新帖子...", "ok")
                    # Jump to redirected page if provided, else refresh current/last page
                    target_page = self.current_post.total_pages if self.current_post else 1
                    if res.redirect:
                        _, r_page = extract_post_id(res.redirect)
                        if r_page:
                            target_page = r_page
                    try:
                        detail = self.client.fetch_post(post_id, page=target_page)
                        with self._lock:
                            if detail.lotteries:
                                self._post_lotteries_cache[post_id] = list(detail.lotteries)
                            elif post_id in self._post_lotteries_cache:
                                detail.lotteries = list(self._post_lotteries_cache[post_id])
                            self.current_post = detail
                            self.post_render_width = 0
                            # Scroll to bottom so user immediately sees the new comment
                            self.post_scroll = 999999
                            self.selected_floor_idx = -1
                            self.status_msg = f"评论发布成功！已刷新至第 {detail.page}/{detail.total_pages} 页"
                            self.status_level = "ok"
                            self._dirty = True
                        if detail.lotteries:
                            self._refresh_post_lotteries_async(detail, force=True)
                    except NodeSeekError:
                        pass
                elif res.status == "unauthorized":
                    with self._lock:
                        self.login_status = LoginStatus(
                            logged_in=False, state="expired", message="Cookie 已失效"
                        )
                        self.status_msg = f"评论失败：{res.message}（请用 /login 更新 Cookie）"
                        self.status_level = "err"
                        self._dirty = True
                else:
                    self._set_status(f"评论失败：{res.message}", "err")
            except (AuthRequiredError, CloudflareChallengeError) as exc:
                self._set_status(str(exc), "warn")
            except NodeSeekError as exc:
                self._set_status(f"评论失败: {exc}", "err")

        self._run_async(f"正在发表评论到 #{post_id}...", task)

    def _save_login_input(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            self._set_status("未输入内容，已取消登录配置。", "warn")
            return
        cookie = ""
        ua = ""
        if "curl " in text.lower() or "-h " in text.lower() or " -b " in text.lower():
            cookie, ua = extract_headers_from_curl(text)
        if not cookie:
            # Treat raw text as Cookie string (strip optional "Cookie:" prefix)
            cleaned = re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).strip().strip("'\"")
            if "=" in cleaned:
                cookie = cleaned
        if not cookie:
            self._set_status("无法识别 Cookie，请粘贴完整的 Copy as cURL 或 Cookie 字符串。", "err")
            return

        self.cfg.cookie = cookie
        if ua:
            self.cfg.user_agent = ua
        save_config(self.cfg)
        self.client = NodeSeekClient(self.cfg, timeout=self.timeout)
        self.view = self.prev_view if self.prev_view in ("list", "post") else "list"
        self.login_status = LoginStatus(logged_in=False, state="checking", message="正在验证登录状态...")
        self._set_status(f"Cookie 已保存（{mask_cookie(cookie)}），正在验证登录态...", "info")
        self.check_login_async(announce=True)

    # ── Input & Command Handling ─────────────────────────────────

    def _execute_input(self) -> None:
        raw = self.input_text.strip()

        # Login paste view: submitting saves cookie/cURL
        if self.view == "login":
            if raw.lower() in ("/exit", "/quit"):
                self.input_text = ""
                self.cursor_pos = 0
                self._running = False
                return
            if raw.lower() in ("/home", "/index", "/main", "/首页"):
                self.input_text = ""
                self.cursor_pos = 0
                self._go_home()
                return
            if raw.lower() in ("/back", "/cancel", "/q"):
                self.input_text = ""
                self.cursor_pos = 0
                self.view = self.prev_view if self.prev_view in ("list", "post") else "list"
                self._set_status("已取消登录配置。", "info")
                return
            self.input_text = ""
            self.cursor_pos = 0
            self._save_login_input(raw)
            return

        # Compose view input handling
        if self.view == "compose":
            if raw.startswith("/"):
                head = raw.split(" ", 1)[0].lower()
                arg_c = raw.split(" ", 1)[1].strip() if " " in raw else ""
                self.input_text = ""
                self.cursor_pos = 0
                self.cmd_popup_idx = 0
                if head in ("/send", "/publish", "/submit", "/发布"):
                    self.do_publish_post_async()
                    return
                if head in ("/editor", "/edit", "/vim", "/nano"):
                    self._pending_editor_launch = True
                    return
                if head in ("/title", "/t"):
                    if self.compose_mode == "edit_comment":
                        self._set_status("编辑评论时没有标题字段，直接输入正文或使用 /editor 修改即可。", "info")
                        return
                    if arg_c:
                        self.compose_title = arg_c
                        self.compose_focus = "body"
                        self._set_status("已更新帖子标题，现在可在下方输入正文行", "ok")
                    else:
                        self.compose_focus = "title"
                        self.input_text = self.compose_title
                        self.cursor_pos = len(self.input_text)
                        self._set_status("已切换到标题编辑，修改后按 Enter 保存", "info")
                    return
                if head in ("/rank", "/perm"):
                    if self.compose_mode == "edit_comment":
                        self._set_status("编辑评论时不支持设置可见权限。", "info")
                        return
                    if arg_c:
                        rv = normalize_post_rank(arg_c)
                        if rv is None:
                            self._set_status("权限可选: 0(公开) / 1~6(Lv1~Lv6) / 255(私有)", "warn")
                            return
                        for idx, (val, _) in enumerate(POST_RANK_OPTIONS):
                            if val == rv:
                                self.compose_rank_idx = idx
                                break
                    else:
                        self.compose_rank_idx = (self.compose_rank_idx + 1) % len(POST_RANK_OPTIONS)
                    self.compose_confirm_private = False
                    _, rlbl = POST_RANK_OPTIONS[self.compose_rank_idx]
                    self._set_status(f"帖子可见权限已设为: {rlbl}", "ok")
                    return
                if head in ("/undo", "/del"):
                    if self.compose_body_lines:
                        self.compose_body_lines.pop()
                        self._set_status(f"已撤销最后一行（剩余 {len(self.compose_body_lines)} 行）", "info")
                    else:
                        self._set_status("正文为空，无需撤销", "info")
                    return
                if head in ("/clear", "/reset"):
                    if self.compose_mode == "new":
                        self.compose_title = ""
                        self.compose_focus = "title"
                    else:
                        self.compose_focus = "body"
                    self.compose_body_lines = []
                    self.compose_confirm_inside = False
                    self.compose_confirm_private = False
                    self._set_status("已清空正文内容", "info")
                    return
                if head in ("/cat", "/c") and arg_c:
                    if self.compose_mode != "new":
                        self._set_status("编辑模式暂不支持修改板块，仅支持修改标题/正文/权限。", "info")
                        return
                    norm = normalize_category(arg_c)
                    for idx, (slug, lbl) in enumerate(POSTABLE_CATEGORIES):
                        if slug == norm:
                            self.compose_cat_idx = idx
                            self.compose_confirm_inside = False
                            self._set_status(f"发帖板块已切换为: {lbl} ({slug})", "ok")
                            return
                    self._set_status(f"未知发帖板块: {arg_c}", "warn")
                    return
                self._handle_slash_command(raw)
                return

            if not raw:
                if self.compose_focus == "body" and self.compose_body_lines:
                    # Blank Enter in body inserts a blank paragraph line
                    self.compose_body_lines.append("")
                    self.compose_scroll = 999999
                    self._set_status("已插入空行（输入 /send 或点击 [立即发布] 提交）", "info")
                elif self.compose_focus == "title" and self.compose_title:
                    self.compose_focus = "body"
                    self._set_status("已切到正文输入（每按一次 Enter 追加一行，/send 发布）", "info")
                return

            if self.compose_focus == "title":
                self.compose_title = raw
                self.input_text = ""
                self.cursor_pos = 0
                self.compose_focus = "body"
                self._set_status("标题已设置！现在可直接输入正文（每按回车追加一行），输入 /send 发布", "ok")
                return

            # Focus == "body": append line
            self.compose_body_lines.append(self.input_text)
            self.input_text = ""
            self.cursor_pos = 0
            self.compose_scroll = 999999
            self.compose_confirm_inside = False
            self._set_status(f"已添加第 {len(self.compose_body_lines)} 行正文（/send 发布 · /editor 外部编辑器 · /undo 撤销）", "info")
            return

        # Empty Enter
        if not raw:
            if self.view == "list" and self.posts:
                post = self.posts[self.selected_idx]
                self._post_return_view = "list"
                self._pending_target_floor = None
                self.open_post_async(post.post_id, page=1, summary_fallback=post)
            elif self.view == "notifications":
                self.open_notification_item(self.notify_selected_idx)
            elif self.view == "user_space":
                self.open_user_space_item(self.user_space_selected)
            elif self.view == "image_viewer":
                self._navigate_back()
            elif self.view in ("help", "history", "autocheckin"):
                self.view = self.prev_view if self.prev_view in ("list", "post") else "list"
            return

        # Slash command handling
        if raw.startswith("/"):
            # If popup is active and user typed partial command like "/ch", pick selected command
            matches = match_slash_commands(raw)
            if " " not in raw and matches:
                chosen = matches[min(self.cmd_popup_idx, len(matches) - 1)]
                if chosen.needs_arg:
                    self.input_text = chosen.name + " "
                    self.cursor_pos = len(self.input_text)
                    self.cmd_popup_idx = 0
                    return
                raw = chosen.name

            self.input_history.append(raw)
            self.input_text = ""
            self.cursor_pos = 0
            self.cmd_popup_idx = 0
            self._handle_slash_command(raw)
            return

        # Non-slash plain text input:
        self.input_history.append(raw)
        if raw.lower() in ("exit", "quit") and self.view not in ("post", "compose", "login", "message_thread"):
            self.input_text = ""
            self.cursor_pos = 0
            self._running = False
            return

        if self.view == "message_thread" and self.current_thread is not None:
            if not self.cfg.effective_cookie():
                self._set_status("请先使用 /login 配置登录 Cookie 后再发送私信。", "warn")
                return
            if self.current_thread.peer_id == 5230:
                self._set_status("系统通知会话不支持回复。", "warn")
                return
            msg_body = raw
            self.input_text = ""
            self.cursor_pos = 0
            self.send_dm_async(self.current_thread.peer_id, msg_body)
            return

        if self.view == "post" and self.current_post is not None:
            # Directly post comment in post detail view!
            if not self.cfg.effective_cookie():
                self._set_status("请先使用 /login 配置登录 Cookie 后再发表评论（草稿已保留）", "warn")
                return
            if self.current_post.locked:
                self._set_status("该帖子已锁定，无法发表评论。", "warn")
                return
            comment_body = raw
            self.input_text = ""
            self.cursor_pos = 0
            self.do_comment_async(self.current_post.post_id, comment_body)
            return

        if self.view == "list":
            # Plain text in list view triggers official full-site keyword search!
            self.search_keyword = raw
            self.input_text = ""
            self.cursor_pos = 0
            self.load_list_async(page=1, reset_cursor=True)
            return

        # In help/history views, go back
        self.input_text = ""
        self.cursor_pos = 0
        self.view = self.prev_view if self.prev_view in ("list", "post") else "list"

    def _handle_slash_command(self, raw: str) -> None:
        parts = raw.split(" ", 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/quit", "/q", "/exit"):
            self._running = False
            return

        if cmd in ("/new", "/post", "/compose", "/publish"):
            self.open_compose_view(arg)
            return

        if cmd in ("/edit", "/modify"):
            self.open_edit_view(arg)
            return

        if cmd in ("/like", "/tip", "/feed", "/jt", "/加鸡腿"):
            self.do_like_floor(arg)
            return

        if cmd in ("/user", "/u", "/space", "/profile"):
            target_u = arg.strip().lstrip("@")
            if target_u.lower() in ("me", "self", "my", "我", "自己"):
                me_user = (
                    self.login_status.user
                    if (self.login_status.logged_in and self.login_status.user and self.login_status.user.member_id)
                    else (self.dashboard.user if (self.dashboard and self.dashboard.user.member_id) else None)
                )
                if me_user is not None:
                    self.open_user_space_async(uid=me_user.member_id, username=me_user.username, open_view=True)
                else:
                    self._set_status("请先使用 /login 登录后再查看自己的发帖与评论。", "warn")
                return
            if target_u:
                if target_u.isdigit():
                    self.open_user_space_async(uid=int(target_u), open_view=True)
                else:
                    # Try local cache lookup from current post/list first
                    found_uid: int | None = None
                    if self.current_post is not None:
                        for fl in self.current_post.floors:
                            if fl.author.lower() == target_u.lower() and fl.author_id:
                                found_uid = fl.author_id
                                break
                    if found_uid is None:
                        for p in self.all_posts:
                            if p.author.lower() == target_u.lower() and p.author_id:
                                found_uid = p.author_id
                                break
                    self.open_user_space_async(uid=found_uid, username=target_u, open_view=True)
                return
            # No arg: infer from current context (selected floor -> OP -> selected list post -> self)
            if self.view == "post" and self.current_post is not None:
                fl: PostFloor | None = None
                if 0 <= self.selected_floor_idx < len(self.current_post.floors):
                    fl = self.current_post.floors[self.selected_floor_idx]
                elif self.current_post.floors:
                    fl = self.current_post.floors[0]
                if fl is not None:
                    self.open_user_space_async(uid=fl.author_id, username=fl.author, open_view=True)
                    return
            if self.view == "list" and self.posts and 0 <= self.selected_idx < len(self.posts):
                p = self.posts[self.selected_idx]
                self.open_user_space_async(uid=p.author_id, username=p.author, open_view=True)
                return
            if self.login_status.logged_in and self.login_status.user and self.login_status.user.member_id:
                self.open_user_space_async(
                    uid=self.login_status.user.member_id,
                    username=self.login_status.user.username,
                    open_view=True,
                )
                return
            self._set_status("用法: /user <用户名或UID>（如 /user 56346），或在列表中直接点击用户名", "warn")
            return

        if cmd in ("/notify", "/notif", "/inbox", "/msg", "/bell"):
            low = arg.lower().strip()
            if cmd == "/bell" or low.startswith("bell"):
                sub = low[4:].strip() if low.startswith("bell") else low
                if sub in ("on", "true", "1", "开", "开启"):
                    self.cfg.notify_bell = True
                elif sub in ("off", "false", "0", "关", "关闭"):
                    self.cfg.notify_bell = False
                else:
                    self.cfg.notify_bell = not self.cfg.effective_notify_bell()
                save_config(self.cfg)
                state_s = "开启" if self.cfg.notify_bell else "关闭"
                self._set_status(f"新通知终端响铃提醒已{state_s}（每 {self.cfg.effective_notify_interval()} 秒后台检测）", "ok")
                return
            if low.startswith("read") or low in ("已读", "全部已读"):
                sub = low[4:].strip() if low.startswith("read") else ("all" if "全部" in low else "")
                if sub in ("all", "全部"):
                    self.mark_notifications_read_async(kind="all")
                elif sub in ("at", "at_me", "@", "@我"):
                    self.mark_notifications_read_async(kind="at_me")
                elif sub in ("reply", "回复"):
                    self.mark_notifications_read_async(kind="reply")
                elif sub in ("msg", "message", "私信"):
                    self.mark_notifications_read_async(kind="message")
                elif self.view == "notifications":
                    self.mark_notifications_read_async(kind=NOTIFY_TABS[self.notify_tab_idx][0])
                else:
                    self.mark_notifications_read_async(kind="all")
                return
            if low.startswith("talk ") or low.startswith("dm "):
                uid_str = arg.split(None, 1)[1].strip()
                if uid_str.isdigit():
                    self.open_message_thread_async(int(uid_str))
                else:
                    self._set_status("用法: /notify talk <UID>（如 /notify talk 5230 查看系统通知）", "warn")
                return
            if low in ("at", "at_me", "@", "@我", "reply", "replies", "回复", "msg", "message", "messages", "dm", "私信", "系统"):
                self.open_notifications_async(tab=low, open_view=True, auto_pick_unread=False)
                return
            self.open_notifications_async(open_view=True, auto_pick_unread=True)
            return

        if cmd in ("/help", "/h"):
            if self.view not in ("help", "history", "login", "status", "autocheckin", "notifications", "message_thread"):
                self.prev_view = self.view
            self.help_scroll = 0
            self.view = "help"
            return

        if cmd in ("/home", "/index", "/main", "/首页"):
            reset_all = arg.lower() in ("all", "reset", "clear", "全部")
            self._go_home(reset_filter=reset_all)
            return

        if cmd in ("/back", "/b"):
            self._navigate_back()
            if self.view == "notifications":
                self._set_status("已返回通知中心", "info")
            elif self.view == "user_space":
                self._set_status("已返回用户主页", "info")
            elif self.view == "status":
                self._set_status("已返回账号状态", "info")
            elif self.view == "post":
                self._set_status("已返回帖子详情", "info")
            else:
                self._set_status("已返回帖子列表", "info")
            return

        if cmd in ("/checkin", "/qd", "/signin"):
            fixed = arg.lower() in ("fixed", "--fixed", "5", "固定")
            self.do_checkin_async(random_mode=False if fixed else True)
            return

        if cmd in ("/autocheckin", "/auto", "/ac"):
            low = arg.lower().strip()
            if not low or low in ("status", "view", "show", "查看"):
                self.load_auto_checkin_async(open_view=True)
                return
            if low in ("on", "enable", "start", "开", "开启"):
                self.set_auto_checkin_async(enabled=True)
                return
            if low in ("off", "disable", "stop", "关", "关闭"):
                self.set_auto_checkin_async(enabled=False)
                return
            if low in ("toggle", "switch", "切换"):
                self.toggle_auto_checkin_async()
                return
            if low in ("fixed", "--fixed", "5", "固定"):
                self.set_auto_checkin_async(mode="fixed")
                return
            if low in ("random", "--random", "随机"):
                self.set_auto_checkin_async(mode="random")
                return
            parts_arg = arg.split()
            if parts_arg[0].lower() in ("delay", "rand", "随机延迟") and len(parts_arg) >= 2:
                try:
                    d_val = normalize_delay_minutes(parts_arg[1])
                except ValueError as exc:
                    self._set_status(str(exc), "warn")
                    return
                self.set_auto_checkin_async(delay=d_val)
                return
            time_candidate = parts_arg[1] if (parts_arg[0].lower() == "time" and len(parts_arg) >= 2) else parts_arg[0]
            try:
                t_norm = normalize_time_str(time_candidate)
            except ValueError:
                self._set_status(
                    "用法: /autocheckin [on|off|toggle|fixed|random|00:00|delay 30]",
                    "warn",
                )
                return
            self.set_auto_checkin_async(time_str=t_norm)
            return

        if cmd in ("/history",):
            if self.view not in ("help", "history", "login", "status", "autocheckin"):
                self.prev_view = self.view
            self.view = "history"
            return

        if cmd in ("/update", "/upgrade"):
            low = arg.lower().strip()
            if not low or low in ("check", "status", "检查"):
                self.check_update_async(silent=False)
                return
            if low in ("now", "apply", "yes", "y", "更新", "立即更新"):
                self.apply_update_async(force=False)
                return
            if low in ("force", "--force", "强制"):
                self.apply_update_async(force=True)
                return
            self._set_status("用法: /update（检查更新） | /update now（同步远端代码） | /update force（同版本也重新安装）", "warn")
            return

        if cmd in ("/status", "/me", "/whoami", "/credit"):
            if not self.cfg.effective_cookie():
                self._set_status("当前未登录（输入 /login 导入 Cookie）", "warn")
            else:
                self.load_dashboard_async(open_view=True)
            return

        if cmd in ("/login", "/auth"):
            if arg:
                self._save_login_input(arg)
            else:
                if self.view not in ("help", "history", "login", "status", "autocheckin"):
                    self.prev_view = self.view
                self.view = "login"
                self._set_status("请直接粘贴 Cookie 或浏览器「Copy as cURL」后按回车保存（Esc 取消）", "info")
            return

        if cmd == "/logout":
            clear_config()
            self.cfg = load_config()
            self.client = NodeSeekClient(self.cfg, timeout=self.timeout)
            self.login_status = LoginStatus(logged_in=False, state="unconfigured", message="未登录")
            self.dashboard = None
            self.unread_counts = UnreadCounts()
            self._unread_initialized = False
            self.notify_at_me = []
            self.notify_replies = []
            self.notify_conversations = []
            self.current_thread = None
            if self.view in ("status", "notifications", "message_thread"):
                self.view = "list"
            self._set_status("已清除本地 Cookie 并退出登录状态。", "ok")
            return

        if cmd in ("/theme", "/t"):
            choice = arg.lower()
            if not choice:
                # Cycle light -> dark -> auto
                order = ["light", "dark", "auto"]
                cur = self.theme_mode if self.theme_mode in order else "auto"
                choice = order[(order.index(cur) + 1) % len(order)]
            if choice in ("浅色", "白底", "white"):
                choice = "light"
            elif choice in ("深色", "黑底", "black"):
                choice = "dark"
            elif choice in ("自动",):
                choice = "auto"
            if choice not in ("auto", "light", "dark"):
                self._set_status("用法: /theme light（白底） | /theme dark（黑底） | /theme auto（自动）", "warn")
                return
            self.theme_mode = choice
            self.theme = resolve_theme(self.theme_mode, self._detected_bg)
            self.cfg.theme = choice
            save_config(self.cfg)
            self.post_render_width = 0  # re-render post body with new theme colors
            self._set_status(f"已切换主题：{choice}（当前配色: {self.theme.name}）", "ok")
            return

        if cmd in ("/mouse", "/m"):
            self.mouse_enabled = not self.mouse_enabled
            if sys.stdout.isatty():
                seq = "\x1b[?1000h\x1b[?1006h" if self.mouse_enabled else "\x1b[?1006l\x1b[?1000l"
                sys.stdout.write(seq)
                sys.stdout.flush()
            if self.mouse_enabled:
                self._set_status("已开启鼠标点击与滚轮（按住 Shift/Option 可拖选复制文字）", "ok")
            else:
                self._set_status("已关闭鼠标捕获（现在可直接拖选复制文字；再输 /mouse 可重新开启）", "info")
            return

        if cmd in ("/refresh", "/rf"):
            if self.view == "image_viewer":
                self.image_viewer_payload = ""
                self.image_viewer_payload_key = None
                self._clear_graphics_next_frame = True
                self._load_viewer_image_async()
            elif self.view == "post" and self.current_post is not None:
                self.open_post_async(self.current_post.post_id, page=self.current_post.page)
            elif self.view == "notifications":
                self.open_notifications_async(open_view=False, auto_pick_unread=False)
            elif self.view == "user_space" and self.user_space_uid is not None:
                self.open_user_space_async(
                    uid=self.user_space_uid,
                    username=self.user_space_name,
                    tab=self.user_space_tab,
                    page=self.user_space_page,
                    open_view=False,
                )
            elif self.view == "message_thread" and self.current_thread is not None:
                self.open_message_thread_async(self.current_thread.peer_id)
            elif self.view == "status":
                self.load_dashboard_async(open_view=False)
            elif self.view == "autocheckin":
                self.load_auto_checkin_async(open_view=False)
            else:
                self.load_list_async(page=self.list_page)
            return

        if cmd in ("/sort", "/so"):
            if not arg:
                target_sort = "replyTime" if self.sort_by == "postTime" else "postTime"
            else:
                target_sort = normalize_sort_by(arg)
                if not target_sort:
                    self._set_status("用法: /sort post（最新发布/新帖子） | /sort reply（最新更新/新评论）", "warn")
                    return
            self.sort_by = target_sort
            self.cfg.sort_by = target_sort
            save_config(self.cfg)
            self.view = "list"
            self.load_list_async(page=1, reset_cursor=True)
            return

        if cmd in ("/cat", "/c"):
            if not arg or arg.lower() in ("all", "全部", "reset"):
                self.tab_index = 0
                self.view = "list"
                self.load_list_async(page=1, reset_cursor=True)
                return
            norm = normalize_category(arg)
            found_idx = None
            for idx, (slug, _) in enumerate(CATEGORY_TABS):
                if slug == norm:
                    found_idx = idx
                    break
            if found_idx is None:
                avail_cats = "/".join(slug for slug, _ in CATEGORY_TABS if slug)
                self._set_status(f"未知分类「{arg}」，可选: {avail_cats}", "warn")
                return
            self.tab_index = found_idx
            self.view = "list"
            self.load_list_async(page=1, reset_cursor=True)
            return

        if cmd in ("/search", "/s"):
            prev_kw = self.search_keyword
            prev_src = self.list_source
            self.search_keyword = arg
            self.view = "list"
            if arg:
                self.load_list_async(page=1, reset_cursor=True)
            elif prev_kw or prev_src == "search":
                self.load_list_async(page=1, reset_cursor=True)
            else:
                self._set_status("当前未设置搜索条件", "info")
            return

        if cmd in ("/open", "/o"):
            if not arg:
                self._set_status("用法: /open <帖子ID或列表编号>[#楼层] [页码|last]", "warn")
                return
            toks = arg.split()
            target = toks[0]
            target_floor = extract_post_target_floor(target)
            page_override: int | None = None
            go_last = False
            if len(toks) > 1:
                extra = toks[1].strip().lower()
                if extra in ("last", "end", "tail", "尾", "尾页"):
                    go_last = True
                elif extra.startswith("#") and extra[1:].isdigit():
                    target_floor = int(extra[1:])
                elif extra.isdigit():
                    page_override = int(extra)
            # Check list index first if small number (without #floor)
            if target.isdigit() and 1 <= int(target) <= len(self.posts):
                p = self.posts[int(target) - 1]
                self._post_return_view = "list"
                self._pending_target_floor = target_floor
                open_page = page_override or (floor_to_page(target_floor) if target_floor is not None else 1)
                self.open_post_async(
                    p.post_id,
                    page=open_page,
                    summary_fallback=p,
                    go_last_page=go_last,
                    scroll_to_last_floor=go_last,
                )
                return
            pid, url_page = extract_post_id(target)
            if pid is None:
                self._set_status(f"无法识别帖子 ID: {target}", "err")
                return
            fallback = next((p for p in self.all_posts if p.post_id == pid), None)
            self._post_return_view = "list"
            self._pending_target_floor = target_floor
            open_page = (
                page_override
                or (floor_to_page(target_floor) if target_floor is not None else None)
                or url_page
                or 1
            )
            self.open_post_async(
                pid,
                page=open_page,
                summary_fallback=fallback,
                go_last_page=go_last,
                scroll_to_last_floor=go_last,
            )
            return

        if cmd in ("/op", "/lz", "/onlyop", "/author"):
            low = arg.lower().strip()
            if not low:
                self._set_post_only_op(None)
            elif low in ("on", "1", "true", "yes", "开", "开启"):
                self._set_post_only_op(True)
            elif low in ("off", "0", "false", "no", "关", "关闭", "all", "全部"):
                self._set_post_only_op(False)
            elif low in ("next", "n", "下", "下一页"):
                self.find_op_page_async(direction=1)
            elif low in ("prev", "p", "pr", "上", "上一页"):
                self.find_op_page_async(direction=-1)
            else:
                self._set_status("用法: /op [on|off|next|prev]（无参数直接切换只看楼主）", "warn")
            return

        if cmd in ("/floor", "/f", "/fl", "/goto", "/g"):
            raw = arg.strip()
            if not raw:
                self._set_status("用法: /floor <#楼层|0|last>（如 /f 88、/f #0、/f last）", "warn")
                return
            low = raw.lower()
            if low in ("last", "end", "tail", "尾", "尾页", "最新"):
                self._handle_slash_command("/last")
                return
            if low in ("first", "top", "op", "主楼", "楼主"):
                self.jump_to_floor(0)
                return
            cleaned = raw.lstrip("#").rstrip("楼fF").strip()
            if not cleaned.isdigit():
                self._set_status(f"无效楼层「{raw}」，请输入楼层数字（如 /f 88）或 /f last", "warn")
                return
            self.jump_to_floor(int(cleaned))
            return

        if cmd in ("/last", "/end", "/tail"):
            if self.view == "post" and self.current_post is not None:
                d = self.current_post
                if d.page < d.total_pages:
                    self._pending_target_floor = None
                    self.open_post_async(d.post_id, page=d.total_pages, scroll_to_last_floor=True)
                else:
                    if self.post_floor_line_starts:
                        self.post_scroll = max(0, self.post_floor_line_starts[-1][0] - 1)
                        last_fl = self.post_floor_line_starts[-1][1]
                        self._set_status(f"已在尾页（第 {d.page}/{d.total_pages} 页），已定位到 {last_fl.floor}", "ok")
                    else:
                        self.post_scroll = 999999
                        self._set_status(f"已在尾页（第 {d.page}/{d.total_pages} 页）", "info")
            elif self.view == "user_space" and self.user_space_uid is not None:
                self.open_user_space_async(
                    uid=self.user_space_uid,
                    username=self.user_space_name,
                    tab=self.user_space_tab,
                    page=max(1, self.user_space_total_pages),
                    open_view=False,
                )
            else:
                self.view = "list"
                self.load_list_async(page=max(1, self.list_total_pages), reset_cursor=True)
            return

        if cmd in ("/first", "/top"):
            if self.view == "post" and self.current_post is not None:
                d = self.current_post
                if d.page > 1:
                    self._pending_target_floor = None
                    self._pending_scroll_to_last_floor = False
                    self.open_post_async(d.post_id, page=1)
                else:
                    self.post_scroll = 0
                    self._set_status("已回到第 1 页顶部（#0 主楼）", "info")
            elif self.view == "user_space" and self.user_space_uid is not None:
                self.open_user_space_async(
                    uid=self.user_space_uid,
                    username=self.user_space_name,
                    tab=self.user_space_tab,
                    page=1,
                    open_view=False,
                )
            else:
                self.view = "list"
                self.load_list_async(page=1, reset_cursor=True)
            return

        if cmd in ("/lottery", "/lucky", "/抽奖"):
            if self.view != "post" or self.current_post is None:
                self._set_status("请先打开一个帖子再使用 /lottery 查看或刷新抽奖状态", "warn")
                return
            d = self.current_post
            if d.lotteries:
                self.post_scroll = 0
                self._set_status("正在刷新抽奖参与人数与开奖状态...", "info")
                self._refresh_post_lotteries_async(d, force=True, notify=True)
                return
            if d.page > 1:
                pid = d.post_id

                def _probe_p1() -> None:
                    try:
                        p1 = self.client.fetch_post(pid, page=1)
                    except NodeSeekError as exc:
                        self._set_status(f"检查主楼抽奖链接失败: {exc}", "err")
                        return
                    if not p1.lotteries:
                        self._set_status("当前帖子未检测到 NodeSeek 官方抽奖链接（/lucky?...）", "info")
                        return
                    with self._lock:
                        self._post_lotteries_cache[pid] = list(p1.lotteries)
                        if self.current_post is not None and self.current_post.post_id == pid:
                            self.current_post.lotteries = list(p1.lotteries)
                            self.post_scroll = 0
                            self.post_render_width = 0
                            self._last_body_signature = None
                            self._dirty = True
                            cur = self.current_post
                        else:
                            cur = None
                    if cur is not None:
                        self._refresh_post_lotteries_async(cur, force=True, notify=True)

                self._run_async(f"正在检测帖子 #{pid} 主楼抽奖信息...", _probe_p1)
                return
            self._set_status("当前帖子未检测到 NodeSeek 官方抽奖链接（/lucky?...）", "info")
            return

        if cmd in ("/page", "/p"):
            if not arg.isdigit() or int(arg) < 1:
                self._set_status("用法: /page <正整数页码>（如 /p 2）", "warn")
                return
            if self.view == "post" and self.current_post is not None:
                pnum = min(int(arg), max(1, self.current_post.total_pages))
                self.open_post_async(self.current_post.post_id, page=pnum)
            elif self.view == "user_space" and self.user_space_uid is not None:
                pnum = min(int(arg), max(1, self.user_space_total_pages))
                self.open_user_space_async(
                    uid=self.user_space_uid,
                    username=self.user_space_name,
                    tab=self.user_space_tab,
                    page=pnum,
                    open_view=False,
                )
            else:
                pnum = min(int(arg), max(1, self.list_total_pages))
                self.view = "list"
                self.load_list_async(page=pnum, reset_cursor=True)
            return

        if cmd in ("/next", "/n"):
            if self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx + 1 < len(self.image_viewer_list):
                    self.image_viewer_idx += 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
                else:
                    self._set_status("已经是最后一张图片", "info")
            elif self.view == "user_space" and self.user_space_uid is not None:
                if self.user_space_page < self.user_space_total_pages:
                    self.open_user_space_async(
                        uid=self.user_space_uid,
                        username=self.user_space_name,
                        tab=self.user_space_tab,
                        page=self.user_space_page + 1,
                        open_view=False,
                    )
                else:
                    self._set_status(f"已经是最后一页（共 {self.user_space_total_pages} 页）", "info")
            elif self.view == "post" and self.current_post is not None:
                if self.current_post.page < self.current_post.total_pages:
                    self.open_post_async(self.current_post.post_id, page=self.current_post.page + 1)
                else:
                    self._set_status(f"已经是最后一页评论（共 {self.current_post.total_pages} 页）", "info")
            else:
                if self.list_page < self.list_total_pages:
                    self.view = "list"
                    self.load_list_async(page=self.list_page + 1, reset_cursor=True)
                else:
                    self._set_status(f"已经是最后一页（共 {self.list_total_pages} 页）", "info")
            return

        if cmd in ("/prev", "/pr"):
            if self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx > 0:
                    self.image_viewer_idx -= 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
                else:
                    self._set_status("已经是第 1 张图片", "info")
            elif self.view == "user_space" and self.user_space_uid is not None:
                if self.user_space_page > 1:
                    self.open_user_space_async(
                        uid=self.user_space_uid,
                        username=self.user_space_name,
                        tab=self.user_space_tab,
                        page=self.user_space_page - 1,
                        open_view=False,
                    )
                else:
                    self._set_status("已经是第 1 页", "info")
            elif self.view == "post" and self.current_post is not None:
                if self.current_post.page > 1:
                    self.open_post_async(self.current_post.post_id, page=self.current_post.page - 1)
                else:
                    self._set_status("已经是第 1 页评论", "info")
            else:
                if self.list_page > 1:
                    self.view = "list"
                    self.load_list_async(page=self.list_page - 1, reset_cursor=True)
                else:
                    self._set_status("已经是第 1 页", "info")
            return

        if cmd in ("/image", "/img"):
            low = arg.lower().strip()
            if low in SUPPORTED_PROTOCOLS:
                self.image_protocol_mode = low
                self.cfg.image_protocol = low
                save_config(self.cfg)
                self.image_viewer_payload = ""
                self.image_viewer_payload_key = None
                self.post_render_width = 0
                self._last_body_signature = None
                eff = self._effective_image_protocol()
                self._set_status(
                    f"图片协议已设为 {low}（当前生效: {protocol_display_name(eff)}）",
                    "ok",
                )
                if self.view == "image_viewer":
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
                elif self.view == "post" and self.current_post is not None:
                    self._clear_graphics_next_frame = True
                    self._prefetch_post_inline_images(self.current_post)
                return
            if self.view in ("post", "image_viewer") and self.current_post is not None:
                imgs = self.current_post.all_images()
                if not imgs:
                    self._set_status("当前帖子页面没有可预览的图片。", "info")
                    return
                if not low:
                    self.open_image_viewer(imgs[0].index)
                    return
                cleaned_idx = low.lstrip("#")
                if cleaned_idx.isdigit():
                    self.open_image_viewer(int(cleaned_idx))
                    return
            eff = self._effective_image_protocol()
            pil_state = "Pillow 已启用" if has_pillow() else "Pillow 未安装"
            self._set_status(
                f"当前图片协议: {self.image_protocol_mode}（生效: {protocol_display_name(eff)} · {pil_state}）· "
                "用法: /img <编号> 或 /img auto|kitty|iterm2|sixel|off",
                "info",
            )
            return

        if cmd in ("/reply", "/r", "/comment"):
            if self.view != "post" or self.current_post is None:
                self._set_status("请先进入帖子详情页后再发表评论。", "warn")
                return
            if not arg:
                self._set_status("用法: /reply <评论内容>  或  /reply #2 <回复内容>", "warn")
                return
            if self.current_post.locked:
                self._set_status("该帖子已锁定，无法发表评论。", "warn")
                return
            # Expand "/reply #2 hello" into "@author #2 hello" automatically!
            content = arg
            m = re.match(r"^#(\d+)\s+(.+)$", arg, re.S)
            if m:
                floor_num = f"#{m.group(1)}"
                body_rest = m.group(2).strip()
                target_floor = next((f for f in self.current_post.floors if f.floor == floor_num), None)
                if target_floor and target_floor.author and target_floor.author != "未知用户":
                    content = f"@{target_floor.author} {floor_num} {body_rest}"
            self.do_comment_async(self.current_post.post_id, content)
            return

        self._set_status(f"未知命令: {cmd}（输入 /help 查看全部命令）", "warn")

    def _select_post_floor(self, floor_idx: int, *, scroll_to_floor: bool = False) -> None:
        if self.current_post is None or not (0 <= floor_idx < len(self.current_post.floors)):
            return
        self.selected_floor_idx = floor_idx
        self.post_render_width = 0  # refresh highlight indicator
        floor = self.current_post.floors[floor_idx]
        prefix = f"@{floor.author} {floor.floor} " if floor.author and floor.author != "未知用户" else f"{floor.floor} "
        body_clean = re.sub(r"^(?:@\S+\s+)?#\d+\s+", "", self.input_text)
        self.input_text = prefix + body_clean
        self.cursor_pos = len(self.input_text)
        if scroll_to_floor:
            for line_start, fl in self.post_floor_line_starts:
                if fl is floor or fl.floor == floor.floor:
                    self.post_scroll = max(0, line_start - 1)
                    break
        self._set_status(f"已选中 {floor.floor} ({floor.author})，输入内容后回车即可回复（Esc 取消）", "info")

    def _effective_image_protocol(self) -> str:
        return detect_image_protocol(
            self.image_protocol_mode,
            probed=self._probed_image_protocol,
        )

    def _inline_image_box(self, width: int | None = None) -> tuple[int, int]:
        w = width if width is not None else self.cols
        base_vh = max(6, self.rows - 8)
        max_cols = max(24, min(68, w - 8))
        max_rows = max(4, min(14, base_vh - 4))
        return max_cols, max_rows

    def _prefetch_post_inline_images(self, detail: PostDetail | None = None) -> None:
        target = detail or self.current_post
        if target is None:
            return
        proto = self._effective_image_protocol()
        if proto == "none":
            return
        imgs = target.all_images()[:12]
        if not imgs:
            return
        max_cols, max_rows = self._inline_image_box()

        for img in imgs:
            key = (img.url, proto, max_cols, max_rows)
            err_key = (img.url, proto)
            with self._lock:
                if key in self._inline_images or key in self._inline_image_loading or err_key in self._inline_image_errors:
                    continue
                self._inline_image_loading.add(key)

            def _worker(
                im: PostImage = img,
                k: tuple[str, str, int, int] = key,
                ek: tuple[str, str] = err_key,
                pr: str = proto,
                mc: int = max_cols,
                mr: int = max_rows,
            ) -> None:
                with self._inline_img_sem:
                    try:
                        fetched = fetch_image(im.url, self.cfg, timeout=self.timeout)
                        enc = encode_image_with_metrics(
                            fetched,
                            pr,
                            max_cols=mc,
                            max_rows=mr,
                            filename=im.label(),
                        )
                        with self._lock:
                            self._inline_images[k] = enc
                            self._inline_image_errors.pop(ek, None)
                            self.post_render_width = 0
                            self._last_body_signature = None
                            self._dirty = True
                    except ImageRenderError as exc:
                        with self._lock:
                            self._inline_image_errors[ek] = str(exc)
                            self.post_render_width = 0
                            self._last_body_signature = None
                            self._dirty = True
                    finally:
                        with self._lock:
                            self._inline_image_loading.discard(k)

            threading.Thread(target=_worker, daemon=True).start()

    def _image_canvas_size(self) -> tuple[int, int]:
        vh = self._viewport_height()
        return max(20, self.cols - 6), max(6, vh - 3)

    def open_image_viewer(self, target_index: int = 1) -> None:
        if self.current_post is None:
            self._set_status("请先打开包含图片的帖子。", "warn")
            return
        imgs = self.current_post.all_images()
        if not imgs:
            self._set_status("当前帖子页面没有图片。", "info")
            return
        pos = 0
        for i, im in enumerate(imgs):
            if im.index == target_index:
                pos = i
                break
        else:
            if 1 <= target_index <= len(imgs):
                pos = target_index - 1
            else:
                self._set_status(f"图片编号超出范围（当前页共 {len(imgs)} 张图片）", "warn")
                return

        self.image_viewer_list = imgs
        self.image_viewer_idx = pos
        self.image_viewer_payload = ""
        self.image_viewer_payload_key = None
        self.image_viewer_error = ""
        self.view = "image_viewer"
        self._clear_graphics_next_frame = True
        self._load_viewer_image_async()

    def _load_viewer_image_async(self) -> None:
        if not self.image_viewer_list or not (0 <= self.image_viewer_idx < len(self.image_viewer_list)):
            return
        img = self.image_viewer_list[self.image_viewer_idx]
        proto = self._effective_image_protocol()
        canvas_cols, canvas_rows = self._image_canvas_size()
        cache_key = (img.url, proto, canvas_cols, canvas_rows)

        if proto == "none":
            self.image_viewer_payload = ""
            self.image_viewer_payload_key = None
            self.image_viewer_error = (
                "当前终端未检测到原生图片协议（iTerm2 / Kitty / Sixel），已回退为链接展示。"
            )
            self._set_status(
                f"图片 #{img.index} 回退链接模式（如终端支持，可输入 /img kitty|iterm2|sixel 手动开启）",
                "warn",
            )
            return

        if self.image_viewer_payload_key == cache_key and self.image_viewer_payload:
            self.image_viewer_error = ""
            self._dirty = True
            return

        with self._lock:
            self._image_req_id += 1
            req_id = self._image_req_id
            self.image_viewer_payload = ""
            self.image_viewer_payload_key = None
            self.image_viewer_error = ""

        def task() -> None:
            try:
                fetched = fetch_image(img.url, self.cfg, timeout=self.timeout)
                payload = encode_image_for_protocol(
                    fetched,
                    proto,
                    max_cols=canvas_cols,
                    max_rows=canvas_rows,
                    filename=img.label(),
                )
                with self._lock:
                    if req_id != self._image_req_id:
                        return
                    self.image_viewer_payload = payload
                    self.image_viewer_payload_key = cache_key
                    self.image_viewer_error = ""
                    self._clear_graphics_next_frame = True
                    cache_tag = "缓存" if fetched.cached else f"{len(fetched.data) // 1024}KB"
                    self.status_msg = (
                        f"已渲染图片 #{img.index}（{protocol_display_name(proto)} · {fetched.fmt.upper()} · {cache_tag}）"
                    )
                    self.status_level = "ok"
                    self._dirty = True
            except ImageRenderError as exc:
                with self._lock:
                    if req_id != self._image_req_id:
                        return
                    self.image_viewer_payload = ""
                    self.image_viewer_payload_key = None
                    self.image_viewer_error = str(exc)
                    self.status_msg = f"图片 #{img.index} 渲染失败，已回退链接：{exc}"
                    self.status_level = "warn"
                    self._dirty = True

        self._run_async(f"正在加载图片 #{img.index} ({img.label()})...", task)

    def _go_home(self, *, reset_filter: bool = False) -> None:
        """Jump straight back to the homepage post list from any view."""
        if self.view in ("image_viewer", "post"):
            self._clear_graphics_next_frame = True
        self.image_viewer_payload = ""
        self.prev_view = "list"
        self._post_return_view = "list"
        self.user_space_return_view = "list"
        self.selected_floor_idx = -1
        self.view = "list"
        if reset_filter:
            self.tab_index = 0
            self.search_keyword = ""
            self.load_list_async(page=1, reset_cursor=True)
            self._set_status("已回到主页（全部板块 · 第 1 页）", "ok")
        elif not self.posts:
            self.load_list_async(page=1, reset_cursor=True)
        else:
            self._set_status("已回到主页列表", "info")

    def _navigate_back(self) -> None:
        if self.view == "image_viewer":
            self.view = "post" if self.current_post is not None else "list"
            self.image_viewer_payload = ""
            self._clear_graphics_next_frame = True
            return
        if self.view == "message_thread":
            self.view = "notifications"
            self.selected_floor_idx = -1
        elif self.view == "user_space":
            dest = self.user_space_return_view if self.user_space_return_view in ("list", "post", "notifications", "status") else "list"
            self.view = dest
            self.selected_floor_idx = -1
        elif self.view == "post":
            dest = self._post_return_view if self._post_return_view in ("list", "notifications", "user_space") else "list"
            self._post_return_view = "list"
            self.view = dest
            self.selected_floor_idx = -1
        elif self.view in ("help", "history", "login", "status", "autocheckin", "notifications", "compose"):
            self.view = self.prev_view if self.prev_view in ("list", "post") else "list"
            self.selected_floor_idx = -1

    def _handle_mouse_click(self, col: int, row: int) -> None:
        for r, c1, c2, action, data in reversed(self._hit_regions):
            if r == row and c1 <= col <= c2:
                if action == "header_back":
                    if self.view != "list":
                        self._navigate_back()
                    else:
                        self.load_list_async(page=self.list_page)
                elif action == "header_notify":
                    self.open_notifications_async(open_view=True, auto_pick_unread=True)
                elif action == "header_login":
                    if self.cfg.effective_cookie():
                        self.load_dashboard_async(open_view=True)
                    else:
                        self._handle_slash_command("/login")
                elif action == "tab":
                    idx = int(data)
                    if 0 <= idx < len(CATEGORY_TABS):
                        self.tab_index = idx
                        self.view = "list"
                        self.load_list_async(page=1, reset_cursor=True)
                elif action == "notify_tab":
                    idx = int(data)
                    if 0 <= idx < len(NOTIFY_TABS):
                        self.notify_tab_idx = idx
                        self.notify_selected_idx = 0
                        self.notify_scroll = 0
                        self._clamp_notify_selection()
                elif action == "notify_read_tab":
                    self.mark_notifications_read_async(kind=NOTIFY_TABS[self.notify_tab_idx][0])
                elif action == "notify_read_all":
                    self.mark_notifications_read_async(kind="all")
                elif action == "compose_cat":
                    idx = int(data)
                    if 0 <= idx < len(POSTABLE_CATEGORIES):
                        self.compose_cat_idx = idx
                        self.compose_confirm_inside = False
                        slug, lbl = POSTABLE_CATEGORIES[idx]
                        note = "（注意：内版发帖扣 5 鸡腿）" if slug == "inside" else ""
                        self._set_status(f"已选发帖板块：{lbl}{note}", "warn" if slug == "inside" else "info")
                elif action == "compose_rank":
                    self.compose_rank_idx = (self.compose_rank_idx + 1) % len(POST_RANK_OPTIONS)
                    self.compose_confirm_private = False
                    _, rlbl = POST_RANK_OPTIONS[self.compose_rank_idx]
                    self._set_status(f"可见权限已切换为：{rlbl}", "info")
                elif action == "compose_focus_title":
                    self.compose_focus = "title"
                    if self.compose_title and not self.input_text:
                        self.input_text = self.compose_title
                        self.cursor_pos = len(self.input_text)
                    self._set_status("正在编辑标题，完成后按 Enter 确认", "info")
                elif action == "compose_focus_body":
                    self.compose_focus = "body"
                    self._set_status("正在编辑正文，输入一行后按 Enter 追加（或点击 [打开 $EDITOR]）", "info")
                elif action == "compose_editor":
                    self._pending_editor_launch = True
                elif action == "compose_clear":
                    if self.compose_mode == "new":
                        self.compose_title = ""
                        self.compose_focus = "title"
                    else:
                        self.compose_focus = "body"
                    self.compose_body_lines = []
                    self.compose_confirm_inside = False
                    self.compose_confirm_private = False
                    self._set_status("已清空正文内容", "info")
                elif action == "compose_publish":
                    self.do_publish_post_async()
                elif action == "notify_item":
                    idx = int(data)
                    items = self._active_notify_items()
                    if 0 <= idx < len(items):
                        now = time.monotonic()
                        prev_idx, prev_t = self._last_click_notify
                        was_selected = idx == self.notify_selected_idx
                        is_double = (idx == prev_idx) and (now - prev_t <= 0.6)
                        self.notify_selected_idx = idx
                        self._last_click_notify = (idx, now)
                        if was_selected or is_double:
                            self.open_notification_item(idx)
                        else:
                            self._set_status("已选中通知，再次点击或按 Enter 打开（按 r 标为已读）", "info")
                elif action == "toggle_sort":
                    self.sort_by = "replyTime" if self.sort_by == "postTime" else "postTime"
                    self.cfg.sort_by = self.sort_by
                    save_config(self.cfg)
                    self.load_list_async(page=1, reset_cursor=True)
                elif action == "toggle_only_op":
                    self._set_post_only_op(None)
                elif action == "page_first":
                    self._handle_slash_command("/first")
                elif action == "page_prev":
                    self._handle_slash_command("/prev")
                elif action == "page_next":
                    self._handle_slash_command("/next")
                elif action == "page_last":
                    self._handle_slash_command("/last")
                elif action == "list_item":
                    idx = int(data)
                    if 0 <= idx < len(self.posts):
                        now = time.monotonic()
                        prev_idx, prev_t = self._last_click_post
                        was_selected = idx == self.selected_idx
                        is_double = (idx == prev_idx) and (now - prev_t <= 0.6)
                        self.selected_idx = idx
                        self._last_click_post = (idx, now)
                        if was_selected or is_double:
                            post = self.posts[idx]
                            self._post_return_view = "list"
                            self._pending_target_floor = None
                            self.open_post_async(post.post_id, page=1, summary_fallback=post)
                        else:
                            post = self.posts[idx]
                            self._set_status(f"已选中 #{idx + 1}《{truncate_display(post.title, 28)}》再次点击或按 Enter 打开", "info")
                elif action == "post_image":
                    img_obj: PostImage = data
                    self.open_image_viewer(img_obj.index)
                elif action == "img_prev":
                    if self.image_viewer_list and self.image_viewer_idx > 0:
                        self.image_viewer_idx -= 1
                        self._clear_graphics_next_frame = True
                        self._load_viewer_image_async()
                elif action == "img_next":
                    if self.image_viewer_list and self.image_viewer_idx + 1 < len(self.image_viewer_list):
                        self.image_viewer_idx += 1
                        self._clear_graphics_next_frame = True
                        self._load_viewer_image_async()
                elif action == "post_floor":
                    self._select_post_floor(int(data), scroll_to_floor=False)
                elif action == "open_user":
                    u_uid, u_name = data
                    self.open_user_space_async(uid=u_uid, username=u_name or "", open_view=True)
                elif action == "open_my_posts":
                    u_uid, u_name = data
                    self.open_user_space_async(uid=u_uid, username=u_name or "", tab="posts", page=1, open_view=True)
                elif action == "open_my_comments":
                    u_uid, u_name = data
                    self.open_user_space_async(uid=u_uid, username=u_name or "", tab="comments", page=1, open_view=True)
                elif action == "user_space_tab":
                    new_tab = str(data)
                    if new_tab in ("posts", "comments") and self.user_space_uid is not None:
                        self.open_user_space_async(
                            uid=self.user_space_uid,
                            username=self.user_space_name,
                            tab=new_tab,
                            page=1,
                            open_view=False,
                        )
                elif action == "user_space_dm":
                    if self.user_space_uid is not None:
                        if not self.cfg.effective_cookie():
                            self._set_status("请先使用 /login 登录 Cookie 后再发送私信。", "warn")
                        else:
                            self.open_message_thread_async(self.user_space_uid)
                elif action == "user_space_item":
                    idx = int(data)
                    items = self._user_space_active_items()
                    if 0 <= idx < len(items):
                        now = time.monotonic()
                        prev_idx, prev_t = self._last_click_user_item
                        was_selected = idx == self.user_space_selected
                        is_double = (idx == prev_idx) and (now - prev_t <= 0.6)
                        self.user_space_selected = idx
                        self._last_click_user_item = (idx, now)
                        if was_selected or is_double:
                            self.open_user_space_item(idx)
                        else:
                            self._set_status("已选中条目，再次点击或按 Enter 打开对应帖子", "info")
                elif action == "autocheckin_toggle":
                    self.toggle_auto_checkin_async()
                elif action == "autocheckin_mode":
                    cur_rand = (
                        self.auto_checkin_status.effective_random_mode(self.cfg)
                        if self.auto_checkin_status is not None
                        else self.cfg.random_checkin
                    )
                    self.set_auto_checkin_async(mode="fixed" if cur_rand else "random")
                elif action == "open_autocheckin":
                    self.load_auto_checkin_async(open_view=True)
                elif action == "popup_cmd":
                    cmd_obj: SlashCommand = data
                    if cmd_obj.needs_arg:
                        self.input_text = cmd_obj.name + " "
                        self.cursor_pos = len(self.input_text)
                        self.cmd_popup_idx = 0
                    elif self.view == "compose":
                        self.input_text = cmd_obj.name
                        self.cursor_pos = len(self.input_text)
                        self.cmd_popup_idx = 0
                        self._execute_input()
                    else:
                        self.input_text = ""
                        self.cursor_pos = 0
                        self.cmd_popup_idx = 0
                        self._handle_slash_command(cmd_obj.name)
                self._dirty = True
                return

    # ── Event Loop Key Dispatch ──────────────────────────────────

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "osc":
            text_payload = str(payload)
            probed_bg = parse_osc11_theme(text_payload)
            if probed_bg and self.theme_mode == "auto":
                self._detected_bg = probed_bg
                new_theme = resolve_theme("auto", probed_bg)
                if new_theme is not self.theme:
                    self.theme = new_theme
                    self.post_render_width = 0
                    self.thread_render_width = 0
                    self._dirty = True
            probed_img = parse_image_probe_reply(text_payload)
            if probed_img:
                rank = {"kitty": 3, "iterm2": 2, "sixel": 1}
                cur_rank = rank.get(self._probed_image_protocol or "", 0)
                if rank.get(probed_img, 0) > cur_rank:
                    self._probed_image_protocol = probed_img
                    if self.view == "image_viewer" and not self.image_viewer_payload:
                        self._load_viewer_image_async()
                    elif self.view == "post" and self.current_post is not None:
                        self.post_render_width = 0
                        self._last_body_signature = None
                        self._prefetch_post_inline_images(self.current_post)
                        self._dirty = True
            return

        if kind == "da1":
            probed_img = parse_image_probe_reply(str(payload))
            if probed_img and not self._probed_image_protocol:
                self._probed_image_protocol = probed_img
                if self.view == "image_viewer" and not self.image_viewer_payload:
                    self._load_viewer_image_async()
                elif self.view == "post" and self.current_post is not None:
                    self.post_render_width = 0
                    self._last_body_signature = None
                    self._prefetch_post_inline_images(self.current_post)
                    self._dirty = True
            return

        if kind == "mouse_click":
            col, row = payload
            self._handle_mouse_click(col, row)
            return

        if kind == "mouse_right_click":
            col, row = payload
            if self.view != "list":
                self._navigate_back()
                self._dirty = True
            elif row == 2:
                self.tab_index = (self.tab_index + 1) % len(CATEGORY_TABS)
                self.load_list_async(page=1, reset_cursor=True)
                self._dirty = True
            return

        if kind == "paste":
            pasted = str(payload)
            if self.view == "login":
                # Keep full cURL/Cookie single-lined cleanly in input box and let user hit Enter or save immediately!
                cleaned = re.sub(r"\\\r?\n", " ", pasted).replace("\r", " ").replace("\n", " ").strip()
                self.input_text = (
                    self.input_text[: self.cursor_pos] + cleaned + self.input_text[self.cursor_pos :]
                )
                self.cursor_pos += len(cleaned)
                self._set_status("已粘贴内容，按 Enter 确认保存（Esc 取消）", "info")
            elif self.view == "compose" and self.compose_focus == "body" and ("\n" in pasted or "\r" in pasted):
                pasted_lines = pasted.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                self.compose_body_lines.extend(pasted_lines)
                self.compose_scroll = 999999
                self.compose_confirm_inside = False
                self._set_status(f"已粘贴 {len(pasted_lines)} 行到正文（当前共 {len(self.compose_body_lines)} 行，/send 发布）", "ok")
            else:
                flat = pasted.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
                self.input_text = (
                    self.input_text[: self.cursor_pos] + flat + self.input_text[self.cursor_pos :]
                )
                self.cursor_pos += len(flat)
            self._dirty = True
            return

        if kind == "char":
            ch = str(payload)
            if not self.input_text and self.view == "image_viewer":
                if ch.lower() == "q":
                    self._navigate_back()
                    self._dirty = True
                    return
            if not self.input_text and self.view == "post" and ch.lower() == "i":
                if self.current_post is not None and self.current_post.all_images():
                    self.open_image_viewer(self.current_post.all_images()[0].index)
                    self._dirty = True
                    return
            if ch == " " and not self.input_text and self.view == "autocheckin":
                self.toggle_auto_checkin_async()
                self._dirty = True
                return
            if ch == " " and not self.input_text and self.view == "help":
                jump = max(5, self._viewport_height() - 3)
                self.help_scroll += jump
                self._dirty = True
                return
            if not self.input_text and self.view == "notifications":
                if ch.lower() == "r":
                    items = self._active_notify_items()
                    slug = NOTIFY_TABS[self.notify_tab_idx][0]
                    if 0 <= self.notify_selected_idx < len(items):
                        if slug in ("at_me", "reply"):
                            it: NotificationItem = items[self.notify_selected_idx]
                            self.mark_notifications_read_async(kind=slug, item_id=it.id)
                        else:
                            conv: MessageConversation = items[self.notify_selected_idx]
                            self.open_message_thread_async(conv.peer_id)
                    self._dirty = True
                    return
                if ch.lower() == "a":
                    self.mark_notifications_read_async(kind=NOTIFY_TABS[self.notify_tab_idx][0])
                    self._dirty = True
                    return
            self.input_text = (
                self.input_text[: self.cursor_pos] + ch + self.input_text[self.cursor_pos :]
            )
            self.cursor_pos += len(ch)
            self.cmd_popup_idx = 0
            self._dirty = True
            return

        # Special keys
        key = str(payload)

        if key == "CTRL_C":
            if self.input_text:
                self.input_text = ""
                self.cursor_pos = 0
                self._set_status("已清空输入（再按一次 Ctrl+C 退出）", "info")
                self._last_ctrl_c = time.monotonic()
            else:
                now = time.monotonic()
                if now - self._last_ctrl_c < 2.0 or self.view == "list":
                    self._running = False
                else:
                    self._last_ctrl_c = now
                    self._set_status("再按一次 Ctrl+C 或输入 /exit 退出", "info")
            self._dirty = True
            return

        if key == "CTRL_D":
            if not self.input_text:
                self._running = False
            self._dirty = True
            return

        if key == "CTRL_U":
            self.input_text = ""
            self.cursor_pos = 0
            self.cmd_popup_idx = 0
            self._dirty = True
            return

        if key == "CTRL_R":
            self._handle_slash_command("/refresh")
            return

        if key == "ESC":
            if self.input_text:
                self.input_text = ""
                self.cursor_pos = 0
                self.cmd_popup_idx = 0
            elif self.view != "list":
                self._navigate_back()
            elif self.search_keyword:
                was_server_search = self.list_source == "search"
                self.search_keyword = ""
                if was_server_search:
                    self.load_list_async(page=1, reset_cursor=True)
                else:
                    self._apply_filters()
                    self._set_status("已清除搜索过滤", "info")
            self._dirty = True
            return

        if key == "BACKSPACE":
            if self.cursor_pos > 0:
                self.input_text = (
                    self.input_text[: self.cursor_pos - 1] + self.input_text[self.cursor_pos :]
                )
                self.cursor_pos -= 1
                self.cmd_popup_idx = 0
                self._dirty = True
            elif self.view == "compose" and self.compose_focus == "body" and self.compose_body_lines:
                # Pull last body line back into input box for easy editing!
                last_line = self.compose_body_lines.pop()
                self.input_text = last_line
                self.cursor_pos = len(last_line)
                self._dirty = True
            return

        if key == "DELETE":
            if self.cursor_pos < len(self.input_text):
                self.input_text = (
                    self.input_text[: self.cursor_pos] + self.input_text[self.cursor_pos + 1 :]
                )
                self._dirty = True
            return

        if key == "HOME":
            if self.input_text:
                self.cursor_pos = 0
            elif self.view == "help":
                self.help_scroll = 0
            elif self.view == "post":
                self.post_scroll = 0
            elif self.view == "status":
                self.status_scroll = 0
            elif self.view == "message_thread":
                self.thread_scroll = 0
            else:
                self.cursor_pos = 0
            self._dirty = True
            return

        if key == "END":
            if self.input_text:
                self.cursor_pos = len(self.input_text)
            elif self.view == "help":
                self.help_scroll = 999999
            elif self.view == "post":
                self.post_scroll = 999999
            elif self.view == "status":
                self.status_scroll = 999999
            elif self.view == "message_thread":
                self.thread_scroll = 999999
            else:
                self.cursor_pos = len(self.input_text)
            self._dirty = True
            return

        if key == "ENTER":
            self._execute_input()
            self._dirty = True
            return

        # Slash command popup navigation
        popup_cmds = self._popup_commands()
        if popup_cmds and " " not in self.input_text:
            if key == "UP":
                self.cmd_popup_idx = (self.cmd_popup_idx - 1) % len(popup_cmds)
                self._dirty = True
                return
            if key == "DOWN":
                self.cmd_popup_idx = (self.cmd_popup_idx + 1) % len(popup_cmds)
                self._dirty = True
                return
            if key == "TAB":
                chosen = popup_cmds[min(self.cmd_popup_idx, len(popup_cmds) - 1)]
                self.input_text = chosen.name + (" " if chosen.needs_arg else "")
                self.cursor_pos = len(self.input_text)
                self.cmd_popup_idx = 0
                self._dirty = True
                return

        # TAB in Compose View (when input empty): toggle title <-> body focus!
        if key in ("TAB", "SHIFT_TAB") and self.view == "compose" and not self.input_text:
            self.compose_focus = "body" if self.compose_focus == "title" else "title"
            if self.compose_focus == "title" and self.compose_title:
                self.input_text = self.compose_title
                self.cursor_pos = len(self.input_text)
            self._set_status(
                "当前焦点：标题（输入后按 Enter 确认）" if self.compose_focus == "title" else "当前焦点：正文（每按 Enter 追加一行，/send 发布）",
                "info",
            )
            self._dirty = True
            return

        # TAB in Auto Check-in View (when input empty): toggle random <-> fixed mode!
        if key in ("TAB", "SHIFT_TAB") and self.view == "autocheckin" and not self.input_text:
            cur_rand = (
                self.auto_checkin_status.effective_random_mode(self.cfg)
                if self.auto_checkin_status is not None
                else self.cfg.random_checkin
            )
            self.set_auto_checkin_async(mode="fixed" if cur_rand else "random")
            self._dirty = True
            return

        # TAB in List View (when input empty): toggle sort mode (最新发布 <-> 最新更新)!
        if key in ("TAB", "SHIFT_TAB") and self.view == "list" and not self.input_text:
            self.sort_by = "replyTime" if self.sort_by == "postTime" else "postTime"
            self.cfg.sort_by = self.sort_by
            save_config(self.cfg)
            self.load_list_async(page=1, reset_cursor=True)
            self._dirty = True
            return

        # TAB in Post View: cycle through visible floors to quickly reply with "@author #floor "
        if key in ("TAB", "SHIFT_TAB") and self.view == "post" and self.current_post and self.current_post.floors:
            visible_indices = [
                i for i, fl in enumerate(self.current_post.floors)
                if (not self.post_only_op) or fl.is_op
            ]
            if not visible_indices:
                self._set_status("本页暂无楼主楼层可选（输入 /op 关闭只看楼主，或 /op next 查找下一页）", "warn")
                self._dirty = True
                return
            if self.selected_floor_idx in visible_indices:
                cur_pos = visible_indices.index(self.selected_floor_idx)
                next_pos = (cur_pos + 1) % len(visible_indices) if key == "TAB" else (cur_pos - 1) % len(visible_indices)
            else:
                next_pos = 0 if key == "TAB" else len(visible_indices) - 1
            self._select_post_floor(visible_indices[next_pos], scroll_to_floor=True)
            self._dirty = True
            return

        # Horizontal wheel / trackpad swipe on list view switches category tabs
        if key == "WHEEL_LEFT":
            if self.view == "list":
                self.tab_index = (self.tab_index - 1) % len(CATEGORY_TABS)
                self.load_list_async(page=1, reset_cursor=True)
                self._dirty = True
            return

        if key == "WHEEL_RIGHT":
            if self.view == "list":
                self.tab_index = (self.tab_index + 1) % len(CATEGORY_TABS)
                self.load_list_async(page=1, reset_cursor=True)
                self._dirty = True
            return

        # Left / Right arrow keys:
        # If input box has text -> edit cursor; if empty -> navigate tabs (list) or pages (post)!
        if key == "LEFT":
            if self.input_text:
                if self.cursor_pos > 0:
                    self.cursor_pos -= 1
            elif self.view == "list":
                self.tab_index = (self.tab_index - 1) % len(CATEGORY_TABS)
                self.load_list_async(page=1, reset_cursor=True)
            elif self.view == "compose":
                self.compose_cat_idx = (self.compose_cat_idx - 1) % len(POSTABLE_CATEGORIES)
                self.compose_confirm_inside = False
            elif self.view == "notifications":
                self.notify_tab_idx = (self.notify_tab_idx - 1) % len(NOTIFY_TABS)
                self.notify_selected_idx = 0
                self.notify_scroll = 0
                self._clamp_notify_selection()
            elif self.view == "user_space" and self.user_space_uid is not None:
                next_tab = "comments" if self.user_space_tab == "posts" else "posts"
                self.open_user_space_async(uid=self.user_space_uid, username=self.user_space_name, tab=next_tab, page=1, open_view=False)
            elif self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx > 0:
                    self.image_viewer_idx -= 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
                else:
                    self._set_status("已经是第 1 张图片了", "info")
            elif self.view == "post" and self.current_post is not None:
                if self.current_post.page > 1:
                    self.open_post_async(self.current_post.post_id, page=self.current_post.page - 1)
                else:
                    self._set_status("已经是第 1 页了（按 Esc 返回列表）", "info")
            self._dirty = True
            return

        if key == "RIGHT":
            if self.input_text:
                if self.cursor_pos < len(self.input_text):
                    self.cursor_pos += 1
            elif self.view == "list":
                self.tab_index = (self.tab_index + 1) % len(CATEGORY_TABS)
                self.load_list_async(page=1, reset_cursor=True)
            elif self.view == "compose":
                self.compose_cat_idx = (self.compose_cat_idx + 1) % len(POSTABLE_CATEGORIES)
                self.compose_confirm_inside = False
            elif self.view == "notifications":
                self.notify_tab_idx = (self.notify_tab_idx + 1) % len(NOTIFY_TABS)
                self.notify_selected_idx = 0
                self.notify_scroll = 0
                self._clamp_notify_selection()
            elif self.view == "user_space" and self.user_space_uid is not None:
                next_tab = "comments" if self.user_space_tab == "posts" else "posts"
                self.open_user_space_async(uid=self.user_space_uid, username=self.user_space_name, tab=next_tab, page=1, open_view=False)
            elif self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx + 1 < len(self.image_viewer_list):
                    self.image_viewer_idx += 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
                else:
                    self._set_status(f"已经是最后一张图片（共 {len(self.image_viewer_list)} 张）", "info")
            elif self.view == "post" and self.current_post is not None:
                if self.current_post.page < self.current_post.total_pages:
                    self.open_post_async(self.current_post.post_id, page=self.current_post.page + 1)
                else:
                    self._set_status(f"已经是最后一页（共 {self.current_post.total_pages} 页）", "info")
            self._dirty = True
            return

        # Up / Down / PageUp / PageDown / Mouse Wheel navigation
        if key in ("UP", "WHEEL_UP"):
            step = 3 if key == "WHEEL_UP" else 1
            if self.view == "list" and self.posts:
                self.selected_idx = max(0, self.selected_idx - step)
            elif self.view == "notifications" and self._active_notify_items():
                self.notify_selected_idx = max(0, self.notify_selected_idx - step)
            elif self.view == "user_space" and self._user_space_active_items():
                self.user_space_selected = max(0, self.user_space_selected - step)
            elif self.view == "message_thread":
                self.thread_scroll = max(0, self.thread_scroll - step)
            elif self.view == "compose":
                self.compose_scroll = max(0, self.compose_scroll - step)
            elif self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx > 0:
                    self.image_viewer_idx -= 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
            elif self.view == "post":
                self.post_scroll = max(0, self.post_scroll - step)
            elif self.view == "status":
                self.status_scroll = max(0, self.status_scroll - step)
            elif self.view == "help":
                self.help_scroll = max(0, self.help_scroll - step)
            self._dirty = True
            return

        if key in ("DOWN", "WHEEL_DOWN"):
            step = 3 if key == "WHEEL_DOWN" else 1
            if self.view == "list" and self.posts:
                self.selected_idx = min(len(self.posts) - 1, self.selected_idx + step)
            elif self.view == "notifications" and self._active_notify_items():
                self.notify_selected_idx = min(len(self._active_notify_items()) - 1, self.notify_selected_idx + step)
            elif self.view == "user_space" and self._user_space_active_items():
                self.user_space_selected = min(len(self._user_space_active_items()) - 1, self.user_space_selected + step)
            elif self.view == "message_thread":
                self.thread_scroll += step
            elif self.view == "compose":
                self.compose_scroll += step
            elif self.view == "image_viewer":
                if self.image_viewer_list and self.image_viewer_idx + 1 < len(self.image_viewer_list):
                    self.image_viewer_idx += 1
                    self._clear_graphics_next_frame = True
                    self._load_viewer_image_async()
            elif self.view == "post":
                self.post_scroll += step
            elif self.view == "status":
                self.status_scroll += step
            elif self.view == "help":
                self.help_scroll += step
            self._dirty = True
            return

        if key == "PGUP":
            jump = max(5, self._viewport_height() - 3)
            if self.view == "list" and self.posts:
                if self.selected_idx == 0 and self.list_page > 1:
                    self.load_list_async(page=self.list_page - 1, reset_cursor=True)
                else:
                    self.selected_idx = max(0, self.selected_idx - jump)
            elif self.view == "notifications" and self._active_notify_items():
                self.notify_selected_idx = max(0, self.notify_selected_idx - jump)
            elif self.view == "user_space" and self.user_space_uid is not None:
                if self.user_space_selected == 0 and self.user_space_page > 1:
                    self.open_user_space_async(
                        uid=self.user_space_uid,
                        username=self.user_space_name,
                        tab=self.user_space_tab,
                        page=self.user_space_page - 1,
                        open_view=False,
                    )
                else:
                    self.user_space_selected = max(0, self.user_space_selected - jump)
            elif self.view == "message_thread":
                self.thread_scroll = max(0, self.thread_scroll - jump)
            elif self.view == "post":
                self.post_scroll = max(0, self.post_scroll - jump)
            elif self.view == "status":
                self.status_scroll = max(0, self.status_scroll - jump)
            elif self.view == "help":
                self.help_scroll = max(0, self.help_scroll - jump)
            self._dirty = True
            return

        if key == "PGDN":
            jump = max(5, self._viewport_height() - 3)
            if self.view == "list" and self.posts:
                if self.selected_idx >= len(self.posts) - 1 and self.list_page < self.list_total_pages:
                    self.load_list_async(page=self.list_page + 1, reset_cursor=True)
                else:
                    self.selected_idx = min(len(self.posts) - 1, self.selected_idx + jump)
            elif self.view == "notifications" and self._active_notify_items():
                self.notify_selected_idx = min(len(self._active_notify_items()) - 1, self.notify_selected_idx + jump)
            elif self.view == "user_space" and self.user_space_uid is not None:
                items = self._user_space_active_items()
                if self.user_space_selected >= max(0, len(items) - 1) and self.user_space_page < self.user_space_total_pages:
                    self.open_user_space_async(
                        uid=self.user_space_uid,
                        username=self.user_space_name,
                        tab=self.user_space_tab,
                        page=self.user_space_page + 1,
                        open_view=False,
                    )
                elif items:
                    self.user_space_selected = min(len(items) - 1, self.user_space_selected + jump)
            elif self.view == "message_thread":
                self.thread_scroll += jump
            elif self.view == "post":
                self.post_scroll += jump
            elif self.view == "status":
                self.status_scroll += jump
            elif self.view == "help":
                self.help_scroll += jump
            self._dirty = True
            return

    # ── Frame Rendering ──────────────────────────────────────────

    def _popup_commands(self) -> list[SlashCommand]:
        if self.view == "login":
            return []
        if self.view == "compose":
            return match_slash_commands(self.input_text, COMPOSE_SLASH_COMMANDS)
        return match_slash_commands(self.input_text)

    def _viewport_height(self) -> int:
        # Header (3) + Status (1) + InputBox (3) + Footer (1) = 8 fixed rows
        popup_cmds = self._popup_commands()
        popup_h = (min(len(popup_cmds), 7) + 2) if popup_cmds else 0
        return max(4, self.rows - 8 - popup_h)

    def _build_post_lines(self, width: int) -> None:
        if self.current_post is None:
            self.post_rendered_lines = []
            self.post_floor_line_starts = []
            self.post_line_floor_map = []
            self.post_line_image_map = []
            self.post_line_author_map = []
            self._post_inline_placements = []
            self.post_render_width = width
            return

        t = self.theme
        md_palette = theme_to_markdown_palette(t)
        detail = self.current_post
        proto = self._effective_image_protocol()
        max_cols, max_rows = self._inline_image_box(width)
        lines: list[str] = []
        floor_starts: list[tuple[int, PostFloor]] = []
        line_map: list[int] = []
        img_map: list[PostImage | None] = []
        author_map: list[tuple[int, int, int | None, str] | None] = []
        placements: list[tuple[int, int, PostImage, EncodedImage]] = []
        placed_img_ids: set[int] = set()
        needs_prefetch = False
        thin = f"  {t.divider}{'─' * max(10, width - 4)}{RESET}"

        def add_line(
            text: str,
            fidx: int,
            img: PostImage | None = None,
            author_hit: tuple[int, int, int | None, str] | None = None,
        ) -> None:
            lines.append(text)
            line_map.append(fidx)
            img_map.append(img)
            author_map.append(author_hit)

        def _render_lottery_box(lt: LotteryInfo, lt_idx: int, total_lts: int) -> None:
            box_w = max(28, width - 4)
            inner_w = box_w - 2
            revealed = lt.is_revealed()
            border_c = t.magenta if revealed else t.yellow
            tag_prefix = f"🎁 官方抽奖 #{lt_idx + 1}" if total_lts > 1 else "🎁 官方抽奖"
            state_txt = f"已开奖 · {lt.countdown_text()}" if revealed else f"进行中 · {lt.countdown_text()}"
            top_title = truncate_display(f" {tag_prefix} ({state_txt}) ", max(10, inner_w - 2))
            dash_n = max(1, inner_w - 1 - display_width(top_title))
            add_line(f"  {border_c}╭─{BOLD}{top_title}{RESET}{border_c}{'─' * dash_n}╮{RESET}", -1)

            def _box_row(plain_txt: str, styled_txt: str) -> None:
                pw = display_width(plain_txt)
                if pw > inner_w - 2:
                    clipped = truncate_display(plain_txt, max(4, inner_w - 2))
                    styled_out = f"{t.text}{clipped}{RESET}"
                    pad_n = max(0, inner_w - 2 - display_width(clipped))
                else:
                    styled_out = styled_txt
                    pad_n = max(0, inner_w - 2 - pw)
                add_line(f"  {border_c}│{RESET} {styled_out}{' ' * pad_n} {border_c}│{RESET}", -1)

            dup_txt = "允许重复" if lt.duplicate else "不可重复"
            r1_plain = f"开奖: {lt.reveal_time_bjt()} (UTC+8)  奖品: {lt.count} 份  起始: #{lt.start_floor} 楼  规则: {dup_txt}"
            r1_styled = (
                f"{t.muted}开奖:{RESET} {t.accent}{lt.reveal_time_bjt()} (UTC+8){RESET}  "
                f"{t.muted}奖品:{RESET} {BOLD}{t.text}{lt.count} 份{RESET}  "
                f"{t.muted}起始:{RESET} {t.magenta}#{lt.start_floor} 楼{RESET}  "
                f"{t.muted}规则:{RESET} {t.text}{dup_txt}{RESET}"
            )
            _box_row(r1_plain, r1_styled)

            logged_in = self.login_status.logged_in or (detail.current_user is not None)
            if lt.status_loaded:
                my_txt, my_lvl = format_lottery_my_status(lt, logged_in=logged_in)
                my_color = {
                    "win": f"{t.green}{BOLD}",
                    "ok": f"{t.green}{BOLD}",
                    "warn": t.yellow,
                    "muted": t.muted,
                }.get(my_lvl, t.muted)
                prob = lt.win_probability()
                prob_txt = f" · 约 {prob:.1f}% 中奖" if (prob is not None and not revealed) else ""
                u_cnt = lt.eligible_users or 0
                f_cnt = lt.eligible_floors or 0
                r2_plain = f"参与: {u_cnt} 人 ({f_cnt} 有效楼层{prob_txt})  我的状态: {my_txt}"
                r2_styled = (
                    f"{t.muted}参与:{RESET} {BOLD}{t.text}{u_cnt} 人{RESET} "
                    f"{t.muted}({f_cnt} 有效楼层{prob_txt}){RESET}  "
                    f"{t.muted}我的状态:{RESET} {my_color}{my_txt}{RESET}"
                )
                _box_row(r2_plain, r2_styled)

                winners = lt.valid_winners()
                if revealed and winners:
                    w_tokens = [f"#{w.floor_id} {w.member_name}" for w in winners]
                    prefix_lbl = "中奖名单: "
                    cur_line = prefix_lbl
                    line_cap = max(12, inner_w - 2)
                    winner_lines: list[str] = []
                    for tok in w_tokens:
                        sep = "" if cur_line in (prefix_lbl, "          ") else ", "
                        if display_width(cur_line + sep + tok) > line_cap and cur_line.strip() not in ("", "中奖名单:"):
                            winner_lines.append(cur_line)
                            cur_line = "          " + tok
                        else:
                            cur_line += sep + tok
                    if cur_line.strip():
                        winner_lines.append(cur_line)
                    for wl in winner_lines:
                        if wl.startswith(prefix_lbl):
                            rest = wl[len(prefix_lbl):]
                            _box_row(wl, f"{t.muted}{prefix_lbl}{RESET}{t.green}{BOLD}{rest}{RESET}")
                        else:
                            _box_row(wl, f"{t.green}{BOLD}{wl}{RESET}")
                elif revealed and not lt.status_error:
                    _box_row("中奖名单: （无有效中奖楼层）", f"{t.muted}中奖名单: （无有效中奖楼层）{RESET}")
            elif not lt.status_error:
                load_txt = "◌ 正在获取参与人数、参与状态与开奖结果...（输入 /lottery 可手动刷新）"
                _box_row(load_txt, f"{t.muted}{load_txt}{RESET}")

            if lt.status_error:
                err_txt = f"提示: {lt.status_error}（输入 /lottery 重试）"
                _box_row(err_txt, f"{t.yellow}{err_txt}{RESET}")

            add_line(f"  {border_c}╰{'─' * inner_w}╯{RESET}", -1)

        if detail.lotteries:
            for lt_idx, lt in enumerate(detail.lotteries):
                _render_lottery_box(lt, lt_idx, len(detail.lotteries))
            add_line("", -1)

        if not detail.floors:
            add_line(f"  {t.yellow}（未能解析到正文内容）{RESET}", -1)
        else:
            visible_floors = [
                (idx, fl)
                for idx, fl in enumerate(detail.floors)
                if (not self.post_only_op) or fl.is_op
            ]
            if not visible_floors:
                add_line("", -1)
                add_line(
                    f"  {t.yellow}{BOLD}当前第 {detail.page}/{detail.total_pages} 页暂无楼主发言{RESET}",
                    -1,
                )
                add_line("", -1)
                add_line(
                    f"  {t.muted}· 输入 /op next 自动向后查找楼主回复，或 /op prev 向前查找{RESET}",
                    -1,
                )
                add_line(
                    f"  {t.muted}· 按 ←/→ 手动翻页，或输入 /op / 点击顶部 [✓只看楼主] 恢复显示全部楼层{RESET}",
                    -1,
                )
            img_hint = "[点击大图]" if proto != "none" else ""
            for vpos, (idx, floor) in enumerate(visible_floors):
                if vpos > 0:
                    add_line(thin, -1)
                floor_starts.append((len(lines), floor))
                is_sel = idx == self.selected_floor_idx
                pointer = f"{t.accent}{BOLD}▸{RESET}" if is_sel else " "
                op_badge = f" {t.yellow}{BOLD}[楼主]{RESET}" if floor.is_op else ""
                me_badge = f" {t.accent}[我]{RESET}" if floor.is_me else ""
                reply_hint = f" {t.accent}[正在回复此楼]{RESET}" if is_sel else ""
                like_badge = ""
                if floor.like_count > 0 or floor.liked:
                    liked_mark = "✓" if floor.liked else ""
                    like_badge = f"  {t.yellow}🍗 {floor.like_count}{liked_mark}{RESET}"
                time_part = f"  {t.muted}{floor.time_str}{RESET}" if floor.time_str else ""
                a_c1 = 4 + display_width(floor.floor)
                a_c2 = a_c1 + max(1, display_width(floor.author)) - 1
                a_hit = (a_c1, a_c2, floor.author_id, floor.author) if floor.author and floor.author != "未知用户" else None
                add_line(
                    f"{pointer} {t.magenta}{BOLD}{floor.floor}{RESET} "
                    f"{t.green}{BOLD}{floor.author}{RESET}{op_badge}{me_badge}{time_part}{like_badge}{reply_hint}",
                    idx,
                    author_hit=a_hit,
                )
                add_line("", idx)
                if floor.content:
                    rendered = render_markdown_lines(
                        floor.content,
                        width,
                        palette=md_palette,
                        indent="    ",
                        base_url=self.cfg.base_url,
                        images=floor.images,
                        image_action_hint=img_hint,
                    )
                    for m_i, rl in enumerate(rendered):
                        add_line(rl.text, idx, rl.image)
                        if rl.image is not None and proto != "none":
                            is_last_card = (
                                m_i + 1 >= len(rendered) or rendered[m_i + 1].image is not rl.image
                            )
                            if is_last_card and rl.image.index not in placed_img_ids:
                                placed_img_ids.add(rl.image.index)
                                key = (rl.image.url, proto, max_cols, max_rows)
                                err_key = (rl.image.url, proto)
                                enc = self._inline_images.get(key)
                                if enc is not None:
                                    start_idx = len(lines)
                                    for _ in range(enc.rows):
                                        add_line("", idx, rl.image)
                                    placements.append((start_idx, enc.rows, rl.image, enc))
                                elif err_key in self._inline_image_errors:
                                    add_line(
                                        f"       {t.muted}({truncate_display(self._inline_image_errors[err_key], max(20, width - 12))}){RESET}",
                                        idx,
                                        rl.image,
                                    )
                                elif rl.image.index <= 12:
                                    add_line(
                                        f"       {t.muted}◌ 正在加载内联图片 #{rl.image.index}...{RESET}",
                                        idx,
                                        rl.image,
                                    )
                                    needs_prefetch = True
                else:
                    add_line(f"    {t.muted}（无文字内容）{RESET}", idx)
                add_line("", idx)

        self.post_rendered_lines = lines
        self.post_floor_line_starts = floor_starts
        self.post_line_floor_map = line_map
        self.post_line_image_map = img_map
        self.post_line_author_map = author_map
        self._post_inline_placements = placements
        self._post_inline_box = (max_cols, max_rows)
        self.post_render_width = width
        if self._pending_target_floor is not None:
            target_tag = f"#{self._pending_target_floor}"
            for line_start, fl in floor_starts:
                if fl.floor == target_tag:
                    self.post_scroll = max(0, line_start - 1)
                    break
            self._pending_target_floor = None
            self._pending_scroll_to_last_floor = False
        elif self._pending_scroll_to_last_floor:
            if floor_starts:
                self.post_scroll = max(0, floor_starts[-1][0] - 1)
            else:
                self.post_scroll = 999999
            self._pending_scroll_to_last_floor = False
        if needs_prefetch:
            self._pending_inline_prefetch = detail

    def _notify_badge(self) -> tuple[str, int]:
        t = self.theme
        if not self.login_status.logged_in and not self.cfg.effective_cookie():
            return "", 0
        cnt = self.unread_counts.total
        if cnt == 0 and self.login_status.user and self.login_status.user.unread_count:
            cnt = self.login_status.user.unread_count
        if cnt > 0:
            plain = f"🔔 {cnt}未读"
            return f"{t.yellow}{BOLD}{plain}{RESET}", display_width(plain)
        if self.login_status.logged_in:
            plain = "🔔 通知"
            return f"{t.muted}{plain}{RESET}", display_width(plain)
        return "", 0

    def _login_badge(self) -> tuple[str, int]:
        t = self.theme
        st = self.login_status
        if st.logged_in and st.user:
            u = st.user
            parts = [f"● {u.username}"]
            if u.rank:
                parts.append(f"Lv.{u.rank}")
            if u.coin is not None:
                parts.append(f"鸡腿 {u.coin}")
            plain = " · ".join(parts)
            return f"{t.green}{BOLD}{plain}{RESET}", display_width(plain)
        if st.state == "checking":
            plain = "◌ 检测登录态..."
            return f"{t.accent}{plain}{RESET}", display_width(plain)
        if st.state in ("expired", "cloudflare"):
            plain = "▲ Cookie需更新 (/login)"
            return f"{t.yellow}{plain}{RESET}", display_width(plain)
        plain = "○ 未登录 (/login)"
        return f"{t.muted}{plain}{RESET}", display_width(plain)

    def _render_header(self, w: int) -> list[str]:
        t = self.theme
        notify_ansi, notify_w = self._notify_badge()
        badge_ansi, badge_w = self._login_badge()
        if self.view == "image_viewer" and self.image_viewer_list:
            cur_im = self.image_viewer_list[min(self.image_viewer_idx, len(self.image_viewer_list) - 1)]
            left_plain = f" ‹ 返回帖子 │ 图片 #{cur_im.index} ({self.image_viewer_idx + 1}/{len(self.image_viewer_list)}) "
        elif self.view == "post":
            if self.current_post is not None:
                left_plain = f" ‹ 返回 │ 帖子 #{self.current_post.post_id} (第 {self.current_post.page}/{self.current_post.total_pages} 页) "
            else:
                left_plain = " ‹ 返回 │ 正在加载帖子... "
        elif self.view == "notifications":
            left_plain = " ‹ 返回 │ 通知中心 "
        elif self.view == "user_space":
            uname = self.user_space_name or (f"UID:{self.user_space_uid}" if self.user_space_uid else "加载中")
            uid_s = f" (UID:{self.user_space_uid})" if self.user_space_uid and uname != f"UID:{self.user_space_uid}" else ""
            left_plain = f" ‹ 返回 │ 用户主页：{truncate_display(uname, 18)}{uid_s} "
        elif self.view == "message_thread" and self.current_thread is not None:
            left_plain = f" ‹ 通知 │ 对话：{truncate_display(self.current_thread.peer_name, 16)} "
        elif self.view == "compose":
            if self.compose_mode == "edit_post":
                left_plain = f" ‹ 返回 │ 编辑帖子 #{self.compose_edit_post_id} "
            elif self.compose_mode == "edit_comment":
                left_plain = f" ‹ 返回 │ 编辑评论 #{self.compose_edit_post_id} {self.compose_edit_floor} "
            else:
                left_plain = " ‹ 返回 │ 发布新帖子 "
        elif self.view == "login":
            left_plain = " ‹ 返回 │ 登录配置 "
        elif self.view == "help":
            left_plain = " ‹ 返回 │ 命令与快捷键帮助 "
        elif self.view == "history":
            left_plain = " ‹ 返回 │ 本地签到记录 "
        elif self.view == "status":
            left_plain = " ‹ 返回 │ 账号状态与今日收益 "
        elif self.view == "autocheckin":
            left_plain = " ‹ 返回 │ 后台自动签到 "
        else:
            left_plain = " ✦ NodeSeek CLI "

        inner_w = max(10, w - 2)
        right_block_w = badge_w + (notify_w + 3 if notify_w > 0 else 0)
        max_left_w = max(10, inner_w - right_block_w - 3)
        if display_width(left_plain) > max_left_w:
            left_plain = truncate_display(left_plain, max_left_w)
        left_w = display_width(left_plain)
        dash_len = max(1, inner_w - left_w - right_block_w - 2)
        if notify_w > 0:
            right_render = f"{notify_ansi} {t.divider}│{RESET} {badge_ansi}"
        else:
            right_render = badge_ansi
        top = (
            f"{t.accent}╭{BOLD}{left_plain}{RESET}{t.accent}{'─' * dash_len} "
            f"{right_render}{t.accent} ╮{RESET}"
        )
        # Register Row 1 hitboxes
        self._hit_regions.append((1, 2, 1 + left_w, "header_back", None))
        right_col_start = 1 + left_w + dash_len + 1
        if notify_w > 0:
            self._hit_regions.append((1, right_col_start, right_col_start + notify_w, "header_notify", None))
            badge_col_start = right_col_start + notify_w + 3
        else:
            badge_col_start = right_col_start
        self._hit_regions.append((1, badge_col_start, badge_col_start + badge_w + 1, "header_login", None))

        # Second header row
        if self.view == "compose":
            if self.compose_mode == "edit_comment":
                pub_btn = "[保存修改]"
                right_w = display_width(pub_btn)
                info_txt = truncate_display(
                    f"修改帖子 #{self.compose_edit_post_id} 的 {self.compose_edit_floor} 评论",
                    max(12, inner_w - right_w - 4),
                )
                pad = max(1, inner_w - 2 - display_width(info_txt) - right_w)
                pb_col = 3 + display_width(info_txt) + pad
                self._hit_regions.append((2, pb_col, pb_col + right_w - 1, "compose_publish", None))
                mid = (
                    f"{t.accent}│{RESET} {BOLD}{t.text}{info_txt}{RESET}{' ' * pad}"
                    f"{t.green}{BOLD}{pub_btn}{RESET} {t.accent}│{RESET}"
                )
            elif self.compose_mode == "edit_post":
                _, rlbl = POST_RANK_OPTIONS[self.compose_rank_idx]
                rank_btn = f"[权限:{rlbl}]"
                pub_btn = "[确认扣10鸡腿保存]" if self.compose_confirm_private else "[保存修改]"
                right_plain = f"{rank_btn} {pub_btn}"
                right_w = display_width(right_plain)
                info_txt = truncate_display(
                    f"编辑帖子 #{self.compose_edit_post_id}（标题 / 正文 / 权限）",
                    max(12, inner_w - right_w - 4),
                )
                pad = max(1, inner_w - 2 - display_width(info_txt) - right_w)
                rk_col = 3 + display_width(info_txt) + pad
                rk_w = display_width(rank_btn)
                pb_col = rk_col + rk_w + 1
                pb_w = display_width(pub_btn)
                self._hit_regions.append((2, rk_col, rk_col + rk_w - 1, "compose_rank", None))
                self._hit_regions.append((2, pb_col, pb_col + pb_w - 1, "compose_publish", None))
                pub_style = f"{t.red}{BOLD}" if self.compose_confirm_private else f"{t.green}{BOLD}"
                mid = (
                    f"{t.accent}│{RESET} {BOLD}{t.text}{info_txt}{RESET}{' ' * pad}"
                    f"{t.accent}{rank_btn}{RESET} {pub_style}{pub_btn}{RESET} {t.accent}│{RESET}"
                )
            else:
                _, rlbl = POST_RANK_OPTIONS[self.compose_rank_idx]
                rank_btn = f"[权限:{rlbl}]"
                pub_btn = "[确认扣5鸡腿发布]" if self.compose_confirm_inside else "[立即发布]"
                right_plain = f"{rank_btn} {pub_btn}"
                right_w = display_width(right_plain)
                tab_avail = max(14, inner_w - right_w - 3)
                tab_chunks: list[str] = []
                used_w = 0
                cur_col = 3
                # Keep active category always visible by sliding start if needed
                start_cat = 0
                if self.compose_cat_idx >= 7:
                    start_cat = max(0, self.compose_cat_idx - 5)
                for idx in range(start_cat, len(POSTABLE_CATEGORIES)):
                    _, label = POSTABLE_CATEGORIES[idx]
                    cell_plain = f" {label} "
                    cw = display_width(cell_plain)
                    if used_w + cw + 1 > tab_avail:
                        break
                    if idx == self.compose_cat_idx:
                        tab_chunks.append(f"{t.tab_active}{cell_plain}{RESET}")
                    else:
                        tab_chunks.append(f"{t.muted}{cell_plain}{RESET}")
                    self._hit_regions.append((2, cur_col, cur_col + cw - 1, "compose_cat", idx))
                    cur_col += cw + 1
                    used_w += cw + 1
                tabs_str = " ".join(tab_chunks)
                tabs_plain_w = max(0, used_w - 1) if tab_chunks else 0
                pad = max(1, inner_w - 2 - tabs_plain_w - right_w)
                rk_col = 3 + tabs_plain_w + pad
                rk_w = display_width(rank_btn)
                pb_col = rk_col + rk_w + 1
                pb_w = display_width(pub_btn)
                self._hit_regions.append((2, rk_col, rk_col + rk_w - 1, "compose_rank", None))
                self._hit_regions.append((2, pb_col, pb_col + pb_w - 1, "compose_publish", None))
                pub_style = f"{t.red}{BOLD}" if self.compose_confirm_inside else f"{t.green}{BOLD}"
                mid = (
                    f"{t.accent}│{RESET} {tabs_str}{' ' * pad}"
                    f"{t.accent}{rank_btn}{RESET} {pub_style}{pub_btn}{RESET} {t.accent}│{RESET}"
                )
        elif self.view == "notifications":
            uc = self.unread_counts
            tab_counts = [uc.at_me, uc.reply, uc.message]
            right_btn1 = "[本页已读]"
            right_btn2 = "[全部已读]"
            right_plain = f"{right_btn1} {right_btn2}"
            right_w = display_width(right_plain)
            tab_chunks: list[str] = []
            used_w = 0
            cur_col = 3
            for idx, (_, label) in enumerate(NOTIFY_TABS):
                cnt = tab_counts[idx]
                cell_plain = f" {label} ({cnt}) " if cnt > 0 else f" {label} "
                cw = display_width(cell_plain)
                if idx == self.notify_tab_idx:
                    tab_chunks.append(f"{t.tab_active}{cell_plain}{RESET}")
                elif cnt > 0:
                    tab_chunks.append(f"{t.yellow}{BOLD}{cell_plain}{RESET}")
                else:
                    tab_chunks.append(f"{t.muted}{cell_plain}{RESET}")
                self._hit_regions.append((2, cur_col, cur_col + cw - 1, "notify_tab", idx))
                cur_col += cw + 1
                used_w += cw + 1
            tabs_str = " ".join(tab_chunks)
            tabs_plain_w = max(0, used_w - 1) if tab_chunks else 0
            pad = max(1, inner_w - 2 - tabs_plain_w - right_w)
            b1_col = 3 + tabs_plain_w + pad
            b1_w = display_width(right_btn1)
            b2_col = b1_col + b1_w + 1
            b2_w = display_width(right_btn2)
            self._hit_regions.append((2, b1_col, b1_col + b1_w - 1, "notify_read_tab", None))
            self._hit_regions.append((2, b2_col, b2_col + b2_w - 1, "notify_read_all", None))
            mid = (
                f"{t.accent}│{RESET} {tabs_str}{' ' * pad}"
                f"{t.accent}{right_btn1}{RESET} {t.yellow}{right_btn2}{RESET} {t.accent}│{RESET}"
            )
        elif self.view == "user_space":
            prof = self.user_space_profile
            n_post_s = f" ({prof.n_post})" if (prof and prof.n_post is not None) else ""
            n_cmt_s = f" ({prof.n_comment})" if (prof and prof.n_comment is not None) else ""
            tab_defs = [("posts", f" 发帖{n_post_s} "), ("comments", f" 评论{n_cmt_s} ")]
            is_self = (
                self.login_status.logged_in
                and self.login_status.user is not None
                and self.user_space_uid is not None
                and self.login_status.user.member_id == self.user_space_uid
            )
            dm_btn = "" if is_self else "[私信TA]"
            page_mid = f"{self.user_space_page}/{self.user_space_total_pages}页"
            pager_plain = f"‹ {page_mid} ›"
            right_plain = f"{dm_btn} {pager_plain}".strip()
            right_w = display_width(right_plain)
            tab_chunks_u: list[str] = []
            used_w = 0
            cur_col = 3
            for tk, tlbl in tab_defs:
                cw = display_width(tlbl)
                if tk == self.user_space_tab:
                    tab_chunks_u.append(f"{t.tab_active}{tlbl}{RESET}")
                else:
                    tab_chunks_u.append(f"{t.muted}{tlbl}{RESET}")
                self._hit_regions.append((2, cur_col, cur_col + cw - 1, "user_space_tab", tk))
                cur_col += cw + 1
                used_w += cw + 1
            tabs_str = " ".join(tab_chunks_u)
            tabs_plain_w = max(0, used_w - 1) if tab_chunks_u else 0
            pad = max(1, inner_w - 2 - tabs_plain_w - right_w)
            right_col = 3 + tabs_plain_w + pad
            if dm_btn:
                dm_w = display_width(dm_btn)
                self._hit_regions.append((2, right_col, right_col + dm_w - 1, "user_space_dm", None))
                prev_col = right_col + dm_w + 1
                dm_ansi = f"{t.accent}{dm_btn}{RESET} "
            else:
                prev_col = right_col
                dm_ansi = ""
            self._hit_regions.append((2, prev_col, prev_col + 1, "page_prev", None))
            next_col = prev_col + 2 + display_width(page_mid) + 1
            self._hit_regions.append((2, next_col, next_col + 1, "page_next", None))
            mid = (
                f"{t.accent}│{RESET} {tabs_str}{' ' * pad}"
                f"{dm_ansi}{t.accent}{BOLD}‹{RESET} {t.muted}{page_mid}{RESET} {t.accent}{BOLD}›{RESET} {t.accent}│{RESET}"
            )
        elif self.view == "message_thread" and self.current_thread is not None:
            th = self.current_thread
            rank_s = f" · Lv.{th.peer_rank}" if th.peer_rank else ""
            readonly_s = " · 系统只读" if th.peer_id == 5230 else ""
            summary_txt = truncate_display(
                f"💬 与 {th.peer_name} (UID:{th.peer_id}{rank_s}) 的对话 · 共 {len(th.messages)} 条消息{readonly_s}",
                max(12, inner_w - 2),
            )
            pad = max(1, inner_w - 2 - display_width(summary_txt))
            mid = f"{t.accent}│{RESET} {BOLD}{t.text}{summary_txt}{RESET}{' ' * pad} {t.accent}│{RESET}"
        elif self.view == "image_viewer" and self.image_viewer_list:
            cur_im = self.image_viewer_list[min(self.image_viewer_idx, len(self.image_viewer_list) - 1)]
            eff_proto = self._effective_image_protocol()
            proto_tag = f"协议: {protocol_display_name(eff_proto)}"
            pager_txt = (
                f" ‹ {self.image_viewer_idx + 1}/{len(self.image_viewer_list)} ›"
                if len(self.image_viewer_list) > 1
                else ""
            )
            right_plain_w = display_width(proto_tag) + display_width(pager_txt)
            title_avail = max(12, inner_w - right_plain_w - 4)
            floor_tag = f"[{cur_im.floor}] " if cur_im.floor else ""
            title_txt = truncate_display(f"🖼 {floor_tag}{cur_im.label()}", title_avail)
            pad = max(1, inner_w - 2 - display_width(title_txt) - right_plain_w)
            pager_ansi = (
                f" {t.accent}{BOLD}‹{RESET} {t.muted}{self.image_viewer_idx + 1}/{len(self.image_viewer_list)}{RESET} {t.accent}{BOLD}›{RESET}"
                if len(self.image_viewer_list) > 1
                else ""
            )
            mid = (
                f"{t.accent}│{RESET} {BOLD}{t.text}{title_txt}{RESET}"
                f"{' ' * pad}{t.muted}{proto_tag}{RESET}{pager_ansi} {t.accent}│{RESET}"
            )
            if len(self.image_viewer_list) > 1:
                pager_col = 3 + display_width(title_txt) + pad + display_width(proto_tag) + 1
                self._hit_regions.append((2, pager_col, pager_col + 1, "img_prev", None))
                next_col = pager_col + display_width(pager_txt) - 2
                self._hit_regions.append((2, next_col, next_col + 1, "img_next", None))
        elif self.view == "post" and self.current_post is not None:
            d = self.current_post
            cat_badge = f"[{category_short(d.category)}]" if d.category else ""
            op_btn_plain = "[✓只看楼主]" if self.post_only_op else "[只看楼主]"
            show_edge_pager = d.total_pages > 1 and inner_w >= 76
            if d.total_pages > 1:
                pager_txt = f" « ‹ {d.page}/{d.total_pages} › »" if show_edge_pager else f" ‹ {d.page}/{d.total_pages} ›"
            else:
                pager_txt = ""
            meta = f"楼主: {d.author} · {len(d.floors)} 楼"
            if d.views is not None:
                meta_full = f"{meta} · {d.views} 浏览"
                if inner_w - display_width(meta_full) - display_width(op_btn_plain) - display_width(pager_txt) - 5 >= 14:
                    meta = meta_full
            if d.locked:
                meta += " · 已锁定"
            right_plain_w = display_width(meta) + 1 + display_width(op_btn_plain) + display_width(pager_txt)
            title_avail = max(4, inner_w - right_plain_w - 4)
            clean_title = " ".join(f"{cat_badge} {d.title}".split())
            title_txt = truncate_display(clean_title, title_avail)
            pad = max(1, inner_w - 2 - display_width(title_txt) - right_plain_w)
            op_btn_ansi = f" {t.tab_active}{op_btn_plain}{RESET}" if self.post_only_op else f" {t.yellow}{op_btn_plain}{RESET}"
            if d.total_pages > 1:
                if show_edge_pager:
                    pager_ansi = (
                        f" {t.accent}{BOLD}«{RESET} {t.accent}{BOLD}‹{RESET} "
                        f"{t.muted}{d.page}/{d.total_pages}{RESET} "
                        f"{t.accent}{BOLD}›{RESET} {t.accent}{BOLD}»{RESET}"
                    )
                else:
                    pager_ansi = (
                        f" {t.accent}{BOLD}‹{RESET} "
                        f"{t.muted}{d.page}/{d.total_pages}{RESET} "
                        f"{t.accent}{BOLD}›{RESET}"
                    )
            else:
                pager_ansi = ""
            mid = (
                f"{t.accent}│{RESET} {BOLD}{t.text}{title_txt}{RESET}"
                f"{' ' * pad}{t.muted}{meta}{RESET}{op_btn_ansi}{pager_ansi} {t.accent}│{RESET}"
            )
            right_col = 3 + display_width(title_txt) + pad
            if d.author and d.author != "未知用户":
                op_c1 = right_col
                op_c2 = op_c1 + display_width(f"楼主: {d.author}") - 1
                self._hit_regions.append((2, op_c1, op_c2, "open_user", (d.author_id, d.author)))
            op_btn_col = right_col + display_width(meta) + 1
            op_btn_w = display_width(op_btn_plain)
            self._hit_regions.append((2, op_btn_col, op_btn_col + op_btn_w - 1, "toggle_only_op", None))
            if d.total_pages > 1:
                pager_col = op_btn_col + op_btn_w + 1
                mid_w = display_width(f"{d.page}/{d.total_pages}")
                if show_edge_pager:
                    self._hit_regions.append((2, pager_col, pager_col + 1, "page_first", None))
                    self._hit_regions.append((2, pager_col + 2, pager_col + 3, "page_prev", None))
                    next_col = pager_col + 4 + mid_w
                    self._hit_regions.append((2, next_col, next_col + 1, "page_next", None))
                    last_col = next_col + 2
                    self._hit_regions.append((2, last_col, last_col + 1, "page_last", None))
                else:
                    self._hit_regions.append((2, pager_col, pager_col + 1, "page_prev", None))
                    next_col = pager_col + 2 + mid_w
                    self._hit_regions.append((2, next_col, next_col + 1, "page_next", None))
        elif self.view == "status" and self.dashboard is not None:
            u = self.dashboard.user
            lp = self.dashboard.level_progress
            parts = [f"{u.username} (UID:{u.member_id})", f"Lv.{u.rank}"]
            if u.coin is not None:
                if lp is not None and not lp.is_max and lp.next_level is not None:
                    if lp.coins_needed > 0:
                        parts.append(f"鸡腿 {u.coin} (距Lv.{lp.next_level}差{lp.coins_needed})")
                    else:
                        parts.append(f"鸡腿 {u.coin} (已达Lv.{lp.next_level}门槛)")
                elif lp is not None and lp.is_max:
                    parts.append(f"鸡腿 {u.coin} (已满级)")
                else:
                    parts.append(f"鸡腿 {u.coin}")
            if u.stardust is not None:
                parts.append(f"星尘 {u.stardust}")
            if u.created_at_str:
                parts.append(f"注册 {u.created_at_str}")
            summary_txt = truncate_display(" · ".join(parts), max(12, inner_w - 2))
            pad = max(1, inner_w - 2 - display_width(summary_txt))
            mid = f"{t.accent}│{RESET} {BOLD}{t.text}{summary_txt}{RESET}{' ' * pad} {t.accent}│{RESET}"
        else:
            # Category tab strip + clickable sort pill + clickable page arrows
            sort_txt = sort_label(self.sort_by, short=True)
            is_paged_web = self.list_source in ("web", "search")
            if is_paged_web:
                page_mid = f"{self.list_page}/{self.list_total_pages}页"
                right_plain = f"[{sort_txt}] ‹ {page_mid} ›"
            else:
                page_mid = ""
                right_plain = f"RSS · {len(self.posts)} 篇"
            search_tag = ""
            if self.search_keyword:
                tag_prefix = "全站搜" if self.list_source == "search" else "本页搜"
                search_tag = f"{tag_prefix}:{truncate_display(self.search_keyword, 8)} · "
                right_plain = f"{search_tag}{right_plain}"
            right_w = display_width(right_plain)
            tab_avail = max(10, inner_w - right_w - 3)
            tab_start, tab_end = compute_visible_tab_window(
                CATEGORY_TABS,
                self.tab_index,
                self.tab_scroll,
                tab_avail,
            )
            self.tab_scroll = tab_start
            tab_chunks: list[str] = []
            tabs_plain_w = 0
            cur_col = 3  # '│' at col 1, space at col 2
            if tab_start > 0:
                tab_chunks.append(f"{t.accent}{BOLD}«{RESET}")
                self._hit_regions.append((2, cur_col, cur_col + 1, "tab", max(0, tab_start - 1)))
                cur_col += 2
                tabs_plain_w += 2
            for pos, idx in enumerate(range(tab_start, tab_end)):
                if pos > 0:
                    cur_col += 1
                    tabs_plain_w += 1
                _, label = CATEGORY_TABS[idx]
                cell_plain = f" {label} "
                cw = display_width(cell_plain)
                if idx == self.tab_index:
                    tab_chunks.append(f"{t.tab_active}{cell_plain}{RESET}")
                else:
                    tab_chunks.append(f"{t.muted}{cell_plain}{RESET}")
                self._hit_regions.append((2, cur_col, cur_col + cw - 1, "tab", idx))
                cur_col += cw
                tabs_plain_w += cw
            if tab_end < len(CATEGORY_TABS):
                tab_chunks.append(f"{t.accent}{BOLD}»{RESET}")
                self._hit_regions.append((2, cur_col, cur_col + 1, "tab", min(len(CATEGORY_TABS) - 1, tab_end)))
                cur_col += 2
                tabs_plain_w += 2
            tabs_str = " ".join(tab_chunks)
            pad = max(1, inner_w - 2 - tabs_plain_w - right_w)

            right_start_col = 3 + tabs_plain_w + pad
            if is_paged_web:
                sort_col = right_start_col + display_width(search_tag)
                sort_w = display_width(f"[{sort_txt}]")
                self._hit_regions.append((2, sort_col, sort_col + sort_w - 1, "toggle_sort", None))
                prev_col = sort_col + sort_w + 1
                self._hit_regions.append((2, prev_col, prev_col + 1, "page_prev", None))
                next_col = prev_col + 2 + display_width(page_mid) + 1
                self._hit_regions.append((2, next_col, next_col + 1, "page_next", None))
                search_ansi = ""
                if search_tag:
                    scolor = f"{t.accent}{BOLD}" if self.list_source == "search" else t.yellow
                    search_ansi = f"{scolor}{search_tag}{RESET}"
                right_ansi = (
                    f"{search_ansi}"
                    f"{t.yellow}{BOLD}[{sort_txt}]{RESET} "
                    f"{t.accent}{BOLD}‹{RESET} {t.muted}{page_mid}{RESET} {t.accent}{BOLD}›{RESET}"
                )
            else:
                right_ansi = f"{t.muted}{right_plain}{RESET}"

            mid = f"{t.accent}│{RESET} {tabs_str}{' ' * pad}{right_ansi} {t.accent}│{RESET}"

        bot = f"{t.accent}╰{'─' * inner_w}╯{RESET}"
        return [top, mid, bot]

    def _render_list_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        lines: list[str] = []
        has_stats = any(p.comments_count is not None or p.views is not None for p in self.posts)
        idx_w = 4
        cat_w = 6
        stats_w = 10 if has_stats else 0
        author_w = 13
        time_w = 8
        fixed_cols = (2 + idx_w + 2 + cat_w + 2 + 2 + (stats_w + 2 if has_stats else 0) + author_w + 2 + time_w + 1)
        title_w = max(16, w - fixed_cols)

        if has_stats:
            hdr = (
                f"  {pad_display('#', idx_w, 'right')}  {pad_display('分类', cat_w)}  "
                f"{pad_display('标题', title_w)}  {pad_display('回/阅', stats_w, 'right')}  "
                f"{pad_display('作者', author_w)}  {pad_display('活跃', time_w, 'right')}"
            )
        else:
            hdr = (
                f"  {pad_display('#', idx_w, 'right')}  {pad_display('分类', cat_w)}  "
                f"{pad_display('标题', title_w)}  {pad_display('作者', author_w)}  "
                f"{pad_display('时间', time_w, 'right')}"
            )
        lines.append(f"{t.muted}{BOLD}{hdr}{RESET}")
        lines.append(f"{t.divider}{'─' * w}{RESET}")

        # Reserve 2 rows at bottom of list viewport for selected post snippet preview
        rows_for_items = max(1, h - 4)
        if not self.posts:
            if self.busy_count > 0:
                msg = f"正在全站搜索「{self.search_keyword}」..." if self.search_keyword else "正在拉取主站帖子..."
            elif self.search_keyword:
                msg = f"（未找到与「{self.search_keyword}」相关的帖子，按 Esc 或输入 /search 清除搜索，或 ←/→ 切换板块）"
            else:
                msg = "（当前筛选条件下没有帖子，可按 ←/→ 切换板块或输入 /refresh 刷新）"
            lines.append(f"  {t.muted}{truncate_display(msg, w - 4)}{RESET}")
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        # Keep selected_idx in visible scroll window
        if self.selected_idx < self.list_scroll:
            self.list_scroll = self.selected_idx
        elif self.selected_idx >= self.list_scroll + rows_for_items:
            self.list_scroll = self.selected_idx - rows_for_items + 1

        visible = self.posts[self.list_scroll : self.list_scroll + rows_for_items]
        author_c1 = 1 + 2 + idx_w + 2 + cat_w + 2 + title_w + 2 + (stats_w + 2 if has_stats else 0)
        author_c2 = author_c1 + author_w - 1
        for offset, post in enumerate(visible):
            real_idx = self.list_scroll + offset
            screen_row = 6 + offset  # header(3) + list_hdr(1) + divider(1) + 1-indexed
            self._hit_regions.append((screen_row, 1, w, "list_item", real_idx))
            if post.author and post.author != "未知用户":
                self._hit_regions.append((screen_row, author_c1, author_c2, "open_user", (post.author_id, post.author)))
            is_sel = real_idx == self.selected_idx
            cat_label = category_short(post.category)
            cat_color = t.cat_color(post.category)
            rel_t = format_relative_time(post.pub_timestamp) or post.pub_date[:10]
            title_display = f"[顶] {post.title}" if post.pinned else post.title
            stats_txt = ""
            if has_stats:
                c_s = format_count(post.comments_count) or "0"
                v_s = format_count(post.views) or "-"
                stats_txt = pad_display(f"{c_s}/{v_s}", stats_w, "right")

            if is_sel and t.sel_uses_reverse:
                if has_stats:
                    row_plain = (
                        f"▸ {pad_display(str(real_idx + 1), idx_w, 'right')}  "
                        f"{pad_display(f'[{cat_label}]', cat_w)}  "
                        f"{pad_display(title_display, title_w)}  "
                        f"{stats_txt}  "
                        f"{pad_display(post.author, author_w)}  "
                        f"{pad_display(rel_t, time_w, 'right')}"
                    )
                else:
                    row_plain = (
                        f"▸ {pad_display(str(real_idx + 1), idx_w, 'right')}  "
                        f"{pad_display(f'[{cat_label}]', cat_w)}  "
                        f"{pad_display(title_display, title_w)}  "
                        f"{pad_display(post.author, author_w)}  "
                        f"{pad_display(rel_t, time_w, 'right')}"
                    )
                lines.append(f"{t.sel_bg}{BOLD}{row_plain}{RESET}")
            else:
                bg = t.sel_bg if is_sel else ""
                ptr = f"{t.accent}{BOLD}▸{RESET}{bg}" if is_sel else " "
                stats_part = f"{t.muted}{stats_txt}{RESET}{bg}  " if has_stats else ""
                row = (
                    f"{bg}{ptr} "
                    f"{t.muted}{pad_display(str(real_idx + 1), idx_w, 'right')}{RESET}{bg}  "
                    f"{cat_color}{pad_display(f'[{cat_label}]', cat_w)}{RESET}{bg}  "
                    f"{BOLD if is_sel else ''}{t.text}{pad_display(title_display, title_w)}{RESET}{bg}  "
                    f"{stats_part}"
                    f"{t.green}{pad_display(post.author, author_w)}{RESET}{bg}  "
                    f"{t.muted}{pad_display(rel_t, time_w, 'right')}{RESET}"
                )
                lines.append(row)

        while len(lines) < h - 2:
            lines.append("")

        # Selected post snippet / metadata preview bar
        sel_post = self.posts[self.selected_idx]
        lines.append(f"{t.divider}{'─' * w}{RESET}")
        if sel_post.description:
            info_txt = sel_post.description.replace("\n", " ").strip()
        else:
            parts = []
            if sel_post.comments_count is not None:
                parts.append(f"回复 {sel_post.comments_count}")
            if sel_post.views is not None:
                parts.append(f"浏览 {sel_post.views}")
            if sel_post.last_commenter:
                parts.append(f"最后回复: {sel_post.last_commenter}")
            if sel_post.pub_date:
                parts.append(sel_post.pub_date)
            parts.append(sel_post.link)
            info_txt = " · ".join(parts)
        preview = f"  {t.accent}#{sel_post.post_id}{RESET} {t.muted}{truncate_display(info_txt, max(10, w - 14))}{RESET}"
        lines.append(preview)
        return lines[:h]

    def _render_post_view(self, w: int, h: int) -> list[str]:
        if self.post_render_width != w or self._post_inline_box != self._inline_image_box(w):
            self._build_post_lines(w)

        t = self.theme
        total = len(self.post_rendered_lines)
        max_scroll = max(0, total - h)
        self.post_scroll = max(0, min(self.post_scroll, max_scroll))
        chunk = list(self.post_rendered_lines[self.post_scroll : self.post_scroll + h])
        for offset in range(len(chunk)):
            line_idx = self.post_scroll + offset
            if line_idx < len(self.post_line_floor_map):
                fidx = self.post_line_floor_map[line_idx]
                if fidx >= 0:
                    self._hit_regions.append((4 + offset, 1, w, "post_floor", fidx))
            if line_idx < len(self.post_line_author_map):
                ahit = self.post_line_author_map[line_idx]
                if ahit is not None:
                    self._hit_regions.append((4 + offset, ahit[0], ahit[1], "open_user", (ahit[2], ahit[3])))
            if line_idx < len(self.post_line_image_map):
                img_obj = self.post_line_image_map[line_idx]
                if img_obj is not None:
                    self._hit_regions.append((4 + offset, 1, w, "post_image", img_obj))

        # Place fully-visible inline native images, and show a clean scroll hint if partially clipped
        for start_idx, num_rows, img_obj, enc in self._post_inline_placements:
            rel_top = start_idx - self.post_scroll
            rel_bot = rel_top + num_rows - 1
            if 0 <= rel_top and rel_bot < h:
                self._frame_graphics.append(
                    (4 + rel_top, 5, f"post:{img_obj.url}:{rel_top}:{enc.cols}x{enc.rows}", enc.payload)
                )
            elif rel_bot >= 0 and rel_top < h:
                hint_row = max(0, rel_top)
                if 0 <= hint_row < len(chunk):
                    chunk[hint_row] = (
                        f"    {t.muted}[🖼 图片 #{img_obj.index} · 继续上下滚动完整显示，或点击查看大图]{RESET}"
                    )

        while len(chunk) < h:
            chunk.append("")
        return chunk[:h]

    def _render_image_viewer_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        if not self.image_viewer_list:
            lines = [f"  {t.muted}（当前没有可预览的图片）{RESET}"]
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        cur_im = self.image_viewer_list[min(self.image_viewer_idx, len(self.image_viewer_list) - 1)]
        # Re-encode if terminal was resized while viewing
        eff_proto = self._effective_image_protocol()
        canvas_cols, canvas_rows = self._image_canvas_size()
        expected_key = (cur_im.url, eff_proto, canvas_cols, canvas_rows)
        if (
            eff_proto != "none"
            and self.image_viewer_payload
            and self.image_viewer_payload_key != expected_key
            and self.busy_count == 0
        ):
            self._pending_viewer_reload = True

        # When native graphic payload is ready, leave clean canvas lines for the protocol overlay
        if self.image_viewer_payload and not self.image_viewer_error:
            url_line = f"  {t.muted}原图链接:{RESET} \x1b]8;;{cur_im.url}\x1b\\{t.blue}\x1b[4m{truncate_display(cur_im.url, max(20, w - 14))}{RESET}\x1b]8;;\x1b\\"
            lines = [url_line] + [""] * max(0, h - 1)
            return lines[:h]

        # Fallback card (loading / unsupported terminal protocol / SVG / download error)
        lines: list[str] = [
            f"  {t.accent}{BOLD}🖼 图片 #{cur_im.index} · {cur_im.label()}{RESET}",
            f"  {t.divider}{'─' * max(10, w - 4)}{RESET}",
            f"  {t.muted}来源楼层 :{RESET} {cur_im.floor or '#0'}",
            f"  {t.muted}原图链接 :{RESET} \x1b]8;;{cur_im.url}\x1b\\{t.blue}\x1b[4m{cur_im.url}{RESET}\x1b]8;;\x1b\\",
            "",
        ]
        if self.busy_count > 0 and not self.image_viewer_error:
            lines.append(f"  {t.accent}正在下载并按 {protocol_display_name(eff_proto)} 协议编码高清图...{RESET}")
        elif self.image_viewer_error:
            lines.append(f"  {t.yellow}{BOLD}回退说明 :{RESET} {self.image_viewer_error}")
            lines.append("")
            lines.append(
                f"  {t.muted}提示: 若你使用 iTerm2 / Kitty / Ghostty / WezTerm / Foot（含 SSH 远程连接），{RESET}"
            )
            lines.append(
                f"  {t.muted}可输入 {t.yellow}/img kitty{t.muted}、{t.yellow}/img iterm2{t.muted} 或 {t.yellow}/img sixel{t.muted} 手动指定协议；"
                f"如需解码 WebP/JPEG 可选安装 `pip install Pillow`。{RESET}"
            )
        lines.append("")
        lines.append(f"  {t.muted}按 ← / → 切换帖子内图片 · 按 Esc / q / Enter / 右键 返回帖子正文{RESET}")
        while len(lines) < h:
            lines.append("")
        return lines[:h]

    def _build_help_lines(self, w: int) -> list[str]:
        t = self.theme
        thin = f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"
        lines: list[str] = []

        def _append_heading(text: str) -> None:
            for ln in _wrap_text_cjk(text, max(12, w - 4)):
                lines.append(f"  {t.accent}{BOLD}{ln}{RESET}")
            lines.append(thin)

        def _append_commands(commands: list[SlashCommand]) -> None:
            max_usage_w = max((display_width(c.usage) for c in commands), default=24)
            if w >= 112:
                usage_col_w = min(max_usage_w + 2, 44)
            elif w >= 96:
                usage_col_w = 34
            elif w >= 72:
                usage_col_w = 28
            else:
                usage_col_w = 0

            for cmd in commands:
                u_w = display_width(cmd.usage)
                if usage_col_w > 0 and u_w <= usage_col_w - 2:
                    desc_w = max(16, w - 2 - usage_col_w - 2)
                    wrapped_desc = _wrap_text_cjk(cmd.desc, desc_w)
                    usage_padded = cmd.usage + " " * (usage_col_w - u_w)
                    lines.append(f"  {t.yellow}{usage_padded}{RESET}{wrapped_desc[0]}")
                    indent = "  " + " " * usage_col_w
                    for cont in wrapped_desc[1:]:
                        lines.append(f"{indent}{cont}")
                else:
                    for u_ln in _wrap_text_cjk(cmd.usage, max(12, w - 4)):
                        lines.append(f"  {t.yellow}{u_ln}{RESET}")
                    indent = "      " if w >= 72 else "    "
                    desc_w = max(12, w - len(indent) - 2)
                    for d_ln in _wrap_text_cjk(cmd.desc, desc_w):
                        lines.append(f"{indent}{d_ln}")

        _append_heading("快捷键说明（↑↓ / 滚轮 / PgUp / PgDn / Space 可上下滚动查看全部）")
        shortcuts = [
            ("↑ / ↓ / 滚轮", "首页选择帖子 / 帖子·帮助·状态页滚动 / 命令菜单选择"),
            ("PgUp / PgDn", "大段滚动或翻页（帮助页也支持 Space 向下翻页、Home/End 顶/底部）"),
            ("← / →", "首页切换板块标签 / 帖子页翻上·下一页评论 / 编辑光标"),
            ("Enter", "首页打开帖子(空输入)或搜索 / 帖子页直接发送评论 / 执行命令"),
            ("Tab", "命令补全 / 首页切换排序(最新发布↔最新更新) / 帖子页选楼层 @回复"),
            ("Esc", "清空输入框 / 返回上一页面"),
            ("Ctrl+R / Ctrl+U", "快速刷新 / 清空当前输入"),
        ]
        key_col_w = 17
        for key_label, desc in shortcuts:
            if w >= 50:
                desc_w = max(12, w - 2 - key_col_w - 2)
                wrapped = _wrap_text_cjk(desc, desc_w)
                lines.append(f"  {BOLD}{pad_display(key_label, key_col_w)}{RESET}{wrapped[0]}")
                for cont in wrapped[1:]:
                    lines.append(f"  {' ' * key_col_w}{cont}")
            else:
                lines.append(f"  {BOLD}{truncate_display(key_label, max(8, w - 4))}{RESET}")
                for cont in _wrap_text_cjk(desc, max(12, w - 6)):
                    lines.append(f"    {cont}")

        lines.append("")
        _append_heading(f"斜杠命令列表（共 {len(SLASH_COMMANDS)} 条 · 输入框键入 / 即可实时弹出补全菜单）")
        _append_commands(SLASH_COMMANDS)

        lines.append("")
        _append_heading(f"发帖 / 编辑页专用命令（共 {len(COMPOSE_SLASH_COMMANDS)} 条 · 在 /new 或 /edit 中使用）")
        _append_commands(COMPOSE_SLASH_COMMANDS)

        lines.append("")
        tip = f"当前主题: {self.theme_mode} ({t.name}) · 按 Esc 或 Enter 返回上一页面"
        for tip_ln in _wrap_text_cjk(tip, max(12, w - 4)):
            lines.append(f"  {t.muted}{tip_ln}{RESET}")
        return lines

    def _render_help_view(self, w: int, h: int) -> list[str]:
        lines = self._build_help_lines(w)
        self._help_total_lines = len(lines)
        max_sc = max(0, len(lines) - h)
        self.help_scroll = max(0, min(self.help_scroll, max_sc))
        chunk = lines[self.help_scroll : self.help_scroll + h]
        while len(chunk) < h:
            chunk.append("")
        return chunk[:h]

    def _render_history_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        history = load_checkin_history()
        lines = [f"  {t.accent}{BOLD}本地签到历史记录（最近 20 条）{RESET}", f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"]
        if not history:
            lines.append(f"  {t.muted}暂无签到记录，输入 /checkin 即可执行今日签到。{RESET}")
        else:
            for row in history[: max(1, h - 4)]:
                ts = row.get("timestamp", "")
                st = row.get("status", "")
                src = "[自动] " if row.get("source") == "auto" else ""
                gain = row.get("gain")
                msg = row.get("message", "")
                color = t.green if st == "success" else (t.accent if st == "already" else t.red)
                gain_s = f" +{gain}鸡腿" if gain is not None else ""
                lines.append(
                    f"  {t.muted}{ts}{RESET}  {color}{src}[{st}]{gain_s}{RESET}  "
                    f"{truncate_display(msg, max(10, w - len(ts) - len(st) - len(gain_s) - display_width(src) - 10))}"
                )
        lines.append("")
        lines.append(f"  {t.muted}按 Esc 或 Enter 返回上一页面{RESET}")
        while len(lines) < h:
            lines.append("")
        return lines[:h]

    def _render_autocheckin_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        thin = f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"
        lines: list[str] = []
        st = self.auto_checkin_status
        if st is None:
            lines.append(f"  {t.muted}正在加载后台自动签到状态...{RESET}")
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        lines.append(f"  {t.accent}{BOLD}后台定时自动签到（systemd timer · 平时 0 占用）{RESET}")
        lines.append(thin)

        if not st.supported:
            lines.append(f"    当前状态   : {t.red}{BOLD}不可用{RESET} {t.muted}({st.message}){RESET}")
        else:
            state_badge = (
                f"{t.green}{BOLD}● 已开启（后台定时运行中）{RESET}"
                if st.is_on
                else f"{t.yellow}{BOLD}○ 未开启{RESET}"
            )
            lines.append(f"    当前状态   : {state_badge}")
            lines.append(f"    定时计划   : {BOLD}{st.schedule_summary()}{RESET}")
            lines.append(f"    签到模式   : {t.accent}{st.mode_label(self.cfg)}{RESET}")
            if st.is_on and st.next_run:
                rel = f"（{st.next_run_relative}）" if st.next_run_relative else ""
                lines.append(f"    下次执行   : {t.green}{st.next_run} 北京时间{RESET} {t.muted}{rel}{RESET}")
            else:
                lines.append(f"    下次执行   : {t.muted}（未开启）{RESET}")
            if st.last_run or st.last_result:
                last_txt = "  ".join(p for p in (st.last_run, st.last_result) if p)
                lines.append(f"    上次执行   : {truncate_display(last_txt, max(12, w - 18))}")
            cookie_ok = bool(self.cfg.effective_cookie())
            ck_badge = (
                f"{t.green}已配置{RESET}"
                if cookie_ok
                else f"{t.yellow}未配置（请先 /login 导入 Cookie）{RESET}"
            )
            lines.append(f"    登录凭证   : {ck_badge}")
            log_sz = format_byte_size(st.total_log_bytes)
            log_max = format_byte_size(st.max_log_bytes)
            lines.append(
                f"    本地日志   : {t.muted}{truncate_display(st.log_path, max(14, w - 38))} "
                f"({log_sz} / {log_max}){RESET}"
            )
            lines.append("")

            # Clickable quick-action buttons
            btn_row = 4 + len(lines)  # Header occupies 3 rows
            toggle_label = " Space / 点击：关闭自动签到 " if st.is_on else " Space / 点击：开启自动签到 "
            mode_label = " Tab / 点击：切换随机↔固定 "
            toggle_style = f"{t.yellow}{BOLD}" if st.is_on else f"{t.green}{BOLD}"
            toggle_btn = f"{toggle_style}[{toggle_label}]{RESET}"
            mode_btn = f"{t.accent}{BOLD}[{mode_label}]{RESET}"
            lines.append(f"    {toggle_btn}    {mode_btn}")

            t_w = display_width(f"[{toggle_label}]")
            m_w = display_width(f"[{mode_label}]")
            t_start = 5
            t_end = t_start + t_w - 1
            m_start = t_end + 5
            m_end = m_start + m_w - 1
            if btn_row < 4 + h:
                self._hit_regions.append((btn_row, t_start, t_end, "autocheckin_toggle", None))
                self._hit_regions.append((btn_row, m_start, m_end, "autocheckin_mode", None))

        lines.append("")
        lines.append(f"  {t.accent}{BOLD}最近本地日志{RESET}")
        lines.append(thin)
        remain = max(1, h - len(lines) - 2)
        if not self.auto_checkin_logs:
            lines.append(f"    {t.muted}（暂无本地日志；自动签到后会在此记录成功、已签或 Cookie 失效原因）{RESET}")
        else:
            for ln in self.auto_checkin_logs[-remain:]:
                color = t.text
                if "[success]" in ln or "[enabled]" in ln:
                    color = t.green
                elif "[already]" in ln or "[disabled]" in ln:
                    color = t.accent
                elif "[unauthorized]" in ln or "[cloudflare]" in ln or "[error]" in ln:
                    color = t.yellow
                txt = truncate_display(ln, max(14, w - 6))
                lines.append(f"    {color}{txt}{RESET}" if color else f"    {txt}")

        while len(lines) < h - 1:
            lines.append("")
        lines.append(
            f"  {t.muted}快捷命令: /autocheckin on|off  ·  /autocheckin 00:00  ·  /autocheckin delay 30  ·  Esc 返回{RESET}"
        )
        return lines[:h]

    def _render_status_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        if self.dashboard is None:
            msg = "正在拉取账号状态与今日鸡腿收益..." if self.busy_count > 0 else "未获取到账号数据，请确认已登录（/login）或按 Ctrl+R 刷新。"
            lines = [f"  {t.muted}{msg}{RESET}"]
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        d = self.dashboard
        u = d.user
        thin = f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"
        lines: list[str] = []

        # Cumulative profile stats
        lines.append(f"  {t.accent}{BOLD}账号概览{RESET}")
        lines.append(thin)
        cum_parts: list[str] = []
        if u.n_post is not None:
            cum_parts.append(f"累计发帖: {BOLD}{u.n_post}{RESET} 篇")
        if u.n_comment is not None:
            cum_parts.append(f"累计评论: {BOLD}{u.n_comment}{RESET} 条")
        if u.follows is not None and u.fans is not None:
            cum_parts.append(f"关注/粉丝: {u.follows}/{u.fans}")
        if u.collection_count is not None:
            cum_parts.append(f"收藏: {u.collection_count}")
        if u.unread_count:
            u_detail = u.unread_counts.summary_text()
            cum_parts.append(f"🔔 未读通知: {t.yellow}{BOLD}{u.unread_count}{RESET} {t.muted}({u_detail}){RESET}")
            if self.status_scroll == 0 and 4 + len(lines) < 4 + h:
                self._hit_regions.append((4 + len(lines), 5, w - 2, "header_notify", None))
        lines.append("    " + ("    ".join(cum_parts) if cum_parts else f"{t.muted}（无更多概览信息）{RESET}"))
        lp = d.level_progress
        if lp is not None:
            if lp.is_max:
                lines.append(
                    f"    升级进度: {t.green}{BOLD}Lv.{lp.current_level}{RESET}"
                    f"{t.muted}（已达最高等级 · 当前 {lp.coin} 鸡腿）{RESET}"
                )
            else:
                pct = f"{lp.progress_ratio * 100:.1f}%"
                bar_w = 10
                filled = min(bar_w, max(0, int(lp.progress_ratio * bar_w)))
                bar = f"[{'█' * filled}{'░' * (bar_w - filled)}]"
                need_part = (
                    f"还差 {t.yellow}{BOLD}{lp.coins_needed}{RESET} 鸡腿"
                    if lp.coins_needed > 0
                    else f"{t.green}{BOLD}已达升级门槛{RESET}"
                )
                prog_line = (
                    f"    升级进度: {t.accent}{BOLD}Lv.{lp.current_level} → Lv.{lp.next_level}{RESET}"
                    f"  {BOLD}{lp.coin}/{lp.next_threshold}{RESET} 鸡腿"
                    f"  {need_part}"
                )
                if w >= 78:
                    prog_line += f"  {t.accent}{bar}{RESET} {t.muted}{pct}{RESET}"
                else:
                    prog_line += f" {t.muted}({pct}){RESET}"
                lines.append(prog_line)
        if u.member_id:
            btn_row = 4 + len(lines) - self.status_scroll
            post_cnt_s = f" ({u.n_post})" if u.n_post is not None else ""
            cmt_cnt_s = f" ({u.n_comment})" if u.n_comment is not None else ""
            btn_posts = f"[查看我的发帖{post_cnt_s}]"
            btn_cmts = f"[查看我的评论{cmt_cnt_s}]"
            lines.append(f"    {t.accent}{BOLD}{btn_posts}{RESET}   {t.blue}{BOLD}{btn_cmts}{RESET}")
            if 4 <= btn_row < 4 + h:
                c1 = 5
                w1 = display_width(btn_posts)
                c2 = c1 + w1 + 3
                w2 = display_width(btn_cmts)
                self._hit_regions.append((btn_row, c1, c1 + w1 - 1, "open_my_posts", (u.member_id, u.username)))
                self._hit_regions.append((btn_row, c2, c2 + w2 - 1, "open_my_comments", (u.member_id, u.username)))
        lines.append("")

        # Today's summary (UTC+8)
        lines.append(f"  {t.accent}{BOLD}今日统计（{d.date_bjt} · 北京时间）{RESET}")
        lines.append(thin)
        net_sign = "+" if d.today_net >= 0 else ""
        spend_part = f" / 支出 -{d.today_spend}" if d.today_spend else ""
        checkin_badge = (
            f"{t.green}{BOLD}✓ 已签到 (+{d.today_checkin_gain} 鸡腿){RESET}"
            if d.today_checked_in
            else f"{t.yellow}○ 今日未签到（输入 /checkin 签到）{RESET}"
        )
        lines.append(
            f"    今日获取鸡腿 : {t.yellow}{BOLD}+{d.today_gain} 鸡腿{RESET}"
            f" {t.muted}（净变动 {net_sign}{d.today_net}{spend_part}）{RESET}"
        )
        lines.append(f"    今日签到     : {checkin_badge}")
        if self.auto_checkin_status is not None:
            ast = self.auto_checkin_status
            if not ast.supported:
                auto_badge = f"{t.muted}不可用 ({ast.message}){RESET}"
            elif ast.is_on:
                nxt_p = f" · 下次 {ast.next_run}" if ast.next_run else ""
                auto_badge = f"{t.green}{BOLD}● 已开启{RESET} {t.muted}({ast.schedule_summary()}{nxt_p}){RESET}"
            else:
                auto_badge = f"{t.yellow}○ 未开启{RESET} {t.muted}（点击或输入 /autocheckin 开启）{RESET}"
            auto_row = 4 + len(lines)  # Header is 3 rows; status_scroll applied below
            lines.append(f"    后台自动签到 : {auto_badge}")
            # Register clickable jump when visible (adjusted if scroll == 0)
            if self.status_scroll == 0 and auto_row < 4 + h:
                self._hit_regions.append((auto_row, 5, w - 2, "open_autocheckin", None))
        post_full = d.today_post_gain >= d.post_coin_limit or d.today_posts >= d.post_reward_limit
        post_col = t.green if post_full else t.accent
        post_tag = f"  {t.green}{BOLD}✓已达上限{RESET}" if post_full else ""

        cmt_full = d.today_comment_gain >= d.comment_coin_limit or d.today_comments >= d.comment_reward_limit
        cmt_col = t.green if cmt_full else t.blue
        cmt_tag = f"  {t.green}{BOLD}✓已达上限{RESET}" if cmt_full else ""

        lines.append(
            f"    今日发帖     : {post_col}{BOLD}{d.today_posts}/{d.post_reward_limit} 篇{RESET}"
            f" {t.muted}(+{d.today_post_gain}/{d.post_coin_limit} 鸡腿){RESET}{post_tag}"
        )
        lines.append(
            f"    今日评论     : {cmt_col}{BOLD}{d.today_comments}/{d.comment_reward_limit} 条{RESET}"
            f" {t.muted}(+{d.today_comment_gain}/{d.comment_coin_limit} 鸡腿){RESET}{cmt_tag}"
        )
        if d.today_other_gain:
            lines.append(f"    今日其他收益 : {t.magenta}{BOLD}+{d.today_other_gain} 鸡腿{RESET}")
        lines.append("")

        # Credit log entries (same as /credit page)
        entries = d.today_entries if d.today_entries else d.recent_entries
        sec_title = (
            f"今日鸡腿流水明细（共 {len(d.today_entries)} 条 · 同 /credit 页面）"
            if d.today_entries
            else "近期鸡腿流水明细（今日暂无变动 · 同 /credit 页面）"
        )
        lines.append(f"  {t.accent}{BOLD}{sec_title}{RESET}")
        lines.append(thin)
        if not entries:
            lines.append(f"    {t.muted}（暂无鸡腿变动记录）{RESET}")
        else:
            for e in entries:
                t_disp = e.time_local[11:] if (d.today_entries and len(e.time_local) >= 19) else e.time_local
                tw = 8 if d.today_entries else 19
                delta_s = f"+{e.delta}" if e.delta >= 0 else str(e.delta)
                d_col = t.green if e.delta > 0 else (t.red if e.delta < 0 else t.muted)
                reason_avail = max(10, w - tw - 26)
                lines.append(
                    f"    {t.muted}{pad_display(t_disp, tw)}{RESET}  "
                    f"{d_col}{BOLD}{pad_display(delta_s, 5, 'right')}{RESET}  "
                    f"{t.muted}{pad_display(f'余额 {e.balance}', 11)}{RESET}  "
                    f"{truncate_display(e.reason, reason_avail)}"
                )

        lines.append("")
        lines.append(
            f"  {t.muted}注: 今日发帖/评论数按 /credit 鸡腿流水统计 · ↑↓ 滚动 · Ctrl+R 刷新 · Esc 返回{RESET}"
        )

        max_sc = max(0, len(lines) - h)
        self.status_scroll = max(0, min(self.status_scroll, max_sc))
        chunk = lines[self.status_scroll : self.status_scroll + h]
        while len(chunk) < h:
            chunk.append("")
        return chunk[:h]

    def _render_user_space_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        thin = f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"
        lines: list[str] = []

        # Profile summary card at top
        prof = self.user_space_profile
        if prof is not None:
            meta_parts: list[str] = [f"{t.green}{BOLD}{prof.username}{RESET} {t.muted}(UID:{prof.member_id}){RESET}"]
            meta_parts.append(f"{t.yellow}{BOLD}Lv.{prof.rank}{RESET}")
            if prof.coin is not None:
                meta_parts.append(f"鸡腿 {t.yellow}{prof.coin}{RESET}")
            if prof.stardust is not None:
                meta_parts.append(f"星尘 {prof.stardust}")
            if prof.n_post is not None:
                meta_parts.append(f"发帖 {BOLD}{prof.n_post}{RESET}")
            if prof.n_comment is not None:
                meta_parts.append(f"评论 {BOLD}{prof.n_comment}{RESET}")
            if prof.follows is not None and prof.fans is not None:
                meta_parts.append(f"关注/粉丝 {prof.follows}/{prof.fans}")
            if prof.created_at_str:
                meta_parts.append(f"{t.muted}注册 {prof.created_at_str}{RESET}")
            elif prof.created_at:
                meta_parts.append(f"{t.muted}注册 {prof.created_at[:10]}{RESET}")
            lines.append("  " + " · ".join(meta_parts))
            if prof.bio:
                lines.append(f"  {t.muted}简介: {truncate_display(prof.bio, max(16, w - 10))}{RESET}")
        else:
            who = self.user_space_name or (f"UID:{self.user_space_uid}" if self.user_space_uid else "用户")
            if self.busy_count > 0:
                lines.append(f"  {t.muted}正在加载 {who} 的资料与历史记录...{RESET}")
            else:
                lines.append(f"  {t.muted}未能获取 {who} 的公开资料{RESET}")
        lines.append(thin)

        items = self._user_space_active_items()
        if not items:
            if self.busy_count > 0:
                lines.append(f"  {t.muted}正在拉取数据...{RESET}")
            elif self.user_space_notice:
                notice_color = (
                    t.yellow
                    if self.user_space_notice_level == "warn"
                    else (t.red if self.user_space_notice_level == "err" else t.muted)
                )
                lines.append(f"  {notice_color}{self.user_space_notice}{RESET}")
            elif self.user_space_tab == "posts":
                lines.append(f"  {t.muted}（该用户暂无公开帖子，或已被隐藏）{RESET}")
            else:
                lines.append(f"  {t.muted}（该用户暂无公开评论，或已被隐藏）{RESET}")
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        self.user_space_selected = max(0, min(self.user_space_selected, len(items) - 1))
        header_rows = len(lines)
        rows_per_item = 1 if self.user_space_tab == "posts" else 2
        avail_rows = max(1, h - header_rows - 1)
        max_vis_items = max(1, avail_rows // rows_per_item)

        if self.user_space_selected < self.user_space_scroll:
            self.user_space_scroll = self.user_space_selected
        elif self.user_space_selected >= self.user_space_scroll + max_vis_items:
            self.user_space_scroll = self.user_space_selected - max_vis_items + 1

        vis_items = items[self.user_space_scroll : self.user_space_scroll + max_vis_items]
        base_num = (self.user_space_page - 1) * 15

        if self.user_space_tab == "posts":
            for off, disc in enumerate(vis_items):
                real_idx = self.user_space_scroll + off
                screen_row = 4 + len(lines)
                self._hit_regions.append((screen_row, 1, w, "user_space_item", real_idx))
                is_sel = real_idx == self.user_space_selected
                num_s = f"{base_num + real_idx + 1:>3}."
                rank_badge = f" [Lv.{disc.rank}]" if 1 <= disc.rank <= 6 else (" [私有]" if disc.rank == 255 else "")
                pid_s = f"#{disc.post_id}"
                title_w = max(16, w - 20 - display_width(rank_badge))
                title_disp = truncate_display(disc.title, title_w)
                if is_sel and t.sel_uses_reverse:
                    row_plain = f"▸ {num_s} {pad_display(title_disp, title_w)}{rank_badge}  {pid_s}"
                    lines.append(f"{REVERSE}{BOLD}{pad_display(row_plain, w)}{RESET}")
                else:
                    bg = t.sel_bg if is_sel else ""
                    ptr = f"{t.accent}{BOLD}▸{RESET}{bg}" if is_sel else f" {bg}"
                    rk_ansi = f"{t.yellow}{rank_badge}{RESET}{bg}" if rank_badge else ""
                    lines.append(
                        f"{bg}{ptr} {t.muted}{num_s}{RESET}{bg} "
                        f"{BOLD if is_sel else ''}{t.text}{pad_display(title_disp, title_w)}{RESET}{bg}"
                        f"{rk_ansi}  {t.muted}{pid_s}{RESET}"
                    )
        else:
            for off, cmt in enumerate(vis_items):
                real_idx = self.user_space_scroll + off
                screen_row1 = 4 + len(lines)
                self._hit_regions.append((screen_row1, 1, w, "user_space_item", real_idx))
                self._hit_regions.append((screen_row1 + 1, 1, w, "user_space_item", real_idx))
                is_sel = real_idx == self.user_space_selected
                num_s = f"{base_num + real_idx + 1:>3}."
                fl_s = f"#{cmt.floor_id}" if cmt.floor_id > 0 else "#0"
                title_disp = truncate_display(cmt.title, max(16, w - 24))
                snip = truncate_display(cmt.text or "（无文字预览）", max(16, w - 10))
                if is_sel and t.sel_uses_reverse:
                    r1 = f"▸ {num_s} [{fl_s}] {title_disp} (#{cmt.post_id})"
                    r2 = f"       ↳ {snip}"
                    lines.append(f"{REVERSE}{BOLD}{pad_display(r1, w)}{RESET}")
                    lines.append(f"{REVERSE}{pad_display(r2, w)}{RESET}")
                else:
                    bg = t.sel_bg if is_sel else ""
                    ptr = f"{t.accent}{BOLD}▸{RESET}{bg}" if is_sel else f" {bg}"
                    lines.append(
                        f"{bg}{ptr} {t.muted}{num_s}{RESET}{bg} "
                        f"{t.magenta}{BOLD}{fl_s}{RESET}{bg} "
                        f"{BOLD if is_sel else ''}{t.text}{title_disp}{RESET}{bg} "
                        f"{t.muted}(#{cmt.post_id}){RESET}"
                    )
                    lines.append(f"{bg}       {t.muted}↳ {snip}{RESET}")

        while len(lines) < h - 1:
            lines.append("")
        lines.append(
            f"  {t.muted}↑↓ 选中 · Enter/双击 打开帖子 · ←→ 切发帖/评论 · PgUp/PgDn 翻页 · Esc 返回{RESET}"
        )
        return lines[:h]

    def _render_notifications_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        slug, tab_label = NOTIFY_TABS[self.notify_tab_idx]
        items = self._active_notify_items()
        lines: list[str] = []

        st_w = 4
        who_w = 14
        time_w = 9
        if slug in ("at_me", "reply"):
            floor_w = 6
            body_w = max(16, w - (2 + st_w + 2 + who_w + 2 + floor_w + 2 + time_w + 3))
            hdr = (
                f"  {pad_display('状态', st_w)}  {pad_display('用户', who_w)}  "
                f"{pad_display('帖子标题', body_w)}  {pad_display('楼层', floor_w, 'right')}  "
                f"{pad_display('时间', time_w, 'right')}"
            )
        else:
            floor_w = 0
            body_w = max(16, w - (2 + st_w + 2 + who_w + 2 + time_w + 3))
            hdr = (
                f"  {pad_display('状态', st_w)}  {pad_display('会话对象', who_w)}  "
                f"{pad_display('最新消息', body_w)}  {pad_display('时间', time_w, 'right')}"
            )
        lines.append(f"{t.muted}{BOLD}{hdr}{RESET}")
        lines.append(f"{t.divider}{'─' * w}{RESET}")

        rows_for_items = max(1, h - 4)
        if not items:
            msg = f"正在加载「{tab_label}」..." if self.busy_count > 0 else f"（暂无「{tab_label}」通知，可按 ←/→ 切换其他分类或 Ctrl+R 刷新）"
            lines.append(f"  {t.muted}{truncate_display(msg, w - 4)}{RESET}")
            while len(lines) < h:
                lines.append("")
            return lines[:h]

        self._clamp_notify_selection()
        if self.notify_selected_idx < self.notify_scroll:
            self.notify_scroll = self.notify_selected_idx
        elif self.notify_selected_idx >= self.notify_scroll + rows_for_items:
            self.notify_scroll = self.notify_selected_idx - rows_for_items + 1

        visible = items[self.notify_scroll : self.notify_scroll + rows_for_items]
        for offset, obj in enumerate(visible):
            real_idx = self.notify_scroll + offset
            screen_row = 6 + offset
            self._hit_regions.append((screen_row, 1, w, "notify_item", real_idx))
            is_sel = real_idx == self.notify_selected_idx

            if slug in ("at_me", "reply"):
                it: NotificationItem = obj
                unread = not it.viewed
                st_plain = "●新" if unread else "○读"
                who_plain = it.commenter_name
                body_plain = it.title
                fl_plain = f"#{it.floor_id}" if it.floor_id else "-"
                rel_t = format_relative_time(it.created_ts) or it.time_local[:10]
            else:
                conv: MessageConversation = obj
                unread = not conv.viewed
                st_plain = "●新" if unread else "○读"
                who_plain = conv.peer_name
                prefix = "[我] " if conv.last_from_me else ""
                body_plain = prefix + (conv.latest_preview or "（空消息）")
                fl_plain = ""
                rel_t = format_relative_time(conv.latest_ts) or conv.time_local[:10]

            if is_sel and t.sel_uses_reverse:
                if slug in ("at_me", "reply"):
                    row_plain = (
                        f"▸ {pad_display(st_plain, st_w)}  {pad_display(who_plain, who_w)}  "
                        f"{pad_display(body_plain, body_w)}  {pad_display(fl_plain, floor_w, 'right')}  "
                        f"{pad_display(rel_t, time_w, 'right')}"
                    )
                else:
                    row_plain = (
                        f"▸ {pad_display(st_plain, st_w)}  {pad_display(who_plain, who_w)}  "
                        f"{pad_display(body_plain, body_w)}  {pad_display(rel_t, time_w, 'right')}"
                    )
                lines.append(f"{t.sel_bg}{BOLD}{row_plain}{RESET}")
            else:
                bg = t.sel_bg if is_sel else ""
                ptr = f"{t.accent}{BOLD}▸{RESET}{bg}" if is_sel else " "
                st_col = f"{t.yellow}{BOLD}" if unread else t.muted
                who_col = t.yellow if (slug == "message" and getattr(obj, "peer_id", 0) == 5230) else t.green
                body_style = f"{BOLD}{t.text}" if (is_sel or unread) else t.text
                if slug in ("at_me", "reply"):
                    row = (
                        f"{bg}{ptr} "
                        f"{st_col}{pad_display(st_plain, st_w)}{RESET}{bg}  "
                        f"{who_col}{pad_display(who_plain, who_w)}{RESET}{bg}  "
                        f"{body_style}{pad_display(body_plain, body_w)}{RESET}{bg}  "
                        f"{t.magenta}{pad_display(fl_plain, floor_w, 'right')}{RESET}{bg}  "
                        f"{t.muted}{pad_display(rel_t, time_w, 'right')}{RESET}"
                    )
                else:
                    row = (
                        f"{bg}{ptr} "
                        f"{st_col}{pad_display(st_plain, st_w)}{RESET}{bg}  "
                        f"{who_col}{pad_display(who_plain, who_w)}{RESET}{bg}  "
                        f"{body_style}{pad_display(body_plain, body_w)}{RESET}{bg}  "
                        f"{t.muted}{pad_display(rel_t, time_w, 'right')}{RESET}"
                    )
                lines.append(row)

        while len(lines) < h - 2:
            lines.append("")

        # Selected notification preview bar
        lines.append(f"{t.divider}{'─' * w}{RESET}")
        sel = items[self.notify_selected_idx]
        if slug in ("at_me", "reply"):
            verb = "@了你" if slug == "at_me" else "回复了你的主题"
            info_txt = f"{sel.commenter_name} {verb} · {sel.time_local} · {sel.link(self.cfg.base_url)}"
            tag = f"#{sel.post_id}"
        else:
            info_txt = f"UID:{sel.peer_id} · {sel.time_local} · {sel.latest_preview}"
            tag = sel.peer_name
        lines.append(
            f"  {t.accent}{truncate_display(tag, 12)}{RESET} "
            f"{t.muted}{truncate_display(info_txt, max(10, w - 18))}{RESET}"
        )
        return lines[:h]

    def _build_thread_lines(self, width: int) -> None:
        if self.current_thread is None:
            self.thread_rendered_lines = []
            self.thread_render_width = width
            return

        t = self.theme
        md_palette = theme_to_markdown_palette(t)
        th = self.current_thread
        my_uid = self.login_status.user.member_id if self.login_status.user else None
        body_w = max(24, width - 6)
        thin = f"  {t.divider}{'─' * max(10, width - 4)}{RESET}"
        lines: list[str] = []

        if not th.messages:
            lines.append(f"  {t.muted}（暂无对话消息）{RESET}")
        else:
            for idx, msg in enumerate(th.messages):
                if idx > 0:
                    lines.append(thin)
                is_me = my_uid is not None and msg.sender_id == my_uid
                who_s = f"{t.accent}{BOLD}我{RESET}" if is_me else f"{t.green}{BOLD}{th.peer_name}{RESET}"
                unread_s = f" {t.yellow}{BOLD}[未读]{RESET}" if (not msg.viewed and not is_me) else ""
                time_s = f"  {t.muted}{msg.time_local or msg.created_at}{RESET}"
                lines.append(f"  {who_s}{unread_s}{time_s}")
                if msg.is_markdown and msg.content:
                    for rl in render_markdown_lines(
                        msg.content,
                        width,
                        palette=md_palette,
                        indent="    ",
                        base_url=self.cfg.base_url,
                    ):
                        lines.append(rl.text)
                else:
                    for wrapped in _wrap_text_cjk(msg.content or "（空消息）", body_w):
                        lines.append(f"    {t.text}{wrapped}{RESET}" if t.text else f"    {wrapped}")
                lines.append("")

        self.thread_rendered_lines = lines
        self.thread_render_width = width

    def _render_message_thread_view(self, w: int, h: int) -> list[str]:
        if self.thread_render_width != w:
            self._build_thread_lines(w)
        total = len(self.thread_rendered_lines)
        max_sc = max(0, total - h)
        self.thread_scroll = max(0, min(self.thread_scroll, max_sc))
        chunk = self.thread_rendered_lines[self.thread_scroll : self.thread_scroll + h]
        while len(chunk) < h:
            chunk.append("")
        return chunk[:h]

    def _render_compose_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        cat_slug, cat_label = POSTABLE_CATEGORIES[self.compose_cat_idx]
        rank_val, rank_label = POST_RANK_OPTIONS[self.compose_rank_idx]
        thin = f"  {t.divider}{'─' * max(10, w - 4)}{RESET}"
        lines: list[str] = []

        if self.compose_mode == "edit_comment":
            lines.append(
                f"  {t.accent}{BOLD}编辑对象:{RESET} {t.yellow}{BOLD}帖子 #{self.compose_edit_post_id} · {self.compose_edit_floor} 评论{RESET}"
                f"   {t.muted}(commentId: {self.compose_edit_comment_id}){RESET}"
            )
        elif self.compose_mode == "edit_post":
            priv_note = (
                f"  {t.yellow}{BOLD}⚠ 公开帖改为私有将扣除 10 鸡腿{RESET}"
                if (rank_val == 255 and self.compose_orig_rank != 255)
                else ""
            )
            lines.append(
                f"  {t.accent}{BOLD}编辑帖子:{RESET} {t.yellow}{BOLD}#{self.compose_edit_post_id} [{cat_label}]{RESET}   "
                f"{t.accent}{BOLD}可见权限:{RESET} {t.green}{rank_label}{RESET}"
                f"{f' (Lv.{rank_val}+)' if 1 <= rank_val <= 6 else ''}{priv_note}"
            )
        else:
            fee_note = f"  {t.yellow}{BOLD}⚠ 内版发帖将扣除 5 鸡腿{RESET}" if cat_slug == "inside" else ""
            lines.append(
                f"  {t.accent}{BOLD}板块:{RESET} {t.yellow}{BOLD}[{cat_label} ({cat_slug})]{RESET}   "
                f"{t.accent}{BOLD}可见权限:{RESET} {t.green}{rank_label}{RESET}"
                f"{f' (Lv.{rank_val}+)' if 1 <= rank_val <= 6 else ''}{fee_note}"
            )

        # Clickable action bar (row 4 + 1 = 5)
        btn_row = 4 + len(lines)
        ed_btn = "[打开 $EDITOR 编辑]" if self.compose_mode != "new" else "[打开 $EDITOR 写长文]"
        clr_btn = "[清空正文]" if self.compose_mode != "new" else "[清空草稿]"
        if self.compose_mode == "edit_comment":
            pub_btn = "[保存修改 (/send)]"
        elif self.compose_mode == "edit_post":
            pub_btn = "[确认扣10鸡腿保存]" if self.compose_confirm_private else "[保存修改 (/send)]"
        else:
            pub_btn = "[确认扣5鸡腿发布]" if self.compose_confirm_inside else "[立即发布 (/send)]"
        lines.append(f"  {t.accent}{BOLD}{ed_btn}{RESET}   {t.muted}{clr_btn}{RESET}   {t.green}{BOLD}{pub_btn}{RESET}")
        c1 = 3
        e_w = display_width(ed_btn)
        c2 = c1 + e_w + 3
        cl_w = display_width(clr_btn)
        c3 = c2 + cl_w + 3
        p_w = display_width(pub_btn)
        if btn_row < 4 + h:
            self._hit_regions.append((btn_row, c1, c1 + e_w - 1, "compose_editor", None))
            self._hit_regions.append((btn_row, c2, c2 + cl_w - 1, "compose_clear", None))
            self._hit_regions.append((btn_row, c3, c3 + p_w - 1, "compose_publish", None))

        lines.append(thin)

        # Title section (only for new post or edit post)
        if self.compose_mode != "edit_comment":
            title_row = 4 + len(lines)
            t_ptr = f"{t.accent}{BOLD}▸{RESET}" if self.compose_focus == "title" else " "
            t_disp = (
                f"{BOLD}{t.text}{truncate_display(self.compose_title, max(12, w - 16))}{RESET}"
                if self.compose_title
                else f"{t.muted}（未填写，请在下方输入标题后按 Enter）{RESET}"
            )
            lines.append(f"{t_ptr} {t.yellow}{BOLD}标题:{RESET} {t_disp}")
            if title_row < 4 + h:
                self._hit_regions.append((title_row, 1, w, "compose_focus_title", None))
            lines.append(thin)

        # Body header (clickable)
        body_hdr_row = 4 + len(lines)
        b_ptr = f"{t.accent}{BOLD}▸{RESET}" if self.compose_focus == "body" else " "
        char_cnt = sum(len(x) for x in self.compose_body_lines)
        lines.append(
            f"{b_ptr} {t.accent}{BOLD}正文 (Markdown):{RESET} "
            f"{t.muted}共 {len(self.compose_body_lines)} 行 · {char_cnt} 字  "
            f"（每按 Enter 追加一行 · 支持多行粘贴 · /editor 调用外部编辑器 · /undo 撤销）{RESET}"
        )
        if body_hdr_row < 4 + h:
            self._hit_regions.append((body_hdr_row, 1, w, "compose_focus_body", None))

        # Body content viewport
        body_slots = max(1, h - len(lines) - 1)
        wrapped_body: list[str] = []
        body_w = max(20, w - 10)
        if not self.compose_body_lines:
            wrapped_body.append(f"    {t.muted}（正文为空，输入内容后按 Enter 追加，或点击 [打开 $EDITOR 写长文]）{RESET}")
        else:
            for idx, raw_l in enumerate(self.compose_body_lines, start=1):
                num_s = f"{idx:>3} │ "
                chunks = _wrap_text_cjk(raw_l, body_w) if raw_l else [""]
                for ci, ch_txt in enumerate(chunks):
                    prefix = f"  {t.muted}{num_s}{RESET}" if ci == 0 else f"  {t.muted}    │ {RESET}"
                    wrapped_body.append(f"{prefix}{t.text}{ch_txt}{RESET}" if t.text else f"{prefix}{ch_txt}")

        max_sc = max(0, len(wrapped_body) - body_slots)
        self.compose_scroll = max(0, min(self.compose_scroll, max_sc))
        vis_body = wrapped_body[self.compose_scroll : self.compose_scroll + body_slots]
        for ln in vis_body:
            row_n = 4 + len(lines)
            if row_n < 4 + h:
                self._hit_regions.append((row_n, 1, w, "compose_focus_body", None))
            lines.append(ln)

        while len(lines) < h - 1:
            lines.append("")
        lines.append(
            f"  {t.muted}命令: /send 发布 · /editor 外部编辑器 · /title 改标题 · /rank 切权限 · /undo 删末行 · /clear 清空{RESET}"
        )
        return lines[:h]

    def _render_login_view(self, w: int, h: int) -> list[str]:
        t = self.theme
        lines = [
            f"  {t.accent}{BOLD}导入 NodeSeek 登录凭证（用于每日签到、发表评论与同步账号状态）{RESET}",
            f"  {t.divider}{'─' * max(10, w - 4)}{RESET}",
            f"  {BOLD}方式一（推荐，自动提取 Cookie + User-Agent）：{RESET}",
            f"    1. 在浏览器打开 {t.blue}https://www.nodeseek.com{RESET} 并登录",
            f"    2. 按 {t.yellow}F12 -> Network{RESET}，刷新页面后右键任意 nodeseek.com 请求",
            f"    3. 选择 {t.green}Copy -> Copy as cURL (bash){RESET}",
            f"    4. 直接在下方输入框 {t.yellow}粘贴（支持多行粘贴）后按 Enter{RESET} 保存",
            "",
            f"  {BOLD}方式二（直接粘贴 Cookie）：{RESET}",
            f"    直接粘贴类似 {t.muted}session=...; cf_clearance=...{RESET} 到下方输入框后按 Enter",
            "",
            f"  {t.muted}当前配置 Cookie: {mask_cookie(self.cfg.effective_cookie())}{RESET}",
            f"  {t.muted}按 Esc 取消并返回{RESET}",
        ]
        while len(lines) < h:
            lines.append("")
        return lines[:h]

    def _render_popup(self, w: int, cmds: list[SlashCommand], start_row: int = 0) -> list[str]:
        if not cmds:
            return []
        t = self.theme
        max_show = min(len(cmds), 7)
        self.cmd_popup_idx = max(0, min(self.cmd_popup_idx, len(cmds) - 1))
        start = 0
        if self.cmd_popup_idx >= max_show:
            start = self.cmd_popup_idx - max_show + 1
        visible = cmds[start : start + max_show]

        inner_w = max(20, w - 4)
        title = " 命令补全 (↑↓/点击选择 · Tab 补全 · Enter 执行) "
        dashes = max(1, inner_w - display_width(title) - 1)
        out = [f" {t.blue}┌─{title}{'─' * dashes}┐{RESET}"]
        for offset, cmd in enumerate(visible):
            real_i = start + offset
            is_sel = real_i == self.cmd_popup_idx
            if start_row > 0:
                self._hit_regions.append((start_row + 1 + offset, 2, w - 1, "popup_cmd", cmd))
            ptr = "▸ " if is_sel else "  "
            usage_col = pad_display(cmd.usage, 26)
            desc_col = pad_display(cmd.desc, max(10, inner_w - 30))
            if is_sel:
                out.append(
                    f" {t.blue}│{RESET}{t.popup_sel}{ptr}{BOLD}{usage_col}  {desc_col}{RESET}{t.blue}│{RESET}"
                )
            else:
                bg = t.popup_bg
                out.append(
                    f" {t.blue}│{RESET}{bg}{ptr}{t.yellow}{usage_col}{RESET}{bg}  {t.text}{desc_col}{RESET}{t.blue}│{RESET}"
                )
        out.append(f" {t.blue}└{'─' * inner_w}┘{RESET}")
        return out

    def _render_status_line(self, w: int) -> str:
        t = self.theme
        if self.busy_count > 0:
            spin = SPINNER_FRAMES[self._spinner_tick % len(SPINNER_FRAMES)]
            txt = truncate_display(f" {spin} {self.busy_label}", w)
            return f"{t.accent}{txt}{RESET}"

        icon_map = {
            "ok": (t.green, "✓"),
            "warn": (t.yellow, "▲"),
            "err": (t.red, "✗"),
            "info": (t.muted, "•"),
        }
        color, icon = icon_map.get(self.status_level, (t.muted, "•"))
        extra_right = ""
        if self.view == "post" and self.current_post is not None and self.post_rendered_lines:
            vh = self._viewport_height()
            max_sc = max(1, len(self.post_rendered_lines) - vh)
            pct = 100 if len(self.post_rendered_lines) <= vh else int(min(100, (self.post_scroll / max_sc) * 100))
            op_prefix = ""
            if self.post_only_op:
                op_cnt = sum(1 for fl in self.current_post.floors if fl.is_op)
                op_prefix = f"只看楼主({op_cnt}/{len(self.current_post.floors)})  "
            extra_right = f"{op_prefix}滚动 {pct}%  第 {self.current_post.page}/{self.current_post.total_pages} 页"
        elif self.view == "help" and self._help_total_lines > 0:
            vh = self._viewport_height()
            total = self._help_total_lines
            if total <= vh:
                extra_right = f"共 {total} 行 (全部)"
            else:
                max_sc = max(1, total - vh)
                pct = int(min(100, (self.help_scroll / max_sc) * 100))
                start_ln = self.help_scroll + 1
                end_ln = min(total, self.help_scroll + vh)
                arrow = "↓" if self.help_scroll == 0 else ("↑" if self.help_scroll >= max_sc else "↑↓")
                extra_right = f"滚动 {pct}%  第 {start_ln}-{end_ln}/{total} 行 {arrow}"

        right_w = display_width(extra_right)
        left_avail = max(12, w - right_w - 4)
        left_txt = truncate_display(f" {icon} {self.status_msg}", left_avail)
        pad = max(1, w - display_width(left_txt) - right_w - 1)
        return f"{color}{left_txt}{RESET}{' ' * pad}{t.muted}{extra_right}{RESET}"

    def _render_input_box(self, w: int) -> tuple[list[str], int]:
        t = self.theme
        inner_w = max(16, w - 2)
        if self.view == "login":
            title = " 粘贴 Cookie 或 Copy as cURL 后回车保存 "
            right_tag = " [Esc 取消] "
            placeholder = "直接粘贴 Cookie 或 cURL 命令..."
        elif self.view == "autocheckin":
            title = " 后台自动签到管理（按 Space 一键开关） "
            right_tag = " [Space 开关 · Tab 切模式 · Esc 返回] "
            placeholder = "按 Space 一键开关，或输入 /autocheckin on|off|00:00|delay 30..."
        elif self.view == "compose":
            if self.compose_focus == "title":
                title = " 发帖：输入帖子标题后按 Enter "
                right_tag = " [←→ 切板块 · Tab 切正文] "
                placeholder = "输入帖子标题（或 /editor 打开编辑器、/rank 切权限）..."
            else:
                title = " 发帖：输入正文（Enter 追加行 · /send 发布） "
                right_tag = " [Tab 改标题 · /editor 长文] "
                placeholder = "输入 Markdown 正文行，支持多行粘贴；写完后输入 /send 发布..."
        elif self.view == "notifications":
            bell_s = "开" if self.cfg.effective_notify_bell() else "关"
            title = f" 通知中心（响铃提醒:{bell_s} · /notify bell 切换） "
            right_tag = " [←→ 切分类 · Enter 打开 · a 本页已读] "
            placeholder = "Enter 打开帖子/私信 · r 标单条已读 · a 本页已读 · /notify read all"
        elif self.view == "message_thread":
            if self.current_thread is not None and self.current_thread.peer_id == 5230:
                title = " 系统通知（只读会话） "
                right_tag = " [↑↓ 滚动 · Esc 返回通知中心] "
                placeholder = "系统通知不支持回复，输入 / 命令或按 Esc 返回..."
            else:
                title = " 输入私信内容直接回车发送，或输入 / 命令 "
                right_tag = " [↑↓ 滚动 · Esc 返回通知中心] "
                placeholder = "输入要发送的私信内容..."
        elif self.view == "image_viewer":
            title = " 原生高清图片预览 "
            right_tag = " [←→ 切图 · Esc/Enter 返回] "
            placeholder = "按 ←/→ 切换图片，输入 /img kitty|iterm2|sixel 切换协议，按 Esc 返回帖子..."
        elif self.view == "help":
            title = " 帮助说明（↑↓/滚轮/PgUp/PgDn/Space 滚动） "
            right_tag = " [↑↓ 滚动 · Esc/Enter 返回] "
            placeholder = "按 ↑↓ / 滚轮 / PgUp / PgDn 滑动查看全部命令，或直接输入 / 命令..."
        elif self.view == "post":
            has_imgs = self.current_post is not None and bool(self.current_post.all_images())
            title = " 输入评论直接回车发送，或输入 / 命令 "
            right_tag = " [Tab 选楼层 · i 看图 · ←→ 翻页] " if has_imgs else " [Tab 选楼层 · ←→ 翻页] "
            placeholder = (
                "说点什么...（或输入 /op /f 88 /last /img /back）"
                if has_imgs
                else "说点什么...（或输入 /op /f 88 /last /page /back）"
            )
        else:
            title = " 输入 / 命令，或直接输入关键词搜索 "
            right_tag = " [↑↓ 选帖 · ←→ 切分类] "
            placeholder = "输入 / 查看命令菜单，或按 Enter 打开当前选中帖子..."

        dash_len = max(1, inner_w - display_width(title) - display_width(right_tag) - 1)
        border_color = t.yellow if self.view == "login" else t.accent
        top = (
            f"{border_color}╭─{BOLD}{title}{RESET}{border_color}{'─' * dash_len}"
            f"{t.muted}{right_tag}{border_color}╮{RESET}"
        )

        # Compute visible slice of input text with cursor
        prompt_str = " › "
        prompt_w = display_width(prompt_str)
        text_box_w = max(8, inner_w - prompt_w - 1)

        if not self.input_text:
            shown = f"{t.muted}{pad_display(placeholder, text_box_w)}{RESET}"
            cursor_col = 1 + prompt_w + 1  # border(1) + prompt_w + 1-indexed
        else:
            # Horizontal scroll so cursor stays visible inside text_box_w
            prefix = self.input_text[: self.cursor_pos]
            prefix_w = display_width(prefix)
            start_idx = 0
            if prefix_w > text_box_w - 1:
                acc = 0
                start_idx = self.cursor_pos
                while start_idx > 0:
                    cw = char_width(self.input_text[start_idx - 1])
                    if acc + cw > text_box_w - 2:
                        break
                    acc += cw
                    start_idx -= 1

            vis_chars: list[str] = []
            vis_w = 0
            for ch in self.input_text[start_idx:]:
                cw = char_width(ch)
                if vis_w + cw > text_box_w:
                    break
                vis_chars.append(ch)
                vis_w += cw
            vis_text = "".join(vis_chars)
            pad_right = max(0, text_box_w - vis_w)
            vis_prefix_w = display_width(self.input_text[start_idx : self.cursor_pos])
            text_color = t.yellow if self.input_text.startswith("/") else t.text
            shown = f"{text_color}{vis_text}{RESET}{' ' * pad_right}" if text_color else f"{vis_text}{' ' * pad_right}"
            cursor_col = 1 + prompt_w + vis_prefix_w + 1

        mid = f"{border_color}│{RESET}{t.accent}{BOLD}{prompt_str}{RESET}{shown} {border_color}│{RESET}"
        bot = f"{border_color}╰{'─' * inner_w}╯{RESET}"
        return [top, mid, bot], cursor_col

    def _render_footer(self, w: int) -> str:
        t = self.theme
        if self.view == "image_viewer":
            hint = " ←→/滚轮 切换图片  /img kitty|iterm2|sixel|auto|off 切协议  Esc/q/Enter/右键 返回帖子"
        elif self.view == "post":
            hint = " 点击图片/按i 预览  点击楼层/Tab @回复  ↑↓/滚轮 滚动  ←→ 翻页  Enter 发评论  Esc 返回"
        elif self.view == "compose":
            hint = " ←→/点击 选板块  Tab 切标题↔正文  Enter 确认/追加行  /editor 外部编辑器  /send 或点击 [立即发布]  Esc 返回"
        elif self.view == "notifications":
            hint = " 单击选中·双击/Enter 打开  ←→ 切分类(@我/回复/私信)  r 标当前已读  a 本页已读  Ctrl+R 刷新  Esc 返回"
        elif self.view == "user_space":
            hint = " ↑↓/滚轮 选条目  Enter/双击 打开帖子  ←→ 切换发帖↔评论  PgUp/PgDn 翻页  点击 [私信TA] 发私信  Esc 返回"
        elif self.view == "message_thread":
            hint = " ↑↓/滚轮 滚动对话  输入文字回车发送私信  Ctrl+R 刷新  右键/Esc 返回通知中心"
        elif self.view == "status":
            hint = " ↑↓/滚轮 滚动明细  /checkin 签到  /autocheckin 自动签到  Ctrl+R 刷新  右键/Esc 返回"
        elif self.view == "autocheckin":
            hint = " Space/点击 开关自动签到  Tab/点击 切换随机↔固定  Ctrl+R 刷新  右键/Esc 返回上一页"
        elif self.view == "login":
            hint = " 直接粘贴 Cookie 或 Copy as cURL  Enter 保存并验证  右键/Esc 取消"
        elif self.view == "help":
            hint = " ↑↓/滚轮 滚动  PgUp/PgDn/Space 翻页  Home/End 顶/底部  / 命令菜单  Enter/右键/Esc 返回"
        else:
            hint = " 单击选帖·双击打开  点击板块/排序/‹›翻页  / 命令菜单  /mouse 开关鼠标  Ctrl+C 退出"
        return f"{t.muted}{truncate_display(hint, w)}{RESET}"

    def _render_frame(self) -> None:
        with self._lock:
            self.cols, self.rows = self._get_size()
            w, h = self.cols, self.rows
            self._hit_regions = []
            self._frame_graphics = []

            popup_cmds = self._popup_commands()
            popup_h = (min(len(popup_cmds), 7) + 2) if popup_cmds else 0
            vh = max(4, h - 8 - popup_h)

            header_lines = self._render_header(w)
            if self.view == "image_viewer":
                body_lines = self._render_image_viewer_view(w, vh)
                if self.image_viewer_payload and not self.image_viewer_error and not popup_cmds:
                    cur_im = self.image_viewer_list[min(self.image_viewer_idx, len(self.image_viewer_list) - 1)]
                    self._frame_graphics.append(
                        (5, 3, f"viewer:{cur_im.url}:{self.image_viewer_payload_key}", self.image_viewer_payload)
                    )
            elif self.view == "post":
                body_lines = self._render_post_view(w, vh)
            elif self.view == "notifications":
                body_lines = self._render_notifications_view(w, vh)
            elif self.view == "user_space":
                body_lines = self._render_user_space_view(w, vh)
            elif self.view == "message_thread":
                body_lines = self._render_message_thread_view(w, vh)
            elif self.view == "compose":
                body_lines = self._render_compose_view(w, vh)
            elif self.view == "help":
                body_lines = self._render_help_view(w, vh)
            elif self.view == "history":
                body_lines = self._render_history_view(w, vh)
            elif self.view == "status":
                body_lines = self._render_status_view(w, vh)
            elif self.view == "autocheckin":
                body_lines = self._render_autocheckin_view(w, vh)
            elif self.view == "login":
                body_lines = self._render_login_view(w, vh)
            else:
                body_lines = self._render_list_view(w, vh)

            if popup_cmds:
                # Hide overlapping graphics while slash command popup is open
                self._frame_graphics = []

            popup_start_row = len(header_lines) + len(body_lines) + 1  # 1-indexed
            popup_lines = self._render_popup(w, popup_cmds, start_row=popup_start_row)

            status_line = self._render_status_line(w)
            input_lines, cursor_col = self._render_input_box(w)
            footer_line = self._render_footer(w)

            all_lines = header_lines + body_lines + popup_lines + [status_line] + input_lines + [footer_line]
            all_lines = all_lines[:h]
            input_row = len(header_lines) + len(body_lines) + len(popup_lines) + 1 + 2  # 1-indexed middle of input box
            input_row = min(h, max(1, input_row))

            gfx_keys = tuple((r, c, k) for r, c, k, _ in self._frame_graphics)
            body_sig = (
                self.view,
                w,
                h,
                popup_h,
                self.post_scroll if self.view == "post" else 0,
                self.selected_floor_idx if self.view == "post" else -1,
                id(self.current_post) if self.view == "post" else 0,
                len(self.post_rendered_lines) if self.view == "post" else 0,
                self.theme.name,
                gfx_keys,
            )

            # Fast partial update: when only typing in the input box / status spinner while images are displayed,
            # redraw ONLY status + input + footer so inline iTerm2/Kitty/Sixel images never flicker or retransmit!
            can_keep_graphics = (
                self.view in ("post", "image_viewer")
                and bool(self._frame_graphics)
                and not self._clear_graphics_next_frame
                and body_sig == self._last_body_signature
            )

            if can_keep_graphics:
                bottom_start_idx = len(header_lines) + len(body_lines) + len(popup_lines)
                bottom_lines = all_lines[bottom_start_idx:]
                buf: list[str] = ["\x1b[?2026h", "\x1b[?25l", "\x1b[?7l"]
                for off, line in enumerate(bottom_lines):
                    row_1 = bottom_start_idx + 1 + off
                    safe_line = line.replace("\r", "").replace("\n", "")
                    buf.append(f"\x1b[{row_1};1H")
                    buf.append(safe_line)
                    buf.append("\x1b[K")
                buf.append("\x1b[?7h")
                buf.append(f"\x1b[{input_row};{cursor_col}H")
                buf.append("\x1b[?25h")
                buf.append("\x1b[?2026l")
                sys.stdout.write("".join(buf))
                sys.stdout.flush()
                self._dirty = False
                return

            buf = [
                "\x1b[?2026h",  # Begin synchronized update for text chrome
                "\x1b[?25l",    # Hide cursor during draw
                "\x1b[?7l",     # Disable auto-wrap so no line can ever scroll row 1 off screen
            ]
            if self._clear_graphics_next_frame or self._had_graphics_last_frame:
                if self._effective_image_protocol() == "kitty":
                    buf.append(clear_kitty_images())
                if self._clear_graphics_next_frame:
                    buf.append("\x1b[2J")
                self._clear_graphics_next_frame = False
            for i, line in enumerate(all_lines):
                safe_line = line.replace("\r", "").replace("\n", "")
                buf.append(f"\x1b[{i + 1};1H")
                buf.append(safe_line)
                buf.append("\x1b[K")  # Clear to end of line
            if len(all_lines) < h:
                buf.append(f"\x1b[{len(all_lines) + 1};1H\x1b[J")
            buf.append("\x1b[?7h")      # Restore auto-wrap
            buf.append("\x1b[?2026l")   # End synchronized update BEFORE emitting native graphics (required by iTerm2!)

            # Emit native terminal images outside DECSET 2026 so iTerm2/Kitty/Sixel render cleanly
            for g_row, g_col, _, g_payload in self._frame_graphics:
                buf.append(f"\x1b[{g_row};{g_col}H")
                buf.append(g_payload)

            buf.append(f"\x1b[{input_row};{cursor_col}H")
            buf.append("\x1b[?25h")     # Show cursor inside input box

            sys.stdout.write("".join(buf))
            sys.stdout.flush()
            self._last_body_signature = body_sig
            self._had_graphics_last_frame = bool(self._frame_graphics)
            self._dirty = False
            pending_prefetch = self._pending_inline_prefetch
            self._pending_inline_prefetch = None
            pending_viewer_reload = self._pending_viewer_reload
            self._pending_viewer_reload = False

        if pending_prefetch is not None:
            self._prefetch_post_inline_images(pending_prefetch)
        if pending_viewer_reload:
            self._load_viewer_image_async()

    # ── Lifecycle ────────────────────────────────────────────────

    def run(self) -> int:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print("错误: 交互界面需要在终端（TTY）中运行。请改用 `nodeseek list` / `nodeseek post` / `nodeseek checkin`。", file=sys.stderr)
            return 1

        fd = sys.stdin.fileno()
        old_term = termios.tcgetattr(fd)
        old_winch = signal.getsignal(signal.SIGWINCH)

        def on_resize(_signum: int, _frame: Any) -> None:
            with self._lock:
                self._dirty = True

        signal.signal(signal.SIGWINCH, on_resize)
        reader = KeyReader(fd)

        try:
            tty.setraw(fd)
            # Enter alternate screen, enable bracketed paste & SGR mouse wheel
            sys.stdout.write("\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1006h\x1b[2J\x1b[H")
            # Probe terminal background & graphics capabilities asynchronously via KeyReader (never blocks)
            if self.theme_mode == "auto" and self._detected_bg is None:
                sys.stdout.write("\x1b]11;?\x07")
            if self.image_protocol_mode == "auto" and detect_image_protocol("auto") == "none":
                sys.stdout.write(terminal_probe_sequences().decode("ascii"))
            sys.stdout.flush()

            self.load_list_async(page=1)
            self.check_update_async(silent=True)
            self._last_unread_poll = time.monotonic()
            self._render_frame()

            last_spin = time.monotonic()
            while self._running:
                events = reader.read_events(timeout=0.06)
                for kind, payload in events:
                    self._handle_event(kind, payload)

                now = time.monotonic()
                if self.busy_count > 0 and now - last_spin >= 0.1:
                    self._spinner_tick += 1
                    last_spin = now
                    self._dirty = True

                # Periodic background notification polling & terminal bell reminder
                poll_interval = self.cfg.effective_notify_interval()
                if (
                    poll_interval > 0
                    and self.cfg.effective_cookie()
                    and not self._unread_poll_inflight
                    and (now - self._last_unread_poll) >= poll_interval
                ):
                    self.poll_unread_async()

                ring_bell = False
                with self._lock:
                    if self._pending_bell:
                        ring_bell = True
                        self._pending_bell = False
                if ring_bell:
                    sys.stdout.write("\a")
                    sys.stdout.flush()

                if self._pending_editor_launch:
                    self._pending_editor_launch = False
                    self._run_compose_external_editor(fd, old_term)

                if self._dirty:
                    self._render_frame()
        finally:
            signal.signal(signal.SIGWINCH, old_winch)
            # Disable mouse, bracketed paste, restore auto-wrap, show cursor, leave alternate screen
            sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_term)

        return 0
