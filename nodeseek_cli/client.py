"""Standard HTTP client for NodeSeek RSS, post pages, and daily attendance API."""

from __future__ import annotations

import gzip
import json
import secrets
import string
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from nodeseek_cli.config import Config
from nodeseek_cli.parsers import (
    AccountDashboard,
    CreditEntry,
    PostDetail,
    PostListPage,
    PostSummary,
    UserProfile,
    build_account_dashboard,
    extract_user_from_html,
    parse_credit_entries,
    parse_post_html,
    parse_post_list_html,
    parse_rss_feed,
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


class NodeSeekClient:
    """Standard urllib-based HTTP client for NodeSeek."""

    def __init__(self, config: Config, timeout: int = 15) -> None:
        self.config = config
        self.timeout = timeout
        self._opener = self._build_opener()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = []
        proxy = self.config.effective_proxy()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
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
    ) -> tuple[int, Any, str]:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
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

    def fetch_user_info(self, uid: int) -> UserProfile | None:
        url = f"{self.config.base_url}/api/account/getInfo/{int(uid)}"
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

    def fetch_unread_count(self) -> int | None:
        url = f"{self.config.base_url}/api/notification/unread-count"
        try:
            status, _, body = self._request(
                url,
                method="GET",
                headers=self._base_headers(
                    include_cookie=True,
                    extra={"Accept": "application/json, text/plain, */*"},
                ),
            )
            if status == 200:
                data = json.loads(body)
                if isinstance(data, dict) and data.get("success"):
                    val = data.get("unreadCount")
                    if isinstance(val, (int, float)):
                        return int(val)
        except Exception:
            pass
        return None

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
                user = detailed
        except NodeSeekError:
            pass

        unread = self.fetch_unread_count()
        if unread is not None:
            user.unread_count = unread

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
