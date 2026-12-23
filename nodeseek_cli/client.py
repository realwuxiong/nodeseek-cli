"""Standard HTTP client for NodeSeek RSS, post pages, and daily attendance API."""

from __future__ import annotations

import gzip
import json
import secrets
import string
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from nodeseek_cli.config import Config
from nodeseek_cli.parsers import (
    DRAND_CHAIN_HASH,
    AccountDashboard,
    CreditEntry,
    LotteryInfo,
    MessageConversation,
    MessageThread,
    NotificationItem,
    POSTABLE_CATEGORIES,
    PostDetail,
    PostListPage,
    PostSummary,
    UnreadCounts,
    UserComment,
    UserDiscussion,
    UserProfile,
    apply_lottery_draw_data,
    build_account_dashboard,
    drand_round_for_time_ms,
    extract_post_id,
    extract_user_from_html,
    normalize_category,
    normalize_post_rank,
    parse_credit_entries,
    parse_message_conversations,
    parse_message_thread,
    parse_notification_items,
    parse_post_html,
    parse_post_list_html,
    parse_rss_feed,
    parse_unread_counts,
    parse_user_comments,
    parse_user_discussions,
    parse_user_from_embedded,
)


class NodeSeekError(Exception):
    """Base error for NodeSeek CLI operations."""


class CloudflareChallengeError(NodeSeekError):
    """Raised when NodeSeek responds with a Cloudflare verification challenge."""


class AuthRequiredError(NodeSeekError):
    """Raised when Cookie is missing or expired."""


@dataclass
class CheckinResult:
    status: str  # "success" | "already" | "unauthorized" | "error"
    message: str
    gain: int | None = None
    current: int | None = None
    random_mode: bool = True
    http_status: int = 200
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CommentResult:
    status: str  # "success" | "unauthorized" | "error"
    message: str
    redirect: str = ""
    redirect_hash: str = ""
    http_status: int = 200
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CreatePostResult:
    status: str  # "success" | "unauthorized" | "error"
    message: str
    post_id: int | None = None
    redirect: str = ""
    redirect_hash: str = ""
    http_status: int = 200
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EditResult:
    status: str  # "success" | "unauthorized" | "error"
    message: str
    target: str = "post"  # "post" | "comment"
    post_id: int | None = None
    comment_id: int | None = None
    http_status: int = 200
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FreeLikeQuota:
    max_free_like: int = 0
    free_like_used: int = 0
    http_status: int = 200
    raw: dict[str, Any] | None = None

    @property
    def remaining(self) -> int:
        return max(0, self.max_free_like - self.free_like_used)

    @property
    def is_free(self) -> bool:
        return self.remaining > 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["remaining"] = self.remaining
        data["is_free"] = self.is_free
        return data


@dataclass
class LikeResult:
    status: str  # "success" | "already" | "unauthorized" | "error"
    message: str
    comment_id: int | None = None
    post_id: int | None = None
    current: int | None = None
    coin: int | None = None
    was_free: bool | None = None
    http_status: int = 200
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LoginStatus:
    logged_in: bool
    state: str  # "logged_in" | "unconfigured" | "expired" | "cloudflare" | "error"
    user: UserProfile | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "state": self.state,
            "user": self.user.to_dict() if self.user else None,
            "message": self.message,
        }


def _random_csrf_token(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _is_cloudflare_challenge(status: int, headers: Any, body: str) -> bool:
    if headers is not None:
        cf_mitigated = headers.get("cf-mitigated", "")
        if cf_mitigated and "challenge" in cf_mitigated.lower():
            return True
    if status in (403, 503):
        low = body.lower()
        markers = (
            "challenges.cloudflare.com",
            "cf-challenge",
            "_cf_chl_opt",
            "<title>just a moment...</title>",
            "enable javascript and cookies to continue",
        )
        if any(m in low for m in markers):
            return True
    return False


def _decode_body(raw_bytes: bytes, content_encoding: str | None) -> str:
    data = raw_bytes
    if content_encoding and "gzip" in content_encoding.lower():
        try:
            data = gzip.decompress(raw_bytes)
        except OSError:
            pass
    return data.decode("utf-8", errors="replace")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from automatically following HTTP redirects (e.g. /search -> Google)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NodeSeekClient:
    """Standard urllib-based HTTP client for NodeSeek."""

    def __init__(self, config: Config, timeout: int = 15) -> None:
        self.config = config
        self.timeout = timeout
        self._opener = self._build_opener(follow_redirects=True)
        self._no_redirect_opener = self._build_opener(follow_redirects=False)

    def _build_opener(self, *, follow_redirects: bool = True) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = []
        proxy = self.config.effective_proxy()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if not follow_redirects:
            handlers.append(_NoRedirectHandler())
        return urllib.request.build_opener(*handlers)

    def _base_headers(self, *, include_cookie: bool = True, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.config.effective_user_agent(),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
        }
        if include_cookie:
            cookie = self.config.effective_cookie()
            if cookie:
                headers["Cookie"] = cookie
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> tuple[int, Any, str]:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        opener = self._opener if follow_redirects else self._no_redirect_opener
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                status = resp.status
                resp_headers = resp.headers
                body = _decode_body(resp.read(), resp_headers.get("Content-Encoding"))
                return status, resp_headers, body
        except urllib.error.HTTPError as exc:
            body = _decode_body(exc.read(), exc.headers.get("Content-Encoding") if exc.headers else None)
            if _is_cloudflare_challenge(exc.code, exc.headers, body):
                raise CloudflareChallengeError(
                    "请求被 Cloudflare 人机验证拦截（HTTP 403）。"
                    "请先在浏览器中打开 https://www.nodeseek.com 完成验证并登录，"
                    "然后通过 `nodeseek config import-curl` 导入最新的 Cookie 与 User-Agent。"
                ) from exc
            return exc.code, exc.headers, body
        except urllib.error.URLError as exc:
            raise NodeSeekError(f"网络请求失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise NodeSeekError("网络请求超时，请检查网络连接或代理设置。") from exc

    def fetch_rss(self, rss_url: str | None = None) -> list[PostSummary]:
        url = rss_url or self.config.rss_url
        status, headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=False,
                extra={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
            ),
        )
        if _is_cloudflare_challenge(status, headers, body):
            raise CloudflareChallengeError("RSS 请求被 Cloudflare 拦截。")
        if status != 200:
            raise NodeSeekError(f"获取 RSS 失败（HTTP {status}）")
        try:
            return parse_rss_feed(body)
        except Exception as exc:
            raise NodeSeekError(f"解析 RSS 数据失败: {exc}") from exc

    def fetch_post_list(
        self,
        *,
        category: str = "",
        page: int = 1,
        sort_by: str | None = None,
    ) -> PostListPage:
        page_num = max(1, int(page))
        cat = category.strip().lower()
        effective_sort = sort_by if sort_by in ("postTime", "replyTime") else self.config.effective_sort_by()
        if cat:
            url = f"{self.config.base_url}/categories/{cat}/page-{page_num}"
        else:
            url = f"{self.config.base_url}/page-{page_num}"

        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{self.config.base_url}/",
            },
        )
        # Apply sortBy cookie (same mechanism as NodeSeek website's 新评论/新帖子 toggle)
        raw_cookie = headers.get("Cookie", "")
        cookie_parts = [p.strip() for p in raw_cookie.split(";") if p.strip() and not p.strip().lower().startswith("sortby=")]
        cookie_parts.append(f"sortBy={effective_sort}")
        headers["Cookie"] = "; ".join(cookie_parts)

        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "访问主站帖子列表触发了 Cloudflare 人机验证。"
                "请先用 `/login` 或 `nodeseek config import-curl` 导入浏览器 Cookie。"
            )
        if status == 404:
            raise NodeSeekError(f"板块或页码不存在（HTTP 404: {url}）。")
        if status != 200:
            raise NodeSeekError(f"获取主站列表失败（HTTP {status}）")
        return parse_post_list_html(
            body,
            page=page_num,
            category=cat,
            sort_by=effective_sort,
            base_url=self.config.base_url,
        )

    def search_posts(
        self,
        keyword: str,
        *,
        category: str = "",
        page: int = 1,
        sort_by: str | None = None,
    ) -> PostListPage:
        """Search posts across the whole NodeSeek site via official /search endpoint (requires login)."""
        kw = keyword.strip()
        if not kw:
            raise NodeSeekError("搜索关键词不能为空。")
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "NodeSeek 官方全站搜索需要登录。"
                "请先通过 `/login` 或 `nodeseek config import-curl` 导入 Cookie。"
            )

        page_num = max(1, int(page))
        cat = normalize_category(category) if category else ""
        effective_sort = sort_by if sort_by in ("postTime", "replyTime") else self.config.effective_sort_by()

        params: list[tuple[str, str]] = [("q", kw)]
        if cat:
            params.append(("category", cat))
        params.append(("page", str(page_num)))
        url = f"{self.config.base_url}/search?{urllib.parse.urlencode(params)}"

        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{self.config.base_url}/",
            },
        )
        raw_cookie = headers.get("Cookie", "")
        cookie_parts = [
            p.strip()
            for p in raw_cookie.split(";")
            if p.strip() and not p.strip().lower().startswith("sortby=")
        ]
        cookie_parts.append(f"sortBy={effective_sort}")
        headers["Cookie"] = "; ".join(cookie_parts)

        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=headers,
            follow_redirects=False,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "官方全站搜索触发了 Cloudflare 人机验证。"
                "请先用 `/login` 或 `nodeseek config import-curl` 更新浏览器 Cookie。"
            )
        if status in (301, 302, 303, 307, 308):
            location = (resp_headers.get("Location", "") if resp_headers else "").strip()
            loc_low = location.lower()
            if "google.com" in loc_low or "/signin" in loc_low or "/login" in loc_low:
                raise AuthRequiredError(
                    "Cookie 已失效或未登录，NodeSeek 官方全站搜索已跳转外部搜索。"
                    "请重新登录并导入最新 Cookie。"
                )
            raise NodeSeekError(f"官方搜索返回重定向（HTTP {status} -> {location or '未知目标'}）。")
        if status == 401:
            raise AuthRequiredError("官方全站搜索需要登录，请先配置有效的 Cookie。")
        if status == 404:
            # NodeSeek returns HTTP 404 for /search when no posts match the query (or page exceeds results)
            if "temp-script" in body:
                parsed_empty = parse_post_list_html(
                    body,
                    page=page_num,
                    category=cat,
                    sort_by=effective_sort,
                    base_url=self.config.base_url,
                    source="search",
                    keyword=kw,
                )
                if not parsed_empty.posts:
                    parsed_empty.total_pages = 1 if page_num == 1 else max(1, page_num - 1)
                return parsed_empty
            raise NodeSeekError(f"搜索页不存在（HTTP 404: {url}）。")
        if status != 200:
            raise NodeSeekError(f"官方全站搜索失败（HTTP {status}）")

        return parse_post_list_html(
            body,
            page=page_num,
            category=cat,
            sort_by=effective_sort,
            base_url=self.config.base_url,
            source="search",
            keyword=kw,
        )

    def fetch_post(self, post_id: int, page: int = 1) -> PostDetail:
        url = f"{self.config.base_url}/post-{post_id}-{page}"
        status, headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=True,
                extra={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": f"{self.config.base_url}/",
                },
            ),
        )
        if _is_cloudflare_challenge(status, headers, body):
            raise CloudflareChallengeError(
                "访问帖子页面触发了 Cloudflare 验证。"
                "请通过 `nodeseek config import-curl` 更新浏览器 Cookie 与 User-Agent 后重试。"
            )
        if status == 404:
            raise NodeSeekError(f"帖子 #{post_id} 不存在或已被删除（HTTP 404）。")
        if status == 401:
            raise AuthRequiredError("该帖子需要登录查看，请先配置有效的 Cookie。")
        if status != 200:
            raise NodeSeekError(f"获取帖子失败（HTTP {status}）")
        return parse_post_html(body, post_id=post_id, page=page, base_url=self.config.base_url)

    def fetch_lottery_floor_data(self, post_id: int, reveal_time_ms: int) -> list[dict[str, Any]]:
        """Fetch floor participation data used by NodeSeek /lucky official draw."""
        url = (
            f"{self.config.base_url}/api/content/floor-data"
            f"?postId={int(post_id)}&time={int(reveal_time_ms)}"
        )
        status, headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=True,
                extra={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{self.config.base_url}/lucky",
                },
            ),
        )
        if _is_cloudflare_challenge(status, headers, body):
            raise CloudflareChallengeError("获取抽奖楼层数据触发了 Cloudflare 验证。")
        if status != 200:
            raise NodeSeekError(f"获取抽奖楼层数据失败（HTTP {status}）")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NodeSeekError(f"解析抽奖楼层数据失败: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("success"):
            msg = payload.get("message") if isinstance(payload, dict) else "未知错误"
            raise NodeSeekError(f"获取抽奖楼层数据失败: {msg}")
        data = payload.get("data")
        return data if isinstance(data, list) else []

    def fetch_drand_randomness(self, reveal_time_ms: int) -> str:
        """Fetch public drand beacon randomness for the reveal timestamp (matches lucky.js)."""
        round_num = drand_round_for_time_ms(reveal_time_ms)
        if round_num <= 0:
            raise NodeSeekError("开奖时间早于 drand 创世时间，无法计算开奖结果。")
        endpoints = (
            f"https://api.drand.sh/{DRAND_CHAIN_HASH}/public/{round_num}",
            f"https://drand.cloudflare.com/{DRAND_CHAIN_HASH}/public/{round_num}",
        )
        last_err: Exception | None = None
        for url in endpoints:
            try:
                status, _, body = self._request(
                    url,
                    method="GET",
                    headers={
                        "User-Agent": self.config.effective_user_agent(),
                        "Accept": "application/json",
                        "Accept-Encoding": "gzip",
                    },
                )
                if status != 200:
                    last_err = NodeSeekError(f"drand 返回 HTTP {status}")
                    continue
                payload = json.loads(body)
                rand = payload.get("randomness") if isinstance(payload, dict) else None
                if isinstance(rand, str) and rand:
                    return rand
                last_err = NodeSeekError("drand 响应缺少 randomness 字段")
            except (NodeSeekError, json.JSONDecodeError) as exc:
                last_err = exc
        raise NodeSeekError(f"获取 drand 开奖随机数失败: {last_err}")

    def resolve_lottery_status(
        self,
        lottery: LotteryInfo,
        *,
        my_uid: int | None = None,
        now_ms: int | None = None,
    ) -> LotteryInfo:
        """Populate participation counts, my participation status, and (if revealed) winners."""
        lottery.status_error = ""
        try:
            floor_data = self.fetch_lottery_floor_data(lottery.post_id, lottery.reveal_time_ms)
        except NodeSeekError as exc:
            lottery.status_error = str(exc)
            return lottery

        randomness: str | None = None
        if lottery.is_revealed(now_ms=now_ms):
            try:
                randomness = self.fetch_drand_randomness(lottery.reveal_time_ms)
            except NodeSeekError as exc:
                lottery.status_error = str(exc)

        apply_lottery_draw_data(
            lottery,
            floor_data,
            randomness=randomness,
            my_uid=my_uid,
        )
        return lottery

    def checkin(self, *, random_mode: bool = True) -> CheckinResult:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法签到。"
                "请先运行 `nodeseek config import-curl` 或 `nodeseek config set` 配置 Cookie。"
            )

        rand_str = "true" if random_mode else "false"
        url = f"{self.config.base_url}/api/attendance?random={rand_str}"
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": self.config.base_url,
                "Referer": f"{self.config.base_url}/board",
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=b"{}",
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "签到请求触发了 Cloudflare 人机验证。"
                "请在浏览器中刷新 NodeSeek 页面后，使用 `nodeseek config import-curl` 更新 Cookie 与 User-Agent。"
            )

        return parse_checkin_response(status, body, random_mode=random_mode)

    def post_comment(self, post_id: int, content: str) -> CommentResult:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法发表评论。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        text = content.strip()
        if not text:
            raise NodeSeekError("评论内容不能为空。")

        url = f"{self.config.base_url}/api/content/new-comment"
        payload = json.dumps(
            {
                "content": text,
                "mode": "new-comment",
                "postId": int(post_id),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "csrf-token": _random_csrf_token(16),
                "Origin": self.config.base_url,
                "Referer": f"{self.config.base_url}/post-{post_id}-1",
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=payload,
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "发表评论触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_comment_response(status, body)

    def create_post(
        self,
        *,
        title: str,
        content: str,
        category: str = "daily",
        rank: int = 0,
    ) -> CreatePostResult:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法发帖。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        clean_title = title.strip()
        if not clean_title:
            raise NodeSeekError("帖子标题不能为空。")
        clean_content = content.strip()
        if not clean_content:
            raise NodeSeekError("帖子正文不能为空。")

        cat_slug = normalize_category(category)
        valid_cats = {k for k, _ in POSTABLE_CATEGORIES}
        if cat_slug not in valid_cats:
            raise NodeSeekError(
                f"不支持的发帖板块 '{category}'，可选: {', '.join(k for k, _ in POSTABLE_CATEGORIES)}"
            )

        norm_rank = normalize_post_rank(rank)
        if norm_rank is None:
            raise NodeSeekError("不支持的可见权限等级，可选: 0(公开) / 1~6(Lv1~Lv6) / 255(私有)。")

        url = f"{self.config.base_url}/api/content/new-discussion"
        payload = json.dumps(
            {
                "title": clean_title,
                "content": clean_content,
                "category": cat_slug,
                "mode": "new-discussion",
                "rank": norm_rank,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "csrf-token": _random_csrf_token(16),
                "Origin": self.config.base_url,
                "Referer": f"{self.config.base_url}/new-discussion",
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=payload,
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "发帖触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_create_post_response(status, body)

    def edit_post(
        self,
        *,
        post_id: int,
        title: str,
        content: str,
        rank: int = 0,
    ) -> EditResult:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法编辑帖子。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        clean_title = title.strip()
        if not clean_title:
            raise NodeSeekError("帖子标题不能为空。")
        clean_content = content.strip()
        if not clean_content:
            raise NodeSeekError("帖子正文不能为空。")

        norm_rank = normalize_post_rank(rank)
        if norm_rank is None:
            raise NodeSeekError("不支持的可见权限等级，可选: 0(公开) / 1~6(Lv1~Lv6) / 255(私有)。")

        url = f"{self.config.base_url}/api/content/edit-discussion"
        payload = json.dumps(
            {
                "title": clean_title,
                "content": clean_content,
                "mode": "edit-discussion",
                "postId": int(post_id),
                "rank": norm_rank,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "csrf-token": _random_csrf_token(16),
                "Origin": self.config.base_url,
                "Referer": f"{self.config.base_url}/post-{int(post_id)}-1",
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=payload,
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "编辑帖子触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_edit_response(status, body, target="post", post_id=int(post_id))

    def edit_comment(
        self,
        *,
        comment_id: int,
        content: str,
        post_id: int | None = None,
        page: int = 1,
    ) -> EditResult:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法编辑评论。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        clean_content = content.strip()
        if not clean_content:
            raise NodeSeekError("评论内容不能为空。")

        url = f"{self.config.base_url}/api/content/edit-comment"
        payload = json.dumps(
            {
                "content": clean_content,
                "mode": "edit-comment",
                "commentId": int(comment_id),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        referer = (
            f"{self.config.base_url}/post-{int(post_id)}-{max(1, int(page))}"
            if post_id is not None
            else f"{self.config.base_url}/"
        )
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "csrf-token": _random_csrf_token(16),
                "Origin": self.config.base_url,
                "Referer": referer,
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=payload,
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "编辑评论触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_edit_response(
            status,
            body,
            target="comment",
            post_id=int(post_id) if post_id is not None else None,
            comment_id=int(comment_id),
        )

    def fetch_free_like_quota(self, post_id: int | None = None) -> FreeLikeQuota:
        """Query today's free drumstick tipping quota via /api/progress/today?scope=freelike."""
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法查询免费投喂鸡腿额度。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        url = f"{self.config.base_url}/api/progress/today?scope=freelike"
        referer = (
            f"{self.config.base_url}/post-{int(post_id)}-1"
            if post_id is not None
            else f"{self.config.base_url}/"
        )
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Referer": referer,
            },
        )
        status, resp_headers, body = self._request(url, headers=headers)
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "查询免费投喂额度触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_freelike_quota_response(status, body)

    def give_drumstick(
        self,
        *,
        comment_id: int,
        post_id: int | None = None,
        page: int = 1,
        was_free: bool | None = None,
    ) -> LikeResult:
        """Tip a drumstick ('加鸡腿') to a post (#0) or comment floor via /api/statistics/like."""
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                "未配置 NodeSeek Cookie，无法投喂鸡腿。请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        url = f"{self.config.base_url}/api/statistics/like"
        payload = json.dumps(
            {
                "commentId": int(comment_id),
                "action": "add",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        referer = (
            f"{self.config.base_url}/post-{int(post_id)}-{max(1, int(page))}"
            if post_id is not None
            else f"{self.config.base_url}/"
        )
        headers = self._base_headers(
            include_cookie=True,
            extra={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": self.config.base_url,
                "Referer": referer,
            },
        )
        status, resp_headers, body = self._request(
            url,
            method="POST",
            data=payload,
            headers=headers,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                "投喂鸡腿触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        return parse_like_response(
            status,
            body,
            comment_id=int(comment_id),
            post_id=int(post_id) if post_id is not None else None,
            was_free=was_free,
        )

    def fetch_login_status(self, sample_post_id: int | None = None) -> LoginStatus:
        cookie = self.config.effective_cookie()
        if not cookie:
            return LoginStatus(logged_in=False, state="unconfigured", message="未配置 Cookie")

        # Prefer checking a post page if we have an ID, since post pages are lightweight & always include #temp-script
        candidate_urls: list[str] = []
        if sample_post_id:
            candidate_urls.append(f"{self.config.base_url}/post-{sample_post_id}-1")
        candidate_urls.extend([f"{self.config.base_url}/board", f"{self.config.base_url}/"])

        last_err = ""
        saw_cf = False
        for url in candidate_urls:
            try:
                status, resp_headers, body = self._request(
                    url,
                    method="GET",
                    headers=self._base_headers(
                        include_cookie=True,
                        extra={
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "Referer": f"{self.config.base_url}/",
                        },
                    ),
                )
            except CloudflareChallengeError as exc:
                saw_cf = True
                last_err = str(exc)
                continue
            except NodeSeekError as exc:
                last_err = str(exc)
                continue

            if _is_cloudflare_challenge(status, resp_headers, body):
                saw_cf = True
                last_err = "需要更新 Cloudflare 验证 Cookie"
                continue

            if status == 200:
                user = extract_user_from_html(body)
                if user is not None:
                    return LoginStatus(
                        logged_in=True,
                        state="logged_in",
                        user=user,
                        message=f"已登录: {user.username}",
                    )
                if "temp-script" in body:
                    return LoginStatus(
                        logged_in=False,
                        state="expired",
                        message="Cookie 已失效或未登录，请重新导入",
                    )

        if saw_cf:
            return LoginStatus(
                logged_in=False,
                state="cloudflare",
                message="触发 Cloudflare 验证，请用浏览器更新 Cookie",
            )
        return LoginStatus(
            logged_in=False,
            state="error",
            message=last_err or "无法检测登录状态",
        )

    def fetch_user_info(self, uid: int, *, include_readme: bool = False) -> UserProfile | None:
        suffix = "?readme=1" if include_readme else ""
        url = f"{self.config.base_url}/api/account/getInfo/{int(uid)}{suffix}"
        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=True,
                extra={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{self.config.base_url}/space/{int(uid)}",
                },
            ),
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError("获取账号信息触发了 Cloudflare 验证。")
        if status != 200:
            return None
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not payload.get("success"):
            return None
        detail = payload.get("detail")
        if not isinstance(detail, dict):
            return None
        return parse_user_from_embedded({"user": detail})

    def resolve_user_uid(self, target: str) -> int | None:
        """Resolve a numeric UID, /space/N link, or username (via /member?t=NAME redirect) into an integer UID."""
        raw = (target or "").strip().lstrip("@")
        if not raw:
            return None
        if raw.isdigit():
            val = int(raw)
            return val if val > 0 else None
        import re as _re
        m_space = _re.search(r"/space/(\d+)", raw)
        if m_space:
            return int(m_space.group(1))

        url = f"{self.config.base_url}/member?t={urllib.parse.quote(raw)}"
        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(include_cookie=True),
            follow_redirects=False,
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError("查询用户触发了 Cloudflare 验证。")
        loc = resp_headers.get("Location") or "" if resp_headers else ""
        m_loc = _re.search(r"/space/(\d+)", loc)
        if m_loc:
            return int(m_loc.group(1))
        if status in (401, 403):
            raise AuthRequiredError("按用户名查询用户主页需要先登录（Cookie 未配置或已失效），请先登录或直接传入数字 UID。")
        # Unauthenticated requests to /member?t=NAME return HTTP 200 with pageType=findUser & user=null instead of 302/404.
        if status == 200 and extract_user_from_html(body) is None and ("temp-script" in body or not self.config.effective_cookie()):
            raise AuthRequiredError("按用户名查询用户主页需要先登录（Cookie 未配置或已失效），请先登录或直接传入数字 UID。")
        return None

    @staticmethod
    def _is_user_content_auth_error(msg: str) -> bool:
        low = msg.lower()
        return (
            "wrong uid" in low
            or "unauthorized" in low
            or "user not found" in low
            or "not login" in low
            or "未登录" in msg
        )

    def fetch_user_discussions(self, uid: int, page: int = 1) -> list[UserDiscussion]:
        """Fetch a user's past posts from /api/content/list-discussions?uid=N&page=P."""
        uid_int = int(uid)
        if uid_int <= 0:
            raise NodeSeekError("无效的用户 UID。")
        page_num = max(1, int(page))
        url = f"{self.config.base_url}/api/content/list-discussions?uid={uid_int}&page={page_num}"
        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=True,
                extra={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{self.config.base_url}/space/{uid_int}",
                },
            ),
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError("获取用户发帖列表触发了 Cloudflare 验证。")
        if status in (401, 403):
            raise AuthRequiredError("查看用户过往发帖需要登录（Cookie 未配置或已失效），请先登录后重试。")
        if status != 200:
            raise NodeSeekError(f"获取用户发帖列表失败（HTTP {status}）")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NodeSeekError(f"解析用户发帖列表失败: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("success") is False:
            msg = str(payload.get("message") or "获取失败").strip() if isinstance(payload, dict) else "返回格式异常"
            if self._is_user_content_auth_error(msg):
                raise AuthRequiredError("查看用户过往发帖需要登录（Cookie 未配置或已失效），请先登录后重试。")
            raise NodeSeekError(f"获取用户发帖列表失败：{msg}")
        rows = payload.get("discussions")
        return parse_user_discussions(rows if isinstance(rows, list) else [])

    def fetch_user_comments(self, uid: int, page: int = 1) -> list[UserComment]:
        """Fetch a user's past comments from /api/content/list-comments?uid=N&page=P."""
        uid_int = int(uid)
        if uid_int <= 0:
            raise NodeSeekError("无效的用户 UID。")
        page_num = max(1, int(page))
        url = f"{self.config.base_url}/api/content/list-comments?uid={uid_int}&page={page_num}"
        status, resp_headers, body = self._request(
            url,
            method="GET",
            headers=self._base_headers(
                include_cookie=True,
                extra={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{self.config.base_url}/space/{uid_int}",
                },
            ),
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError("获取用户评论列表触发了 Cloudflare 验证。")
        if status in (401, 403):
            raise AuthRequiredError("查看用户历史评论需要登录（Cookie 未配置或已失效），请先登录后重试。")
        if status != 200:
            raise NodeSeekError(f"获取用户评论列表失败（HTTP {status}）")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NodeSeekError(f"解析用户评论列表失败: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("success") is False:
            msg = str(payload.get("message") or "获取失败").strip() if isinstance(payload, dict) else "返回格式异常"
            if self._is_user_content_auth_error(msg):
                raise AuthRequiredError("查看用户历史评论需要登录（Cookie 未配置或已失效），请先登录后重试。")
            raise NodeSeekError(f"获取用户评论列表失败：{msg}")
        rows = payload.get("comments")
        return parse_user_comments(rows if isinstance(rows, list) else [])

    def fetch_credit_entries(self, *, max_pages: int = 5) -> list[CreditEntry]:
        """Fetch recent credit/drumstick entries from /api/account/credit/page-N covering all of today (UTC+8)."""
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError("未配置 Cookie，无法获取鸡腿流水。")

        bjt_today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        all_entries: list[CreditEntry] = []

        for page in range(1, max(1, max_pages) + 1):
            url = f"{self.config.base_url}/api/account/credit/page-{page}"
            status, resp_headers, body = self._request(
                url,
                method="GET",
                headers=self._base_headers(
                    include_cookie=True,
                    extra={
                        "Accept": "application/json, text/plain, */*",
                        "Referer": f"{self.config.base_url}/credit",
                    },
                ),
            )
            if _is_cloudflare_challenge(status, resp_headers, body):
                raise CloudflareChallengeError("获取鸡腿流水触发了 Cloudflare 验证。")
            if status in (401, 403):
                raise AuthRequiredError("Cookie 已失效，无法获取鸡腿流水。")
            if status != 200:
                if page == 1:
                    raise NodeSeekError(f"获取鸡腿流水失败（HTTP {status}）")
                break
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                break
            if not isinstance(payload, dict) or not payload.get("success"):
                if page == 1:
                    msg = str(payload.get("message") or "未登录") if isinstance(payload, dict) else "未登录"
                    raise AuthRequiredError(f"获取鸡腿流水失败：{msg}")
                break
            rows = payload.get("data")
            if not isinstance(rows, list) or not rows:
                break
            parsed = parse_credit_entries(rows)
            if not parsed:
                break
            all_entries.extend(parsed)
            # Stop paginating as soon as the oldest entry on this page is before today (UTC+8)
            oldest_date = parsed[-1].date_bjt
            if oldest_date and oldest_date < bjt_today:
                break

        return all_entries

    def _notification_api_json(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        action_label: str = "通知操作",
    ) -> dict[str, Any]:
        cookie = self.config.effective_cookie()
        if not cookie:
            raise AuthRequiredError(
                f"未配置 NodeSeek Cookie，无法执行{action_label}。"
                "请先使用 `/login` 或 `nodeseek config import-curl` 登录。"
            )
        url = f"{self.config.base_url}{path}"
        extra = {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.config.base_url}/notification",
        }
        data: bytes | None = None
        if method.upper() == "POST":
            extra["Origin"] = self.config.base_url
            extra["Content-Type"] = "application/json"
            # Always send a non-empty JSON body ({}) on POST so Cloudflare never issues 303 -> GET -> 404
            body_obj = payload if payload is not None else {}
            data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

        status, resp_headers, body = self._request(
            url,
            method=method.upper(),
            data=data,
            headers=self._base_headers(include_cookie=True, extra=extra),
        )
        if _is_cloudflare_challenge(status, resp_headers, body):
            raise CloudflareChallengeError(
                f"{action_label}触发了 Cloudflare 人机验证。请在浏览器刷新 NodeSeek 后使用 `/login` 更新 Cookie。"
            )
        if status in (401, 403):
            raise AuthRequiredError(f"Cookie 已失效或未登录，无法执行{action_label}。")
        if status != 200:
            raise NodeSeekError(f"{action_label}失败（HTTP {status}）")
        try:
            obj = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NodeSeekError(f"解析{action_label}响应失败: {exc}") from exc
        if not isinstance(obj, dict):
            raise NodeSeekError(f"{action_label}返回数据格式异常。")
        if obj.get("success") is False:
            msg = str(obj.get("message") or obj.get("msg") or "请求失败").strip()
            low = msg.lower()
            if "未登录" in msg or "unauthorized" in low or "user not found" in low:
                raise AuthRequiredError(f"Cookie 已失效或未登录（{msg}）")
            raise NodeSeekError(f"{action_label}失败：{msg}")
        return obj

    def fetch_unread_counts(self) -> UnreadCounts:
        """Fetch structured unread notification counts from /api/notification/unread-count."""
        data = self._notification_api_json(
            "/api/notification/unread-count",
            method="GET",
            action_label="获取未读通知数",
        )
        return parse_unread_counts(data.get("unreadCount"))

    def fetch_unread_count(self) -> int | None:
        """Best-effort unread total count (returns None on any error)."""
        try:
            return self.fetch_unread_counts().total
        except Exception:
            return None

    def fetch_at_me_notifications(self) -> list[NotificationItem]:
        """Fetch '@我' notifications from /api/notification/at-me/list."""
        data = self._notification_api_json(
            "/api/notification/at-me/list",
            method="GET",
            action_label="获取 @我 通知",
        )
        rows = data.get("data")
        return parse_notification_items(rows if isinstance(rows, list) else [], kind="at_me")

    def fetch_reply_notifications(self) -> list[NotificationItem]:
        """Fetch '主题回复' notifications from /api/notification/reply-to-me/list."""
        data = self._notification_api_json(
            "/api/notification/reply-to-me/list",
            method="GET",
            action_label="获取主题回复通知",
        )
        rows = data.get("data")
        return parse_notification_items(rows if isinstance(rows, list) else [], kind="reply")

    def fetch_message_conversations(self, *, my_uid: int | None = None) -> list[MessageConversation]:
        """Fetch private message & system notification conversations from /api/notification/message/list."""
        data = self._notification_api_json(
            "/api/notification/message/list",
            method="GET",
            action_label="获取私信与系统通知列表",
        )
        rows = data.get("msgArray")
        return parse_message_conversations(rows if isinstance(rows, list) else [], my_uid=my_uid)

    def fetch_message_thread(self, peer_uid: int) -> MessageThread:
        """Fetch full message history with a specific peer (including 系统通知 UID 5230)."""
        data = self._notification_api_json(
            f"/api/notification/message/with/{int(peer_uid)}",
            method="GET",
            action_label="获取私信对话详情",
        )
        return parse_message_thread(data)

    def mark_notifications_read(
        self,
        kind: str,
        ids: list[int] | None = None,
        *,
        mark_all: bool = False,
    ) -> bool:
        """Mark notifications as read for kind in ('at_me', 'reply', 'message', 'all')."""
        norm = kind.strip().lower()
        if norm == "all":
            if not mark_all:
                raise NodeSeekError("标记全部类型已读时必须指定 mark_all=True。")
            for sub_kind in ("at_me", "reply", "message"):
                self.mark_notifications_read(sub_kind, mark_all=True)
            return True

        route_map = {
            "at_me": ("/api/notification/at-me/markViewed", "atMe", "标记 @我 已读"),
            "at": ("/api/notification/at-me/markViewed", "atMe", "标记 @我 已读"),
            "reply": ("/api/notification/reply-to-me/markViewed", "replys", "标记主题回复已读"),
            "message": ("/api/notification/message/markViewed", "messages", "标记私信已读"),
            "msg": ("/api/notification/message/markViewed", "messages", "标记私信已读"),
        }
        entry = route_map.get(norm)
        if entry is None:
            raise NodeSeekError(f"不支持的通知类型: {kind}")
        endpoint, field_name, label = entry
        if mark_all:
            self._notification_api_json(f"{endpoint}?all=true", method="POST", payload={}, action_label=label)
            return True
        clean_ids = [int(i) for i in (ids or []) if int(i) > 0]
        if not clean_ids:
            return True
        self._notification_api_json(
            endpoint,
            method="POST",
            payload={field_name: clean_ids},
            action_label=label,
        )
        return True

    def send_private_message(
        self,
        receiver_uid: int,
        content: str,
        *,
        markdown: bool = True,
    ) -> tuple[bool, str]:
        """Send a private message via /api/notification/message/send."""
        text = content.strip()
        if not text:
            raise NodeSeekError("私信内容不能为空。")
        data = self._notification_api_json(
            "/api/notification/message/send",
            method="POST",
            payload={
                "receiverUid": int(receiver_uid),
                "content": text,
                "markdown": bool(markdown),
            },
            action_label="发送私信",
        )
        msg = str(data.get("message") or data.get("msg") or "发送成功").strip()
        return True, msg

    def fetch_account_dashboard(
        self,
        *,
        known_user: UserProfile | None = None,
        sample_post_id: int | None = None,
    ) -> tuple[LoginStatus, AccountDashboard | None]:
        """Fetch full account status: profile, total posts/comments, and today's credit breakdown."""
        user = known_user
        if user is None or not user.member_id:
            st = self.fetch_login_status(sample_post_id=sample_post_id)
            if not st.logged_in or st.user is None:
                return st, None
            user = st.user

        # Enrich with /api/account/getInfo/{uid} (adds nPost, nComment, stardust, etc.)
        try:
            detailed = self.fetch_user_info(user.member_id)
            if detailed is not None:
                if detailed.unread_count == 0 and user.unread_count:
                    detailed.unread_count = user.unread_count
                    detailed.unread_counts = user.unread_counts
                user = detailed
        except NodeSeekError:
            pass

        try:
            unread_counts = self.fetch_unread_counts()
            user.unread_counts = unread_counts
            user.unread_count = unread_counts.total
        except NodeSeekError:
            pass

        entries = self.fetch_credit_entries(max_pages=5)
        dash = build_account_dashboard(user, entries)
        # Sync latest coin balance from newest credit record if newer
        if entries and user.coin is None:
            user.coin = entries[0].balance
        login_st = LoginStatus(
            logged_in=True,
            state="logged_in",
            user=user,
            message=f"已登录: {user.username}",
        )
        return login_st, dash


def parse_comment_response(http_status: int, body: str) -> CommentResult:
    """Parse NodeSeek /api/content/new-comment JSON response."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    message = ""
    if payload is not None:
        message = str(payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = body.strip()[:200] or f"HTTP {http_status}"

    low_msg = message.lower()
    if http_status in (401, 403) or "未登录" in message or "unauthorized" in low_msg or "user not found" in low_msg:
        return CommentResult(
            status="unauthorized",
            message=f"未登录或 Cookie 已过期（{message}）",
            http_status=http_status,
            raw=payload,
        )

    if payload is not None and payload.get("success") is True:
        return CommentResult(
            status="success",
            message=message if message != f"HTTP {http_status}" else "评论发布成功",
            redirect=str(payload.get("redirect") or ""),
            redirect_hash=str(payload.get("redirectHash") or ""),
            http_status=http_status,
            raw=payload,
        )

    return CommentResult(
        status="error",
        message=message,
        http_status=http_status,
        raw=payload,
    )


def parse_create_post_response(http_status: int, body: str) -> CreatePostResult:
    """Parse NodeSeek /api/content/new-discussion JSON response."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    message = ""
    if payload is not None:
        message = str(payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = body.strip()[:200] or f"HTTP {http_status}"

    low_msg = message.lower()
    if http_status in (401, 403) or "未登录" in message or "unauthorized" in low_msg or "user not found" in low_msg:
        return CreatePostResult(
            status="unauthorized",
            message=f"未登录或 Cookie 已过期（{message}）",
            http_status=http_status,
            raw=payload,
        )

    if payload is not None and payload.get("success") is True:
        redirect = str(payload.get("redirect") or "")
        redirect_hash = str(payload.get("redirectHash") or "")
        post_id: int | None = None
        raw_pid = payload.get("postId") or payload.get("post_id")
        if isinstance(raw_pid, int):
            post_id = raw_pid
        elif isinstance(raw_pid, str) and raw_pid.isdigit():
            post_id = int(raw_pid)
        if post_id is None and redirect:
            pid, _ = extract_post_id(redirect)
            post_id = pid
        return CreatePostResult(
            status="success",
            message=message if message != f"HTTP {http_status}" else "帖子发布成功",
            post_id=post_id,
            redirect=redirect,
            redirect_hash=redirect_hash,
            http_status=http_status,
            raw=payload,
        )

    return CreatePostResult(
        status="error",
        message=message,
        http_status=http_status,
        raw=payload,
    )


def parse_edit_response(
    http_status: int,
    body: str,
    *,
    target: str = "post",
    post_id: int | None = None,
    comment_id: int | None = None,
) -> EditResult:
    """Parse NodeSeek /api/content/edit-discussion or /api/content/edit-comment JSON response."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    message = ""
    if payload is not None:
        message = str(payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = body.strip()[:200] or f"HTTP {http_status}"

    low_msg = message.lower()
    if http_status in (401, 403) or "未登录" in message or "unauthorized" in low_msg or "user not found" in low_msg:
        return EditResult(
            status="unauthorized",
            message=f"未登录或无权编辑（{message}）",
            target=target,
            post_id=post_id,
            comment_id=comment_id,
            http_status=http_status,
            raw=payload,
        )

    if payload is not None and payload.get("success") is True:
        default_ok = "帖子修改成功" if target == "post" else "评论修改成功"
        return EditResult(
            status="success",
            message=message if message != f"HTTP {http_status}" else default_ok,
            target=target,
            post_id=post_id,
            comment_id=comment_id,
            http_status=http_status,
            raw=payload,
        )

    return EditResult(
        status="error",
        message=message,
        target=target,
        post_id=post_id,
        comment_id=comment_id,
        http_status=http_status,
        raw=payload,
    )


def parse_checkin_response(http_status: int, body: str, *, random_mode: bool = True) -> CheckinResult:
    """Parse NodeSeek /api/attendance JSON response into CheckinResult."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    message = ""
    if payload is not None:
        message = str(payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = body.strip()[:200] or f"HTTP {http_status}"

    gain_val = payload.get("gain") if payload else None
    current_val = payload.get("current") if payload else None
    gain = int(gain_val) if isinstance(gain_val, (int, float)) else None
    current = int(current_val) if isinstance(current_val, (int, float)) else None
    success_flag = payload.get("success") if payload else None

    low_msg = message.lower()
    if "已完成签到" in message or "重复" in message or "already" in low_msg:
        return CheckinResult(
            status="already",
            message=message,
            gain=gain,
            current=current,
            random_mode=random_mode,
            http_status=http_status,
            raw=payload,
        )

    if http_status in (401, 404) or "user not found" in low_msg or "unauthorized" in low_msg or "未登录" in message:
        return CheckinResult(
            status="unauthorized",
            message=f"Cookie 无效或已过期（{message}）",
            gain=gain,
            current=current,
            random_mode=random_mode,
            http_status=http_status,
            raw=payload,
        )

    if success_flag is True or (http_status == 200 and (gain is not None or "鸡腿" in message)):
        return CheckinResult(
            status="success",
            message=message or "签到成功",
            gain=gain,
            current=current,
            random_mode=random_mode,
            http_status=http_status,
            raw=payload,
        )

    return CheckinResult(
        status="error",
        message=message,
        gain=gain,
        current=current,
        random_mode=random_mode,
        http_status=http_status,
        raw=payload,
    )


def parse_freelike_quota_response(http_status: int, body: str) -> FreeLikeQuota:
    """Parse NodeSeek /api/progress/today?scope=freelike JSON response."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    if http_status in (401, 403):
        msg = (payload or {}).get("message") or f"HTTP {http_status}"
        raise AuthRequiredError(f"Cookie 无效或已过期，无法查询免费投喂额度（{msg}）。")

    if payload is None or payload.get("success") is False:
        msg = str((payload or {}).get("message") or body.strip()[:200] or f"HTTP {http_status}")
        if "未登录" in msg or "unauthorized" in msg.lower():
            raise AuthRequiredError(f"Cookie 无效或已过期（{msg}）。")
        raise NodeSeekError(f"查询免费投喂鸡腿额度失败（HTTP {http_status}）: {msg}")

    max_free = payload.get("maxFreeLike")
    used = payload.get("freeLikeUsed")
    return FreeLikeQuota(
        max_free_like=int(max_free) if isinstance(max_free, (int, float)) else 0,
        free_like_used=int(used) if isinstance(used, (int, float)) else 0,
        http_status=http_status,
        raw=payload,
    )


def parse_like_response(
    http_status: int,
    body: str,
    *,
    comment_id: int | None = None,
    post_id: int | None = None,
    was_free: bool | None = None,
) -> LikeResult:
    """Parse NodeSeek /api/statistics/like JSON response into LikeResult."""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    message = ""
    if payload is not None:
        message = str(payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = body.strip()[:200] or f"HTTP {http_status}"

    current_val = payload.get("current") if payload else None
    coin_val = payload.get("coin") if payload else None
    current = int(current_val) if isinstance(current_val, (int, float)) else None
    coin = int(coin_val) if isinstance(coin_val, (int, float)) else None

    low_msg = message.lower()
    if http_status in (401, 403) or "未登录" in message or "unauthorized" in low_msg or "user not found" in low_msg:
        return LikeResult(
            status="unauthorized",
            message=f"Cookie 无效或已过期（{message}）",
            comment_id=comment_id,
            post_id=post_id,
            current=current,
            coin=coin,
            was_free=was_free,
            http_status=http_status,
            raw=payload,
        )

    if payload is not None and payload.get("success") is True:
        return LikeResult(
            status="success",
            message=message if message != f"HTTP {http_status}" else "投喂鸡腿成功",
            comment_id=comment_id,
            post_id=post_id,
            current=current,
            coin=coin,
            was_free=was_free,
            http_status=http_status,
            raw=payload,
        )

    if "已经" in message or "重复" in message or "already" in low_msg:
        return LikeResult(
            status="already",
            message=message,
            comment_id=comment_id,
            post_id=post_id,
            current=current,
            coin=coin,
            was_free=was_free,
            http_status=http_status,
            raw=payload,
        )

    return LikeResult(
        status="error",
        message=message,
        comment_id=comment_id,
        post_id=post_id,
        current=current,
        coin=coin,
        was_free=was_free,
        http_status=http_status,
        raw=payload,
    )
