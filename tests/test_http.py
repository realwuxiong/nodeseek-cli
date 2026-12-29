"""Exercise urllib's actual wire headers and redirect handling on loopback."""

from __future__ import annotations

import gzip
import io
import json
import os
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from nodeseek_cli.cli import main
from nodeseek_cli.client import (
    AuthRequiredError,
    CloudflareChallengeError,
    NodeSeekClient,
    NodeSeekError,
    parse_checkin_response,
    parse_comment_response,
    parse_create_post_response,
    parse_edit_response,
    parse_freelike_quota_response,
    parse_like_response,
)
from nodeseek_cli.config import Config
from nodeseek_cli.transport import _RedirectHandler, http_origin
from nodeseek_cli.images import ImageRenderError, fetch_image
from nodeseek_cli.tui import NodeSeekTUI
from nodeseek_cli.updater import UpdateError, _http_get_bytes


class TestAPIResponses(unittest.TestCase):
    def test_http_errors_cannot_report_a_successful_write(self) -> None:
        for parse in (
            parse_checkin_response,
            parse_comment_response,
            parse_create_post_response,
            parse_edit_response,
            parse_like_response,
        ):
            with self.subTest(operation=parse.__name__):
                body = '{"success":true,"details":"sensitive"}'
                self.assertEqual(parse(500, body).status, "error")
                self.assertNotIn("sensitive", parse(200, body).message)
                self.assertEqual(parse(500, "<html>sensitive</html>").message, "HTTP 500")

    def test_rejected_checkin_is_not_success_even_if_it_mentions_drumsticks(self) -> None:
        for body in (
            '{"success":false,"message":"未能获得鸡腿"}',
            '{"success":false,"gain":0}',
            '{"message":"鸡腿服务暂停"}',
            '{"gain":true}',
        ):
            self.assertEqual(parse_checkin_response(200, body).status, "error")
        self.assertEqual(parse_checkin_response(200, '{"gain":5}').status, "success")
        self.assertEqual(parse_checkin_response(200, '{"success":true}').message, "签到成功")
        self.assertEqual(parse_checkin_response(403, "{}").status, "unauthorized")

    def test_invalid_quota_cannot_authorize_an_unconfirmed_tip(self) -> None:
        valid = '{"success":true,"maxFreeLike":3,"freeLikeUsed":0}'
        self.assertTrue(parse_freelike_quota_response(200, valid).is_free)
        with self.assertRaises(NodeSeekError):
            parse_freelike_quota_response(500, valid)
        for used in (None, -1, 0.5, False, "0"):
            with self.subTest(used=used), self.assertRaises(NodeSeekError):
                parse_freelike_quota_response(200, json.dumps({"maxFreeLike": 3, "freeLikeUsed": used}))


class TestHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.requests: list[tuple[int, str, str, dict[str, str], bytes]] = []
        cls.responses: dict[str, tuple[int, dict[str, str], bytes]] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                body = self.rfile.read(int(headers.get("content-length", "0")))
                cls.requests.append((self.server.server_port, self.command, self.path, headers, body))
                code, fields, data = cls.responses.get(self.path, (200, {}, b'{"success":true}'))
                self.send_response(code)
                for key, value in fields.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

            def log_message(self, *args) -> None:
                pass

        def serve() -> str:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(worker.join)
            cls.addClassCleanup(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}"

        cls.forum = serve()
        cls.other = serve()

    def setUp(self) -> None:
        env = patch.dict(os.environ, {"no_proxy": "*"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.requests.clear()
        self.responses.clear()
        self.cfg = Config(
            base_url=self.forum, cookie="session=test==; sortBy=replyTime", user_agent="Test-UA"
        )
        self.client = NodeSeekClient(self.cfg, timeout=2)

    def assert_public(self, headers: dict[str, str]) -> None:
        self.assertTrue(headers.keys() <= {"accept", "accept-encoding", "host", "connection"}, headers.keys())

    def test_forum_redirects_stay_on_origin_and_keep_sort_preference(self) -> None:
        self.responses["/page-1"] = (302, {"Location": "/list"}, b"")
        self.responses["/list"] = (302, {"Location": self.other + "/outside"}, b"")
        with self.assertRaisesRegex(NodeSeekError, "302"):
            self.client.fetch_post_list(sort_by="postTime")
        self.assertEqual([r[2] for r in self.requests], ["/page-1", "/list"])
        for _, _, _, headers, _ in self.requests:
            self.assertEqual(headers["cookie"], "session=test==; sortBy=postTime")
            self.assertEqual(headers["user-agent"], "Test-UA")
            self.assertNotIn("csrf-token", headers)
            self.assertNotIn("origin", headers)
        self.assertIn("replyTime", self.cfg.cookie)
        with self.assertRaises(NodeSeekError):
            self.client._request(self.other, headers=self.client._base_headers())
        self.assertEqual(len(self.requests), 2)

    def test_redirect_policy_rejects_downgrades_and_non_http_urls(self) -> None:
        self.assertEqual(http_origin("https://EXAMPLE.org:443/a"), http_origin("https://example.org"))
        req = urllib.request.Request("https://example.org", headers={"Cookie": "s=private"})
        for policy in ("public", "same-origin"):
            handler = _RedirectHandler(policy)
            for url in ("http://example.org", "ftp://example.org/", "https://a@example.org/", "file:///a"):
                with self.subTest(policy=policy, url=url):
                    self.assertIsNone(handler.redirect_request(req, None, 302, "", {}, url))
        for url in ("file:///a", "data:text/plain,x", "https://bad:port/", "http://user:pass@localhost/"):
            with self.subTest(url=url), self.assertRaises(NodeSeekError):
                self.client.fetch_rss(url)

    def test_explicit_redirect_consumers_never_fetch_location(self) -> None:
        self.responses["/member?t=alice"] = (302, {"Location": "/space/123"}, b"")
        self.responses["/search?q=hello&page=1"] = (302, {"Location": "/login"}, b"")
        self.assertEqual(self.client.resolve_user_uid("alice"), 123)
        with self.assertRaises(AuthRequiredError):
            self.client.search_posts("hello")
        self.assertEqual(len(self.requests), 2)

    def test_post_redirect_is_not_followed_or_replayed(self) -> None:
        self.responses["/api/content/new-comment"] = (303, {"Location": "/unexpected"}, b"")
        with self.assertRaisesRegex(NodeSeekError, "303"):
            self.client.post_comment(27, "测试")
        self.assertEqual(len(self.requests), 1)
        _, method, _, headers, data = self.requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(headers["origin"], self.forum)
        self.assertEqual(headers["referer"], self.forum + "/post-27-1")
        self.assertEqual(headers["cookie"], self.cfg.cookie)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertTrue(headers["csrf-token"])
        self.assertEqual(json.loads(data)["content"], "测试")

    def test_denied_list_or_search_only_falls_back_to_public_summaries(self) -> None:
        self.cfg.rss_url = self.other + "/feed"
        self.responses["/feed"] = (200, {}, b"<rss><channel><item><guid>42</guid><title>test</title></item></channel></rss>")
        for args, path in (
            (["list", "-p", "4"], "/page-4"),
            (["search", "test"], "/search?q=test&page=1"),
        ):
            self.requests.clear()
            self.responses[path] = (403, {}, b"denied")
            out = io.StringIO()
            with (
                self.subTest(path=path),
                patch("nodeseek_cli.cli.load_config", return_value=self.cfg),
                patch("nodeseek_cli.cli.save_list_cache", return_value=True),
                redirect_stdout(out),
            ):
                self.assertEqual(main([*args, "--json"]), 0)
                result = json.loads(out.getvalue())
                self.assertEqual((result["source"], result["page"], result["count"]), ("rss", 1, 1))
                self.assertIn("HTTP 403", result["note"])
                self.assertEqual([r[2] for r in self.requests], [path, "/feed"])
                self.assert_public(self.requests[1][3])

    def test_tui_distinguishes_access_denial_from_a_challenge(self) -> None:
        self.cfg.rss_url = self.other + "/feed"
        self.responses["/feed"] = (200, {}, b"<rss><channel/></rss>")
        with patch("nodeseek_cli.tui.load_config", return_value=self.cfg):
            app = NodeSeekTUI()
        for headers, state in (({}, "error"), ({"cf-mitigated": "challenge"}, "cloudflare")):
            self.requests.clear()
            self.responses["/page-1"] = (403, headers, b"denied")
            with (
                self.subTest(state=state),
                patch.object(app, "_run_async", side_effect=lambda label, task: task()),
                patch("nodeseek_cli.tui.save_list_cache", return_value=True),
            ):
                app.load_list_async()
                self.assertEqual(app.list_source, "rss")
                self.assertEqual(app.login_status.state, state)
                self.assertEqual([r[2] for r in self.requests], ["/page-1", "/feed"])
                self.assert_public(self.requests[1][3])

    def test_denied_post_can_show_a_cached_summary_without_another_request(self) -> None:
        self.responses["/post-500-1"] = (403, {}, b"denied")
        out = io.StringIO()
        with (
            patch("nodeseek_cli.cli.load_config", return_value=self.cfg),
            patch("nodeseek_cli.cli.load_list_cache", return_value=[{"post_id": 500, "description": "preview"}]),
            redirect_stdout(out),
        ):
            self.assertEqual(main(["post", "500", "--json"]), 0)
        result = json.loads(out.getvalue())
        self.assertIn("HTTP 403", result["note"])
        self.assertEqual(result["floors"][0]["content"], "preview")
        self.assertEqual(len(self.requests), 1)

    def test_drand_uses_only_the_public_transport(self) -> None:
        with patch.object(self.client, "_request", return_value=(200, {}, '{"randomness":"demo"}')) as request:
            self.assertEqual(self.client.fetch_drand_randomness(1798027200000), "demo")
        self.assertTrue(request.call_args.kwargs["public"])
        self.assertEqual(request.call_args.kwargs["headers"], {"Accept": "application/json"})

    def test_api_header_and_body_contracts(self) -> None:
        self.client.checkin(random_mode=False)
        self.client.mark_notifications_read("reply", mark_all=True)
        self.client.send_private_message(2, "测试")
        self.client.give_drumstick(comment_id=11)
        self.client.create_post(title="测试", content="正文")
        self.client.edit_post(post_id=10, title="测试", content="修改")
        self.client.edit_comment(comment_id=11, content="修改")
        self.assertEqual(len(self.requests), 7)
        for _, method, path, headers, body in self.requests:
            self.assertEqual(method, "POST")
            self.assertEqual(headers["origin"], self.forum)
            self.assertEqual(headers["user-agent"], "Test-UA")
            self.assertEqual(headers["cookie"], self.cfg.cookie)
            self.assertEqual("csrf-token" in headers, path.startswith("/api/content/"))
            self.assertIsInstance(json.loads(body), dict)

    def test_incomplete_notification_responses_are_not_success_or_zero(self) -> None:
        self.responses["/api/notification/message/send"] = (200, {}, b"{}")
        self.responses["/api/notification/reply-to-me/markViewed"] = (200, {}, b'{"success":"false"}')
        with self.assertRaisesRegex(NodeSeekError, "无法确认"):
            self.client.send_private_message(2, "text")
        with self.assertRaisesRegex(NodeSeekError, "无法确认"):
            self.client.mark_notifications_read("reply", ids=[1])
        with self.assertRaises(NodeSeekError):
            self.client.fetch_unread_counts()
        self.responses["/api/notification/unread-count"] = (200, {}, b'{"unViewedCount":2}')
        self.assertEqual(self.client.fetch_unread_counts().total, 2)
        self.assertEqual(len(self.requests), 4)

    def test_public_resources_have_no_forum_headers_even_after_redirects(self) -> None:
        self.responses["/feed"] = (301, {"Location": self.other + "/rss"}, b"")
        rss = b"<rss><channel><item><guid>12</guid></item></channel></rss>"
        self.responses["/rss"] = (200, {"Content-Encoding": "gzip"}, gzip.compress(rss))
        self.responses["/img"] = (302, {"Location": self.other + "/a.jpg"}, b"")
        self.responses["/a.jpg"] = (200, {"Content-Type": "image/jpeg"}, b"\xff\xd8\xff")
        self.assertEqual(self.client.fetch_rss(self.forum + "/feed")[0].post_id, 12)
        self.assertEqual(fetch_image(self.forum + "/img", self.cfg, use_cache=False).fmt, "jpeg")
        self.assertEqual(len(self.requests), 4)
        for _, _, _, headers, _ in self.requests:
            self.assert_public(headers)

    def test_updater_does_not_send_installed_version_or_login_headers(self) -> None:
        _http_get_bytes(self.other + "/version", cfg=self.cfg)
        headers = self.requests[0][3].copy()
        self.assertEqual(headers.pop("user-agent"), "NodeSeek-Updater")
        self.assert_public(headers)

    def test_updater_rejects_oversize_or_truncated_downloads(self) -> None:
        self.responses["/large"] = (200, {}, b"x" * 65)
        self.responses["/short"] = (200, {"Content-Length": "20"}, b"short")
        with patch("nodeseek_cli.updater.MAX_DOWNLOAD_BYTES", 64):
            for path in ("/large", "/short"):
                with self.subTest(path=path), self.assertRaises(UpdateError):
                    _http_get_bytes(self.other + path, cfg=self.cfg)

    def test_rejected_images_do_not_retry_or_treat_html_as_jpeg(self) -> None:
        for code in (403, 200):
            self.responses["/bad.jpg"] = (code, {"Content-Type": "text/html"}, b"<html>no</html>")
            with self.subTest(code=code), self.assertRaises(ImageRenderError):
                fetch_image(self.other + "/bad.jpg", self.cfg, use_cache=False)
        self.assertEqual(len(self.requests), 2)

    def test_challenges_and_rate_limits_stop_login_probes(self) -> None:
        for code, state in ((503, "cloudflare"), (429, "error"), (401, "expired")):
            self.requests.clear()
            fields = {"cf-mitigated": "challenge"} if code == 503 else {}
            self.responses["/post-1-1"] = (code, fields, b"")
            status = self.client.fetch_login_status(sample_post_id=1)
            self.assertEqual(status.state, state)
            self.assertEqual(len(self.requests), 1)
        self.responses["/post-1-1"] = (503, {}, b"<title>Just a moment...</title>")
        with self.assertRaisesRegex(CloudflareChallengeError, "503"):
            self.client.fetch_post(1)

    def test_bounded_reads_and_malformed_gzip_for_success_and_error(self) -> None:
        for status in (200, 500):
            for data in (b"x" * 65, gzip.compress(b"x" * 65), gzip.compress(b"x")[:-3]):
                headers = {} if data.startswith(b"x") else {"Content-Encoding": "gzip"}
                self.responses["/test"] = status, headers, data
                with self.subTest(status=status), patch("nodeseek_cli.client.MAX_RESPONSE_BYTES", 64):
                    with self.assertRaisesRegex(NodeSeekError, "过大|gzip"):
                        self.client._request(self.forum + "/test")

    def test_truncated_responses_are_not_parsed_or_cached(self) -> None:
        self.responses["/short"] = (200, {"Content-Length": "20"}, b"short")
        with self.assertRaises(NodeSeekError):
            self.client._request(self.forum + "/short")
        with self.assertRaises(ImageRenderError):
            fetch_image(self.other + "/short", self.cfg, use_cache=False)

    def test_invalid_credential_headers_are_never_sent_or_echoed(self) -> None:
        for key in ("cookie", "user_agent"):
            with self.subTest(key=key), patch.object(self.cfg, key, "secret\r\n extra"):
                with self.assertRaises(NodeSeekError) as error:
                    self.client.fetch_post_list()
                self.assertNotIn("secret", str(error.exception))
        self.assertFalse(self.requests)
