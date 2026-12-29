"""Unit tests for nodeseek-cli."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodeseek_cli.autocheckin import (
    DEFAULT_AUTO_TIME,
    DEFAULT_RANDOM_DELAY_MINUTES,
    AutoCheckinStatus,
    normalize_delay_minutes,
    normalize_time_str,
    parse_service_unit,
    parse_timer_unit,
    render_service_unit,
    render_timer_unit,
)
from nodeseek_cli.client import (
    AuthRequiredError,
    FreeLikeQuota,
    LikeResult,
    NodeSeekClient,
    parse_checkin_response,
    parse_comment_response,
    parse_create_post_response,
    parse_freelike_quota_response,
    parse_like_response,
)
from nodeseek_cli.config import (
    MAX_TOTAL_LOG_BYTES,
    Config,
    append_checkin_history,
    append_cli_log,
    extract_headers_from_curl,
    get_total_log_bytes,
    load_config,
    mask_cookie,
    read_cli_logs,
    save_config,
)
from nodeseek_cli.cli import build_parser
from nodeseek_cli.images import (
    EncodedImage,
    FetchedImage,
    detect_image_format,
    detect_image_protocol,
    encode_image_for_protocol,
    encode_image_with_metrics,
    encode_iterm2_image,
    encode_kitty_png,
    encode_png_rgba,
    encode_sixel_rgba,
    get_image_dimensions,
    parse_image_probe_reply,
)
from nodeseek_cli.markdown_render import (
    CLI_PALETTE_COLOR,
    CLI_PALETTE_PLAIN,
    render_markdown_lines,
    strip_ansi,
)
from nodeseek_cli.parsers import (
    LotteryInfo,
    MessageConversation,
    MessageThread,
    NotificationItem,
    PostDetail,
    PostFloor,
    PostImage,
    PostSummary,
    PrivateMessage,
    UnreadCounts,
    UserProfile,
    build_account_dashboard,
    clean_markdown_preview,
    compute_level_progress,
    extract_images_from_markdown,
    extract_post_id,
    extract_user_from_html,
    floor_to_page,
    html_to_markdown,
    html_to_plain_text,
    normalize_category,
    normalize_post_rank,
    normalize_sort_by,
    post_rank_label,
    parse_credit_entries,
    parse_message_conversations,
    parse_message_thread,
    parse_notification_items,
    parse_post_html,
    parse_post_list_html,
    parse_rss_feed,
    parse_unread_counts,
    unwrap_nodeseek_url,
)
from nodeseek_cli.tui import (
    ADAPTIVE_THEME,
    DARK_THEME,
    LIGHT_THEME,
    KeyReader,
    NodeSeekTUI,
    detect_env_theme,
    match_slash_commands,
    parse_osc11_theme,
    resolve_theme,
)
from nodeseek_cli.ui import (
    display_width,
    pad_display,
    render_account_dashboard,
    render_message_thread,
    render_notifications_overview,
    truncate_display,
)
from nodeseek_cli.updater import (
    UpdateError,
    UpdateInfo,
    check_for_updates,
    extract_version_from_init,
    is_newer_version,
    parse_version_tuple,
    perform_update,
)


def setUpModule() -> None:
    """Keep the TUI tests away from the developer's account and last post list."""
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    env = patch.dict(os.environ, {
        "HOME": home.name,
        "XDG_CONFIG_HOME": str(Path(home.name) / "config"),
        "XDG_CACHE_HOME": str(Path(home.name) / "cache"),
    })
    env.start()
    unittest.addModuleCleanup(env.stop)
    for key in list(os.environ):
        if key.startswith("NODESEEK_"):
            del os.environ[key]


SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0">
  <channel>
    <title><![CDATA[NodeSeek]]></title>
    <item>
      <title><![CDATA[测试帖子标题 &amp; VPS 推荐]]></title>
      <description><![CDATA[这是一段测试摘要内容，包含\x1b[36m颜色\x1b[0m。]]></description>
      <link>https://www.nodeseek.com/post-1147531-1</link>
      <guid isPermaLink="false">1147531</guid>
      <category><![CDATA[tech]]></category>
      <dc:creator><![CDATA[alice]]></dc:creator>
      <pubDate>Tue, 22 Dec 2026 06:37:52 GMT</pubDate>
    </item>
    <item>
      <title><![CDATA[出一台日本小鸡]]></title>
      <description><![CDATA[明盘 100 元]]></description>
      <link>https://www.nodeseek.com/post-1147530-1</link>
      <guid isPermaLink="false">1147530</guid>
      <category><![CDATA[trade]]></category>
      <dc:creator><![CDATA[bob]]></dc:creator>
      <pubDate>Tue, 22 Dec 2026 06:30:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


class TestParsers(unittest.TestCase):
    def test_parse_rss_feed(self) -> None:
        posts = parse_rss_feed(SAMPLE_RSS)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0].post_id, 1147531)
        self.assertEqual(posts[0].title, "测试帖子标题 & VPS 推荐")
        self.assertEqual(posts[0].author, "alice")
        self.assertEqual(posts[0].category, "tech")
        self.assertNotIn("\x1b", posts[0].description)
        self.assertIn("颜色", posts[0].description)
        self.assertGreater(posts[0].pub_timestamp, 0)

    def test_extract_post_id(self) -> None:
        self.assertEqual(extract_post_id("https://www.nodeseek.com/post-1147531-2"), (1147531, 2))
        self.assertEqual(extract_post_id("1147531"), (1147531, None))
        self.assertEqual(extract_post_id("invalid"), (None, None))

    def test_normalize_category(self) -> None:
        self.assertEqual(normalize_category("交易"), "trade")
        self.assertEqual(normalize_category("TECH"), "tech")
        self.assertEqual(normalize_category("贴图"), "photo-share")
        self.assertEqual(normalize_sort_by("最新发布"), "postTime")
        self.assertEqual(normalize_sort_by("post"), "postTime")
        self.assertEqual(normalize_sort_by("最新更新"), "replyTime")
        self.assertEqual(normalize_sort_by("新评论"), "replyTime")
        self.assertIsNone(normalize_sort_by("unknown"))

    def test_html_to_plain_text(self) -> None:
        frag = '<p>Hello <b>NodeSeek</b>!</p><pre><code>echo 1</code></pre><a href="https://example.com">示例</a>'
        txt = html_to_plain_text(frag)
        self.assertIn("Hello NodeSeek!", txt)
        self.assertIn("```", txt)
        self.assertIn("echo 1", txt)
        self.assertIn("示例 (https://example.com)", txt)

    def test_parse_post_html(self) -> None:
        cfg_b64 = base64.b64encode(
            json.dumps({"postData": {"title": "Fallback Title", "category": "trade"}}).encode("utf-8")
        ).decode("ascii")
        sample_html = f"""<!doctype html>
        <html>
          <head><meta charset="utf-8"><link rel="icon" href="/favicon.ico"><title>测试主帖 - NodeSeek</title></head>
          <body>
            <nav><a href="/categories/daily">日常</a></nav>
            <div class="post-title"><h1>测试主帖标题</h1></div>
            <div class="nsk-post">
              <div id="0" class="content-item">
                <div class="avatar-wrapper"><a title="楼主大大" href="/space/100"><img src="/avatar/100.png" alt="楼主大大"></a></div>
                <div class="author-info"><a class="author-name" href="/space/100">楼主大大</a><span class="is-poster">楼主</span></div>
                <div class="content-info"><time title="2026-12-22 14:00:00">刚刚</time><span class="content-category"> in <a href="/categories/trade">交易</a></span></div>
                <a class="floor-link" href="#0">#0</a>
                <article class="post-content"><p>主楼第一段<br>换行内容</p><p>主楼第二段</p></article>
              </div>
              <ul class="comments">
                <li id="1" class="content-item">
                  <div class="avatar-wrapper"><a title="热心网友" href="/space/200"><img src="/avatar/200.png" alt="热心网友"></a></div>
                  <div class="author-info"><a class="author-name" href="/space/200">热心网友</a></div>
                  <a class="floor-link" href="#1">#1</a>
                  <time datetime="2026-12-22 14:05:00">5分钟前</time>
                  <article class="post-content"><p>前排支持！</p></article>
                </li>
              </ul>
            </div>
            <a href="/post-1147531-3">3</a>
            <script id="temp-script" type="application/json">{cfg_b64}</script>
          </body>
        </html>
        """
        detail = parse_post_html(sample_html, post_id=1147531, page=1)
        self.assertEqual(detail.title, "测试主帖标题")
        self.assertEqual(detail.category, "trade")
        self.assertEqual(detail.total_pages, 3)
        self.assertEqual(len(detail.floors), 2)
        self.assertEqual(detail.floors[0].author, "楼主大大")
        self.assertTrue(detail.floors[0].is_op)
        self.assertIn("主楼第一段", detail.floors[0].content)
        self.assertIn("换行内容", detail.floors[0].content)
        self.assertEqual(detail.floors[1].floor, "#1")
        self.assertEqual(detail.floors[1].author, "热心网友")
        self.assertIn("前排支持", detail.floors[1].content)

    def test_parse_post_list_html(self) -> None:
        u_b64 = base64.b64encode(
            json.dumps({"user": {"member_id": 99, "member_name": "tester", "rank": 3, "coin": 188}}).encode("utf-8")
        ).decode("ascii")
        sample_list = f"""<!doctype html>
        <html><body>
          <div class="nsk-pager">
            <a href="/page-1">1</a><a href="/page-2">2</a><a href="/page-100">100</a>
          </div>
          <ul class="post-list">
            <li class="post-list-item">
              <a href="/space/9"><img src="/avatar/9.png" alt="酒神"></a>
              <div class="post-list-content">
                <div class="post-title">
                  <a href="/post-832584-1">iLatency公测</a>
                  <span title="置顶"><svg class="pined"></svg></span>
                </div>
                <div class="post-info">
                  <span class="info-item info-author"><a href="/space/9">酒神</a></span>
                  <span class="info-item info-views"><span title="554537 views">554537</span></span>
                  <span title="856 comments" class="info-item info-comments-count"><span>856</span></span>
                  <span class="info-item info-last-commenter"><a href="/space/81230">phaimon</a></span>
                  <a href="/post-832584-86#856"><time title="2026-12-22 12:18:41" datetime="2026-12-22T04:18:41.000Z">3h ago</time></a>
                  <a href="/categories/dev" class="info-item post-category">Dev</a>
                </div>
              </div>
            </li>
            <li class="post-list-item">
              <div class="post-list-content">
                <div class="post-title"><a href="/post-1147624-1">普通技术讨论贴</a></div>
                <div class="post-info">
                  <span class="info-item info-author"><a href="/space/79866">CCCCY</a></span>
                  <span class="info-item info-views"><span>120</span></span>
                  <span class="info-item info-comments-count"><span>15</span></span>
                  <time title="2026-12-22 15:00:00" datetime="2026-12-22T07:00:00.000Z">5m ago</time>
                  <a href="/categories/tech" class="info-item post-category">Tech</a>
                </div>
              </div>
            </li>
          </ul>
          <script id="temp-script" type="application/json">{u_b64}</script>
        </body></html>
        """
        page = parse_post_list_html(sample_list, page=1)
        self.assertEqual(page.total_pages, 100)
        self.assertEqual(len(page.posts), 2)
        self.assertIsNotNone(page.current_user)
        assert page.current_user is not None
        self.assertEqual(page.current_user.username, "tester")
        self.assertEqual(page.posts[0].post_id, 832584)
        self.assertTrue(page.posts[0].pinned)
        self.assertEqual(page.posts[0].views, 554537)
        self.assertEqual(page.posts[0].comments_count, 856)
        self.assertEqual(page.posts[0].last_commenter, "phaimon")
        self.assertEqual(page.posts[0].category, "dev")
        self.assertEqual(page.posts[1].post_id, 1147624)
        self.assertFalse(page.posts[1].pinned)
        self.assertEqual(page.posts[1].comments_count, 15)


class TestCheckinAndConfig(unittest.TestCase):
    def test_parse_checkin_responses(self) -> None:
        ok = parse_checkin_response(
            200,
            json.dumps({"success": True, "message": "签到成功，获得 12 个鸡腿", "gain": 12, "current": 345}),
            random_mode=True,
        )
        self.assertEqual(ok.status, "success")
        self.assertEqual(ok.gain, 12)
        self.assertEqual(ok.current, 345)

        dup = parse_checkin_response(
            500,
            json.dumps({"success": False, "message": "今天已完成签到，请勿重复操作"}),
            random_mode=False,
        )
        self.assertEqual(dup.status, "already")

        unauth = parse_checkin_response(
            404,
            json.dumps({"success": False, "message": "USER NOT FOUND"}),
        )
        self.assertEqual(unauth.status, "unauthorized")

    def test_extract_headers_from_curl(self) -> None:
        curl_cmd = """curl 'https://www.nodeseek.com/api/attendance?random=true' \\
          -H 'accept: application/json' \\
          -b 'session=abc123456789; cf_clearance=xyz987654321' \\
          -H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'
        """
        cookie, ua = extract_headers_from_curl(curl_cmd)
        self.assertEqual(cookie, "session=abc123456789; cf_clearance=xyz987654321")
        self.assertEqual(ua, "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)")

    def test_mask_and_save_config(self) -> None:
        masked = mask_cookie("session=abcdefghijkl; smac=1234")
        self.assertEqual(masked, "session=***; smac=***")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = Config(cookie="session=secret123456", random_checkin=False)
            save_config(cfg, cfg_path)
            mode = os.stat(cfg_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.cookie, "session=secret123456")
            self.assertFalse(loaded.random_checkin)


class TestUIWidth(unittest.TestCase):
    def test_cjk_display_width(self) -> None:
        self.assertEqual(display_width("abc中文"), 7)
        self.assertEqual(display_width(pad_display("中文", 8)), 8)
        trimmed = truncate_display("非常长的中文标题测试", 9)
        self.assertLessEqual(display_width(trimmed), 9)
        self.assertTrue(trimmed.endswith("…"))


class TestCommentUserAndTUI(unittest.TestCase):
    def test_parse_comment_response(self) -> None:
        ok = parse_comment_response(
            200,
            json.dumps({"success": True, "redirect": "/post-1147531-1", "redirectHash": "#8"}),
        )
        self.assertEqual(ok.status, "success")
        self.assertEqual(ok.redirect, "/post-1147531-1")
        self.assertEqual(ok.redirect_hash, "#8")

        unauth = parse_comment_response(401, json.dumps({"success": False, "message": "未登录"}))
        self.assertEqual(unauth.status, "unauthorized")

        err = parse_comment_response(400, json.dumps({"success": False, "message": "评论太频繁"}))
        self.assertEqual(err.status, "error")
        self.assertIn("频繁", err.message)

    def test_extract_user_from_html(self) -> None:
        payload = {
            "pageType": "post",
            "user": {
                "member_id": 12345,
                "member_name": "alice_ns",
                "rank": 4,
                "coin": 520,
                "unViewedCount": 3,
                "isAdmin": False,
            },
        }
        b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        html_doc = f'<html><body><script id="temp-script" type="application/json">{b64}</script></body></html>'
        user = extract_user_from_html(html_doc)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertEqual(user.member_id, 12345)
        self.assertEqual(user.username, "alice_ns")
        self.assertEqual(user.rank, 4)
        self.assertEqual(user.coin, 520)
        self.assertEqual(user.unread_count, 3)

        guest_b64 = base64.b64encode(json.dumps({"user": None}).encode("utf-8")).decode("ascii")
        guest_html = f'<script id="temp-script" type="application/json">{guest_b64}</script>'
        self.assertIsNone(extract_user_from_html(guest_html))

    def test_tui_slash_match_and_render(self) -> None:
        cmds = match_slash_commands("/c")
        names = [c.name for c in cmds]
        self.assertIn("/checkin", names)
        self.assertIn("/cat", names)
        self.assertEqual(match_slash_commands("hello"), [])

        app = NodeSeekTUI()
        app.all_posts = [
            PostSummary(
                post_id=1147531,
                title="测试帖子标题",
                author="alice",
                category="tech",
                link="https://www.nodeseek.com/post-1147531-1",
                pub_date="2026-12-22 14:37:52",
                pub_timestamp=1797921472.0,
                description="摘要内容",
            )
        ]
        app._apply_filters()
        app.login_status.logged_in = True
        app.login_status.state = "logged_in"
        app.login_status.user = UserProfile(member_id=1, username="alice", rank=4, coin=328)

        # Render all views cleanly at width=90, height=24
        hdr = app._render_header(90)
        self.assertEqual(len(hdr), 3)
        self.assertIn("alice", hdr[0])
        self.assertIn("328", hdr[0])

        # Regression: rank-gated post H1 with lock badge & CRLF must never inject newlines into header
        rank_html = (
            '<html><body>'
            '<h1><a href="/post-1148293-1" class="post-title-link">收-ZgoCloud 9.9/年</a> '
            '<span><svg><use href="#lock"></use></svg> <span>\r\n  1\r\n</span></span></h1>'
            '<div class="content-item op-item"><a class="author-name">spiritnet</a>'
            '<article class="post-content"><p>收一台</p></article></div>'
            '</body></html>'
        )
        parsed_rank = parse_post_html(rank_html, post_id=1148293, page=1)
        self.assertEqual(parsed_rank.title, "收-ZgoCloud 9.9/年")
        app.view = "post"
        app.current_post = parsed_rank
        post_hdr = app._render_header(90)
        self.assertIn("‹ 返回", post_hdr[0])
        for row in post_hdr:
            self.assertNotIn("\n", row)
            self.assertNotIn("\r", row)
        app.view = "list"

        list_lines = app._render_list_view(90, 14)
        self.assertEqual(len(list_lines), 14)

        app.current_post = PostDetail(
            post_id=1147531,
            page=1,
            title="测试帖子标题",
            author="alice",
            category="tech",
            link="https://www.nodeseek.com/post-1147531-1",
            total_pages=2,
            floors=[
                PostFloor(floor="#0", author="alice", time_str="2026-12-22 14:37:52", content="主楼正文", is_op=True),
                PostFloor(floor="#1", author="bob", time_str="2026-12-22 14:38:00", content="沙发评论", is_op=False),
            ],
        )
        app.view = "post"
        post_lines = app._render_post_view(90, 14)
        self.assertEqual(len(post_lines), 14)
        self.assertTrue(any("沙发评论" in ln for ln in app.post_rendered_lines))

        app.input_text = "/ch"
        app.cursor_pos = 3
        popup = app._render_popup(90, match_slash_commands("/ch"))
        self.assertTrue(any("/checkin" in ln for ln in popup))
        inp_lines, col = app._render_input_box(90)
        self.assertEqual(len(inp_lines), 3)
        self.assertGreater(col, 4)

        # /exit, /quit, /q and plain exit in list view all exit cleanly
        self.assertTrue(any(c.name == "/exit" for c in match_slash_commands("/ex")))
        self.assertTrue(any(c.name == "/exit" for c in match_slash_commands("/qu")))
        for view_name, cmd_text in [("list", "/exit"), ("list", "/quit"), ("list", "/q"), ("list", "exit"), ("login", "/exit")]:
            app._running = True
            app.view = view_name
            app.input_text = cmd_text
            app.cursor_pos = len(cmd_text)
            app._execute_input()
            self.assertFalse(app._running, f"{cmd_text!r} in view {view_name!r} should exit TUI")

    def test_theme_detection_and_light_readability(self) -> None:
        self.assertEqual(parse_osc11_theme("\x1b]11;rgb:ffff/ffff/ffff\x07"), "light")
        self.assertEqual(parse_osc11_theme("\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\"), "dark")
        self.assertEqual(detect_env_theme({"COLORFGBG": "0;15"}), "light")
        self.assertEqual(detect_env_theme({"COLORFGBG": "15;0"}), "dark")
        self.assertIs(resolve_theme("auto", "light"), LIGHT_THEME)
        self.assertIs(resolve_theme("auto", "dark"), DARK_THEME)
        self.assertIs(resolve_theme("auto", None), ADAPTIVE_THEME)

        # Verify light and adaptive themes NEVER emit bright-white foreground (\x1b[97m) for titles or body text
        for mode in ("light", "auto"):
            app = NodeSeekTUI(theme_override=mode)
            app.all_posts = [
                PostSummary(
                    post_id=1,
                    title="白底可见标题",
                    author="alice",
                    category="daily",
                    link="https://www.nodeseek.com/post-1-1",
                    pub_date="2026-12-22 14:00:00",
                    pub_timestamp=1797921472.0,
                    description="正文摘要",
                )
            ]
            app._apply_filters()
            list_out = "\n".join(app._render_list_view(90, 10))
            self.assertNotIn("\x1b[97m", list_out)
            app.current_post = PostDetail(
                post_id=1,
                page=1,
                title="白底可见标题",
                author="alice",
                category="daily",
                link="https://www.nodeseek.com/post-1-1",
                floors=[PostFloor(floor="#0", author="alice", time_str="", content="白底可见正文", is_op=True)],
            )
            app.view = "post"
            post_out = "\n".join(app._render_post_view(90, 10))
            self.assertNotIn("\x1b[97m", post_out)
            app.input_text = "测试输入"
            app.cursor_pos = 4
            inp_out = "\n".join(app._render_input_box(90)[0])
            self.assertNotIn("\x1b[97m", inp_out)

    def test_credit_parsing_and_account_dashboard(self) -> None:
        raw_rows = [
            [1, 500, "回帖奖励", "2026-12-22T07:23:53.000Z"],   # 2026-12-22 15:23:53 BJT
            [5, 499, "发帖奖励", "2026-12-22T01:10:00.000Z"],   # 2026-12-22 09:10:00 BJT
            [8, 494, "签到收益8个鸡腿", "2026-12-22T00:05:57.000Z"],  # 2026-12-22 08:05:57 BJT
            [1, 486, "回帖奖励", "2026-12-21T16:05:00.000Z"],   # 2026-12-22 00:05:00 BJT (still today in UTC+8!)
            [-5, 485, "内版发帖扣费", "2026-12-22T02:00:00.000Z"],
            [1, 484, "回帖奖励", "2026-12-21T15:59:59.000Z"],   # 2026-12-21 23:59:59 BJT (yesterday!)
        ]
        entries = parse_credit_entries(raw_rows)
        self.assertEqual(len(entries), 6)
        self.assertEqual(entries[3].date_bjt, "2026-12-22")
        self.assertEqual(entries[5].date_bjt, "2026-12-21")

        user = UserProfile(member_id=10001, username="demo_user", rank=3, coin=500, stardust=10, n_post=12, n_comment=34)
        dash = build_account_dashboard(user, entries, today_bjt="2026-12-22")
        self.assertEqual(dash.today_gain, 15)  # 1 + 5 + 8 + 1
        self.assertEqual(dash.today_spend, 5)
        self.assertEqual(dash.today_net, 10)
        self.assertTrue(dash.today_checked_in)
        self.assertEqual(dash.today_checkin_gain, 8)
        self.assertEqual(dash.today_posts, 1)
        self.assertEqual(dash.today_post_gain, 5)
        self.assertEqual(dash.today_comments, 2)
        self.assertEqual(dash.today_comment_gain, 2)
        self.assertEqual(len(dash.today_entries), 5)

        app = NodeSeekTUI(theme_override="light")
        app.dashboard = dash
        app.view = "status"
        rendered = "\n".join(app._render_status_view(96, 20))
        self.assertIn("+15 鸡腿", rendered)
        self.assertIn("Lv.3 → Lv.4", rendered)
        self.assertIn("500/1600", rendered)
        self.assertIn("还差", rendered)
        self.assertIn("1100", rendered)
        self.assertIn("查看我的发帖 (12)", rendered)
        self.assertIn("查看我的评论 (34)", rendered)
        self.assertTrue(any(r[3] == "open_my_posts" for r in app._hit_regions))
        self.assertTrue(any(r[3] == "open_my_comments" for r in app._hit_regions))
        self.assertIn("1/4 篇", rendered)
        self.assertIn("+5/20 鸡腿", rendered)
        self.assertIn("2/20 条", rendered)
        self.assertIn("+2/20 鸡腿", rendered)
        self.assertIn("签到收益8个鸡腿", rendered)

        # Level progress math, CLI dashboard, TUI header & max level handling
        lp4 = compute_level_progress(4, 2461)
        self.assertIsNotNone(lp4)
        assert lp4 is not None
        self.assertEqual(lp4.current_level, 4)
        self.assertEqual(lp4.current_threshold, 1600)
        self.assertEqual(lp4.next_level, 5)
        self.assertEqual(lp4.next_threshold, 2500)
        self.assertEqual(lp4.coins_needed, 39)
        self.assertFalse(lp4.is_max)
        self.assertAlmostEqual(lp4.progress_ratio, 861 / 900, places=4)

        lp0 = compute_level_progress(0, -10)
        assert lp0 is not None
        self.assertEqual(lp0.next_level, 1)
        self.assertEqual(lp0.coins_needed, 110)
        self.assertEqual(lp0.progress_ratio, 0.0)

        lp6 = compute_level_progress(6, 4000)
        assert lp6 is not None
        self.assertTrue(lp6.is_max)
        self.assertIsNone(lp6.next_level)
        self.assertEqual(lp6.coins_needed, 0)
        self.assertIsNone(compute_level_progress(4, None))

        user_lv4 = UserProfile(member_id=72074, username="BurgerKing", rank=4, coin=2461, stardust=33, n_post=91, n_comment=1776)
        dash_lv4 = build_account_dashboard(user_lv4, entries, today_bjt="2026-12-22")
        self.assertEqual(dash_lv4.to_dict()["level_progress"]["coins_needed"], 39)
        cli_out = strip_ansi(render_account_dashboard(dash_lv4))
        self.assertIn("Lv.4 → Lv.5", cli_out)
        self.assertIn("2461/2500 鸡腿", cli_out)
        self.assertIn("还差 39 鸡腿", cli_out)

        app.dashboard = dash_lv4
        app._hit_regions = []
        hdr_lv4 = strip_ansi("\n".join(app._render_header(110)))
        self.assertIn("距Lv.5差39", hdr_lv4)
        body_lv4 = strip_ansi("\n".join(app._render_status_view(96, 20)))
        self.assertIn("Lv.4 → Lv.5", body_lv4)
        self.assertIn("还差 39 鸡腿", body_lv4)
        self.assertIn("95.7%", body_lv4)

        user_lv6 = UserProfile(member_id=10002, username="top_user", rank=6, coin=4200)
        dash_lv6 = build_account_dashboard(user_lv6, entries, today_bjt="2026-12-22")
        cli_lv6 = strip_ansi(render_account_dashboard(dash_lv6))
        self.assertIn("已达最高等级", cli_lv6)
        app.dashboard = dash_lv6
        self.assertIn("已满级", strip_ansi("\n".join(app._render_header(110))))
        self.assertIn("已达最高等级", strip_ansi("\n".join(app._render_status_view(96, 20))))

        # Maxed-out daily reward cap displays ✓已达上限 badge
        dash_full = build_account_dashboard(user, entries, today_bjt="2026-12-22")
        dash_full.today_posts = 4
        dash_full.today_post_gain = 20
        dash_full.today_comments = 20
        dash_full.today_comment_gain = 20
        app.dashboard = dash_full
        rendered_full = "\n".join(app._render_status_view(96, 20))
        self.assertIn("4/4 篇", rendered_full)
        self.assertIn("20/20 条", rendered_full)
        self.assertIn("✓已达上限", rendered_full)

    def test_mouse_click_decoding_and_hitboxes(self) -> None:
        self.assertEqual(KeyReader._map_escape_seq(b"\x1b[<0;15;7M"), ("mouse_click", (15, 7)))
        self.assertIsNone(KeyReader._map_escape_seq(b"\x1b[<0;15;7m"))  # release ignored
        self.assertEqual(KeyReader._map_escape_seq(b"\x1b[<2;10;5M"), ("mouse_right_click", (10, 5)))
        self.assertEqual(KeyReader._map_escape_seq(b"\x1b[<64;10;5M"), ("key", "WHEEL_UP"))

        app = NodeSeekTUI(theme_override="light")
        app.all_posts = [
            PostSummary(post_id=101, title="第一篇", author="a", category="daily", link="", pub_date="", pub_timestamp=0.0),
            PostSummary(post_id=102, title="第二篇", author="b", category="tech", link="", pub_date="", pub_timestamp=0.0),
        ]
        app._apply_filters()
        app._hit_regions = []
        app._render_header(100)
        app._render_list_view(100, 14)

        # Click row 7 (second post, index 1) -> selects index 1
        app._handle_event("mouse_click", (20, 7))
        self.assertEqual(app.selected_idx, 1)

        # Test clicking floor #1 in post view -> fills "@bob #1 "
        app.current_post = PostDetail(
            post_id=102,
            page=1,
            title="第二篇",
            author="b",
            category="tech",
            link="",
            floors=[
                PostFloor(floor="#0", author="b", time_str="", content="主楼", is_op=True),
                PostFloor(floor="#1", author="bob", time_str="", content="测试回复", is_op=False),
            ],
        )
        app.view = "post"
        app._hit_regions = []
        app._render_header(100)
        app._render_post_view(100, 16)
        floor1_region = next(r for r in app._hit_regions if r[3] == "post_floor" and r[4] == 1)
        app._handle_event("mouse_click", (10, floor1_region[0]))
        self.assertEqual(app.selected_floor_idx, 1)
        self.assertEqual(app.input_text, "@bob #1 ")

        # Right click returns to list view
        app._handle_event("mouse_right_click", (10, 10))
        self.assertEqual(app.view, "list")


class TestAutoCheckinAndLogs(unittest.TestCase):
    def test_unit_render_and_parse(self) -> None:
        self.assertEqual(DEFAULT_AUTO_TIME, "00:00")
        self.assertEqual(DEFAULT_RANDOM_DELAY_MINUTES, 30)
        self.assertEqual(normalize_time_str("0:05"), "00:05")
        self.assertEqual(normalize_delay_minutes("30"), 30)
        with self.assertRaises(ValueError):
            normalize_time_str("25:00")
        with self.assertRaises(ValueError):
            normalize_delay_minutes(-1)

        tmr = render_timer_unit(time_str="00:00", random_delay_minutes=30)
        self.assertIn("OnCalendar=*-*-* 00:00:00 Asia/Shanghai", tmr)
        self.assertIn("RandomizedDelaySec=1800", tmr)
        self.assertEqual(parse_timer_unit(tmr), ("00:00", 30, "Asia/Shanghai"))

        svc = render_service_unit(["/usr/local/bin/nodeseek"], home_dir="/home/demo", mode="fixed")
        self.assertIn("ExecStart=/usr/local/bin/nodeseek checkin --source auto --fixed", svc)
        self.assertIn("SuccessExitStatus=0 2 3", svc)
        self.assertEqual(parse_service_unit(svc), "fixed")

    def test_total_log_size_cap(self) -> None:
        self.assertEqual(MAX_TOTAL_LOG_BYTES, 20 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            log_p = Path(tmp) / "nodeseek.log"
            hist_p = Path(tmp) / "checkin_history.json"
            append_checkin_history({"status": "already", "message": "今天已完成签到"}, path=hist_p)
            cap = 2048
            for i in range(60):
                append_cli_log(
                    "auto-checkin",
                    "already",
                    f"第 {i:03d} 次记录：今天已完成签到，请勿重复操作",
                    path=log_p,
                    max_total_bytes=cap,
                )
                total = get_total_log_bytes(log_path=log_p, history_path=hist_p)
                self.assertLessEqual(total, cap)
            recent = read_cli_logs(lines=5, path=log_p)
            self.assertTrue(any("059" in ln for ln in recent))
            self.assertFalse(any("000" in ln for ln in recent))

    def test_tui_autocheckin_view(self) -> None:
        cmds = match_slash_commands("/au")
        self.assertTrue(any(c.name == "/autocheckin" for c in cmds))

        app = NodeSeekTUI(theme_override="light")
        app.auto_checkin_status = AutoCheckinStatus(
            supported=True,
            scope="system",
            enabled=True,
            active=True,
            installed=True,
            time_str="00:00",
            random_delay_minutes=30,
            next_run="2026-12-23 00:14:22",
            next_run_relative="7小时后",
            log_path="/home/demo/.config/nodeseek-cli/nodeseek.log",
            total_log_bytes=512,
        )
        app.auto_checkin_logs = ["2026-12-22 16:30:00 +0800 [auto-checkin] [already] 今天已完成签到"]
        app.view = "autocheckin"
        app._hit_regions = []
        rendered = "\n".join(app._render_autocheckin_view(96, 20))
        self.assertIn("已开启", rendered)
        self.assertIn("00:00 + 0~30 分钟随机延迟", rendered)
        self.assertIn("2026-12-23 00:14:22", rendered)
        self.assertNotIn("\x1b[97m", rendered)
        actions = {r[3] for r in app._hit_regions}
        self.assertIn("autocheckin_toggle", actions)
        self.assertIn("autocheckin_mode", actions)


class TestUpdater(unittest.TestCase):
    def test_update_check_reads_version_from_reported_commit(self) -> None:
        sha = "a" * 40
        repo = "realwuxiong/nodeseek-cli"
        api_base = f"https://api.github.com/repos/{repo}"
        api_url = f"{api_base}/commits/master?_=123"
        raw_url = f"https://raw.githubusercontent.com/{repo}/{sha}/nodeseek_cli/__init__.py"
        contents_url = f"{api_base}/contents/nodeseek_cli/__init__.py?ref={sha}"
        responses = {
            api_url: json.dumps({"sha": sha, "commit": {"message": "Version bump"}}).encode(),
            raw_url: b'__version__ = "0.2.2"\n',
            contents_url: b'__version__ = "0.2.2"\n',
        }

        def read(url: str, **kwargs) -> bytes:
            if url not in responses:
                raise UpdateError("URL unavailable")
            return responses[url]

        with (
            patch("nodeseek_cli.updater._detect_local_install", return_value=("git", sha, repo, "master")),
            patch("nodeseek_cli.updater._http_get_bytes", side_effect=read),
            patch("nodeseek_cli.updater._save_update_cache"),
            patch("nodeseek_cli.updater.time.time_ns", return_value=123),
            patch("nodeseek_cli.updater.__version__", "0.2.2"),
        ):
            info = check_for_updates(cfg=Config())
            self.assertEqual(info.latest_label(), "v0.2.2 (aaaaaaa)")
            self.assertFalse(info.has_update)

            del responses[raw_url]
            self.assertEqual(check_for_updates(cfg=Config()).latest_version, "0.2.2")

            del responses[contents_url]
            with self.assertRaisesRegex(UpdateError, "无法读取远端提交"):
                check_for_updates(cfg=Config())

    @unittest.skipUnless(shutil.which("git"), "Git is required for self-update")
    def test_git_update_replaces_installed_code_with_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            upstream = Path(tempdir) / "upstream"
            checkout = Path(tempdir) / "checkout"

            def git(path: Path, *args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()

            upstream.mkdir()
            git(upstream, "init", "--initial-branch=master")
            package = upstream / "nodeseek_cli"
            package.mkdir()
            (package / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
            git(upstream, "add", ".")
            git(upstream, "commit", "-m", "Initial version")
            git(upstream, "clone", "--depth=1", upstream.as_uri(), str(checkout))
            (package / "__init__.py").write_text('__version__ = "0.2.0"\n', encoding="utf-8")
            git(upstream, "commit", "-am", "New version")
            git(checkout, "fetch", "--depth=1", "origin", "master")

            with (
                patch("nodeseek_cli.updater.check_for_updates", side_effect=AssertionError("Unexpected API check")),
                patch("nodeseek_cli.updater._save_update_cache"),
                patch("nodeseek_cli.updater.append_cli_log"),
            ):
                updated, _, info = perform_update(cfg=Config(), install_dir=checkout)
                self.assertTrue(updated)
                self.assertEqual(info.current_version, "0.2.0")
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), git(upstream, "rev-parse", "HEAD"))

                installed = checkout / "nodeseek_cli" / "__init__.py"
                installed.write_text("local commit\n", encoding="utf-8")
                git(checkout, "commit", "-am", "Local change")
                installed.write_text("uncommitted change\n", encoding="utf-8")
                (package / "__init__.py").write_text('__version__ = "0.3.0"\n', encoding="utf-8")
                git(upstream, "commit", "-am", "New upstream change")
                updated, _, info = perform_update(cfg=Config(), install_dir=checkout)
                self.assertTrue(updated)
                self.assertEqual(info.current_version, "0.3.0")
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), git(upstream, "rev-parse", "HEAD"))
                self.assertEqual(installed.read_text(encoding="utf-8"), '__version__ = "0.3.0"\n')

                self.assertFalse(perform_update(cfg=Config(), install_dir=checkout)[0])
                installed.write_text("another uncommitted change\n", encoding="utf-8")
                self.assertTrue(perform_update(cfg=Config(), install_dir=checkout)[0])
                self.assertEqual(installed.read_text(encoding="utf-8"), '__version__ = "0.3.0"\n')

    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(parse_version_tuple("0.1.0"), (0, 1, 0))
        self.assertEqual(parse_version_tuple("v1.2.10"), (1, 2, 10))
        self.assertTrue(is_newer_version("0.1.1", "0.1.0"))
        self.assertTrue(is_newer_version("0.2", "0.1.9"))
        self.assertFalse(is_newer_version("0.1.0", "0.1.0"))
        self.assertFalse(is_newer_version("0.0.9", "0.1.0"))
        self.assertEqual(extract_version_from_init('__version__ = "0.2.3"\n'), "0.2.3")

        info = UpdateInfo(
            current_version="0.1.0",
            latest_version="0.2.0",
            current_commit="1234567abcdef",
            latest_commit="89abcde012345",
            has_update=True,
        )
        self.assertEqual(info.current_label(), "v0.1.0 (1234567)")
        self.assertEqual(info.latest_label(), "v0.2.0 (89abcde)")

        cmds = match_slash_commands("/up")
        self.assertTrue(any(c.name == "/update" for c in cmds))


class TestNotificationsAndReminders(unittest.TestCase):
    def test_parse_unread_counts_dict_and_int(self) -> None:
        uc = parse_unread_counts({"message": 1, "atMe": 2, "reply": 3, "all": 6})
        self.assertEqual(uc.at_me, 2)
        self.assertEqual(uc.reply, 3)
        self.assertEqual(uc.message, 1)
        self.assertEqual(uc.total, 6)
        self.assertIn("@我 2", uc.summary_text())
        self.assertIn("回复 3", uc.summary_text())
        self.assertIn("私信 1", uc.summary_text())

        uc_int = parse_unread_counts(4)
        self.assertEqual(uc_int.total, 4)

        # Embedded user HTML with real NodeSeek dict unViewedCount
        payload = {
            "user": {
                "member_id": 72074,
                "member_name": "demo",
                "rank": 4,
                "coin": 100,
                "unViewedCount": {"message": 1, "atMe": 2, "reply": 0, "all": 3},
            }
        }
        b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        user = extract_user_from_html(f'<script id="temp-script">{b64}</script>')
        self.assertIsNotNone(user)
        assert user is not None
        self.assertEqual(user.unread_count, 3)
        self.assertEqual(user.unread_counts.at_me, 2)
        self.assertEqual(user.unread_counts.message, 1)

    def test_floor_to_page_and_notification_parsers(self) -> None:
        self.assertEqual(floor_to_page(1), 1)
        self.assertEqual(floor_to_page(10), 1)
        self.assertEqual(floor_to_page(11), 2)
        self.assertEqual(floor_to_page(16), 2)
        self.assertEqual(floor_to_page(21), 3)

        at_rows = [
            {
                "id": 4607352,
                "viewed": 0,
                "comment_id": 15239762,
                "floor_id": 16,
                "created_at": "2026-12-22T08:55:26.000Z",
                "commenter_id": 38599,
                "title": "日区学生活动什么时候结束",
                "post_id": 1147311,
                "commenter_name": "rocky",
            }
        ]
        items = parse_notification_items(at_rows, kind="at_me")
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0].viewed)
        self.assertEqual(items[0].page, 2)
        self.assertEqual(items[0].link(), "https://www.nodeseek.com/post-1147311-2#16")

        msg_rows = [
            {
                "receiver_id": 72074,
                "sender_id": 5230,
                "max_id": 10075096,
                "content": "您的 [评论](https://www.nodeseek.com/post-1-1#2) 被用户 [小明](https://www.nodeseek.com/space/2) 投喂鸡腿",
                "created_at": "2026-12-22T07:27:22.000Z",
                "viewed": 0,
                "sender_name": "系统通知",
                "receiver_name": "me",
            },
            {
                "receiver_id": 99999,
                "sender_id": 72074,
                "max_id": 9760074,
                "content": "你好，还在吗？",
                "created_at": "2026-12-21T09:00:00.000Z",
                "viewed": 0,
                "sender_name": "me",
                "receiver_name": "alice",
            },
        ]
        convs = parse_message_conversations(msg_rows, my_uid=72074)
        self.assertEqual(len(convs), 2)
        self.assertEqual(convs[0].peer_id, 5230)
        self.assertFalse(convs[0].viewed)
        self.assertEqual(convs[0].latest_preview, "您的 评论 被用户 小明 投喂鸡腿")
        self.assertEqual(convs[1].peer_id, 99999)
        self.assertEqual(convs[1].peer_name, "alice")
        self.assertTrue(convs[1].last_from_me)
        self.assertTrue(convs[1].viewed)

        thread = parse_message_thread(
            {
                "success": True,
                "talkTo": {"member_id": 5230, "member_name": "系统通知", "rank": 3},
                "msgArray": [
                    {
                        "id": 1,
                        "sender_id": 5230,
                        "receiver_id": 72074,
                        "viewed": 1,
                        "content": "第一条系统消息",
                        "created_at": "2026-12-22T07:00:00.000Z",
                        "is_markdown": 1,
                    }
                ],
            }
        )
        self.assertEqual(thread.peer_name, "系统通知")
        self.assertEqual(len(thread.messages), 1)
        self.assertEqual(clean_markdown_preview("[链接](https://a.b)"), "链接")

    def test_cli_ui_and_tui_notifications_and_reminders(self) -> None:
        counts = UnreadCounts(at_me=1, reply=2, message=1, total=4)
        at_item = NotificationItem(
            id=10,
            kind="at_me",
            viewed=False,
            comment_id=100,
            floor_id=12,
            post_id=1147311,
            title="测试通知帖子",
            commenter_id=20,
            commenter_name="rocky",
            time_local="2026-12-22 16:55:26",
        )
        conv = MessageConversation(
            peer_id=5230,
            peer_name="系统通知",
            latest_id=999,
            latest_content="收到投喂",
            latest_preview="收到投喂",
            time_local="2026-12-22 15:27:22",
            viewed=False,
        )
        overview = render_notifications_overview(counts, at_me=[at_item], replies=[], conversations=[conv])
        self.assertIn("未读 4 条", overview)
        self.assertIn("测试通知帖子", overview)
        self.assertIn("系统通知", overview)

        thread = MessageThread(
            peer_id=5230,
            peer_name="系统通知",
            messages=[
                PrivateMessage(
                    id=1,
                    sender_id=5230,
                    receiver_id=72074,
                    viewed=False,
                    content="投喂鸡腿通知",
                    time_local="2026-12-22 15:27:22",
                )
            ],
        )
        th_out = render_message_thread(thread, my_uid=72074)
        self.assertIn("投喂鸡腿通知", th_out)

        # CLI argument parser checks
        parser = build_parser()
        ns = parser.parse_args(["notify", "-u", "-t", "at"])
        self.assertIn(ns.notify_action, (None, "list"))
        self.assertTrue(ns.unread)
        self.assertEqual(ns.type, "at")
        ns_list = parser.parse_args(["notify", "list", "-u"])
        self.assertEqual(ns_list.notify_action, "list")
        self.assertTrue(ns_list.unread)
        ns_watch = parser.parse_args(["notify", "watch", "-i", "30", "--desktop"])
        self.assertEqual(ns_watch.notify_action, "watch")
        self.assertEqual(ns_watch.interval, 30)
        self.assertTrue(ns_watch.desktop)

        # TUI slash match, live reminder alerting, header badge, and light-theme readability
        cmds = match_slash_commands("/no")
        self.assertTrue(any(c.name == "/notify" for c in cmds))

        app = NodeSeekTUI(theme_override="light")
        app.cfg.notify_bell = True
        app.login_status.logged_in = True
        app.login_status.state = "logged_in"
        app.login_status.user = UserProfile(member_id=72074, username="alice", rank=4, coin=500)

        # Initial unread triggers startup reminder + bell
        alerted = app._apply_unread_counts_locked(UnreadCounts(at_me=1, reply=1, message=0, total=2))
        self.assertTrue(alerted)
        self.assertTrue(app._pending_bell)
        self.assertIn("2 条未读通知", app.status_msg)
        app._pending_bell = False

        # Same count does NOT re-alert
        alerted_same = app._apply_unread_counts_locked(UnreadCounts(at_me=1, reply=1, message=0, total=2))
        self.assertFalse(alerted_same)
        self.assertFalse(app._pending_bell)

        # Increased count triggers new-notification reminder + bell
        alerted_new = app._apply_unread_counts_locked(UnreadCounts(at_me=2, reply=1, message=1, total=4))
        self.assertTrue(alerted_new)
        self.assertTrue(app._pending_bell)
        self.assertIn("收到 2 条新通知", app.status_msg)

        app.notify_at_me = [at_item]
        app.notify_conversations = [conv]
        app.view = "notifications"
        app._hit_regions = []
        hdr = app._render_header(100)
        self.assertIn("4未读", hdr[0])
        actions_hdr = {r[3] for r in app._hit_regions}
        self.assertIn("header_notify", actions_hdr)
        self.assertIn("notify_tab", actions_hdr)
        self.assertIn("notify_read_all", actions_hdr)

        body = "\n".join(app._render_notifications_view(100, 14))
        self.assertIn("测试通知帖子", body)
        self.assertNotIn("\x1b[97m", body)

        app.current_thread = thread
        app.view = "message_thread"
        th_body = "\n".join(app._render_message_thread_view(100, 14))
        self.assertIn("投喂鸡腿通知", th_body)
        self.assertNotIn("\x1b[97m", th_body)


class TestCreatePost(unittest.TestCase):
    def test_rank_and_response_parsing(self) -> None:
        self.assertEqual(normalize_post_rank(0), 0)
        self.assertEqual(normalize_post_rank("公开"), 0)
        self.assertEqual(normalize_post_rank("Lv2"), 2)
        self.assertEqual(normalize_post_rank("私有"), 255)
        self.assertEqual(normalize_post_rank("private"), 255)
        self.assertIsNone(normalize_post_rank("99"))
        self.assertEqual(post_rank_label(0), "公开")
        self.assertEqual(post_rank_label(2), "Lv2+")
        self.assertEqual(post_rank_label(255), "私有")
        self.assertEqual(normalize_category("生活"), "life")
        self.assertEqual(normalize_category("内板"), "inside")

        ok = parse_create_post_response(
            200,
            json.dumps({"success": True, "redirect": "/post-1149999-1", "redirectHash": ""}),
        )
        self.assertEqual(ok.status, "success")
        self.assertEqual(ok.post_id, 1149999)
        self.assertEqual(ok.redirect, "/post-1149999-1")

        unauth = parse_create_post_response(401, json.dumps({"success": False, "message": "未登录"}))
        self.assertEqual(unauth.status, "unauthorized")

        err = parse_create_post_response(400, json.dumps({"success": False, "message": "发帖太频繁"}))
        self.assertEqual(err.status, "error")
        self.assertIn("频繁", err.message)

    def test_cli_new_parser_and_tui_compose_view(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["new", "-c", "技术", "-t", "测试标题", "--rank", "Lv1", "第一段正文"])
        self.assertEqual(ns.category, "技术")
        self.assertEqual(ns.title, "测试标题")
        self.assertEqual(ns.rank, "Lv1")
        self.assertEqual(ns.content, ["第一段正文"])

        cmds = match_slash_commands("/ne")
        self.assertTrue(any(c.name == "/new" for c in cmds))

        app = NodeSeekTUI(theme_override="light")
        app.cfg.cookie = "session=test123"
        app.open_compose_view("tech")
        self.assertEqual(app.view, "compose")
        self.assertEqual(app.compose_focus, "title")

        # Enter title -> moves focus to body
        app.input_text = "我的测试帖子"
        app.cursor_pos = len(app.input_text)
        app._execute_input()
        self.assertEqual(app.compose_title, "我的测试帖子")
        self.assertEqual(app.compose_focus, "body")

        # Paste multi-line Markdown body
        app._handle_event("paste", "第一行内容\n第二行 **加粗**")
        self.assertEqual(app.compose_body_lines, ["第一行内容", "第二行 **加粗**"])

        # Compose popup commands
        app.input_text = "/s"
        self.assertTrue(any(c.name == "/send" for c in app._popup_commands()))
        app.input_text = ""

        # Render header & body in light mode (no bright-white foreground)
        app._hit_regions = []
        hdr = app._render_header(100)
        body = app._render_compose_view(100, 16)
        self.assertEqual(len(hdr), 3)
        self.assertEqual(len(body), 16)
        joined = "\n".join(body)
        self.assertIn("我的测试帖子", joined)
        self.assertIn("第一行内容", joined)
        self.assertNotIn("\x1b[97m", joined)
        actions = {r[3] for r in app._hit_regions}
        self.assertIn("compose_cat", actions)
        self.assertIn("compose_rank", actions)
        self.assertIn("compose_editor", actions)
        self.assertIn("compose_publish", actions)

        # Inside category requires confirmation on first publish attempt
        app.open_compose_view("inside")
        app.compose_title = "内版测试"
        app.compose_body_lines = ["内容"]
        app.do_publish_post_async()
        self.assertTrue(app.compose_confirm_inside)
        self.assertIn("5 鸡腿", app.status_msg)

    def test_bracketed_paste_keeps_utf8_across_terminal_reads(self) -> None:
        text = "终端粘贴📌\n第二行"
        rest = text.encode() + b"\x1b[201~"
        for split in range(len(rest) + 1):
            with self.subTest(split=split):
                reader = KeyReader(-1)
                reader._buf.extend(b"\x1b[200~" + rest[:split])
                events = reader._drain()
                reader._buf.extend(rest[split:] + b"a")
                self.assertEqual(events + reader._drain(), [("paste", text), ("char", "a")])

    def test_keyreader_consumes_osc11_reply_even_when_split(self) -> None:
        reader = KeyReader(-1)
        # Split OSC 11 reply arriving across multiple SSH packets followed by normal char 'a'
        reader._buf.extend(b"\x1b]11;rgb:ffed/")
        ev1 = reader._drain()
        self.assertEqual(ev1, [])

        reader._buf.extend(b"ff9d/ff99\x1b")
        ev2 = reader._drain()
        self.assertEqual(ev2, [])

        reader._buf.extend(b"\\a")
        ev3 = reader._drain()
        self.assertEqual(ev3, [("osc", "11;rgb:ffed/ff9d/ff99"), ("char", "a")])

        # Also test BEL-terminated dark reply and verify theme updates dynamically
        reader._buf.extend(b"\x1b]11;rgb:1a1a/1b1b/2626\x07")
        ev4 = reader._drain()
        self.assertEqual(ev4, [("osc", "11;rgb:1a1a/1b1b/2626")])

        app = NodeSeekTUI(theme_override="auto")
        app._detected_bg = None
        app.theme = ADAPTIVE_THEME
        app._handle_event("osc", "11;rgb:ffed/ff9d/ff99")
        self.assertIs(app.theme, LIGHT_THEME)
        self.assertEqual(app.input_text, "")
        app._handle_event("osc", "11;rgb:1a1a/1b1b/2626")
        self.assertIs(app.theme, DARK_THEME)
        self.assertEqual(app.input_text, "")

    def test_official_search_parser_client_cli_and_tui(self) -> None:
        # 1. Parser extracts /search?q=...&page=N pagination links and search metadata
        u_b64 = base64.b64encode(
            json.dumps({"user": {"member_id": 7, "member_name": "searcher", "rank": 2, "coin": 50}}).encode("utf-8")
        ).decode("ascii")
        search_html = f"""<!doctype html>
        <html><body>
          <a data-sort="postTime" class="selected">新帖子</a>
          <div class="nsk-pager">
            <a href="/search?q=vps&amp;category=trade&amp;page=2">2</a>
            <a href="/search?q=vps&amp;category=trade&amp;page=42">..42</a>
          </div>
          <ul class="post-list">
            <li class="post-list-item">
              <div class="post-list-content">
                <div class="post-title"><a href="/post-1148001-1">出一台特价机器（正文含关键配置）</a></div>
                <div class="post-info">
                  <span class="info-item info-author"><a href="/space/12">seller</a></span>
                  <span class="info-item info-views"><span>88</span></span>
                  <span class="info-item info-comments-count"><span>6</span></span>
                  <time title="2026-12-22 18:00:00" datetime="2026-12-22T10:00:00.000Z">2m ago</time>
                  <a href="/categories/trade" class="info-item post-category">Trade</a>
                </div>
              </div>
            </li>
          </ul>
          <script id="temp-script" type="application/json">{u_b64}</script>
        </body></html>
        """
        page = parse_post_list_html(search_html, page=1, category="trade", source="search", keyword="vps")
        self.assertEqual(page.source, "search")
        self.assertEqual(page.keyword, "vps")
        self.assertEqual(page.total_pages, 42)
        self.assertEqual(page.sort_by, "postTime")
        self.assertEqual(len(page.posts), 1)
        self.assertEqual(page.posts[0].post_id, 1148001)

        # 2. Client search_posts: requires cookie, detects Google 302 redirect, handles empty 404
        client_no_cookie = NodeSeekClient(Config(cookie=""))
        with self.assertRaises(AuthRequiredError):
            client_no_cookie.search_posts("vps")

        client = NodeSeekClient(Config(cookie="session=abc123"))
        recorded: list[tuple[str, bool, str]] = []

        def fake_request_ok(url: str, *, method: str = "GET", data=None, headers=None, follow_redirects: bool = True):
            recorded.append((url, follow_redirects, (headers or {}).get("Cookie", "")))
            return 200, {}, search_html

        client._request = fake_request_ok  # type: ignore[method-assign]
        res = client.search_posts("vps 测试", category="交易", page=2, sort_by="postTime")
        self.assertEqual(res.source, "search")
        self.assertEqual(res.total_pages, 42)
        self.assertEqual(len(recorded), 1)
        req_url, follow_redir, req_cookie = recorded[0]
        self.assertFalse(follow_redir)
        self.assertIn("/search?q=vps+", req_url)
        self.assertIn("category=trade", req_url)
        self.assertIn("page=2", req_url)
        self.assertIn("sortBy=postTime", req_cookie)

        # Redirect to Google -> AuthRequiredError
        client._request = lambda *a, **kw: (302, {"Location": "https://www.google.com/search?q=site:www.nodeseek.com&q=vps"}, "")  # type: ignore[method-assign]
        with self.assertRaises(AuthRequiredError):
            client.search_posts("vps")

        # HTTP 404 with temp-script -> empty PostListPage (0 matches)
        empty_html = f'<html><body><script id="temp-script" type="application/json">{u_b64}</script></body></html>'
        client._request = lambda *a, **kw: (404, {}, empty_html)  # type: ignore[method-assign]
        empty_res = client.search_posts("nonexistent_kw_xyz", page=1)
        self.assertEqual(empty_res.posts, [])
        self.assertEqual(empty_res.source, "search")
        self.assertEqual(empty_res.total_pages, 1)

        # 3. CLI search subcommand parser
        parser = build_parser()
        ns = parser.parse_args(["search", "vps", "绿云", "-c", "交易", "-p", "2", "--sort", "post"])
        self.assertEqual(ns.keyword, ["vps", "绿云"])
        self.assertEqual(ns.category, "交易")
        self.assertEqual(ns.page, 2)
        self.assertEqual(ns.sort, "post")

        # 4. TUI preserves full-text server search hits (title need not contain keyword) and renders pager/sort
        app = NodeSeekTUI(theme_override="dark")
        app.list_source = "search"
        app.search_keyword = "vps"
        app.list_page = 1
        app.list_total_pages = 42
        app.all_posts = list(page.posts)
        app._apply_filters()
        self.assertEqual(len(app.posts), 1)  # Must NOT be dropped even though "vps" isn't in title
        app._hit_regions = []
        hdr = app._render_header(100)
        self.assertIn("全站搜:vps", hdr[1])
        self.assertIn("1/42页", hdr[1])
        actions = {r[3] for r in app._hit_regions}
        self.assertIn("toggle_sort", actions)
        self.assertIn("page_next", actions)


class TestMarkdownAndNativeImages(unittest.TestCase):
    def test_html_to_markdown_and_url_unwrap(self) -> None:
        self.assertEqual(
            unwrap_nodeseek_url("/jump?to=https%3A%2F%2Fgithub.com%2Ffoo%2Fbar"),
            "https://github.com/foo/bar",
        )
        self.assertEqual(
            unwrap_nodeseek_url("/post-123-1"),
            "https://www.nodeseek.com/post-123-1",
        )

        frag = (
            '<h2>安装指南</h2>'
            '<p>使用 <strong>粗体</strong>、<em>斜体</em>、<s>旧方案</s> 和 <code>apt update</code>。</p>'
            '<p>详见 <a href="/jump?to=https%3A%2F%2Fexample.com%2Fdoc">官方文档</a> '
            '<img class="sticker" src="/static/image/sticker/ac/1023.png" alt="ac1023"></p>'
            '<ul><li>第一项</li><li>第二项</li></ul>'
            '<pre><code class="language-bash">echo "hello"</code></pre>'
            '<table><thead><tr><th>项目</th><th>数值</th></tr></thead>'
            '<tbody><tr><td>内存</td><td>4GB</td></tr></tbody></table>'
            '<p><img src="https://cdn.nodeimage.com/i/demo.webp" alt="demo.webp"></p>'
        )
        md = html_to_markdown(frag)
        self.assertIn("## 安装指南", md)
        self.assertIn("**粗体**", md)
        self.assertIn("*斜体*", md)
        self.assertIn("~~旧方案~~", md)
        self.assertIn("`apt update`", md)
        self.assertIn("[官方文档](https://example.com/doc)", md)
        self.assertIn("[表情:ac1023]", md)
        self.assertIn("- 第一项\n- 第二项", md)
        self.assertIn("```bash\necho \"hello\"\n```", md)
        self.assertIn("| 项目 | 数值 |", md)
        self.assertIn("![demo.webp](https://cdn.nodeimage.com/i/demo.webp)", md)

        imgs = extract_images_from_markdown(md, floor="#0")
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0].url, "https://cdn.nodeimage.com/i/demo.webp")
        self.assertEqual(imgs[0].index, 1)

    def test_markdown_terminal_rendering(self) -> None:
        md = (
            "# 一级标题\n\n"
            "正文含 **加粗**、*斜体*、~~删除~~、`code` 和 [示例链接](https://example.com) @alice\n\n"
            "> 这是一段引用内容\n\n"
            "- [x] 已完成任务\n"
            "- [ ] 待办任务\n"
            "1. 有序一\n"
            "2. 有序二\n\n"
            "```python\nprint('hi')\n```\n\n"
            "| 节点 | 延迟 |\n"
            "| --- | ---: |\n"
            "| 香港 | 25ms |\n\n"
            "![截图](https://cdn.nodeimage.com/i/shot.png)\n"
        )
        imgs = extract_images_from_markdown(md, floor="#0")
        colored = render_markdown_lines(md, 80, palette=CLI_PALETTE_COLOR, indent="  ", images=imgs)
        joined_color = "\n".join(r.text for r in colored)
        # ANSI styles + OSC 8 hyperlink present
        self.assertIn("\x1b[1m", joined_color)
        self.assertIn("\x1b[3m", joined_color)
        self.assertIn("\x1b[9m", joined_color)
        self.assertIn("\x1b]8;;https://example.com\x1b\\", joined_color)
        self.assertIn("╭─ python", strip_ansi(joined_color))
        self.assertIn("┌", strip_ansi(joined_color))
        self.assertIn("☑", strip_ansi(joined_color))
        self.assertIn("☐", strip_ansi(joined_color))
        self.assertIn("┃", strip_ansi(joined_color))
        # Image card bound to PostImage
        img_lines = [r for r in colored if r.image is not None]
        self.assertTrue(img_lines)
        self.assertEqual(img_lines[0].image.url, "https://cdn.nodeimage.com/i/shot.png")

        # Plain mode emits zero ANSI escapes
        plain = render_markdown_lines(md, 80, palette=CLI_PALETTE_PLAIN, indent="  ", images=imgs)
        self.assertNotIn("\x1b", "\n".join(r.text for r in plain))

    def test_nodeseek_review_magic_tabs_and_ansi_blocks(self) -> None:
        # NodeQuality / Check.Place HTML with nsk-magic-tabs + language-ansi + data-ansicode=27/8
        nq_html = (
            '<div class="nsk-magic-tabs">'
            '<div class="nsk-magic-tab-title">💻基本信息</div>'
            '<div class="nsk-magic-tab-body"><pre><code class="language-ansi">'
            '<span data-ansicode="27"></span>[36m架构：<span data-ansicode="27"></span>[32mx86_64<span data-ansicode="27"></span>[0m\n'
            '<span data-ansicode="27"></span>[36mGB5单核： <span data-ansicode="27"></span>[0m'
            '<span data-ansicode="27"></span>[41m   <span data-ansicode="27"></span>[0m'
            '<span data-ansicode="8"></span>'
            '<span data-ansicode="27"></span>[41m<span data-ansicode="27"></span>[37m<span data-ansicode="27"></span>[1m|<span data-ansicode="27"></span>[0m475\n'
            '<span data-ansicode="27"></span>[2J安全测试'
            '</code></pre></div>'
            '<div class="nsk-magic-tab-title">IPv4回程</div>'
            '<div class="nsk-magic-tab-body"><p><img src="https://tcpquality.ibsgss.uk/r/demo.png?section=ipv4" alt=""></p></div>'
            '</div>'
        )
        md = html_to_markdown(nq_html)
        self.assertIn("## 💻基本信息", md)
        self.assertIn("## IPv4回程", md)
        self.assertIn("```ansi", md)
        self.assertIn("\x1b[36m架构：", md)
        self.assertNotIn("[2J", md)  # Dangerous non-SGR clear-screen sequence must be stripped
        self.assertNotIn("\x08", md)  # Backspace resolved into line buffer

        imgs = extract_images_from_markdown(md, floor="#0")
        self.assertEqual(len(imgs), 1)
        colored = render_markdown_lines(md, 90, palette=CLI_PALETTE_COLOR, images=imgs)
        joined_color = "\n".join(r.text for r in colored)
        self.assertIn("▌ 💻基本信息", strip_ansi(joined_color))
        self.assertIn("▌ IPv4回程", strip_ansi(joined_color))
        self.assertIn("\x1b[36m架构：", joined_color)
        self.assertIn("\x1b[32mx86_64", joined_color)
        # Backspace overwrote 3rd space with '|' -> 2 spaces before '|'
        self.assertIn("GB5单核：   |475", strip_ansi(joined_color))
        self.assertNotIn("[36m", strip_ansi(joined_color))

        # Plain mode and html_to_plain_text contain zero raw ANSI codes
        plain = render_markdown_lines(md, 90, palette=CLI_PALETTE_PLAIN, images=imgs)
        joined_plain = "\n".join(r.text for r in plain)
        self.assertNotIn("\x1b", joined_plain)
        self.assertNotIn("[36m", joined_plain)
        self.assertIn("架构：x86_64", joined_plain)
        plain_txt = html_to_plain_text(nq_html)
        self.assertNotIn("[36m", plain_txt)
        self.assertIn("架构：x86_64", plain_txt)

    def test_native_image_protocol_detection_and_encoding(self) -> None:
        self.assertEqual(detect_image_protocol("auto", env={"KITTY_WINDOW_ID": "1"}, is_tty=True), "kitty")
        self.assertEqual(detect_image_protocol("auto", env={"TERM_PROGRAM": "ghostty"}, is_tty=True), "kitty")
        self.assertEqual(detect_image_protocol("auto", env={"TERM_PROGRAM": "iTerm.app"}, is_tty=True), "iterm2")
        self.assertEqual(detect_image_protocol("auto", env={"TERM_PROGRAM": "WezTerm"}, is_tty=True), "iterm2")
        self.assertEqual(detect_image_protocol("auto", env={"TERM": "foot"}, is_tty=True), "sixel")
        self.assertEqual(detect_image_protocol("auto", env={"TERM": "xterm-256color"}, is_tty=True), "none")
        self.assertEqual(detect_image_protocol("off", env={"KITTY_WINDOW_ID": "1"}, is_tty=True), "none")
        self.assertEqual(detect_image_protocol("kitty", env={}, is_tty=False), "none")

        self.assertEqual(parse_image_probe_reply("Gi=31;OK"), "kitty")
        self.assertEqual(parse_image_probe_reply("1337;ReportCellSize=18.0;9.0"), "iterm2")
        self.assertEqual(parse_image_probe_reply("\x1b[?62;1;2;4;6;22c"), "sixel")
        self.assertIsNone(parse_image_probe_reply("\x1b[?62;1;2;6;22c"))

        # Encode tiny 4x4 RGBA image to PNG, Kitty, iTerm2, and Sixel
        rgba = bytes([255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 255, 255, 255, 0, 255] * 4)
        png = encode_png_rgba(4, 4, rgba)
        self.assertEqual(detect_image_format(png), "png")

        kitty_seq = encode_kitty_png(png, cols=10, rows=5, env={})
        self.assertTrue(kitty_seq.startswith("\x1b_Ga=T,f=100,q=2,c=10,r=5,m=0;"))
        self.assertTrue(kitty_seq.endswith("\x1b\\"))

        iterm_seq = encode_iterm2_image(png, filename="test.png", cols=10, env={})
        self.assertTrue(iterm_seq.startswith("\x1b]1337;File="))
        self.assertTrue(iterm_seq.endswith("\x07"))

        sixel_seq = encode_sixel_rgba(4, 4, rgba, env={})
        self.assertTrue(sixel_seq.startswith('\x1bP0;1q"1;1;4;4'))
        self.assertTrue(sixel_seq.endswith("\x1b\\"))

        # Tmux passthrough wrapping
        tmux_seq = encode_kitty_png(png, cols=10, env={"TMUX": "/tmp/tmux-0/default,1,0"})
        self.assertTrue(tmux_seq.startswith("\x1bPtmux;"))

        # Full encode_image_for_protocol on FetchedImage (kitty & iterm2)
        fetched = FetchedImage(url="https://example.com/a.png", data=png, content_type="image/png", fmt="png")
        self.assertEqual(get_image_dimensions(png, fmt="png"), (4, 4))
        enc_k = encode_image_with_metrics(fetched, "kitty", max_cols=40, max_rows=20, env={})
        self.assertIn("a=T,f=100", enc_k.payload)
        self.assertGreaterEqual(enc_k.rows, 1)
        self.assertLessEqual(enc_k.rows, 20)
        enc_i = encode_image_with_metrics(fetched, "iterm2", max_cols=40, max_rows=20, env={})
        self.assertIn("1337;File=", enc_i.payload)

        # Format sniffing for AVIF / BMP / JPEG
        self.assertEqual(detect_image_format(b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", url="https://x/a.jpg"), "avif")
        self.assertEqual(detect_image_format(b"BM\x00\x00\x00\x00", url="https://x/a.bmp"), "bmp")

        # Image requests omit forum headers and do not ask for AVIF.
        import io as _io
        import urllib.error as _uerr
        from unittest.mock import patch
        from nodeseek_cli.config import DEFAULT_USER_AGENT
        from nodeseek_cli.images import fetch_image, has_pillow, prepare_png_bytes

        seen_headers: list[dict[str, str]] = []

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._buf = _io.BytesIO(payload)
                self.headers = {"Content-Type": "image/jpeg"}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        class _FakeOpener:
            def open(self, req: object, timeout: int = 10) -> _FakeResp:
                hdrs = {k.lower(): v for k, v in req.header_items()}  # type: ignore[attr-defined]
                seen_headers.append(hdrs)
                if "referer" in hdrs:
                    raise _uerr.HTTPError(req.full_url, 403, "Forbidden", {}, None)  # type: ignore[attr-defined]
                return _FakeResp(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16)

        cfg = Config(cookie="session=private", user_agent="forum-browser")
        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            for host in ("img.example.com", "cdn.nodeimage.com"):
                got = fetch_image(f"https://{host}/photo.jpg", cfg, use_cache=False)
                self.assertEqual(got.fmt, "jpeg")
        external_headers, cdn_headers = seen_headers
        for headers in seen_headers:
            self.assertNotIn("avif", headers.get("accept", "").lower())
            self.assertNotIn("referer", headers)
            self.assertNotIn("cookie", headers)
        self.assertNotIn("user-agent", external_headers)
        self.assertEqual(cdn_headers["user-agent"], DEFAULT_USER_AGENT)

        # Pillow JPEG decoding handles RGB, CMYK, and truncated JPEGs cleanly
        if has_pillow():
            from PIL import Image as _PilImage

            for mode in ("RGB", "CMYK"):
                buf = _io.BytesIO()
                _PilImage.new(mode, (16, 12), (200, 100, 50) if mode == "RGB" else (0, 50, 100, 0)).save(buf, format="JPEG")
                jpg_bytes = buf.getvalue()
                out_png = prepare_png_bytes(jpg_bytes, fmt="jpeg", max_width=100, max_height=100)
                self.assertEqual(detect_image_format(out_png), "png")
            # Truncated JPEG (missing trailing EOI marker)
            trunc_png = prepare_png_bytes(jpg_bytes[:-2], fmt="jpeg", max_width=100, max_height=100)
            self.assertEqual(detect_image_format(trunc_png), "png")
        self.assertIn(f"width={enc_i.cols};height={enc_i.rows}", enc_i.payload)
        out_k = encode_image_for_protocol(fetched, "kitty", max_cols=40, max_rows=20, env={})
        self.assertEqual(out_k, enc_k.payload)

    def test_tui_and_cli_image_hooks(self) -> None:
        # KeyReader DA1 event
        reader = KeyReader(0)
        reader._buf.extend(b"\x1b[?62;4;22c")
        events = reader._drain()
        self.assertEqual(events, [("da1", "\x1b[?62;4;22c")])

        # /image slash command matching
        cmds = match_slash_commands("/img")
        self.assertTrue(any(c.name == "/image" for c in cmds))

        # CLI parser flags
        parser = build_parser()
        ns = parser.parse_args(["post", "123", "--image-protocol", "kitty", "--max-images", "5"])
        self.assertEqual(ns.image_protocol, "kitty")
        self.assertEqual(ns.max_images, 5)
        ns_off = parser.parse_args(["post", "123", "--no-images"])
        self.assertTrue(ns_off.no_images)

        # Config persistence for image_protocol
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            cfg = Config(image_protocol="iterm2")
            save_config(cfg, p)
            loaded = load_config(p)
            self.assertEqual(loaded.image_protocol, "iterm2")
            self.assertEqual(loaded.effective_image_protocol(), "iterm2")

        # TUI post view binds post_image hit-region for image cards
        app = NodeSeekTUI(theme_override="dark")
        img = PostImage(index=1, url="https://cdn.nodeimage.com/i/a.png", alt="a.png", floor="#0")
        app.current_post = PostDetail(
            post_id=100,
            page=1,
            title="图片帖",
            author="alice",
            category="photo-share",
            link="https://www.nodeseek.com/post-100-1",
            floors=[
                PostFloor(
                    floor="#0",
                    author="alice",
                    time_str="刚刚",
                    content="## 看图\n\n![a.png](https://cdn.nodeimage.com/i/a.png)",
                    is_op=True,
                    images=[img],
                )
            ],
        )
        app.view = "post"
        app._hit_regions = []
        app._render_post_view(100, 20)
        img_hits = [r for r in app._hit_regions if r[3] == "post_image"]
        self.assertTrue(img_hits)
        self.assertEqual(img_hits[0][4].url, "https://cdn.nodeimage.com/i/a.png")

        # TUI inline native image placement directly in post body (no click needed)
        app.cols, app.rows = 100, 32
        app._probed_image_protocol = "iterm2"
        app.image_protocol_mode = "auto"
        mc, mr = app._inline_image_box(100)
        fake_enc = EncodedImage(
            protocol="iterm2",
            payload="\x1b]1337;File=inline=1:AAAA\x07",
            cols=40,
            rows=8,
            fmt="png",
            size_bytes=1234,
        )
        app._inline_images[(img.url, "iterm2", mc, mr)] = fake_enc
        app.post_render_width = 0
        app._frame_graphics = []
        app._effective_image_protocol = lambda: "iterm2"  # type: ignore[method-assign]
        app._render_post_view(100, 24)
        self.assertEqual(len(app._post_inline_placements), 1)
        self.assertEqual(len(app._frame_graphics), 1)
        g_row, g_col, _, g_payload = app._frame_graphics[0]
        self.assertGreaterEqual(g_row, 4)
        self.assertEqual(g_col, 5)
        self.assertEqual(g_payload, fake_enc.payload)

        # Partially scrolled image shows scroll hint instead of overflowing viewport
        app.post_scroll = app._post_inline_placements[0][0] + 2
        app._frame_graphics = []
        clipped_lines = app._render_post_view(100, 6)
        self.assertEqual(app._frame_graphics, [])
        self.assertIn("继续上下滚动完整显示", clipped_lines[0])

        # Regression: _render_frame with uncached images must never deadlock on self._lock
        import io
        from unittest.mock import patch

        tiny_png = encode_png_rgba(2, 2, bytes([255, 0, 0, 255] * 4))
        fake_fetched = FetchedImage(url=img.url, data=tiny_png, content_type="image/png", fmt="png")
        app._inline_images.clear()
        app._inline_image_loading.clear()
        app._inline_image_errors.clear()
        app.post_render_width = 0
        app.post_scroll = 0
        fake_out = io.StringIO()
        with (
            patch("sys.stdout", fake_out),
            patch("nodeseek_cli.tui.fetch_image", return_value=fake_fetched),
            patch("nodeseek_cli.tui.threading.Thread") as worker,
        ):
            app._render_frame()
            job = worker.call_args.kwargs
            job["target"](*job["args"])
        self.assertIn("正在加载内联图片", fake_out.getvalue())
        self.assertEqual(len(app._inline_images), 1)

    @patch("sys.stdout.isatty", return_value=True)
    def test_image_prefetch_skips_hidden_floors_and_stale_pages(self, _isatty) -> None:
        app = NodeSeekTUI()
        app.view = "post"
        app.image_protocol_mode = "iterm2"
        floors = []
        for index in range(1, 16):
            img = PostImage(index=index, url=f"https://cdn.example/{index}.png")
            floors.append(PostFloor(
                floor=f"#{index - 1}", author="test", time_str="", content=f"![image]({img.url})",
                is_op=index == 1, images=[img],
            ))
        post = PostDetail(post_id=11, page=1, title="Images", author="test", category="daily", link="", floors=floors)
        app.current_post = post
        app.post_only_op = True
        app._build_post_lines(100)
        self.assertEqual(list(app._inline_targets.values()), floors[0].images)
        app.post_only_op = False
        app._build_post_lines(100)
        self.assertEqual(len(app._inline_targets), 12)
        with patch("nodeseek_cli.tui.threading.Thread") as workers, patch("nodeseek_cli.tui.fetch_image") as fetch:
            app._prefetch_post_inline_images(post)
            app._prefetch_post_inline_images(post)
            self.assertEqual(workers.call_count, 3)
            app.view = "list"
            for call in workers.call_args_list:
                call.kwargs["target"](*call.kwargs["args"])
            fetch.assert_not_called()
            self.assertFalse(app._inline_image_loading)
            self.assertFalse(app._inline_targets)
            app.view = "post"
            app.image_protocol_mode = "off"
            app._build_post_lines(100)
            app._prefetch_post_inline_images(post)
            self.assertEqual(workers.call_count, 3)


class TestEditPostAndComment(unittest.TestCase):
    def test_parse_raw_markdown_is_me_and_edit_response(self) -> None:
        import base64
        import json as _json
        from nodeseek_cli.client import parse_edit_response

        embedded = {
            "user": {"member_id": 42, "member_name": "alice", "rank": 3, "coin": 900},
            "postData": {
                "postId": 777,
                "title": "原帖标题",
                "rank": 2,
                "category": "tech",
                "comments": [
                    {
                        "floorIndex": 0,
                        "commentId": 1000,
                        "markdown": "## 原始主楼 Markdown\n\n第一段",
                        "poster": {"name": "alice", "uid": 42, "isOp": True, "isMe": True},
                    },
                    {
                        "floorIndex": 1,
                        "commentId": 1001,
                        "markdown": "别人的评论",
                        "poster": {"name": "bob", "uid": 99, "isOp": False, "isMe": False},
                    },
                    {
                        "floorIndex": 2,
                        "commentId": 1002,
                        "markdown": "我的评论 **原文**",
                        "poster": {"name": "alice", "uid": 42, "isOp": False, "isMe": True},
                    },
                ],
            },
        }
        b64 = base64.b64encode(_json.dumps(embedded).encode("utf-8")).decode("ascii")
        html_doc = (
            f'<html><body><script id="temp-script">"{b64}"</script>'
            '<h1><a class="post-title-link" href="/post-777-1">原帖标题</a></h1>'
            '<div class="content-item op-item"><a class="author-name">alice</a><a class="floor-link">#0</a>'
            '<article class="post-content"><h2>原始主楼 Markdown</h2><p>第一段</p></article></div>'
            '<div class="content-item"><a class="author-name">bob</a><a class="floor-link">#1</a>'
            '<article class="post-content"><p>别人的评论</p></article></div>'
            '<div class="content-item"><a class="author-name">alice</a><a class="floor-link">#2</a>'
            '<article class="post-content"><p>我的评论 <strong>原文</strong></p></article></div>'
            '</body></html>'
        )
        detail = parse_post_html(html_doc, post_id=777, page=1)
        self.assertEqual(detail.rank, 2)
        self.assertEqual(len(detail.floors), 3)
        self.assertTrue(detail.floors[0].is_me)
        self.assertEqual(detail.floors[0].editable_markdown(), "## 原始主楼 Markdown\n\n第一段")
        self.assertFalse(detail.floors[1].is_me)
        self.assertTrue(detail.floors[2].is_me)
        self.assertEqual(detail.floors[2].comment_id, 1002)
        self.assertEqual(detail.floors[2].editable_markdown(), "我的评论 **原文**")

        ok_post = parse_edit_response(200, '{"success": true}', target="post", post_id=777)
        self.assertEqual(ok_post.status, "success")
        ok_cmt = parse_edit_response(200, '{"success": true}', target="comment", post_id=777, comment_id=1002)
        self.assertEqual(ok_cmt.status, "success")
        unauth = parse_edit_response(403, '{"success": false, "message": "无权限"}', target="comment", comment_id=1001)
        self.assertEqual(unauth.status, "unauthorized")

    def test_options_within_multiline_and_multiword_arguments(self) -> None:
        from nodeseek_cli.cli import build_parser

        parser = build_parser()
        for command in (
            "edit 777 第一行 -r 1 第二行",
            "reply 777 第一行 -f 2 第二行",
            "new -t 标题 第一行 -c tech 第二行",
            "notify send 123 第一行 --plain 第二行",
        ):
            with self.subTest(command=command):
                self.assertEqual(parser.parse_args(command.split()).content, ["第一行", "第二行"])
        self.assertEqual(parser.parse_args("search a -c tech b".split()).keyword, ["a", "b"])
        escaped = parser.parse_args("edit 777 -f 2 -- --json".split())
        self.assertFalse(escaped.json)
        self.assertEqual(escaped.content, ["--json"])
        _, extra = parser.parse_known_args("edit 777 -t title body --invalid".split())
        self.assertEqual(extra, ["--invalid"])

    def test_cli_edit_parser_and_tui_edit_modes(self) -> None:
        from nodeseek_cli.cli import build_parser

        parser = build_parser()
        ns_post = parser.parse_args(["edit", "777", "-t", "新标题", "-r", "1", "新正文"])
        self.assertEqual(ns_post.target, "777")
        self.assertEqual(ns_post.title, "新标题")
        self.assertEqual(ns_post.rank, "1")
        self.assertEqual(ns_post.content, ["新正文"])
        ns_cmt = parser.parse_args(["edit", "777", "-f", "2", "-e"])
        self.assertEqual(ns_cmt.floor, 2)
        self.assertTrue(ns_cmt.editor)

        # /edit slash command matches
        self.assertTrue(any(c.name == "/edit" for c in match_slash_commands("/ed")))

        # TUI open_edit_view for post (#0) and comment (#2), plus ownership guard on #1
        app = NodeSeekTUI(theme_override="light")
        app.cfg = Config(cookie="session=abc")
        app.login_status.logged_in = True
        app.login_status.user = UserProfile(member_id=42, username="alice", rank=3, coin=900)
        app.current_post = PostDetail(
            post_id=777,
            page=1,
            title="原帖标题",
            author="alice",
            category="tech",
            link="https://www.nodeseek.com/post-777-1",
            rank=2,
            lotteries=[LotteryInfo(post_id=777, reveal_time_ms=2_000_000_000_000, count=1)],
            floors=[
                PostFloor(floor="#0", author="alice", time_str="", content="主楼", is_op=True, comment_id=1000, raw_markdown="主楼 **原MD**", is_me=True),
                PostFloor(floor="#1", author="bob", time_str="", content="他人评论", is_op=False, comment_id=1001, raw_markdown="他人评论", is_me=False),
                PostFloor(floor="#2", author="alice", time_str="", content="我的评论", is_op=False, comment_id=1002, raw_markdown="我的评论 *原MD*", is_me=True),
            ],
        )
        app.view = "post"

        # Editing someone else's floor is blocked with warning
        app.open_edit_view("#1")
        self.assertEqual(app.view, "post")
        self.assertIn("无法编辑他人", app.status_msg)

        # Editing own post pre-fills title, rank, raw Markdown, and renders cleanly
        app.open_edit_view("#0")
        self.assertEqual(app.view, "compose")
        self.assertEqual(app.compose_mode, "edit_post")
        self.assertEqual(app.compose_title, "原帖标题")
        self.assertEqual(app.compose_body_lines, ["主楼 **原MD**"])
        hdr = app._render_header(96)
        self.assertIn("编辑帖子 #777", hdr[0])
        body = "\n".join(app._render_compose_view(96, 18))
        self.assertIn("主楼 **原MD**", body)

        # Editing own comment (#2) opens edit_comment mode without title bar
        app.view = "post"
        app.open_edit_view("#2")
        self.assertEqual(app.view, "compose")
        self.assertEqual(app.compose_mode, "edit_comment")
        self.assertEqual(app.compose_edit_comment_id, 1002)
        self.assertEqual(app.compose_body_lines, ["我的评论 *原MD*"])
        hdr_c = app._render_header(96)
        self.assertIn("编辑评论 #777 #2", hdr_c[0])
        body_c = "\n".join(app._render_compose_view(96, 18))
        self.assertIn("我的评论 *原MD*", body_c)


class TestMarkAllReadAndUserSpace(unittest.TestCase):
    def test_mark_all_notifications_sends_json_body(self) -> None:
        from unittest.mock import patch
        from nodeseek_cli.client import NodeSeekClient

        client = NodeSeekClient(Config(cookie="session=abc"))
        calls: list[tuple[str, str, bytes | None, dict[str, str]]] = []

        def fake_request(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None, follow_redirects: bool = True):
            calls.append((url, method, data, dict(headers or {})))
            return 200, {}, '{"success": true}'

        with patch.object(client, "_request", side_effect=fake_request):
            self.assertTrue(client.mark_notifications_read("all", mark_all=True))

        self.assertEqual(len(calls), 3)
        for url, method, data, hdrs in calls:
            self.assertEqual(method, "POST")
            self.assertIn("?all=true", url)
            self.assertEqual(data, b"{}")
            self.assertEqual(hdrs.get("Content-Type"), "application/json")

    def test_user_space_parsing_cli_and_tui_click_hitboxes(self) -> None:
        from nodeseek_cli.cli import build_parser
        from nodeseek_cli.parsers import (
            UserComment,
            UserDiscussion,
            parse_post_list_html,
            parse_user_comments,
            parse_user_discussions,
        )

        # Author UID extracted from list HTML
        list_html = (
            '<html><body><ul>'
            '<li class="post-list-item">'
            '<div class="post-title"><a href="/post-1148293-1">测试贴</a></div>'
            '<span class="info-item info-author"><a href="/space/56346">spiritnet</a></span>'
            '<a class="post-category" href="/categories/trade">交易</a>'
            '</li></ul></body></html>'
        )
        lp = parse_post_list_html(list_html)
        self.assertEqual(len(lp.posts), 1)
        self.assertEqual(lp.posts[0].author_id, 56346)

        discs = parse_user_discussions([{"post_id": 1148293, "title": "测试贴", "rank": 1}])
        self.assertEqual(len(discs), 1)
        self.assertEqual(discs[0].post_id, 1148293)
        self.assertEqual(discs[0].rank, 1)

        cmts = parse_user_comments([{"post_id": 1148293, "title": "测试贴", "floor_id": 12, "text": "前排支持"}])
        self.assertEqual(len(cmts), 1)
        self.assertEqual(cmts[0].page, 2)
        self.assertEqual(cmts[0].text, "前排支持")

        # CLI parser
        parser = build_parser()
        ns = parser.parse_args(["user", "spiritnet", "-t", "comments", "-p", "2"])
        self.assertEqual(ns.target, "spiritnet")
        self.assertEqual(ns.tab, "comments")
        self.assertEqual(ns.page, 2)

        # TUI /user slash command & clickable author hitboxes in list view & post view
        self.assertTrue(any(c.name == "/user" for c in match_slash_commands("/us")))

        app = NodeSeekTUI(theme_override="light")
        app.all_posts = lp.posts
        app._apply_filters()
        app._hit_regions = []
        app._render_list_view(100, 16)
        list_user_hits = [r for r in app._hit_regions if r[3] == "open_user"]
        self.assertTrue(list_user_hits)
        self.assertEqual(list_user_hits[0][4], (56346, "spiritnet"))

        app.current_post = PostDetail(
            post_id=1148293,
            page=1,
            title="测试贴",
            author="spiritnet",
            author_id=56346,
            category="trade",
            link="https://www.nodeseek.com/post-1148293-1",
            floors=[PostFloor(floor="#0", author="spiritnet", author_id=56346, time_str="", content="内容", is_op=True)],
        )
        app.view = "post"
        app._hit_regions = []
        app._render_header(100)
        app._render_post_view(100, 16)
        post_user_hits = [r for r in app._hit_regions if r[3] == "open_user"]
        self.assertGreaterEqual(len(post_user_hits), 2)  # header OP + floor #0 author

        # TUI user_space view renders both posts & comments tabs cleanly
        app.view = "user_space"
        app.user_space_uid = 56346
        app.user_space_name = "spiritnet"
        app.user_space_profile = UserProfile(member_id=56346, username="spiritnet", rank=6, coin=4746, n_post=297, n_comment=2438, bio="mjj")
        app.user_space_posts = [UserDiscussion(post_id=1148293, title="测试贴", rank=1)]
        app.user_space_comments = [UserComment(post_id=1148293, title="测试贴", floor_id=12, text="前排支持")]
        app.user_space_tab = "posts"
        hdr_u = app._render_header(100)
        self.assertIn("spiritnet", hdr_u[0])
        body_posts = "\n".join(app._render_user_space_view(100, 16))
        self.assertIn("测试贴", body_posts)
        self.assertIn("Lv.6", body_posts)
        app.user_space_tab = "comments"
        body_cmts = "\n".join(app._render_user_space_view(100, 16))
        self.assertIn("#12", body_cmts)
        self.assertIn("前排支持", body_cmts)

        # /home jumps straight back to list view from nested views (user_space / post / status / login)
        self.assertTrue(any(c.name == "/home" for c in match_slash_commands("/ho")))
        app.view = "user_space"
        app.user_space_return_view = "status"
        app._handle_slash_command("/home")
        self.assertEqual(app.view, "list")
        app.view = "login"
        app.input_text = "/home"
        app.cursor_pos = 5
        app._execute_input()
        self.assertEqual(app.view, "list")

        # CLI render_user_space
        from nodeseek_cli.ui import render_user_space
        cli_p = render_user_space(app.user_space_profile, uid=56346, tab="posts", discussions=app.user_space_posts)
        self.assertIn("spiritnet", cli_p)
        self.assertIn("测试贴", cli_p)
        cli_c = render_user_space(app.user_space_profile, uid=56346, tab="comments", comments=app.user_space_comments)
        self.assertIn("前排支持", cli_c)

    def test_tui_help_view_full_content_and_scroll(self) -> None:
        import re
        from nodeseek_cli.tui import COMPOSE_SLASH_COMMANDS, SLASH_COMMANDS
        from nodeseek_cli.ui import display_width

        ansi_re = re.compile(r"\x1b\[[0-9;]*m")
        app = NodeSeekTUI()
        app.rows = 24
        app.cols = 80
        app._handle_slash_command("/help")
        self.assertEqual(app.view, "help")
        self.assertEqual(app.help_scroll, 0)

        # Verify every command usage & description appears completely without truncation at multiple widths
        for width in (64, 80, 100, 120):
            full_lines = app._build_help_lines(width)
            plain_lines = [ansi_re.sub("", ln) for ln in full_lines]
            for pl in plain_lines:
                self.assertLessEqual(display_width(pl), width, f"Line overflow at width={width}: {pl!r}")
            joined_nospace = re.sub(r"\s+", "", "".join(plain_lines))
            for cmd in SLASH_COMMANDS + COMPOSE_SLASH_COMMANDS:
                self.assertIn(re.sub(r"\s+", "", cmd.usage), joined_nospace, f"Missing full usage {cmd.usage} at width={width}")
                self.assertIn(re.sub(r"\s+", "", cmd.desc), joined_nospace, f"Missing full desc {cmd.desc} at width={width}")

        # Verify scrolling works cleanly across DOWN/UP/WHEEL/PGDN/PGUP/Space/END/HOME
        vh = 14
        top_chunk = app._render_help_view(80, vh)
        self.assertEqual(len(top_chunk), vh)
        total = app._help_total_lines
        self.assertGreater(total, vh)

        status_top = ansi_re.sub("", app._render_status_line(80))
        self.assertIn("滚动 0%", status_top)
        self.assertIn(f"/{total} 行", status_top)

        app._handle_event("key", "DOWN")
        self.assertEqual(app.help_scroll, 1)
        app._handle_event("key", "WHEEL_DOWN")
        self.assertEqual(app.help_scroll, 4)
        app._handle_event("key", "UP")
        self.assertEqual(app.help_scroll, 3)
        app._handle_event("key", "WHEEL_UP")
        self.assertEqual(app.help_scroll, 0)

        app._handle_event("key", "PGDN")
        self.assertGreater(app.help_scroll, 0)
        mid_scroll = app.help_scroll
        app._handle_event("char", " ")
        self.assertGreater(app.help_scroll, mid_scroll)
        app._handle_event("key", "PGUP")
        self.assertLessEqual(app.help_scroll, mid_scroll)

        app._handle_event("key", "END")
        bot_chunk = app._render_help_view(80, vh)
        self.assertEqual(app.help_scroll, total - vh)
        self.assertTrue(any("返回上一页面" in ansi_re.sub("", ln) for ln in bot_chunk))
        status_bot = ansi_re.sub("", app._render_status_line(80))
        self.assertIn("滚动 100%", status_bot)

        app._handle_event("key", "HOME")
        app._render_help_view(80, vh)
        self.assertEqual(app.help_scroll, 0)

        # Re-entering /help resets scroll to 0
        app.help_scroll = 10
        app._handle_slash_command("/help")
        self.assertEqual(app.help_scroll, 0)

        # Help-specific input box & footer hints
        inp_lines, _ = app._render_input_box(80)
        self.assertIn("滚动", ansi_re.sub("", inp_lines[0]))
        footer = ansi_re.sub("", app._render_footer(80))
        self.assertIn("滚轮", footer)

    def test_freelike_quota_and_like_response_parsing(self) -> None:
        q_free = parse_freelike_quota_response(200, '{"success":true,"maxFreeLike":3,"freeLikeUsed":1}')
        self.assertEqual(q_free.max_free_like, 3)
        self.assertEqual(q_free.free_like_used, 1)
        self.assertEqual(q_free.remaining, 2)
        self.assertTrue(q_free.is_free)
        self.assertTrue(q_free.to_dict()["is_free"])

        q_used = parse_freelike_quota_response(200, '{"success":true,"maxFreeLike":3,"freeLikeUsed":3}')
        self.assertEqual(q_used.remaining, 0)
        self.assertFalse(q_used.is_free)

        with self.assertRaises(AuthRequiredError):
            parse_freelike_quota_response(401, '{"success":false,"message":"未登录"}')

        ok = parse_like_response(
            200,
            '{"success":true,"current":5,"coin":2469}',
            comment_id=15272606,
            post_id=1150203,
            was_free=True,
        )
        self.assertEqual(ok.status, "success")
        self.assertEqual(ok.current, 5)
        self.assertEqual(ok.coin, 2469)
        self.assertTrue(ok.was_free)

        dup = parse_like_response(200, '{"success":false,"message":"已经进行过加鸡腿操作"}')
        self.assertEqual(dup.status, "already")

        unauth = parse_like_response(401, '{"success":false,"message":"未登录"}')
        self.assertEqual(unauth.status, "unauthorized")

        err = parse_like_response(200, '{"success":false,"message":"鸡腿不足"}')
        self.assertEqual(err.status, "error")
        self.assertEqual(err.message, "鸡腿不足")

    def test_client_give_drumstick_and_quota_request(self) -> None:
        cfg = Config(cookie="session=abc", base_url="https://www.nodeseek.com")
        client = NodeSeekClient(cfg)

        calls: list[tuple[str, str, bytes | None, dict[str, str] | None]] = []

        def fake_request(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None, **_kw):
            calls.append((url, method, data, headers))
            if "scope=freelike" in url:
                return 200, {}, '{"success":true,"maxFreeLike":3,"freeLikeUsed":0}'
            return 200, {}, '{"success":true,"current":4,"coin":2469}'

        with patch.object(client, "_request", side_effect=fake_request):
            quota = client.fetch_free_like_quota(post_id=1150203)
            self.assertEqual(quota.remaining, 3)
            res = client.give_drumstick(comment_id=15272606, post_id=1150203, page=1, was_free=True)
            self.assertEqual(res.status, "success")
            self.assertEqual(res.current, 4)
            self.assertEqual(res.coin, 2469)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "https://www.nodeseek.com/api/progress/today?scope=freelike")
        self.assertEqual(calls[0][1], "GET")
        self.assertEqual(calls[1][0], "https://www.nodeseek.com/api/statistics/like")
        self.assertEqual(calls[1][1], "POST")
        sent_body = json.loads((calls[1][2] or b"{}").decode("utf-8"))
        self.assertEqual(sent_body, {"commentId": 15272606, "action": "add"})

        no_cookie_client = NodeSeekClient(Config(cookie=""))
        with self.assertRaises(AuthRequiredError):
            no_cookie_client.give_drumstick(comment_id=15272606)

    def test_post_html_parses_like_count_and_renders_drumstick(self) -> None:
        embedded = {
            "user": {"member_id": 100, "member_name": "me", "rank": 4, "coin": 2000},
            "postData": {
                "title": "鸡腿测试贴",
                "category": "tech",
                "comments": [
                    {
                        "floorIndex": 0,
                        "commentId": 9001,
                        "markdown": "主楼正文",
                        "likeCount": 7,
                        "liked": True,
                        "poster": {"uid": 200, "isMe": False},
                    }
                ],
            },
        }
        b64 = base64.b64encode(json.dumps(embedded).encode("utf-8")).decode("ascii")
        html = (
            "<html><body><h1>鸡腿测试贴</h1>"
            f'<script id="temp-script" type="application/json">{b64}</script>'
            '<div class="content-item"><a class="author-name">alice</a>'
            '<a class="floor-link">#0</a><article class="post-content"><p>主楼正文</p></article></div>'
            "</body></html>"
        )
        from nodeseek_cli.ui import render_post_detail

        detail = parse_post_html(html, post_id=12345, page=1)
        self.assertEqual(len(detail.floors), 1)
        self.assertEqual(detail.floors[0].like_count, 7)
        self.assertTrue(detail.floors[0].liked)
        rendered = render_post_detail(detail)
        self.assertIn("🍗 7", rendered)
        self.assertIn("已投喂", rendered)

    def test_cli_like_parser_and_flow(self) -> None:
        from io import StringIO
        from nodeseek_cli.cli import cmd_like
        from nodeseek_cli.parsers import PostDetail, PostFloor

        parser = build_parser()
        ns = parser.parse_args(["like", "1150203", "-f", "2", "-y", "--json"])
        self.assertEqual(ns.target, "1150203")
        self.assertEqual(ns.floor, 2)
        self.assertTrue(ns.yes)
        self.assertTrue(ns.json)

        ns_alias = parser.parse_args(["jt", "--quota", "--json"])
        self.assertTrue(ns_alias.quota)

        fake_detail = PostDetail(
            post_id=1150203,
            page=1,
            title="测试帖",
            author="alice",
            category="tech",
            link="https://www.nodeseek.com/post-1150203-1",
            floors=[
                PostFloor(floor="#0", author="alice", time_str="2026-12-23", content="hello", is_op=True, comment_id=5550, like_count=2, liked=False),
                PostFloor(floor="#1", author="bob", time_str="2026-12-23", content="reply", is_op=False, comment_id=5551, like_count=0, liked=False),
            ],
        )

        # 1. Free quota available -> succeeds without -y
        args_free = parser.parse_args(["like", "https://www.nodeseek.com/post-1150203-1#1", "--json"])
        buf = StringIO()
        with patch("nodeseek_cli.cli.load_config", return_value=Config(cookie="s=1")), \
             patch("nodeseek_cli.cli.NodeSeekClient.fetch_post", return_value=fake_detail), \
             patch("nodeseek_cli.cli.NodeSeekClient.fetch_free_like_quota", return_value=FreeLikeQuota(3, 1)), \
             patch("nodeseek_cli.cli.NodeSeekClient.give_drumstick", return_value=LikeResult("success", "ok", comment_id=5551, post_id=1150203, current=1, coin=2469, was_free=True)) as mock_give, \
             patch("sys.stdout", buf):
            rc = cmd_like(args_free)
        self.assertEqual(rc, 0)
        mock_give.assert_called_once_with(comment_id=5551, post_id=1150203, page=1, was_free=True)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["current"], 1)

        # 2. Paid (free quota exhausted) without -y in non-tty -> confirm_required
        args_paid = parser.parse_args(["like", "1150203", "--json"])
        buf2 = StringIO()
        with patch("nodeseek_cli.cli.load_config", return_value=Config(cookie="s=1")), \
             patch("nodeseek_cli.cli.NodeSeekClient.fetch_post", return_value=fake_detail), \
             patch("nodeseek_cli.cli.NodeSeekClient.fetch_free_like_quota", return_value=FreeLikeQuota(3, 3)), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf2):
            rc2 = cmd_like(args_paid)
        self.assertEqual(rc2, 1)
        self.assertEqual(json.loads(buf2.getvalue())["status"], "confirm_required")

    def test_tui_like_slash_command_free_and_paid_confirm(self) -> None:
        from nodeseek_cli.client import LoginStatus
        from nodeseek_cli.parsers import PostDetail, PostFloor, UserProfile
        from nodeseek_cli.tui import match_slash_commands

        matches = match_slash_commands("/like")
        self.assertTrue(any(c.name == "/like" for c in matches))
        self.assertTrue(any(c.name == "/like" for c in match_slash_commands("/jt")))

        app = NodeSeekTUI()
        app.cfg = Config(cookie="s=1")
        app.client.config = app.cfg
        app.view = "post"
        app.login_status = LoginStatus(
            logged_in=True,
            state="logged_in",
            user=UserProfile(member_id=100, username="me", rank=4, coin=2000),
        )
        app.current_post = PostDetail(
            post_id=1150203,
            page=1,
            title="测试帖",
            author="alice",
            category="tech",
            link="https://www.nodeseek.com/post-1150203-1",
            lotteries=[LotteryInfo(post_id=1150203, reveal_time_ms=2_000_000_000_000, count=1)],
            floors=[
                PostFloor(floor="#0", author="alice", time_str="2026-12-23", content="body", is_op=True, comment_id=7001, like_count=1, liked=False),
            ],
        )
        app.selected_floor_idx = 0

        # Run async tasks synchronously for deterministic testing
        def run_sync(_label, fn):
            fn()

        app._run_async = run_sync  # type: ignore[method-assign]

        # Paid quota exhausted -> first call asks for confirmation, second call tips!
        with patch.object(app.client, "fetch_free_like_quota", return_value=FreeLikeQuota(3, 3)), \
             patch.object(app.client, "give_drumstick", return_value=LikeResult("success", "ok", comment_id=7001, post_id=1150203, current=2, coin=1999, was_free=False)) as mock_give:
            app._handle_slash_command("/like")
            mock_give.assert_not_called()
            self.assertEqual(app._like_confirm_cid, 7001)
            self.assertIn("消耗 1 鸡腿", app.status_msg)

            app._handle_slash_command("/like #0")
            mock_give.assert_called_once()
            self.assertTrue(app.current_post.floors[0].liked)
            self.assertEqual(app.current_post.floors[0].like_count, 2)
            self.assertEqual(app.login_status.user.coin, 1999)
            self.assertIn("已给 #0(alice) 投喂鸡腿", app.status_msg)

    def test_tui_edit_op_own_comment_does_not_overwrite_main_post(self) -> None:
        from nodeseek_cli.client import EditResult, LoginStatus
        from nodeseek_cli.parsers import PostDetail, PostFloor, UserProfile

        app = NodeSeekTUI()
        app.cfg = Config(cookie="s=1")
        app.client.config = app.cfg
        app.view = "post"
        app.login_status = LoginStatus(
            logged_in=True,
            state="logged_in",
            user=UserProfile(member_id=100, username="BurgerKing", rank=4, coin=2000),
        )
        # OP's own comment #10 also has is_op=True on NodeSeek
        app.current_post = PostDetail(
            post_id=1150256,
            page=1,
            title="[情报]Gemini4 Neon2要来了",
            author="BurgerKing",
            category="info",
            link="https://www.nodeseek.com/post-1150256-1",
            floors=[
                PostFloor(
                    floor="#0",
                    author="BurgerKing",
                    time_str="2026-12-23",
                    content="主楼正文内容",
                    raw_markdown="主楼正文内容",
                    is_op=True,
                    is_me=True,
                    comment_id=15273401,
                ),
                PostFloor(
                    floor="#10",
                    author="BurgerKing",
                    time_str="2026-12-23",
                    content="@菩提 #9 搁着被元素周期表呢",
                    raw_markdown="@菩提 #9 搁着被元素周期表呢",
                    is_op=True,
                    is_me=True,
                    comment_id=15274596,
                ),
            ],
        )

        # 1. Selecting #10 and running `/edit` must open edit_comment (NOT edit_post)
        app.selected_floor_idx = 1
        app.open_edit_view("")
        self.assertEqual(app.view, "compose")
        self.assertEqual(app.compose_mode, "edit_comment")
        self.assertEqual(app.compose_edit_comment_id, 15274596)
        self.assertEqual(app.compose_edit_floor, "#10")
        self.assertEqual(app.compose_body_lines, ["@菩提 #9 搁着被元素周期表呢"])

        # 2. Inline `/edit #10 新内容` must call edit_comment (NOT open edit_post!)
        app.view = "post"
        app._run_async = lambda _label, fn: fn()  # type: ignore[method-assign]
        with patch.object(
            app.client,
            "edit_comment",
            return_value=EditResult("success", "ok", target="comment", post_id=1150256, comment_id=15274596),
        ) as mock_edit_cmt, patch.object(app.client, "edit_post") as mock_edit_post, patch.object(
            app, "open_post_async"
        ):
            app.open_edit_view("#10 @菩提 #9 搁这儿背元素周期表呢")
            mock_edit_cmt.assert_called_once_with(
                comment_id=15274596,
                content="@菩提 #9 搁这儿背元素周期表呢",
                post_id=1150256,
                page=1,
            )
            mock_edit_post.assert_not_called()

        # 3. Explicitly editing #0 still opens edit_post
        app.view = "post"
        app.open_edit_view("#0")
        self.assertEqual(app.compose_mode, "edit_post")
        self.assertEqual(app.compose_body_lines, ["主楼正文内容"])

    def test_category_tabs_include_inside_and_scroll_window(self) -> None:
        import re

        from nodeseek_cli.parsers import CATEGORY_LABELS, clean_text
        from nodeseek_cli.tui import (
            CATEGORY_TABS,
            COLLAPSED_CATEGORY_SLUGS,
            KeyReader,
            compute_visible_tab_window,
        )
        from nodeseek_cli.ui import display_width

        # Every known category in CATEGORY_LABELS must exist in CATEGORY_TABS
        tab_slugs = {slug for slug, _ in CATEGORY_TABS if slug}
        self.assertIn("inside", tab_slugs)
        for slug in CATEGORY_LABELS:
            self.assertIn(slug, tab_slugs)

        primary_count = len(CATEGORY_TABS) - len(COLLAPSED_CATEGORY_SLUGS)
        self.assertEqual(COLLAPSED_CATEGORY_SLUGS, {"promotion", "sandbox", "meaningless"})

        # Wide terminal folds promotion/sandbox/meaningless behind '»' by default
        s_wide, e_wide = compute_visible_tab_window(CATEGORY_TABS, 0, 0, 120)
        self.assertEqual((s_wide, e_wide), (0, primary_count))

        # Selecting a folded category expands it on wide terminal
        last_idx = len(CATEGORY_TABS) - 1
        s_exp, e_exp = compute_visible_tab_window(CATEGORY_TABS, last_idx, 0, 120)
        self.assertEqual((s_exp, e_exp), (0, len(CATEGORY_TABS)))

        # Narrower window keeps active tab visible and adjusts window smoothly
        inside_idx = next(i for i, (slug, _) in enumerate(CATEGORY_TABS) if slug == "inside")
        s_mid, e_mid = compute_visible_tab_window(CATEGORY_TABS, 0, 0, 56)
        self.assertEqual(s_mid, 0)
        self.assertLess(e_mid, primary_count)
        self.assertLess(inside_idx, e_mid)  # 内版 visible on initial 80+ col screen

        s_end, e_end = compute_visible_tab_window(CATEGORY_TABS, last_idx, 0, 56)
        self.assertEqual(e_end, len(CATEGORY_TABS))
        self.assertGreater(s_end, 0)
        self.assertLessEqual(s_end, last_idx)

        # Horizontal wheel escape sequences map cleanly
        self.assertEqual(KeyReader._map_escape_seq(b"\x1b[<66;10;2M"), ("key", "WHEEL_LEFT"))
        self.assertEqual(KeyReader._map_escape_seq(b"\x1b[<67;10;2M"), ("key", "WHEEL_RIGHT"))

        # Default header on 150 cols hides 推广/沙盒/水贴 behind '»' and shows 内版
        app = NodeSeekTUI(theme_override="light")
        app._hit_regions = []
        hdr_default = app._render_header(150)
        mid_default = clean_text(hdr_default[1])
        self.assertIn("内版", mid_default)
        self.assertIn("曝光", mid_default)
        self.assertIn("»", mid_default)
        self.assertNotIn("推广", mid_default)
        self.assertNotIn("沙盒", mid_default)
        self.assertNotIn("水贴", mid_default)
        self.assertEqual(display_width(re.sub(r"\x1b\[[0-9;]*m", "", hdr_default[1])), 150)

        # TUI RIGHT arrow, WHEEL_RIGHT, header right-click, and `/cat` can reach folded tabs
        with patch.object(app, "load_list_async"):
            app._handle_slash_command("/cat 内板")
            self.assertEqual(CATEGORY_TABS[app.tab_index][0], "inside")

            app.tab_index = primary_count - 1  # expose
            app._handle_event("key", "RIGHT")
            self.assertEqual(CATEGORY_TABS[app.tab_index][0], "promotion")

            app._handle_event("key", "WHEEL_RIGHT")
            self.assertEqual(CATEGORY_TABS[app.tab_index][0], "sandbox")

            app._handle_event("mouse_right_click", (20, 2))
            self.assertEqual(CATEGORY_TABS[app.tab_index][0], "meaningless")

        for width in (80, 100, 150):
            app._hit_regions = []
            hdr = app._render_header(width)
            mid_plain = clean_text(hdr[1])
            self.assertIn("水贴", mid_plain)
            self.assertEqual(display_width(re.sub(r"\x1b\[[0-9;]*m", "", hdr[1])), width)
            if width == 80:
                self.assertIn("«", mid_plain)
                tab_hits = [r for r in app._hit_regions if r[3] == "tab"]
                self.assertTrue(any(r[4] == last_idx for r in tab_hits))
                self.assertTrue(any(r[4] == app.tab_scroll - 1 for r in tab_hits))
            if width == 150:
                self.assertNotIn("«", mid_plain)
                self.assertNotIn("»", mid_plain)
                self.assertIn("内版", mid_plain)
                self.assertIn("推广", mid_plain)
                self.assertIn("沙盒", mid_plain)

    def test_only_op_and_floor_and_last_page_navigation(self) -> None:
        import base64
        import re

        from nodeseek_cli.cli import build_parser
        from nodeseek_cli.parsers import (
            extract_post_id,
            extract_post_target_floor,
            parse_post_html,
        )
        from nodeseek_cli.ui import display_width, render_post_detail

        # 1. URL / shorthand #floor extraction
        self.assertEqual(extract_post_id("832584#88"), (832584, None))
        self.assertEqual(extract_post_target_floor("832584#88"), 88)
        self.assertEqual(extract_post_target_floor("https://www.nodeseek.com/post-832584-9#88"), 88)
        self.assertIsNone(extract_post_target_floor("https://www.nodeseek.com/post-832584-9"))

        # 2. parse_post_html decodes dict postData["op"] on page 2+ and tags OP floors reliably
        cfg_obj = {
            "postData": {
                "postId": 832584,
                "postPage": 2,
                "postPageCount": 10,
                "title": "长帖测试",
                "op": {"uid": 9, "name": "酒神"},
                "comments": [
                    {"floorIndex": 11, "commentId": 101, "poster": {"uid": 42}},
                    {"floorIndex": 12, "commentId": 102, "poster": {"uid": 9}},
                ],
            }
        }
        b64 = base64.b64encode(json.dumps(cfg_obj, ensure_ascii=False).encode("utf-8")).decode("ascii")
        html_p2 = (
            f'<html><body><h1>长帖测试</h1>'
            f'<script id="temp-script">const __config__ = JSON.parse(atob("{b64}"));</script>'
            f'<div class="content-item"><a href="/space/42" class="author-name">路人甲</a>'
            f'<a class="floor-link">#11</a><article class="post-content"><p>路人回复</p></article></div>'
            f'<div class="content-item"><a href="/space/9" class="author-name">酒神</a>'
            f'<a class="floor-link">#12</a><article class="post-content"><p>楼主补充说明</p></article></div>'
            f'</body></html>'
        )
        d2 = parse_post_html(html_p2, post_id=832584, page=2)
        self.assertEqual(d2.author, "酒神")
        self.assertEqual(d2.author_id, 9)
        self.assertEqual(d2.total_pages, 10)
        self.assertFalse(d2.floors[0].is_op)
        self.assertTrue(d2.floors[1].is_op)

        # 3. CLI parser & render_post_detail only_op / target_floor
        parser = build_parser()
        ns = parser.parse_args(["post", "832584", "--only-op", "--last", "-f", "#88"])
        self.assertTrue(ns.only_op)
        self.assertTrue(ns.last)
        self.assertEqual(ns.floor, "#88")

        cli_op = render_post_detail(d2, only_op=True)
        self.assertIn("楼主补充说明", cli_op)
        self.assertNotIn("路人回复", cli_op)
        self.assertIn("仅看楼主 (1/2 楼)", cli_op)

        cli_fl = render_post_detail(d2, target_floor=11)
        self.assertIn("[目标楼层]", cli_fl)
        self.assertIn("路人回复", cli_fl)

        # 4. TUI only-OP toggle, header buttons, TAB filtering, /floor, /last, /first, /op next
        app = NodeSeekTUI(theme_override="light")
        app._run_async = lambda _label, fn: fn()  # type: ignore[method-assign]
        p1 = PostDetail(
            post_id=832584,
            page=1,
            total_pages=10,
            title="长帖测试",
            author="酒神",
            author_id=9,
            category="daily",
            link="https://www.nodeseek.com/post-832584-1",
            floors=[
                PostFloor(floor="#0", author="酒神", author_id=9, time_str="", content="主楼正文", is_op=True),
                PostFloor(floor="#1", author="路人A", author_id=100, time_str="", content="沙发回复", is_op=False),
                PostFloor(floor="#2", author="酒神", author_id=9, time_str="", content="楼主二楼补充", is_op=True),
            ],
        )
        p3_no_op = PostDetail(
            post_id=832584,
            page=3,
            total_pages=10,
            title="长帖测试",
            author="酒神",
            author_id=9,
            category="daily",
            link="https://www.nodeseek.com/post-832584-3",
            floors=[
                PostFloor(floor="#21", author="路人B", author_id=101, time_str="", content="21楼回复", is_op=False),
            ],
        )
        p9 = PostDetail(
            post_id=832584,
            page=9,
            total_pages=10,
            title="长帖测试",
            author="酒神",
            author_id=9,
            category="daily",
            link="https://www.nodeseek.com/post-832584-9",
            floors=[
                PostFloor(floor="#87", author="路人C", author_id=102, time_str="", content="87楼", is_op=False),
                PostFloor(floor="#88", author="路人D", author_id=103, time_str="", content="88楼目标内容", is_op=False),
            ],
        )
        p10 = PostDetail(
            post_id=832584,
            page=10,
            total_pages=10,
            title="长帖测试",
            author="酒神",
            author_id=9,
            category="daily",
            link="https://www.nodeseek.com/post-832584-10",
            floors=[
                PostFloor(floor="#91", author="路人E", author_id=104, time_str="", content="91楼", is_op=False),
                PostFloor(floor="#92", author="酒神", author_id=9, time_str="", content="尾页最新楼", is_op=True),
            ],
        )
        page_map = {1: p1, 2: d2, 3: p3_no_op, 9: p9, 10: p10}

        app.view = "post"
        app.current_post = p1

        # Toggle /op on: hides #1, keeps #0 and #2, TAB cycles only OP floors (0 -> 2 -> 0)
        app._handle_slash_command("/op")
        self.assertTrue(app.post_only_op)
        app._build_post_lines(100)
        rendered_op = "\n".join(app.post_rendered_lines)
        self.assertIn("主楼正文", rendered_op)
        self.assertIn("楼主二楼补充", rendered_op)
        self.assertNotIn("沙发回复", rendered_op)

        app._handle_event("key", "TAB")
        self.assertEqual(app.selected_floor_idx, 0)
        app._handle_event("key", "TAB")
        self.assertEqual(app.selected_floor_idx, 2)
        app._handle_event("key", "TAB")
        self.assertEqual(app.selected_floor_idx, 0)

        # Header renders [✓只看楼主] + « ‹ 1/10 › » with exact width and all hit regions
        app._hit_regions = []
        hdr = app._render_header(100)
        self.assertEqual(display_width(re.sub(r"\x1b\[[0-9;]*m", "", hdr[1])), 100)
        actions = {r[3] for r in app._hit_regions}
        self.assertTrue({"toggle_only_op", "page_first", "page_prev", "page_next", "page_last"}.issubset(actions))

        # /op next scans forward to page with OP reply (skipping page 3 with no OP if needed)
        with patch.object(app.client, "fetch_post", side_effect=lambda _pid, page=1: page_map[page]):
            app.current_post = p3_no_op
            app._handle_slash_command("/op prev")
            self.assertEqual(app.current_post.page, 2)
            self.assertTrue(app.post_only_op)

            # /floor 88 jumps to page 9, turns off only_op so #88 is visible, and selects #88
            app._handle_slash_command("/f 88")
            self.assertEqual(app.current_post.page, 9)
            self.assertFalse(app.post_only_op)
            self.assertEqual(app.selected_floor_idx, 1)

            # /last jumps to page 10 and scrolls to last floor (#92)
            app._handle_slash_command("/last")
            self.assertEqual(app.current_post.page, 10)
            app._build_post_lines(100)
            self.assertGreater(app.post_scroll, 0)

            # /first jumps back to page 1
            app._handle_slash_command("/first")
            self.assertEqual(app.current_post.page, 1)

    def test_lottery_parsing_prng_client_cli_and_tui_card(self) -> None:
        import re

        from nodeseek_cli.parsers import (
            LotteryInfo,
            apply_lottery_draw_data,
            drand_round_for_time_ms,
            extract_lotteries_from_floors,
            extract_lotteries_from_text,
        )
        from nodeseek_cli.ui import display_width, render_post_detail

        # 1. Extract official /lucky links from OP markdown/HTML only (ignore non-OP comments)
        op_floor = PostFloor(
            floor="#0",
            author="Liiang",
            author_id=80592,
            time_str="",
            content="今晚 8 点开奖 [开奖链接](/lucky?post=1150115&time=1798027200000&count=2&start=2&duplicate=false&mode=view)",
            is_op=True,
        )
        other_floor = PostFloor(
            floor="#1",
            author="路人",
            author_id=123,
            time_str="",
            content="https://www.nodeseek.com/lucky?post=999999&time=1798099999000&count=5&start=1&duplicate=true&mode=view",
            is_op=False,
        )
        lts = extract_lotteries_from_floors([op_floor, other_floor], post_id=1150115)
        self.assertEqual(len(lts), 1)
        lt = lts[0]
        self.assertEqual(lt.post_id, 1150115)
        self.assertEqual(lt.reveal_time_ms, 1798027200000)
        self.assertEqual(lt.count, 2)
        self.assertEqual(lt.start_floor, 2)
        self.assertFalse(lt.duplicate)

        # Also handles HTML-escaped &amp; full URLs
        lts2 = extract_lotteries_from_text(
            "https://www.nodeseek.com/lucky?post=1150748&amp;time=1798078088000&amp;count=1&amp;start=3&amp;duplicate=true&amp;mode=view"
        )
        self.assertEqual(len(lts2), 1)
        self.assertTrue(lts2[0].duplicate)
        self.assertEqual(lts2[0].start_floor, 3)

        # 2. Exact drand round and deterministic winner calculation + participation tracking
        self.assertEqual(drand_round_for_time_ms(1798027200000), 6753205)
        floor_rows = [
            {"member_id": 80592, "member_name": "Liiang", "floor_id": 0},
            {"member_id": 72074, "member_name": "MeEarly", "floor_id": 1},
            {"member_id": 1001, "member_name": "Alice", "floor_id": 2},
            {"member_id": 1001, "member_name": "Alice", "floor_id": 3},  # duplicate
            {"member_id": 1002, "member_name": "Bob", "floor_id": 4},
            {"member_id": 1003, "member_name": "Carol", "floor_id": 5},
        ]
        # Ongoing (before reveal): no randomness, tracks eligible users & early reply warning
        lt_ongoing = LotteryInfo(
            post_id=1150115,
            reveal_time_ms=9_999_999_999_000,
            count=2,
            start_floor=2,
            duplicate=False,
        )
        apply_lottery_draw_data(lt_ongoing, floor_rows, my_uid=72074)
        self.assertTrue(lt_ongoing.status_loaded)
        self.assertEqual(lt_ongoing.eligible_floors, 4)
        self.assertEqual(lt_ongoing.eligible_users, 3)
        self.assertEqual(lt_ongoing.my_floors, [])
        self.assertEqual(lt_ongoing.my_early_floors, [1])
        self.assertAlmostEqual(lt_ongoing.win_probability() or 0.0, 2 / 3 * 100.0, places=3)

        # Revealed: exact winners with duplicate removal
        lt_done = LotteryInfo(
            post_id=1150115,
            reveal_time_ms=1798027200000,
            count=2,
            start_floor=2,
            duplicate=False,
        )
        apply_lottery_draw_data(
            lt_done,
            floor_rows,
            randomness="8423ba333a81ad0290c68e10832ef9223a6099ae86b68bae3b0b6cf8a845b1c5",
            my_uid=1002,
        )
        valid_w = lt_done.valid_winners()
        self.assertEqual(len(valid_w), 2)
        # No winner should be below start_floor or duplicate member_id
        self.assertTrue(all(w.floor_id >= 2 for w in valid_w))
        self.assertEqual(len({w.member_id for w in valid_w}), 2)
        self.assertEqual(lt_done.my_won, any(w.member_id == 1002 for w in valid_w))

        # 3. Client resolve_lottery_status skips drand when unrevealed, calls drand when revealed
        cfg = Config()
        client = NodeSeekClient(cfg)
        with patch.object(client, "fetch_lottery_floor_data", return_value=floor_rows) as mock_fd, patch.object(
            client, "fetch_drand_randomness", return_value="deadbeef" * 8
        ) as mock_drand:
            lt_u = LotteryInfo(post_id=1150115, reveal_time_ms=2_000_000_000_000, count=1, start_floor=2)
            client.resolve_lottery_status(lt_u, my_uid=1001, now_ms=1_900_000_000_000)
            mock_fd.assert_called_once()
            mock_drand.assert_not_called()
            self.assertEqual(lt_u.my_floors, [2, 3])

            lt_r = LotteryInfo(post_id=1150115, reveal_time_ms=1_798_027_200_000, count=1, start_floor=2)
            client.resolve_lottery_status(lt_r, my_uid=1001, now_ms=1_798_027_300_000)
            mock_drand.assert_called_once()
            self.assertEqual(len(lt_r.valid_winners()), 1)

        # 4. CLI & TUI card rendering
        detail = PostDetail(
            post_id=1150115,
            page=1,
            total_pages=1,
            title="【抽奖】测试",
            author="Liiang",
            author_id=80592,
            category="daily",
            link="https://www.nodeseek.com/post-1150115-1",
            floors=[op_floor],
            current_user=UserProfile(member_id=1002, username="Bob"),
            lotteries=[lt_done],
        )
        cli_out = render_post_detail(detail)
        self.assertIn("官方抽奖", cli_out)
        self.assertIn("已开奖", cli_out)
        self.assertIn("中奖名单", cli_out)

        app = NodeSeekTUI(theme_override="light")
        app.view = "post"
        app.current_post = detail
        app._build_post_lines(100)
        tui_text = "\n".join(app.post_rendered_lines)
        self.assertIn("官方抽奖", tui_text)
        self.assertIn("中奖名单", tui_text)
        # Every border line of the lottery box fits cleanly within width=100
        for line in app.post_rendered_lines[:8]:
            plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
            self.assertLessEqual(display_width(plain), 100)

    def test_user_space_unauthenticated_wrong_uid_handled_gracefully(self) -> None:
        import base64
        from nodeseek_cli.client import AuthRequiredError, NodeSeekClient
        from nodeseek_cli.ui import render_user_space

        cfg = Config()
        client = NodeSeekClient(cfg)

        # 1. NodeSeek returns {"success":false,"message":"wrong uid"} for list endpoints when unauthenticated
        with patch.object(
            client,
            "_request",
            return_value=(200, {}, '{"success":false,"message":"wrong uid"}'),
        ):
            with self.assertRaises(AuthRequiredError) as ctx_d:
                client.fetch_user_discussions(9, page=1)
            self.assertNotIn("wrong uid", str(ctx_d.exception).lower())
            self.assertIn("需要登录", str(ctx_d.exception))

            with self.assertRaises(AuthRequiredError) as ctx_c:
                client.fetch_user_comments(9, page=1)
            self.assertNotIn("wrong uid", str(ctx_c.exception).lower())
            self.assertIn("需要登录", str(ctx_c.exception))

        # 2. /member?t=NAME returns 200 findUser with user=null when unauthenticated -> AuthRequiredError
        b64_payload = base64.b64encode(b'{"pageType":"findUser","user":null}').decode("ascii")
        unauth_member_html = f'<html><script id="temp-script">{b64_payload}</script></html>'
        with patch.object(client, "_request", return_value=(200, {}, unauth_member_html)):
            with self.assertRaises(AuthRequiredError):
                client.resolve_user_uid("kobe")

        # Logged-in nonexistent user returns 404 -> None; existing returns 302 Location -> UID
        with patch.object(client, "_request", return_value=(404, {}, "Not Found")):
            self.assertIsNone(client.resolve_user_uid("no_such_user"))
        with patch.object(client, "_request", return_value=(302, {"Location": "/space/30236"}, "")):
            self.assertEqual(client.resolve_user_uid("kobe"), 30236)

        # 3. TUI keeps fetched profile visible and displays login hint instead of "wrong uid"
        app = NodeSeekTUI(theme_override="light")
        prof = UserProfile(member_id=9, username="酒神", rank=6, coin=18329, n_post=374, n_comment=4811, bio="测试简介")

        def run_sync(_msg: str, fn) -> None:
            fn()

        with patch.object(app, "_run_async", side_effect=run_sync), patch.object(
            app.client, "fetch_user_info", return_value=prof
        ), patch.object(
            app.client,
            "fetch_user_discussions",
            side_effect=AuthRequiredError("查看用户过往发帖需要登录（Cookie 未配置或已失效），请先登录后重试。"),
        ):
            app.open_user_space_async(uid=9, username="酒神", open_view=True)

        self.assertEqual(app.view, "user_space")
        self.assertEqual(app.user_space_uid, 9)
        self.assertIsNotNone(app.user_space_profile)
        self.assertEqual(app.user_space_profile.username, "酒神")
        self.assertEqual(app.status_level, "warn")
        self.assertIn("/login", app.status_msg)
        self.assertNotIn("wrong uid", app.status_msg.lower())

        rendered = "\n".join(app._render_user_space_view(100, 16))
        self.assertIn("酒神", rendered)
        self.assertIn("UID:9", rendered)
        self.assertIn("Lv.6", rendered)
        self.assertIn("/login", rendered)
        self.assertNotIn("暂无公开帖子", rendered)

        # 4. CLI render_user_space displays list_notice cleanly when provided
        cli_out = render_user_space(
            prof,
            uid=9,
            tab="posts",
            discussions=[],
            list_notice="🔒 查看用户过往发帖需要登录",
        )
        self.assertIn("酒神", cli_out)
        self.assertIn("查看用户过往发帖需要登录", cli_out)
        self.assertNotIn("暂无公开帖子", cli_out)


if __name__ == "__main__":
    unittest.main()
