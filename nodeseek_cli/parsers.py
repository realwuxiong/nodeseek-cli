"""Parsers for NodeSeek RSS feeds and post HTML pages."""

from __future__ import annotations

import base64
import html
import json
import math
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

CATEGORY_LABELS: dict[str, str] = {
    "daily": "日常",
    "tech": "技术",
    "info": "情报",
    "review": "测评",
    "trade": "交易",
    "carpool": "拼车",
    "life": "生活",
    "dev": "开发",
    "photo-share": "贴图",
    "expose": "曝光",
    "promotion": "推广",
    "sandbox": "沙盒",
    "meaningless": "水贴",
    "inside": "内版",
}

POSTABLE_CATEGORIES: list[tuple[str, str]] = [
    ("daily", "日常"),
    ("tech", "技术"),
    ("info", "情报"),
    ("review", "测评"),
    ("trade", "交易"),
    ("carpool", "拼车"),
    ("life", "生活"),
    ("dev", "开发"),
    ("photo-share", "贴图"),
    ("expose", "曝光"),
    ("promotion", "推广"),
    ("sandbox", "沙盒"),
    ("inside", "内版"),
]

POST_RANK_OPTIONS: list[tuple[int, str]] = [
    (0, "公开"),
    (1, "Lv1+"),
    (2, "Lv2+"),
    (3, "Lv3+"),
    (4, "Lv4+"),
    (5, "Lv5+"),
    (6, "Lv6+"),
    (255, "私有"),
]

CATEGORY_ALIASES: dict[str, str] = {v: k for k, v in CATEGORY_LABELS.items()}
CATEGORY_ALIASES.update({k.lower(): k for k in CATEGORY_LABELS})
CATEGORY_ALIASES.update({"photo": "photo-share", "图": "photo-share", "水": "meaningless", "内板": "inside"})

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ANSI_ANY_ESC_RE = re.compile(
    r"\x1b(?:\[[0-9;]*m|\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_ANSI_SGR_RE = re.compile(r"(\x1b\[[0-9;]*m)")


def sanitize_ansi_sgr_line(line: str) -> str:
    """Keep only safe SGR color/style escapes and resolve backspace/CR in an ANSI report line."""
    def _keep_sgr(m: re.Match[str]) -> str:
        tok = m.group(0)
        return tok if tok.startswith("\x1b[") and tok.endswith("m") and _ANSI_SGR_RE.fullmatch(tok) else ""

    cleaned = _ANSI_ANY_ESC_RE.sub(_keep_sgr, line)
    parts = _ANSI_SGR_RE.split(cleaned)
    cur_sgr: list[str] = []
    cells: list[tuple[str, str]] = []
    pos = 0

    for idx, tok in enumerate(parts):
        if not tok:
            continue
        if idx % 2 == 1:
            if tok in ("\x1b[0m", "\x1b[m"):
                cur_sgr.clear()
            else:
                if tok.startswith("\x1b[0;"):
                    cur_sgr.clear()
                cur_sgr.append(tok)
            continue
        for ch in tok:
            if ch == "\x08":
                pos = max(0, pos - 1)
            elif ch == "\r":
                pos = 0
            elif ch == "\x1b":
                continue
            elif ch == "\t":
                style = "".join(cur_sgr)
                for _ in range(4):
                    if pos < len(cells):
                        cells[pos] = (style, " ")
                    else:
                        cells.append((style, " "))
                    pos += 1
            elif ord(ch) < 32:
                continue
            else:
                style = "".join(cur_sgr)
                if pos < len(cells):
                    cells[pos] = (style, ch)
                else:
                    cells.append((style, ch))
                pos += 1

    out: list[str] = []
    active = ""
    for style, ch in cells:
        if style != active:
            if active:
                out.append("\x1b[0m")
            if style:
                out.append(style)
            active = style
        out.append(ch)
    if active:
        out.append("\x1b[0m")
    return "".join(out)
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_POST_ID_RE = re.compile(r"/post-(\d+)(?:-(\d+))?")
_SPACE_RE = re.compile(r"/space/(\d+)")


SORT_LABELS: dict[str, str] = {
    "postTime": "最新发布",
    "replyTime": "最新更新",
}

SORT_SHORT_LABELS: dict[str, str] = {
    "postTime": "新帖子",
    "replyTime": "新评论",
}

SORT_ALIASES: dict[str, str] = {
    "posttime": "postTime",
    "post": "postTime",
    "new": "postTime",
    "latest": "postTime",
    "publish": "postTime",
    "published": "postTime",
    "新帖子": "postTime",
    "最新发布": "postTime",
    "发布": "postTime",
    "发帖": "postTime",
    "replytime": "replyTime",
    "reply": "replyTime",
    "update": "replyTime",
    "updated": "replyTime",
    "active": "replyTime",
    "comment": "replyTime",
    "新评论": "replyTime",
    "最新更新": "replyTime",
    "最新回复": "replyTime",
    "更新": "replyTime",
    "回复": "replyTime",
}


def normalize_sort_by(value: str) -> str | None:
    raw = value.strip()
    if not raw:
        return None
    return SORT_ALIASES.get(raw.lower(), SORT_ALIASES.get(raw))


def sort_label(sort_by: str, *, short: bool = False) -> str:
    table = SORT_SHORT_LABELS if short else SORT_LABELS
    return table.get(sort_by, sort_by)


def normalize_category(value: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    return CATEGORY_ALIASES.get(raw.lower(), CATEGORY_ALIASES.get(raw, raw.lower()))


def normalize_post_rank(value: str | int) -> int | None:
    """Parse visibility rank ('0'/'public'/'公开', '1'..'6'/'lv2', '255'/'private'/'私有')."""
    if isinstance(value, int):
        return value if (0 <= value <= 6 or value == 255) else None
    raw = str(value).strip().lower()
    if not raw:
        return None
    if raw in ("0", "public", "all", "公开", "所有人"):
        return 0
    if raw in ("255", "private", "self", "私有", "仅自己"):
        return 255
    cleaned = raw.lstrip("lv").rstrip("+").strip()
    if cleaned.isdigit():
        num = int(cleaned)
        if 0 <= num <= 6 or num == 255:
            return num
    return None


def post_rank_label(rank: int) -> str:
    for val, label in POST_RANK_OPTIONS:
        if val == rank:
            return label
    return "私有" if rank == 255 else f"Lv{rank}+"


def category_display(slug: str) -> str:
    if not slug:
        return "其他"
    label = CATEGORY_LABELS.get(slug.lower())
    return f"{label}({slug})" if label else slug


def category_short(slug: str) -> str:
    if not slug:
        return "其他"
    return CATEGORY_LABELS.get(slug.lower(), slug)


def clean_text(text: str) -> str:
    text = _ANSI_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def extract_post_target_floor(target: str) -> int | None:
    """Extract target floor number from URL anchor or shorthand like 'post-123-2#15' or '123#15'."""
    s = target.strip()
    m = re.search(r"#(\d+)\s*$", s)
    if m:
        return int(m.group(1))
    return None


def extract_post_id(target: str) -> tuple[int | None, int | None]:
    """Extract (post_id, page) from URL or numeric string (optionally with #floor suffix)."""
    s = target.strip()
    m = _POST_ID_RE.search(s)
    if m:
        pid = int(m.group(1))
        page = int(m.group(2)) if m.group(2) else None
        return pid, page
    base = s.split("#", 1)[0].strip()
    if base.isdigit():
        return int(base), None
    return None, None


@dataclass
class PostSummary:
    post_id: int
    title: str
    author: str
    category: str
    link: str
    pub_date: str
    pub_timestamp: float = 0.0
    description: str = ""
    views: int | None = None
    comments_count: int | None = None
    pinned: bool = False
    last_commenter: str = ""
    author_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PostListPage:
    posts: list[PostSummary]
    page: int = 1
    total_pages: int = 1
    category: str = ""
    source: str = "web"  # "web" | "search" | "rss"
    sort_by: str = "replyTime"
    current_user: UserProfile | None = None
    keyword: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "page": self.page,
            "total_pages": self.total_pages,
            "category": self.category,
            "source": self.source,
            "sort_by": self.sort_by,
            "posts": [p.to_dict() for p in self.posts],
            "current_user": self.current_user.to_dict() if self.current_user else None,
        }
        if self.keyword:
            data["keyword"] = self.keyword
        return data


@dataclass
class UnreadCounts:
    at_me: int = 0
    reply: int = 0
    message: int = 0
    total: int = 0

    def summary_parts(self) -> list[str]:
        parts: list[str] = []
        if self.at_me:
            parts.append(f"@我 {self.at_me}")
        if self.reply:
            parts.append(f"回复 {self.reply}")
        if self.message:
            parts.append(f"私信 {self.message}")
        return parts

    def summary_text(self) -> str:
        parts = self.summary_parts()
        if parts:
            return " · ".join(parts)
        return f"共 {self.total} 条" if self.total else "无未读"

    def to_dict(self) -> dict[str, int]:
        return {
            "at_me": self.at_me,
            "reply": self.reply,
            "message": self.message,
            "all": self.total,
        }


def parse_unread_counts(raw: Any) -> UnreadCounts:
    """Parse NodeSeek unreadCount / unViewedCount (either dict or legacy int)."""
    if isinstance(raw, UnreadCounts):
        return UnreadCounts(
            at_me=raw.at_me,
            reply=raw.reply,
            message=raw.message,
            total=raw.total,
        )
    if isinstance(raw, dict):
        def _to_int(val: Any) -> int:
            return max(0, int(val)) if isinstance(val, (int, float)) else 0

        at_me = _to_int(raw.get("atMe") if "atMe" in raw else raw.get("at_me"))
        reply = _to_int(raw.get("reply"))
        message = _to_int(raw.get("message"))
        raw_total = raw.get("all") if "all" in raw else raw.get("total")
        total = _to_int(raw_total) if isinstance(raw_total, (int, float)) else (at_me + reply + message)
        return UnreadCounts(at_me=at_me, reply=reply, message=message, total=total)
    if isinstance(raw, (int, float)):
        val = max(0, int(raw))
        return UnreadCounts(total=val)
    return UnreadCounts()


def floor_to_page(floor_id: int, per_page: int = 10) -> int:
    """Match NodeSeek's floor-to-page formula (10 comments per page)."""
    fid = max(0, int(floor_id))
    step = max(1, int(per_page))
    if fid <= step:
        return 1
    return ((fid - 1) // step) + 1


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def clean_markdown_preview(text: str) -> str:
    """Turn a markdown message body into a concise single-line preview."""
    cleaned = _MD_LINK_RE.sub(r"\1", text or "")
    cleaned = re.sub(r"[`*_~]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


@dataclass
class NotificationItem:
    id: int
    kind: str  # "at_me" | "reply"
    viewed: bool
    comment_id: int
    floor_id: int
    post_id: int
    title: str
    commenter_id: int
    commenter_name: str
    created_at: str = ""
    created_ts: float = 0.0
    time_local: str = ""

    @property
    def page(self) -> int:
        return floor_to_page(self.floor_id)

    def link(self, base_url: str = "https://www.nodeseek.com") -> str:
        base = base_url.rstrip("/")
        if self.floor_id > 0:
            return f"{base}/post-{self.post_id}-{self.page}#{self.floor_id}"
        return f"{base}/post-{self.post_id}-1"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["page"] = self.page
        d["link"] = self.link()
        return d


@dataclass
class MessageConversation:
    peer_id: int
    peer_name: str
    latest_id: int
    latest_content: str
    latest_preview: str
    latest_created_at: str = ""
    latest_ts: float = 0.0
    time_local: str = ""
    viewed: bool = True
    last_from_me: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PrivateMessage:
    id: int
    sender_id: int
    receiver_id: int
    viewed: bool
    content: str
    created_at: str = ""
    created_ts: float = 0.0
    time_local: str = ""
    is_markdown: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MessageThread:
    peer_id: int
    peer_name: str
    peer_rank: int = 0
    messages: list[PrivateMessage] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "peer_id": self.peer_id,
            "peer_name": self.peer_name,
            "peer_rank": self.peer_rank,
            "messages": [m.to_dict() for m in self.messages],
        }


@dataclass
class UserProfile:
    member_id: int
    username: str
    rank: int = 0
    coin: int | None = None
    stardust: int | None = None
    unread_count: int = 0
    unread_counts: UnreadCounts = field(default_factory=UnreadCounts)
    is_admin: bool = False
    n_post: int | None = None
    n_comment: int | None = None
    follows: int | None = None
    fans: int | None = None
    collection_count: int | None = None
    created_at: str = ""
    created_at_str: str = ""
    bio: str = ""
    readme: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["unread_counts"] = self.unread_counts.to_dict()
        return d


@dataclass
class UserDiscussion:
    post_id: int
    title: str
    rank: int = 0

    def link(self, base_url: str = "https://www.nodeseek.com") -> str:
        return f"{base_url.rstrip('/')}/post-{self.post_id}-1"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["link"] = self.link()
        return d


@dataclass
class UserComment:
    post_id: int
    title: str
    floor_id: int = 0
    text: str = ""
    rank: int = 0

    @property
    def page(self) -> int:
        return floor_to_page(self.floor_id)

    def link(self, base_url: str = "https://www.nodeseek.com") -> str:
        base = base_url.rstrip("/")
        if self.floor_id > 0:
            return f"{base}/post-{self.post_id}-{self.page}#{self.floor_id}"
        return f"{base}/post-{self.post_id}-1"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["page"] = self.page
        d["link"] = self.link()
        return d


def parse_user_discussions(rows: list[Any]) -> list[UserDiscussion]:
    """Parse /api/content/list-discussions?uid=N&page=P JSON array."""
    out: list[UserDiscussion] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_pid = row.get("post_id") or row.get("postId") or row.get("id")
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        title = clean_text(str(row.get("title") or f"帖子 #{pid}"))
        raw_rank = row.get("rank")
        rank = int(raw_rank) if isinstance(raw_rank, (int, float)) else 0
        out.append(UserDiscussion(post_id=pid, title=title, rank=rank))
    return out


def parse_user_comments(rows: list[Any]) -> list[UserComment]:
    """Parse /api/content/list-comments?uid=N&page=P JSON array."""
    out: list[UserComment] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_pid = row.get("post_id") or row.get("postId")
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        title = clean_text(str(row.get("title") or f"帖子 #{pid}"))
        raw_fl = row.get("floor_id") if "floor_id" in row else row.get("floorIndex")
        floor_id = int(raw_fl) if isinstance(raw_fl, (int, float)) else 0
        raw_rank = row.get("rank")
        rank = int(raw_rank) if isinstance(raw_rank, (int, float)) else 0
        text = clean_text(str(row.get("text") or row.get("content") or ""))
        out.append(UserComment(post_id=pid, title=title, floor_id=floor_id, text=text, rank=rank))
    return out


@dataclass
class CreditEntry:
    delta: int
    balance: int
    reason: str
    timestamp_utc: str
    time_local: str
    date_bjt: str  # YYYY-MM-DD in Asia/Shanghai (UTC+8)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DAILY_POST_REWARD_LIMIT = 4       # 每日发帖有奖上限：4 篇（每篇 +5 鸡腿）
DAILY_POST_COIN_LIMIT = 20        # 每日发帖鸡腿上限：20 鸡腿
DAILY_COMMENT_REWARD_LIMIT = 20   # 每日评论有奖上限：20 条（每条 +1 鸡腿）
DAILY_COMMENT_COIN_LIMIT = 20     # 每日评论鸡腿上限：20 鸡腿
MAX_USER_LEVEL = 6                # NodeSeek 常规最高用户等级（Lv.6 = 3600 鸡腿）
LEVEL_COIN_THRESHOLDS: tuple[int, ...] = tuple(lv * lv * 100 for lv in range(MAX_USER_LEVEL + 1))


@dataclass
class LevelProgress:
    current_level: int
    coin: int
    current_threshold: int
    next_level: int | None
    next_threshold: int | None
    coins_needed: int
    progress_ratio: float
    is_max: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_level": self.current_level,
            "coin": self.coin,
            "current_threshold": self.current_threshold,
            "next_level": self.next_level,
            "next_threshold": self.next_threshold,
            "coins_needed": self.coins_needed,
            "progress_ratio": round(self.progress_ratio, 4),
            "is_max": self.is_max,
        }


def compute_level_progress(rank: int, coin: int | None) -> LevelProgress | None:
    """Compute NodeSeek level upgrade progress using official formula: Lv.N = N^2 * 100 (max Lv.6)."""
    if coin is None:
        return None
    cur_lv = max(0, int(rank))
    cur_th = cur_lv * cur_lv * 100
    if cur_lv >= MAX_USER_LEVEL:
        return LevelProgress(
            current_level=cur_lv,
            coin=coin,
            current_threshold=cur_th,
            next_level=None,
            next_threshold=None,
            coins_needed=0,
            progress_ratio=1.0,
            is_max=True,
        )
    next_lv = cur_lv + 1
    next_th = next_lv * next_lv * 100
    needed = max(0, next_th - coin)
    span = max(1, next_th - cur_th)
    ratio = max(0.0, min(1.0, (coin - cur_th) / span))
    return LevelProgress(
        current_level=cur_lv,
        coin=coin,
        current_threshold=cur_th,
        next_level=next_lv,
        next_threshold=next_th,
        coins_needed=needed,
        progress_ratio=ratio,
        is_max=False,
    )


@dataclass
class AccountDashboard:
    user: UserProfile
    date_bjt: str
    today_gain: int = 0
    today_spend: int = 0
    today_net: int = 0
    today_posts: int = 0
    today_post_gain: int = 0
    today_comments: int = 0
    today_comment_gain: int = 0
    today_checked_in: bool = False
    today_checkin_gain: int = 0
    today_other_gain: int = 0
    post_reward_limit: int = DAILY_POST_REWARD_LIMIT
    post_coin_limit: int = DAILY_POST_COIN_LIMIT
    comment_reward_limit: int = DAILY_COMMENT_REWARD_LIMIT
    comment_coin_limit: int = DAILY_COMMENT_COIN_LIMIT
    today_entries: list[CreditEntry] = field(default_factory=list)
    recent_entries: list[CreditEntry] = field(default_factory=list)

    @property
    def level_progress(self) -> LevelProgress | None:
        return compute_level_progress(self.user.rank, self.user.coin)

    def to_dict(self) -> dict[str, Any]:
        lp = self.level_progress
        return {
            "user": self.user.to_dict(),
            "level_progress": lp.to_dict() if lp is not None else None,
            "date_bjt": self.date_bjt,
            "today_gain": self.today_gain,
            "today_spend": self.today_spend,
            "today_net": self.today_net,
            "today_posts": self.today_posts,
            "today_post_gain": self.today_post_gain,
            "today_comments": self.today_comments,
            "today_comment_gain": self.today_comment_gain,
            "post_reward_limit": self.post_reward_limit,
            "post_coin_limit": self.post_coin_limit,
            "comment_reward_limit": self.comment_reward_limit,
            "comment_coin_limit": self.comment_coin_limit,
            "today_checked_in": self.today_checked_in,
            "today_checkin_gain": self.today_checkin_gain,
            "today_other_gain": self.today_other_gain,
            "today_entries": [e.to_dict() for e in self.today_entries],
            "recent_entries": [e.to_dict() for e in self.recent_entries],
        }


def unwrap_nodeseek_url(href: str, base_url: str = "https://www.nodeseek.com") -> str:
    """Resolve NodeSeek /jump?to=... redirects and relative paths into real URLs."""
    raw = (href or "").strip()
    if not raw:
        return ""
    if raw.startswith("/jump?") or raw.startswith("jump?"):
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("to") or [""])[0].strip()
        if target:
            return target
    if raw.startswith("//"):
        return "https:" + raw
    if raw.startswith("/"):
        return f"{base_url.rstrip('/')}{raw}"
    return raw


def is_sticker_image(src: str, classes: str = "") -> bool:
    """Return True if an <img> tag represents a NodeSeek emoji/sticker rather than a post photo."""
    cls_set = set((classes or "").split())
    if "sticker" in cls_set:
        return True
    low = (src or "").lower()
    return "/static/image/sticker/" in low


@dataclass
class PostImage:
    index: int
    url: str
    alt: str = ""
    floor: str = ""

    def label(self) -> str:
        if self.alt and self.alt.lower() not in ("image", "img", "图片"):
            return self.alt
        path = urllib.parse.urlparse(self.url).path
        name = path.rsplit("/", 1)[-1].strip() if "/" in path else ""
        return name or f"image-{self.index}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PostFloor:
    floor: str
    author: str
    time_str: str
    content: str
    is_op: bool = False
    comment_id: int | None = None
    images: list[PostImage] = field(default_factory=list)
    raw_markdown: str = ""
    is_me: bool = False
    author_id: int | None = None
    like_count: int = 0
    liked: bool = False

    def editable_markdown(self) -> str:
        return self.raw_markdown if self.raw_markdown else self.content

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "floor": self.floor,
            "author": self.author,
            "time_str": self.time_str,
            "content": self.content,
            "is_op": self.is_op,
            "comment_id": self.comment_id,
            "is_me": self.is_me,
            "author_id": self.author_id,
            "like_count": self.like_count,
            "liked": self.liked,
        }
        if self.raw_markdown:
            data["raw_markdown"] = self.raw_markdown
        if self.images:
            data["images"] = [img.to_dict() for img in self.images]
        return data


DRAND_CHAIN_HASH = "8990e7a9aaed2ffed73dbd7092123d6f289930540d7651336225dc172e51b2ce"
DRAND_GENESIS_SEC = 1595431050
DRAND_PERIOD_SEC = 30
_LUCKY_LINK_RE = re.compile(
    r"""(?:https?://(?:www\.)?nodeseek\.com)?/lucky\?([^\s"'<>)\]]+)""",
    re.I,
)


@dataclass
class LotteryWinner:
    member_id: int
    member_name: str
    floor_id: int
    number: int = 0
    available: bool = True
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LotteryInfo:
    post_id: int
    reveal_time_ms: int
    count: int
    start_floor: int = 1
    duplicate: bool = False
    url: str = ""
    total_floors: int | None = None
    eligible_floors: int | None = None
    eligible_users: int | None = None
    my_floors: list[int] = field(default_factory=list)
    my_early_floors: list[int] = field(default_factory=list)
    winners: list[LotteryWinner] = field(default_factory=list)
    my_won: bool | None = None
    status_loaded: bool = False
    status_error: str = ""

    def is_revealed(self, now_ms: int | None = None) -> bool:
        cur = int(time.time() * 1000) if now_ms is None else int(now_ms)
        return cur > self.reveal_time_ms

    def reveal_time_bjt(self) -> str:
        try:
            dt = datetime.fromtimestamp(self.reveal_time_ms / 1000.0, tz=timezone.utc).astimezone(_BJT_TZ)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return str(self.reveal_time_ms)

    def countdown_text(self, now_ms: int | None = None) -> str:
        cur = int(time.time() * 1000) if now_ms is None else int(now_ms)
        diff_sec = int((self.reveal_time_ms - cur) / 1000)
        if diff_sec <= 0:
            ago = abs(diff_sec)
            if ago < 60:
                return "刚刚开奖"
            if ago < 3600:
                return f"{ago // 60}分钟前开奖"
            if ago < 86400:
                return f"{ago // 3600}小时前开奖"
            return f"{ago // 86400}天前开奖"
        if diff_sec < 60:
            return "即将开奖"
        mins = diff_sec // 60
        if mins < 60:
            return f"距开奖 {mins}分"
        hours, rem_m = divmod(mins, 60)
        if hours < 24:
            return f"距开奖 {hours}小时{rem_m}分" if rem_m else f"距开奖 {hours}小时"
        days, rem_h = divmod(hours, 24)
        return f"距开奖 {days}天{rem_h}小时" if rem_h else f"距开奖 {days}天"

    def win_probability(self) -> float | None:
        denom = self.eligible_floors if self.duplicate else self.eligible_users
        if denom is None or denom <= 0 or self.count <= 0:
            return None
        return min(100.0, (self.count / denom) * 100.0)

    def valid_winners(self) -> list[LotteryWinner]:
        return [w for w in self.winners if w.available]

    def to_dict(self) -> dict[str, Any]:
        return {
            "post_id": self.post_id,
            "reveal_time_ms": self.reveal_time_ms,
            "reveal_time_bjt": self.reveal_time_bjt(),
            "revealed": self.is_revealed(),
            "count": self.count,
            "start_floor": self.start_floor,
            "duplicate": self.duplicate,
            "url": self.url,
            "total_floors": self.total_floors,
            "eligible_floors": self.eligible_floors,
            "eligible_users": self.eligible_users,
            "my_floors": list(self.my_floors),
            "my_early_floors": list(self.my_early_floors),
            "winners": [w.to_dict() for w in self.winners],
            "my_won": self.my_won,
            "status_loaded": self.status_loaded,
            "status_error": self.status_error,
        }


def extract_lotteries_from_text(
    text: str,
    *,
    default_post_id: int | None = None,
    base_url: str = "https://www.nodeseek.com",
) -> list[LotteryInfo]:
    """Extract NodeSeek official /lucky?... lottery specs from markdown/HTML text."""
    if not text:
        return []
    unescaped = html.unescape(text)
    found: list[LotteryInfo] = []
    seen_keys: set[tuple[int, int, int, int, bool]] = set()
    base = base_url.rstrip("/")

    for m in _LUCKY_LINK_RE.finditer(unescaped):
        raw_qs = m.group(1).rstrip(".,;!?`'\"）)]")
        params = urllib.parse.parse_qs(raw_qs, keep_blank_values=False)
        raw_post = (params.get("post") or [None])[0]
        raw_time = (params.get("time") or [None])[0]
        raw_count = (params.get("count") or [None])[0]
        raw_start = (params.get("start") or ["1"])[0]
        raw_dup = (params.get("duplicate") or ["false"])[0]

        if not raw_time or not raw_count:
            continue
        try:
            pid = int(raw_post) if raw_post is not None else (int(default_post_id) if default_post_id else 0)
            reveal_ms = int(raw_time)
            count = int(raw_count)
            start_floor = int(raw_start) if raw_start is not None else 1
        except (TypeError, ValueError):
            continue
        if pid <= 0 or reveal_ms <= 0 or count <= 0 or start_floor < 0:
            continue
        # Handle seconds accidentally passed instead of milliseconds
        if reveal_ms < 10_000_000_000:
            reveal_ms *= 1000
        duplicate = str(raw_dup).strip().lower() == "true"
        key = (pid, reveal_ms, count, start_floor, duplicate)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dup_str = "true" if duplicate else "false"
        canonical_url = (
            f"{base}/lucky?post={pid}&time={reveal_ms}&count={count}"
            f"&start={start_floor}&duplicate={dup_str}&mode=view"
        )
        found.append(
            LotteryInfo(
                post_id=pid,
                reveal_time_ms=reveal_ms,
                count=count,
                start_floor=start_floor,
                duplicate=duplicate,
                url=canonical_url,
            )
        )
    return found


def extract_lotteries_from_floors(
    floors: list[PostFloor],
    *,
    post_id: int,
    base_url: str = "https://www.nodeseek.com",
) -> list[LotteryInfo]:
    """Scan OP floors (preferring #0 main post) for official NodeSeek lottery links."""
    out: list[LotteryInfo] = []
    seen_keys: set[tuple[int, int, int, int, bool]] = set()
    for fl in floors:
        if not fl.is_op:
            continue
        blob = "\n".join(part for part in (fl.raw_markdown, fl.content) if part)
        for info in extract_lotteries_from_text(blob, default_post_id=post_id, base_url=base_url):
            key = (info.post_id, info.reveal_time_ms, info.count, info.start_floor, info.duplicate)
            if key not in seen_keys:
                seen_keys.add(key)
                out.append(info)
    return out


def drand_round_for_time_ms(reveal_time_ms: int) -> int:
    """Compute drand round number matching NodeSeek lucky.js."""
    return math.floor((reveal_time_ms / 1000.0 - DRAND_GENESIS_SEC) / DRAND_PERIOD_SEC)


def _imul32(a: int, b: int) -> int:
    return ((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF


def _cyrb128(seed: str) -> tuple[int, int, int, int]:
    """Exact port of cyrb128 seed hash used in NodeSeek lucky.js."""
    n = 1779033703
    r = 3144134277
    i = 1013904242
    a = 2773480762
    for ch in seed:
        t = ord(ch)
        n = (r ^ _imul32(n ^ t, 597399067)) & 0xFFFFFFFF
        r = (i ^ _imul32(r ^ t, 2869860233)) & 0xFFFFFFFF
        i = (a ^ _imul32(i ^ t, 951274213)) & 0xFFFFFFFF
        a = (n ^ _imul32(a ^ t, 2716044179)) & 0xFFFFFFFF
    n = _imul32(i ^ (n >> 18), 597399067)
    r = _imul32(a ^ (r >> 22), 2869860233)
    i = _imul32(n ^ (i >> 17), 951274213)
    a = _imul32(r ^ (a >> 19), 2716044179)
    return (
        (n ^ r ^ i ^ a) & 0xFFFFFFFF,
        (r ^ n) & 0xFFFFFFFF,
        (i ^ n) & 0xFFFFFFFF,
        (a ^ n) & 0xFFFFFFFF,
    )


def compute_lottery_order(randomness: str, length: int) -> list[int]:
    """Exact port of sfc32 shuffle order used in NodeSeek lucky.js."""
    if length <= 0:
        return []
    n, r, i, a = _cyrb128(randomness)
    vals: list[tuple[float, int]] = []
    for idx in range(length):
        e = (n + r) & 0xFFFFFFFF
        n = (r ^ (r >> 9)) & 0xFFFFFFFF
        r = (i + ((i << 3) & 0xFFFFFFFF)) & 0xFFFFFFFF
        i_rot = ((i << 21) | (i >> 11)) & 0xFFFFFFFF
        a = (a + 1) & 0xFFFFFFFF
        e = (e + a) & 0xFFFFFFFF
        i = (i_rot + e) & 0xFFFFFFFF
        vals.append((e / 4294967296.0, idx))
    vals.sort(key=lambda pair: pair[0])
    return [idx for _, idx in vals]


def apply_lottery_draw_data(
    lottery: LotteryInfo,
    floor_data: list[dict[str, Any]],
    *,
    randomness: str | None = None,
    my_uid: int | None = None,
) -> LotteryInfo:
    """Populate participation stats and (when randomness is given) exact winners matching lucky.js."""
    rows: list[dict[str, Any]] = []
    for raw in floor_data:
        if not isinstance(raw, dict):
            continue
        try:
            mid = int(raw.get("member_id", 0))
            fid = int(raw.get("floor_id", 0))
        except (TypeError, ValueError):
            continue
        mname = str(raw.get("member_name") or "").strip() or f"UID:{mid}"
        rows.append({"member_id": mid, "member_name": mname, "floor_id": fid, "dup": False})

    # Exact duplicate marking logic from lucky.js
    seen_members: set[int] = set()
    eligible_floors = 0
    eligible_members: set[int] = set()
    my_floors: list[int] = []
    my_early_floors: list[int] = []

    for idx, row in enumerate(rows):
        fid = row["floor_id"]
        mid = row["member_id"]
        if fid >= lottery.start_floor:
            eligible_floors += 1
            eligible_members.add(mid)
            if my_uid is not None and mid == my_uid:
                my_floors.append(fid)
        elif fid > 0 and my_uid is not None and mid == my_uid:
            my_early_floors.append(fid)

        if idx < lottery.start_floor:
            row["dup"] = False
            continue
        if mid in seen_members:
            row["dup"] = True
        else:
            row["dup"] = False
            seen_members.add(mid)

    lottery.total_floors = len(rows)
    lottery.eligible_floors = eligible_floors
    lottery.eligible_users = len(eligible_members)
    lottery.my_floors = sorted(my_floors)
    lottery.my_early_floors = sorted(my_early_floors)
    lottery.status_loaded = True

    if randomness and rows:
        order = compute_lottery_order(randomness, len(rows))
        remove_dup = not lottery.duplicate
        picked: list[LotteryWinner] = []
        valid_count = 0
        for ridx in order:
            if valid_count >= lottery.count:
                break
            row = rows[ridx]
            if row["floor_id"] < lottery.start_floor:
                picked.append(
                    LotteryWinner(
                        member_id=row["member_id"],
                        member_name=row["member_name"],
                        floor_id=row["floor_id"],
                        available=False,
                        reason="低于起始楼层",
                    )
                )
            elif row["dup"] and remove_dup:
                picked.append(
                    LotteryWinner(
                        member_id=row["member_id"],
                        member_name=row["member_name"],
                        floor_id=row["floor_id"],
                        available=False,
                        reason="重复",
                    )
                )
            else:
                valid_count += 1
                picked.append(
                    LotteryWinner(
                        member_id=row["member_id"],
                        member_name=row["member_name"],
                        floor_id=row["floor_id"],
                        available=True,
                    )
                )
        picked.sort(key=lambda w: w.floor_id)
        while picked and not picked[-1].available:
            picked.pop()
        num = 0
        for w in picked:
            if w.available:
                num += 1
                w.number = num
            else:
                w.number = 0
        lottery.winners = picked
        if my_uid is not None:
            lottery.my_won = any(w.available and w.member_id == my_uid for w in picked)
    elif randomness and not rows:
        lottery.winners = []
        if my_uid is not None:
            lottery.my_won = False

    return lottery


@dataclass
class PostDetail:
    post_id: int
    page: int
    title: str
    author: str
    category: str
    link: str
    pub_date: str = ""
    total_pages: int = 1
    views: int | None = None
    locked: bool = False
    rank: int = 0
    floors: list[PostFloor] = field(default_factory=list)
    source: str = "web"
    current_user: UserProfile | None = None
    author_id: int | None = None
    lotteries: list[LotteryInfo] = field(default_factory=list)

    def all_images(self) -> list[PostImage]:
        out: list[PostImage] = []
        for fl in self.floors:
            out.extend(fl.images)
        return out

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "post_id": self.post_id,
            "page": self.page,
            "title": self.title,
            "author": self.author,
            "category": self.category,
            "link": self.link,
            "pub_date": self.pub_date,
            "total_pages": self.total_pages,
            "views": self.views,
            "locked": self.locked,
            "source": self.source,
            "floors": [f.to_dict() for f in self.floors],
            "current_user": self.current_user.to_dict() if self.current_user else None,
        }
        if self.lotteries:
            data["lotteries"] = [lt.to_dict() for lt in self.lotteries]
        return data


def parse_rss_feed(xml_text: str) -> list[PostSummary]:
    """Parse NodeSeek RSS XML into a list of PostSummary items."""
    sanitized = _XML_CTRL_RE.sub("", _ANSI_RE.sub("", xml_text))
    root = ET.fromstring(sanitized)
    dc_ns = "{http://purl.org/dc/elements/1.1/}"

    items: list[PostSummary] = []
    for item in root.findall("./channel/item"):
        title = clean_text(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        category = (item.findtext("category") or "").strip()
        author = clean_text(item.findtext(f"{dc_ns}creator") or item.findtext("author") or "")
        raw_desc = item.findtext("description") or ""
        desc = html_to_plain_text(raw_desc) if ("<" in raw_desc and ">" in raw_desc) else clean_text(raw_desc)
        pub_raw = (item.findtext("pubDate") or "").strip()

        post_id = 0
        if guid.isdigit():
            post_id = int(guid)
        else:
            pid, _ = extract_post_id(link)
            if pid:
                post_id = pid

        pub_ts = 0.0
        pub_iso = pub_raw
        if pub_raw:
            try:
                dt = parsedate_to_datetime(pub_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                pub_ts = dt.timestamp()
                pub_iso = dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError):
                pass

        items.append(
            PostSummary(
                post_id=post_id,
                title=title,
                author=author,
                category=category,
                link=link or f"https://www.nodeseek.com/post-{post_id}-1",
                pub_date=pub_iso,
                pub_timestamp=pub_ts,
                description=desc,
            )
        )

    return items


class _HtmlToTextParser(HTMLParser):
    """Lightweight HTML-to-terminal text renderer."""

    BLOCK_TAGS = {"p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr"}
    SKIP_TAGS = {"script", "style", "svg", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self._in_pre = 0
        self._in_quote = 0
        self._link_href: str | None = None
        self._link_buf: list[str] = []

    def _emit(self, text: str) -> None:
        if self._link_href is not None:
            self._link_buf.append(text)
        else:
            self.parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit("\n" + "─" * 40 + "\n")
        elif tag == "pre":
            self._in_pre += 1
            self._emit("\n```\n")
        elif tag == "code" and self._in_pre == 0:
            self._emit("`")
        elif tag == "blockquote":
            self._in_quote += 1
            self._emit("\n> ")
        elif tag == "li":
            self._emit("\n• ")
        elif tag in ("h1", "h2", "h3", "h4"):
            self._emit("\n" + "#" * int(tag[1]) + " ")
        elif tag in self.BLOCK_TAGS:
            self._emit("\n")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith("javascript:"):
                self._link_href = href
                self._link_buf = []
        elif tag == "span" and self._in_pre > 0:
            ansicode = (attr_map.get("data-ansicode") or "").strip()
            if ansicode == "27":
                self._emit("\x1b")
            elif ansicode == "8":
                self._emit("\x08")
        elif tag == "img":
            src = (attr_map.get("src") or attr_map.get("data-src") or "").strip()
            alt = (attr_map.get("alt") or "").strip()
            cls = (attr_map.get("class") or "").strip()
            if src:
                if is_sticker_image(src, cls):
                    self._emit(f"[表情:{alt or 'sticker'}]")
                else:
                    resolved = unwrap_nodeseek_url(src)
                    label = f"[图片: {alt} ({resolved})]" if alt else f"[图片: {resolved}]"
                    self._emit(label)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if tag == "pre":
            self._in_pre = max(0, self._in_pre - 1)
            self._emit("\n```\n")
        elif tag == "code" and self._in_pre == 0:
            self._emit("`")
        elif tag == "blockquote":
            self._in_quote = max(0, self._in_quote - 1)
            self._emit("\n")
        elif tag == "a" and self._link_href is not None:
            text = "".join(self._link_buf).strip()
            raw_href = self._link_href
            self._link_href = None
            self._link_buf = []
            resolved_href = unwrap_nodeseek_url(raw_href) if raw_href.startswith("/jump?") else raw_href
            if not text or text == raw_href or text == resolved_href:
                self._emit(resolved_href)
            elif raw_href.startswith("#") or raw_href.startswith("/member?") or _POST_ID_RE.match(raw_href) and "#" in raw_href:
                self._emit(text)
            else:
                self._emit(f"{text} ({resolved_href})")
        elif tag in self.BLOCK_TAGS or tag in ("ul", "ol"):
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_pre > 0:
            self._emit(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._emit(collapsed)

    def get_text(self) -> str:
        raw = "".join(self.parts)
        raw = _ANSI_RE.sub("", raw)
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned_lines: list[str] = []
        blank_count = 0
        for line in lines:
            if not line.strip():
                blank_count += 1
                if blank_count <= 1 and cleaned_lines:
                    cleaned_lines.append("")
            else:
                blank_count = 0
                cleaned_lines.append(line.lstrip() if not line.startswith("    ") else line)
        return "\n".join(cleaned_lines).strip()


def html_to_plain_text(fragment: str) -> str:
    parser = _HtmlToTextParser()
    parser.feed(fragment)
    parser.close()
    return parser.get_text()


class _HtmlToMarkdownParser(HTMLParser):
    """Convert NodeSeek rendered post HTML back into clean standard Markdown."""

    SKIP_TAGS = {"script", "style", "svg", "noscript"}

    def __init__(self, *, base_url: str = "https://www.nodeseek.com") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url.rstrip("/")
        self._buf_stack: list[list[str]] = [[]]
        self._skip_depth = 0
        self._in_pre = 0
        self._pre_lang = ""
        self._quote_depth = 0
        self._list_stack: list[tuple[str, int]] = []  # ("ul"|"ol", counter)
        self._in_li = 0
        self._link_stack: list[tuple[str, list[str]]] = []
        self._in_table = False
        self._table_rows: list[tuple[bool, list[str]]] = []  # (is_header_row, cells)
        self._cur_row_cells: list[str] | None = None
        self._cur_row_is_header = False
        self._in_cell = False
        self._in_thead = False
        self._in_details = False
        self._in_summary = False
        self._div_stack: list[str] = []

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._link_stack:
            self._link_stack[-1][1].append(text)
        else:
            self._buf_stack[-1].append(text)

    def _emit_newline(self) -> None:
        if self._in_cell:
            self._emit(" ")
            return
        prefix = "> " * self._quote_depth if self._quote_depth > 0 else ""
        self._emit("\n" + prefix)

    def _ensure_blank_line(self) -> None:
        if self._in_cell:
            return
        cur = "".join(self._buf_stack[-1][-4:])
        if not cur.strip():
            if self._quote_depth > 0:
                self._emit("> " * self._quote_depth)
            return
        if not cur.endswith("\n\n"):
            if cur.endswith("\n"):
                self._emit_newline()
            else:
                self._emit_newline()
                self._emit_newline()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if tag == "br":
            self._emit_newline()
        elif tag == "hr":
            self._ensure_blank_line()
            self._emit("---\n\n")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._ensure_blank_line()
            self._emit("#" * int(tag[1]) + " ")
        elif tag == "p":
            if not self._list_stack and not self._in_cell:
                self._ensure_blank_line()
        elif tag == "div":
            cls_set = set(amap.get("class", "").split())
            if "nsk-magic-tab-title" in cls_set:
                self._ensure_blank_line()
                self._emit("## ")
                self._div_stack.append("tab_title")
            elif "nsk-magic-tab-body" in cls_set:
                self._ensure_blank_line()
                self._div_stack.append("tab_body")
            else:
                self._div_stack.append("")
        elif tag == "span" and self._in_pre > 0:
            ansicode = amap.get("data-ansicode", "").strip()
            if ansicode == "27":
                self._emit("\x1b")
            elif ansicode == "8":
                self._emit("\x08")
            elif ansicode == "13":
                self._emit("\r")
            elif ansicode == "9":
                self._emit("\t")
        elif tag == "blockquote":
            self._ensure_blank_line()
            self._quote_depth += 1
            self._emit("> " * self._quote_depth)
        elif tag == "pre":
            self._ensure_blank_line()
            self._in_pre += 1
            self._pre_lang = ""
            # Will emit opening fence when <code> arrives or on first text
            self._buf_stack.append([])
        elif tag == "code":
            if self._in_pre > 0:
                cls = amap.get("class", "")
                m = re.search(r"(?:language|lang)-([a-zA-Z0-9_+#.-]+)", cls)
                if m:
                    self._pre_lang = m.group(1)
            else:
                self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in ("s", "del", "strike"):
            self._emit("~~")
        elif tag == "ul":
            if not self._list_stack:
                self._ensure_blank_line()
            self._list_stack.append(("ul", 0))
        elif tag == "ol":
            if not self._list_stack:
                self._ensure_blank_line()
            start = int(amap["start"]) - 1 if amap.get("start", "").isdigit() else 0
            self._list_stack.append(("ol", start))
        elif tag == "li":
            if not self._list_stack:
                self._list_stack.append(("ul", 0))
            self._in_li += 1
            kind, cnt = self._list_stack[-1]
            cnt += 1
            self._list_stack[-1] = (kind, cnt)
            indent = "  " * max(0, len(self._list_stack) - 1)
            marker = f"{cnt}. " if kind == "ol" else "- "
            cur = "".join(self._buf_stack[-1][-3:])
            if cur and not cur.endswith("\n"):
                self._emit_newline()
            self._emit(f"{indent}{marker}")
        elif tag == "input" and amap.get("type", "").lower() == "checkbox":
            checked = "checked" in amap
            self._emit("[x] " if checked else "[ ] ")
        elif tag == "a":
            href = amap.get("href", "").strip()
            if href and not href.startswith("javascript:"):
                self._link_stack.append((href, []))
        elif tag == "span" and self._in_pre > 0:
            ansicode = (attr_map.get("data-ansicode") or "").strip()
            if ansicode == "27":
                self._emit("\x1b")
            elif ansicode == "8":
                self._emit("\x08")
        elif tag == "img":
            src = (amap.get("src") or amap.get("data-src") or "").strip()
            alt = amap.get("alt", "").strip()
            cls = amap.get("class", "")
            if src:
                if is_sticker_image(src, cls):
                    self._emit(f"[表情:{alt or 'sticker'}]")
                else:
                    url = unwrap_nodeseek_url(src, base_url=self.base_url)
                    clean_alt = alt.replace("[", "(").replace("]", ")")
                    self._emit(f"![{clean_alt}]({url})")
        elif tag == "table":
            self._ensure_blank_line()
            self._in_table = True
            self._table_rows = []
            self._in_thead = False
        elif tag == "thead" and self._in_table:
            self._in_thead = True
        elif tag == "tr" and self._in_table:
            self._cur_row_cells = []
            self._cur_row_is_header = self._in_thead
        elif tag in ("th", "td") and self._in_table and self._cur_row_cells is not None:
            if tag == "th":
                self._cur_row_is_header = True
            self._in_cell = True
            self._buf_stack.append([])
        elif tag == "details":
            self._ensure_blank_line()
            self._in_details = True
        elif tag == "summary":
            self._in_summary = True
            self._emit("> **")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
            if not self._in_cell:
                self._emit("\n\n" if not self._list_stack else "\n")
        elif tag == "div" and self._div_stack:
            kind = self._div_stack.pop()
            if kind == "tab_title":
                self._emit("\n\n")
            elif kind == "tab_body":
                self._ensure_blank_line()
        elif tag == "blockquote":
            self._quote_depth = max(0, self._quote_depth - 1)
            self._emit("\n\n")
        elif tag == "pre":
            if self._in_pre > 0:
                self._in_pre -= 1
                code_text = "".join(self._buf_stack.pop()).rstrip("\n")
                lang = self._pre_lang
                self._pre_lang = ""
                fence = "````" if "```" in code_text else "```"
                self._emit(f"{fence}{lang}\n{code_text}\n{fence}\n\n")
        elif tag == "code":
            if self._in_pre == 0:
                self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in ("s", "del", "strike"):
            self._emit("~~")
        elif tag in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            if not self._list_stack:
                self._emit("\n\n")
        elif tag == "li":
            self._in_li = max(0, self._in_li - 1)
            cur = "".join(self._buf_stack[-1][-2:])
            if cur and not cur.endswith("\n"):
                self._emit("\n")
        elif tag == "a" and self._link_stack:
            raw_href, buf = self._link_stack.pop()
            text = "".join(buf).strip()
            resolved = unwrap_nodeseek_url(raw_href, base_url=self.base_url)
            if raw_href.startswith("#") or raw_href.startswith("/member?") or (_POST_ID_RE.match(raw_href) and "#" in raw_href):
                self._emit(text or resolved)
            elif not text or text == raw_href or text == resolved:
                self._emit(resolved)
            else:
                self._emit(f"[{text}]({resolved})")
        elif tag == "thead" and self._in_table:
            self._in_thead = False
        elif tag in ("th", "td") and self._in_table and self._in_cell:
            cell_raw = "".join(self._buf_stack.pop())
            cell_clean = re.sub(r"\s+", " ", cell_raw).strip().replace("|", "\\|")
            if self._cur_row_cells is not None:
                self._cur_row_cells.append(cell_clean)
            self._in_cell = False
        elif tag == "tr" and self._in_table and self._cur_row_cells is not None:
            if any(c for c in self._cur_row_cells):
                self._table_rows.append((self._cur_row_is_header, self._cur_row_cells))
            self._cur_row_cells = None
        elif tag == "table" and self._in_table:
            self._in_table = False
            if self._table_rows:
                ncols = max(len(r[1]) for r in self._table_rows)
                norm_rows = [r[1] + [""] * (ncols - len(r[1])) for r in self._table_rows]
                md_lines = [
                    "| " + " | ".join(norm_rows[0]) + " |",
                    "| " + " | ".join(["---"] * ncols) + " |",
                ]
                for row_cells in norm_rows[1:]:
                    md_lines.append("| " + " | ".join(row_cells) + " |")
                self._emit("\n".join(md_lines) + "\n\n")
            self._table_rows = []
        elif tag == "summary":
            self._in_summary = False
            self._emit("**\n")
        elif tag == "details":
            self._in_details = False
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_pre > 0:
            self._emit(data)
        else:
            # Ignore inter-element whitespace directly inside <ul>/<ol> outside <li> or inside <table> outside cells
            if (self._list_stack and self._in_li == 0 and not data.strip()) or (
                self._in_table and not self._in_cell and not data.strip()
            ):
                return
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._emit(collapsed)

    def get_markdown(self) -> str:
        raw = "".join(self._buf_stack[0])
        out_lines: list[str] = []
        in_fence = False
        fence_char = ""
        fence_lang = ""
        blank_count = 0
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_char = stripped[:4] if stripped.startswith("````") else "```"
                    fence_lang = stripped[len(fence_char):].strip().lower()
                elif stripped.startswith(fence_char):
                    in_fence = False
                    fence_lang = ""
                blank_count = 0
                out_lines.append(_ANSI_RE.sub("", line).rstrip())
                continue
            if in_fence:
                if fence_lang == "ansi":
                    out_lines.append(sanitize_ansi_sgr_line(line))
                else:
                    out_lines.append(_ANSI_RE.sub("", line).rstrip())
                continue
            clean_line = _ANSI_RE.sub("", line)
            clean_stripped = clean_line.strip()
            if not clean_stripped:
                blank_count += 1
                if blank_count <= 1 and out_lines:
                    out_lines.append("")
                continue
            blank_count = 0
            # Keep list indentation (2+ leading spaces before list marker), trim accidental single leading space
            if re.match(r"^\s{2,}(?:[-*+] |\d+\. )", clean_line):
                out_lines.append(clean_line.rstrip())
            else:
                out_lines.append(clean_line.lstrip().rstrip())
        return "\n".join(out_lines).strip()


def html_to_markdown(fragment: str, *, base_url: str = "https://www.nodeseek.com") -> str:
    """Convert rendered post HTML into clean Markdown text."""
    parser = _HtmlToMarkdownParser(base_url=base_url)
    parser.feed(fragment)
    parser.close()
    return parser.get_markdown()


_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def extract_images_from_markdown(
    md_text: str,
    *,
    base_url: str = "https://www.nodeseek.com",
    floor: str = "",
    start_index: int = 1,
) -> list[PostImage]:
    """Extract non-sticker PostImage entries from Markdown image syntax ![alt](url)."""
    if not md_text or "![" not in md_text:
        return []
    images: list[PostImage] = []
    idx = start_index
    in_fence = False
    for line in md_text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in _MD_IMAGE_RE.finditer(line):
            alt = m.group(1).strip()
            raw_url = m.group(2).strip()
            if not raw_url or raw_url.startswith("data:") or is_sticker_image(raw_url):
                continue
            url = unwrap_nodeseek_url(raw_url, base_url=base_url)
            images.append(PostImage(index=idx, url=url, alt=alt, floor=floor))
            idx += 1
    return images


def _has_class(attrs: dict[str, str], target: str) -> bool:
    classes = attrs.get("class", "").split()
    return target in classes


class _NodeSeekPostParser(HTMLParser):
    """DOM parser for NodeSeek post pages (/post-{id}-{page})."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.page_title = ""
        self.h1_title = ""
        self.h1_link_title = ""
        self.category = ""
        self.temp_script_text = ""
        self.max_page = 1
        self.items: list[dict[str, Any]] = []
        self.standalone_articles: list[str] = []

        self._in_title = False
        self._in_h1 = False
        self._in_h1_link = False
        self._in_temp_script = False
        self._depth = 0

        # Active content-item state
        self._item_depth: int | None = None
        self._cur_item: dict[str, Any] | None = None

        # Active sub-element capture inside content-item
        self._capture_author_depth: int | None = None
        self._author_buf: list[str] = []

        self._capture_floor_depth: int | None = None
        self._floor_buf: list[str] = []

        self._capture_time_depth: int | None = None
        self._time_buf: list[str] = []
        self._time_attr: str = ""

        # Active article.post-content raw HTML capture
        self._article_depth: int | None = None
        self._article_buf: list[str] = []

        # Category capture inside .content-category
        self._in_category_depth: int | None = None

    def _raw_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        parts = [tag]
        for k, v in attrs:
            if v is None:
                parts.append(k)
            else:
                escaped = html.escape(v, quote=True)
                parts.append(f'{k}="{escaped}"')
        return "<" + " ".join(parts) + ">"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if self._article_depth is not None:
            self._article_buf.append(self._raw_starttag(tag_l, attrs))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        is_void = tag_l in self.VOID_TAGS

        # If currently recording inside <article class="post-content">, capture inner HTML
        if self._article_depth is not None:
            if not is_void:
                self._depth += 1
            self._article_buf.append(self._raw_starttag(tag_l, attrs))
            return

        if is_void:
            return

        self._depth += 1

        if tag_l == "title":
            self._in_title = True
        elif tag_l == "h1" and not self.h1_title:
            self._in_h1 = True
        elif self._in_h1 and tag_l == "a" and _has_class(attr_map, "post-title-link") and not self.h1_link_title:
            self._in_h1_link = True
        elif tag_l == "script" and attr_map.get("id") == "temp-script":
            self._in_temp_script = True

        # Detect pagination links like /post-12345-3
        if tag_l == "a":
            href = attr_map.get("href", "")
            m = _POST_ID_RE.search(href)
            if m and m.group(2):
                try:
                    self.max_page = max(self.max_page, int(m.group(2)))
                except ValueError:
                    pass
            # Detect post category link inside .content-category
            if self._in_category_depth is not None and not self.category:
                cm = re.search(r"/categories/([a-zA-Z0-9_-]+)", href)
                if cm:
                    self.category = cm.group(1)

        if _has_class(attr_map, "content-category") and self._in_category_depth is None:
            self._in_category_depth = self._depth

        # Start of a floor / post item
        if self._item_depth is None and _has_class(attr_map, "content-item"):
            self._item_depth = self._depth
            self._cur_item = {
                "floor": "",
                "author": "",
                "author_id": None,
                "time": "",
                "html": "",
                "is_op": _has_class(attr_map, "op-item") or False,
            }
            return

        # Start of <article class="post-content"> (either inside or outside content-item)
        if tag_l == "article" and _has_class(attr_map, "post-content"):
            self._article_depth = self._depth
            self._article_buf = []
            return

        # Metadata inside content-item
        if self._cur_item is not None:
            href_val = attr_map.get("href", "")
            sp_m = _SPACE_RE.search(href_val) if tag_l == "a" else None
            if sp_m and self._cur_item.get("author_id") is None:
                try:
                    self._cur_item["author_id"] = int(sp_m.group(1))
                except ValueError:
                    pass
            if _has_class(attr_map, "author-name") and not self._cur_item["author"]:
                self._capture_author_depth = self._depth
                self._author_buf = []
            elif (
                sp_m is not None
                and not self._cur_item["author"]
                and self._capture_author_depth is None
                and not attr_map.get("title")
            ):
                self._capture_author_depth = self._depth
                self._author_buf = []

            if _has_class(attr_map, "floor-link") and not self._cur_item["floor"]:
                self._capture_floor_depth = self._depth
                self._floor_buf = []

            if tag_l == "time" and not self._cur_item["time"]:
                self._capture_time_depth = self._depth
                self._time_buf = []
                self._time_attr = attr_map.get("title") or attr_map.get("datetime") or ""

            if _has_class(attr_map, "is-poster") or _has_class(attr_map, "post-author"):
                self._cur_item["is_op"] = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self.VOID_TAGS:
            return

        if self._article_depth is not None:
            if self._depth == self._article_depth and tag_l == "article":
                frag = "".join(self._article_buf)
                if self._cur_item is not None and not self._cur_item["html"]:
                    self._cur_item["html"] = frag
                else:
                    self.standalone_articles.append(frag)
                self._article_depth = None
                self._article_buf = []
            else:
                self._article_buf.append(f"</{tag_l}>")
            self._depth = max(0, self._depth - 1)
            return

        if tag_l == "title":
            self._in_title = False
        elif tag_l == "a" and self._in_h1_link:
            self._in_h1_link = False
        elif tag_l == "h1":
            self._in_h1 = False
            self._in_h1_link = False
        elif tag_l == "script" and self._in_temp_script:
            self._in_temp_script = False

        if self._in_category_depth == self._depth:
            self._in_category_depth = None

        if self._capture_author_depth == self._depth and self._cur_item is not None:
            text = html.unescape("".join(self._author_buf)).strip()
            if text:
                self._cur_item["author"] = text
            self._capture_author_depth = None
            self._author_buf = []

        if self._capture_floor_depth == self._depth and self._cur_item is not None:
            text = html.unescape("".join(self._floor_buf)).strip()
            if text:
                self._cur_item["floor"] = text
            self._capture_floor_depth = None
            self._floor_buf = []

        if self._capture_time_depth == self._depth and self._cur_item is not None:
            text = html.unescape("".join(self._time_buf)).strip()
            self._cur_item["time"] = self._time_attr or text
            self._capture_time_depth = None
            self._time_buf = []
            self._time_attr = ""

        if self._item_depth == self._depth and self._cur_item is not None:
            if self._cur_item["html"] or self._cur_item["author"]:
                self.items.append(self._cur_item)
            self._cur_item = None
            self._item_depth = None

        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._article_depth is not None:
            self._article_buf.append(data)
            return
        if self._in_temp_script:
            self.temp_script_text += data
            return
        if self._in_title:
            self.page_title += data
        if self._in_h1:
            self.h1_title += data
        if self._in_h1_link:
            self.h1_link_title += data
        if self._capture_author_depth is not None:
            self._author_buf.append(data)
        if self._capture_floor_depth is not None:
            self._floor_buf.append(data)
        if self._capture_time_depth is not None:
            self._time_buf.append(data)

    def handle_entityref(self, name: str) -> None:
        text = f"&{name};"
        if self._article_depth is not None:
            self._article_buf.append(text)
        else:
            self.handle_data(html.unescape(text))

    def handle_charref(self, name: str) -> None:
        text = f"&#{name};"
        if self._article_depth is not None:
            self._article_buf.append(text)
        else:
            self.handle_data(html.unescape(text))


def _extract_embedded_config(script_text: str) -> dict[str, Any]:
    """Try decoding base64 JSON embedded in script#temp-script if present."""
    raw = script_text.strip()
    if not raw:
        return {}
    candidates = [raw]
    for m in re.finditer(r"""["']([A-Za-z0-9+/=_-]{40,})["']""", raw):
        candidates.append(m.group(1))
    for b64 in candidates:
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            decoded = base64.b64decode(padded).decode("utf-8")
            obj = json.loads(decoded)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return {}


def parse_user_from_embedded(embedded: dict[str, Any]) -> UserProfile | None:
    """Extract logged-in user profile from NodeSeek embedded __config__ JSON."""
    user = embedded.get("user")
    if not isinstance(user, dict):
        return None
    member_id = user.get("member_id") or user.get("memberId") or user.get("id")
    username = (
        user.get("member_name")
        or user.get("memberName")
        or user.get("username")
        or user.get("name")
        or ""
    )
    if not member_id and not username:
        return None
    rank_val = user.get("rank")
    coin_val = user.get("coin")
    stardust_val = user.get("stardust")
    unread_raw = user.get("unViewedCount")
    if unread_raw is None:
        unread_raw = user.get("unreadCount")
    unread_counts = parse_unread_counts(unread_raw)
    n_post_val = user.get("nPost")
    n_comment_val = user.get("nComment")
    follows_val = user.get("follows")
    fans_val = user.get("fans")
    col_val = user.get("collectionCount")
    return UserProfile(
        member_id=int(member_id) if str(member_id or "").isdigit() else 0,
        username=str(username or f"UID:{member_id}"),
        rank=int(rank_val) if isinstance(rank_val, (int, float)) else 0,
        coin=int(coin_val) if isinstance(coin_val, (int, float)) else None,
        stardust=int(stardust_val) if isinstance(stardust_val, (int, float)) else None,
        unread_count=unread_counts.total,
        unread_counts=unread_counts,
        is_admin=bool(user.get("isAdmin", False)),
        n_post=int(n_post_val) if isinstance(n_post_val, (int, float)) else None,
        n_comment=int(n_comment_val) if isinstance(n_comment_val, (int, float)) else None,
        follows=int(follows_val) if isinstance(follows_val, (int, float)) else None,
        fans=int(fans_val) if isinstance(fans_val, (int, float)) else None,
        collection_count=int(col_val) if isinstance(col_val, (int, float)) else None,
        created_at=str(user.get("created_at") or ""),
        created_at_str=str(user.get("created_at_str") or ""),
        bio=clean_text(str(user.get("bio") or "")),
        readme=str(user.get("readme") or "").strip(),
    )


_BJT_TZ = timezone(timedelta(hours=8))


def parse_credit_entries(raw_rows: list[Any]) -> list[CreditEntry]:
    """Parse rows from /api/account/credit/page-N ([delta, balance, reason, iso_ts])."""
    entries: list[CreditEntry] = []
    for row in raw_rows:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        try:
            delta = int(row[0])
            balance = int(row[1])
        except (TypeError, ValueError):
            continue
        reason = str(row[2] or "").strip()
        ts_raw = str(row[3] or "").strip()
        time_bjt = ts_raw
        date_bjt = ""
        if ts_raw:
            try:
                fixed = ts_raw[:-1] + "+00:00" if ts_raw.endswith("Z") else ts_raw
                dt = datetime.fromisoformat(fixed)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt_bjt = dt.astimezone(_BJT_TZ)
                date_bjt = dt_bjt.strftime("%Y-%m-%d")
                time_bjt = dt_bjt.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        entries.append(
            CreditEntry(
                delta=delta,
                balance=balance,
                reason=reason,
                timestamp_utc=ts_raw,
                time_local=time_bjt,
                date_bjt=date_bjt,
            )
        )
    return entries


def build_account_dashboard(
    user: UserProfile,
    entries: list[CreditEntry],
    *,
    today_bjt: str | None = None,
) -> AccountDashboard:
    """Summarize today's (UTC+8) drumstick earnings, posts, comments, and check-in from credit entries."""
    today = today_bjt or datetime.now(_BJT_TZ).strftime("%Y-%m-%d")
    dash = AccountDashboard(user=user, date_bjt=today, recent_entries=entries[:20])

    for e in entries:
        if e.date_bjt != today:
            continue
        dash.today_entries.append(e)
        dash.today_net += e.delta
        if e.delta > 0:
            dash.today_gain += e.delta
        elif e.delta < 0:
            dash.today_spend += abs(e.delta)

        reason = e.reason
        if "签到" in reason and e.delta >= 0:
            dash.today_checked_in = True
            dash.today_checkin_gain += e.delta
        elif "发帖" in reason and e.delta > 0:
            dash.today_posts += 1
            dash.today_post_gain += e.delta
        elif ("回帖" in reason or "评论" in reason) and e.delta > 0:
            dash.today_comments += 1
            dash.today_comment_gain += e.delta
        elif e.delta > 0:
            dash.today_other_gain += e.delta

    return dash


def extract_user_from_html(html_text: str) -> UserProfile | None:
    """Extract logged-in user profile from any NodeSeek HTML page containing #temp-script."""
    m = re.search(r'<script[^>]+id=["\']temp-script["\'][^>]*>(.*?)</script>', html_text, re.S | re.I)
    if not m:
        return None
    embedded = _extract_embedded_config(m.group(1))
    return parse_user_from_embedded(embedded)


def parse_post_html(html_text: str, post_id: int, page: int = 1, base_url: str = "https://www.nodeseek.com") -> PostDetail:
    """Parse a NodeSeek post HTML page into PostDetail."""
    parser = _NodeSeekPostParser()
    parser.feed(html_text)
    parser.close()

    embedded = _extract_embedded_config(parser.temp_script_text)
    post_data = embedded.get("postData") if isinstance(embedded.get("postData"), dict) else {}
    current_user = parse_user_from_embedded(embedded)

    title = clean_text(parser.h1_link_title) or clean_text(parser.h1_title)
    if not title and isinstance(post_data.get("title"), str):
        title = clean_text(post_data["title"])
    if not title:
        raw_t = clean_text(parser.page_title)
        title = re.sub(r"\s*[-|]\s*NodeSeek\s*$", "", raw_t, flags=re.I)

    category = parser.category or str(post_data.get("category", "") or "")
    embedded_comments = post_data.get("comments") if isinstance(post_data.get("comments"), list) else []
    floors: list[PostFloor] = []
    next_img_idx = 1

    if parser.items:
        embedded_by_floor: dict[int, dict[str, Any]] = {}
        for ec in embedded_comments:
            if isinstance(ec, dict):
                fi = ec.get("floorIndex")
                if isinstance(fi, int):
                    embedded_by_floor[fi] = ec
        for idx, item in enumerate(parser.items):
            raw_html = item["html"] or ""
            content = html_to_markdown(raw_html, base_url=base_url) if raw_html else ""
            floor_label = item["floor"] or (f"#{idx}" if page == 1 else f"#{(page - 1) * 10 + idx}")
            is_op = bool(item["is_op"] or (page == 1 and idx == 0) or floor_label == "#0")
            cid = None
            raw_md = ""
            is_me = False
            like_count = 0
            liked = False
            author_id: int | None = item.get("author_id")
            ec_obj: dict[str, Any] | None = None
            fm = re.search(r"(\d+)", floor_label)
            if fm:
                ec_obj = embedded_by_floor.get(int(fm.group(1)))
            if ec_obj is None and idx < len(embedded_comments) and isinstance(embedded_comments[idx], dict):
                ec_obj = embedded_comments[idx]
            if ec_obj is not None:
                raw_cid = ec_obj.get("commentId")
                if isinstance(raw_cid, int):
                    cid = raw_cid
                elif isinstance(raw_cid, str) and raw_cid.isdigit():
                    cid = int(raw_cid)
                if isinstance(ec_obj.get("markdown"), str):
                    raw_md = ec_obj["markdown"]
                raw_like_count = ec_obj.get("likeCount")
                if isinstance(raw_like_count, (int, float)):
                    like_count = max(0, int(raw_like_count))
                elif isinstance(raw_like_count, str) and raw_like_count.isdigit():
                    like_count = int(raw_like_count)
                liked = bool(ec_obj.get("liked", False))
                poster_obj = ec_obj.get("poster")
                if isinstance(poster_obj, dict):
                    is_me = bool(poster_obj.get("isMe", False))
                    p_uid = poster_obj.get("uid") or poster_obj.get("member_id")
                    if isinstance(p_uid, int) and p_uid > 0:
                        author_id = p_uid
                    elif isinstance(p_uid, str) and p_uid.isdigit():
                        author_id = int(p_uid)
            if not is_me and current_user is not None and current_user.username and item["author"] == current_user.username:
                is_me = True
            imgs = extract_images_from_markdown(
                content,
                base_url=base_url,
                floor=floor_label,
                start_index=next_img_idx,
            )
            next_img_idx += len(imgs)
            floors.append(
                PostFloor(
                    floor=floor_label,
                    author=item["author"] or "未知用户",
                    time_str=item["time"],
                    content=content,
                    is_op=is_op,
                    comment_id=cid,
                    images=imgs,
                    raw_markdown=raw_md,
                    is_me=is_me,
                    author_id=author_id,
                    like_count=like_count,
                    liked=liked,
                )
            )
    elif parser.standalone_articles:
        for idx, frag in enumerate(parser.standalone_articles):
            floor_label = f"#{idx}"
            content = html_to_markdown(frag, base_url=base_url)
            imgs = extract_images_from_markdown(
                content,
                base_url=base_url,
                floor=floor_label,
                start_index=next_img_idx,
            )
            next_img_idx += len(imgs)
            floors.append(
                PostFloor(
                    floor=floor_label,
                    author="未知用户",
                    time_str="",
                    content=content,
                    is_op=(page == 1 and idx == 0),
                    images=imgs,
                )
            )

    op_raw = post_data.get("op")
    op_author_from_meta = ""
    op_author_id: int | None = floors[0].author_id if floors and page == 1 else None
    if isinstance(op_raw, dict):
        op_author_from_meta = str(op_raw.get("name") or op_raw.get("username") or "").strip()
        if op_author_id is None:
            op_uid_raw = op_raw.get("uid") or op_raw.get("member_id")
            if isinstance(op_uid_raw, int) and op_uid_raw > 0:
                op_author_id = op_uid_raw
            elif isinstance(op_uid_raw, str) and op_uid_raw.isdigit() and int(op_uid_raw) > 0:
                op_author_id = int(op_uid_raw)
    elif isinstance(op_raw, str):
        op_author_from_meta = op_raw.strip()
    if not op_author_from_meta:
        op_author_from_meta = str(post_data.get("author", "") or "").strip()

    op_author = floors[0].author if floors and page == 1 else op_author_from_meta
    if not op_author:
        op_author = op_author_from_meta

    # Ensure OP replies on subsequent pages are reliably tagged even if HTML omits .is-poster
    if op_author_id is not None or (op_author and op_author != "未知用户"):
        for fl in floors:
            if fl.is_op:
                continue
            if op_author_id is not None and fl.author_id == op_author_id:
                fl.is_op = True
            elif op_author and op_author != "未知用户" and fl.author == op_author:
                fl.is_op = True

    pub_date = floors[0].time_str if floors and page == 1 else ""
    page_count_embedded = post_data.get("postPageCount")
    total_pages = max(
        page,
        parser.max_page,
        int(page_count_embedded) if isinstance(page_count_embedded, (int, float)) else 1,
    )
    views_val = post_data.get("views")
    views = int(views_val) if isinstance(views_val, (int, float)) else None
    locked = bool(post_data.get("locked", False))
    raw_rank = post_data.get("rank")
    rank_val = normalize_post_rank(raw_rank) if raw_rank is not None else 0
    rank = rank_val if rank_val is not None else 0

    lotteries = extract_lotteries_from_floors(floors, post_id=post_id, base_url=base_url)

    return PostDetail(
        post_id=post_id,
        page=page,
        title=title or f"帖子 #{post_id}",
        author=op_author or "未知用户",
        category=category,
        link=f"{base_url.rstrip('/')}/post-{post_id}-{page}",
        pub_date=pub_date,
        total_pages=total_pages,
        views=views,
        locked=locked,
        rank=rank,
        floors=floors,
        source="web",
        current_user=current_user,
        author_id=op_author_id,
        lotteries=lotteries,
    )


def format_count(n: int | None) -> str:
    if n is None:
        return ""
    if n >= 10000:
        return f"{n / 10000:.1f}w"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _parse_iso_timestamp(iso_str: str) -> tuple[float, str]:
    raw = iso_str.strip()
    if not raw:
        return 0.0, ""
    try:
        fixed = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(fixed)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp(), dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0.0, raw


class _NodeSeekListParser(HTMLParser):
    """DOM parser for NodeSeek main-site post listing pages (/page-N, /categories/{cat}/page-N)."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, Any]] = []
        self.max_page: int = 1
        self.selected_sort: str = ""
        self.temp_script_text: str = ""

        self._depth = 0
        self._in_temp_script = False

        self._item_depth: int | None = None
        self._cur: dict[str, Any] | None = None

        self._in_title_div_depth: int | None = None
        self._cap_title_depth: int | None = None
        self._title_buf: list[str] = []

        self._in_author_depth: int | None = None
        self._cap_author_depth: int | None = None
        self._author_buf: list[str] = []

        self._in_views_depth: int | None = None
        self._views_buf: list[str] = []

        self._in_comments_depth: int | None = None
        self._comments_buf: list[str] = []

        self._in_last_commenter_depth: int | None = None
        self._cap_last_commenter_depth: int | None = None
        self._last_commenter_buf: list[str] = []

        self._cap_time_depth: int | None = None
        self._time_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in self.VOID_TAGS:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        self._depth += 1

        if tag_l == "script" and attr_map.get("id") == "temp-script":
            self._in_temp_script = True
            return

        # Pagination links: /page-100, /categories/tech/page-100, or /search?q=...&page=100, and active sort tab
        if tag_l == "a" and self._item_depth is None:
            data_sort = attr_map.get("data-sort", "")
            if data_sort in ("postTime", "replyTime") and _has_class(attr_map, "selected"):
                self.selected_sort = data_sort
            href = attr_map.get("href", "")
            pm = re.search(r"/page-(\d+)(?:\b|$)", href)
            if not pm and "/search" in href:
                pm = re.search(r"[?&]page=(\d+)(?:&|$)", href)
            if pm:
                try:
                    self.max_page = max(self.max_page, int(pm.group(1)))
                except ValueError:
                    pass

        if tag_l == "li" and self._item_depth is None and _has_class(attr_map, "post-list-item"):
            self._item_depth = self._depth
            self._cur = {
                "post_id": 0,
                "title": "",
                "link": "",
                "author": "",
                "author_id": None,
                "category": "",
                "views": None,
                "comments": None,
                "pinned": False,
                "last_commenter": "",
                "time_title": "",
                "datetime": "",
                "time_text": "",
            }
            return

        if self._cur is None:
            return

        if _has_class(attr_map, "post-title"):
            self._in_title_div_depth = self._depth
        elif self._in_title_div_depth is not None:
            if tag_l == "a" and not self._cur["post_id"]:
                href = attr_map.get("href", "")
                pid, _ = extract_post_id(href)
                if pid:
                    self._cur["post_id"] = pid
                    self._cur["link"] = href
                    self._cap_title_depth = self._depth
                    self._title_buf = []
            if attr_map.get("title") == "置顶" or _has_class(attr_map, "pined"):
                self._cur["pinned"] = True

        if _has_class(attr_map, "info-author"):
            self._in_author_depth = self._depth
        elif self._in_author_depth is not None and tag_l == "a" and not self._cur["author"]:
            self._cap_author_depth = self._depth
            self._author_buf = []
            sp_m = _SPACE_RE.search(attr_map.get("href", ""))
            if sp_m:
                try:
                    self._cur["author_id"] = int(sp_m.group(1))
                except ValueError:
                    pass

        if _has_class(attr_map, "info-views"):
            self._in_views_depth = self._depth
            self._views_buf = []
        elif self._in_views_depth is not None and attr_map.get("title"):
            m = re.search(r"(\d+)", attr_map["title"])
            if m and self._cur["views"] is None:
                self._cur["views"] = int(m.group(1))

        if _has_class(attr_map, "info-comments-count"):
            self._in_comments_depth = self._depth
            self._comments_buf = []
            if attr_map.get("title"):
                m = re.search(r"(\d+)", attr_map["title"])
                if m:
                    self._cur["comments"] = int(m.group(1))

        if _has_class(attr_map, "info-last-commenter"):
            self._in_last_commenter_depth = self._depth
        elif self._in_last_commenter_depth is not None and tag_l == "a" and not self._cur["last_commenter"]:
            self._cap_last_commenter_depth = self._depth
            self._last_commenter_buf = []

        if tag_l == "time" and not self._cur["datetime"]:
            self._cur["time_title"] = attr_map.get("title", "")
            self._cur["datetime"] = attr_map.get("datetime", "")
            self._cap_time_depth = self._depth
            self._time_buf = []

        if tag_l == "a" and _has_class(attr_map, "post-category"):
            cm = re.search(r"/categories/([a-zA-Z0-9_-]+)", attr_map.get("href", ""))
            if cm:
                self._cur["category"] = cm.group(1)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self.VOID_TAGS:
            return

        if tag_l == "script" and self._in_temp_script:
            self._in_temp_script = False

        if self._cur is not None:
            if self._cap_title_depth == self._depth:
                self._cur["title"] = clean_text("".join(self._title_buf))
                self._cap_title_depth = None
                self._title_buf = []
            if self._in_title_div_depth == self._depth:
                self._in_title_div_depth = None

            if self._cap_author_depth == self._depth:
                self._cur["author"] = clean_text("".join(self._author_buf))
                self._cap_author_depth = None
                self._author_buf = []
            if self._in_author_depth == self._depth:
                self._in_author_depth = None

            if self._in_views_depth == self._depth:
                if self._cur["views"] is None:
                    m = re.search(r"(\d+)", "".join(self._views_buf))
                    if m:
                        self._cur["views"] = int(m.group(1))
                self._in_views_depth = None
                self._views_buf = []

            if self._in_comments_depth == self._depth:
                if self._cur["comments"] is None:
                    m = re.search(r"(\d+)", "".join(self._comments_buf))
                    if m:
                        self._cur["comments"] = int(m.group(1))
                self._in_comments_depth = None
                self._comments_buf = []

            if self._cap_last_commenter_depth == self._depth:
                self._cur["last_commenter"] = clean_text("".join(self._last_commenter_buf))
                self._cap_last_commenter_depth = None
                self._last_commenter_buf = []
            if self._in_last_commenter_depth == self._depth:
                self._in_last_commenter_depth = None

            if self._cap_time_depth == self._depth:
                self._cur["time_text"] = clean_text("".join(self._time_buf))
                self._cap_time_depth = None
                self._time_buf = []

            if self._item_depth == self._depth:
                if self._cur["post_id"] and self._cur["title"]:
                    self.items.append(self._cur)
                self._cur = None
                self._item_depth = None

        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._in_temp_script:
            self.temp_script_text += data
            return
        if self._cap_title_depth is not None:
            self._title_buf.append(data)
        if self._cap_author_depth is not None:
            self._author_buf.append(data)
        if self._in_views_depth is not None:
            self._views_buf.append(data)
        if self._in_comments_depth is not None:
            self._comments_buf.append(data)
        if self._cap_last_commenter_depth is not None:
            self._last_commenter_buf.append(data)
        if self._cap_time_depth is not None:
            self._time_buf.append(data)


def parse_post_list_html(
    html_text: str,
    *,
    page: int = 1,
    category: str = "",
    sort_by: str = "",
    base_url: str = "https://www.nodeseek.com",
    source: str = "web",
    keyword: str = "",
) -> PostListPage:
    """Parse a NodeSeek main-site post listing page into PostListPage."""
    parser = _NodeSeekListParser()
    parser.feed(html_text)
    parser.close()

    embedded = _extract_embedded_config(parser.temp_script_text)
    current_user = parse_user_from_embedded(embedded)
    base = base_url.rstrip("/")

    posts: list[PostSummary] = []
    for item in parser.items:
        pid = int(item["post_id"])
        link = item["link"]
        if link.startswith("/"):
            link = f"{base}{link}"
        elif not link:
            link = f"{base}/post-{pid}-1"

        ts, iso_local = _parse_iso_timestamp(item["datetime"])
        pub_date = item["time_title"] or iso_local or item["time_text"]
        cat = item["category"] or category
        posts.append(
            PostSummary(
                post_id=pid,
                title=item["title"],
                author=item["author"] or "未知用户",
                category=cat,
                link=link,
                pub_date=pub_date,
                pub_timestamp=ts,
                views=item["views"],
                comments_count=item["comments"],
                pinned=bool(item["pinned"]),
                last_commenter=item["last_commenter"],
                author_id=item.get("author_id"),
            )
        )

    return PostListPage(
        posts=posts,
        page=page,
        total_pages=max(page, parser.max_page),
        category=category,
        source=source,
        sort_by=parser.selected_sort or sort_by or "replyTime",
        current_user=current_user,
        keyword=keyword,
    )


def parse_notification_items(raw_rows: list[Any], *, kind: str) -> list[NotificationItem]:
    """Parse /api/notification/at-me/list or /api/notification/reply-to-me/list data rows."""
    items: list[NotificationItem] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        try:
            nid = int(row.get("id", 0))
            post_id = int(row.get("post_id", 0))
        except (TypeError, ValueError):
            continue
        if not nid:
            continue
        comment_id = int(row.get("comment_id", 0)) if str(row.get("comment_id", "")).isdigit() else 0
        floor_id = int(row.get("floor_id", 0)) if str(row.get("floor_id", "")).isdigit() else 0
        commenter_id = int(row.get("commenter_id", 0)) if str(row.get("commenter_id", "")).isdigit() else 0
        created_at = str(row.get("created_at") or "").strip()
        ts, time_local = _parse_iso_timestamp(created_at)
        items.append(
            NotificationItem(
                id=nid,
                kind=kind,
                viewed=bool(row.get("viewed", 0)),
                comment_id=comment_id,
                floor_id=floor_id,
                post_id=post_id,
                title=clean_text(str(row.get("title") or f"帖子 #{post_id}")),
                commenter_id=commenter_id,
                commenter_name=clean_text(str(row.get("commenter_name") or f"UID:{commenter_id}")),
                created_at=created_at,
                created_ts=ts,
                time_local=time_local,
            )
        )
    return items


def parse_message_conversations(
    raw_rows: list[Any],
    *,
    my_uid: int | None = None,
) -> list[MessageConversation]:
    """Parse /api/notification/message/list msgArray into deduplicated conversations sorted newest-first."""
    by_peer: dict[int, MessageConversation] = {}
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        try:
            sender_id = int(row.get("sender_id", 0))
            receiver_id = int(row.get("receiver_id", 0))
        except (TypeError, ValueError):
            continue
        if not sender_id and not receiver_id:
            continue
        sender_name = clean_text(str(row.get("sender_name") or f"UID:{sender_id}"))
        receiver_name = clean_text(str(row.get("receiver_name") or f"UID:{receiver_id}"))

        if my_uid and sender_id == my_uid:
            peer_id = receiver_id
            peer_name = receiver_name
            last_from_me = True
        elif my_uid and receiver_id == my_uid:
            peer_id = sender_id
            peer_name = sender_name
            last_from_me = False
        else:
            peer_id = sender_id
            peer_name = sender_name
            last_from_me = False

        created_at = str(row.get("created_at") or "").strip()
        ts, time_local = _parse_iso_timestamp(created_at)
        content = str(row.get("content") or "").strip()
        latest_id = int(row.get("max_id") or row.get("id") or 0)
        viewed = True if last_from_me else bool(row.get("viewed", 0))

        conv = MessageConversation(
            peer_id=peer_id,
            peer_name=peer_name,
            latest_id=latest_id,
            latest_content=content,
            latest_preview=clean_markdown_preview(content),
            latest_created_at=created_at,
            latest_ts=ts,
            time_local=time_local,
            viewed=viewed,
            last_from_me=last_from_me,
        )
        existing = by_peer.get(peer_id)
        if existing is None or conv.latest_ts > existing.latest_ts or (
            conv.latest_ts == existing.latest_ts and conv.latest_id > existing.latest_id
        ):
            # Preserve unread state if any row in this conversation is unread
            if existing is not None and not existing.viewed:
                conv.viewed = False
            by_peer[peer_id] = conv
        elif not conv.viewed:
            existing.viewed = False

    return sorted(by_peer.values(), key=lambda c: (c.latest_ts, c.latest_id), reverse=True)


def parse_message_thread(payload: dict[str, Any]) -> MessageThread:
    """Parse /api/notification/message/with/{uid} JSON payload into MessageThread."""
    talk_to = payload.get("talkTo") if isinstance(payload.get("talkTo"), dict) else {}
    peer_id = int(talk_to.get("member_id") or 0)
    peer_name = clean_text(str(talk_to.get("member_name") or f"UID:{peer_id}"))
    rank_val = talk_to.get("rank")
    peer_rank = int(rank_val) if isinstance(rank_val, (int, float)) else 0

    msgs: list[PrivateMessage] = []
    raw_rows = payload.get("msgArray") if isinstance(payload.get("msgArray"), list) else []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        try:
            mid = int(row.get("id", 0))
            sender_id = int(row.get("sender_id", 0))
            receiver_id = int(row.get("receiver_id", 0))
        except (TypeError, ValueError):
            continue
        created_at = str(row.get("created_at") or "").strip()
        ts, time_local = _parse_iso_timestamp(created_at)
        msgs.append(
            PrivateMessage(
                id=mid,
                sender_id=sender_id,
                receiver_id=receiver_id,
                viewed=bool(row.get("viewed", 0)),
                content=str(row.get("content") or ""),
                created_at=created_at,
                created_ts=ts,
                time_local=time_local,
                is_markdown=bool(row.get("is_markdown", 1)),
            )
        )
    msgs.sort(key=lambda m: (m.created_ts, m.id))
    return MessageThread(peer_id=peer_id, peer_name=peer_name, peer_rank=peer_rank, messages=msgs)


def format_relative_time(ts: float, now: float | None = None) -> str:
    if ts <= 0:
        return ""
    cur = now if now is not None else datetime.now(timezone.utc).timestamp()
    diff = int(cur - ts)
    if diff < 0:
        return "刚刚"
    if diff < 60:
        return f"{diff}秒前"
    if diff < 3600:
        return f"{diff // 60}分钟前"
    if diff < 86400:
        return f"{diff // 3600}小时前"
    if diff < 86400 * 30:
        return f"{diff // 86400}天前"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
