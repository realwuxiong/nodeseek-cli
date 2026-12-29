"""Credential handling in the CLI, TUI and local files. No real account required."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from nodeseek_cli.cli import main
from nodeseek_cli.config import (
    DEFAULT_BASE_URL,
    Config,
    append_checkin_history,
    append_cli_log,
    extract_headers_from_curl,
    get_config_path,
    get_history_path,
    get_list_cache_path,
    get_log_path,
    load_config,
    load_list_cache,
    parse_login_input,
    save_config,
    save_list_cache,
)
from nodeseek_cli.parsers import MessageThread, PostDetail, PostSummary
from nodeseek_cli.tui import NodeSeekTUI


class TestPrivacy(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"HOME": directory.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *args: str, stdin: str = "") -> tuple[int, str]:
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(buf), redirect_stderr(buf):
            code = main(list(args))
        return code, buf.getvalue()

    def test_config_set_individual_preferences_and_update_opt_in(self) -> None:
        self.assertFalse(load_config().effective_update_check())
        with patch("getpass.getpass", side_effect=AssertionError("Unexpected credential prompt")):
            for flag in (("--image-protocol", "off"), ("--update-check",)):
                self.assertEqual(self.run_cli("config", "set", *flag)[0], 0)
        cfg = load_config()
        self.assertEqual(cfg.image_protocol, "off")
        self.assertTrue(cfg.effective_update_check())
        self.assertEqual(self.run_cli("config", "set", "--no-update-check")[0], 0)
        app = NodeSeekTUI()
        with patch("nodeseek_cli.tui.threading.Thread") as thread:
            app.check_update_async(silent=True)
            thread.assert_not_called()
            with patch.dict(os.environ, NODESEEK_UPDATE_CHECK="1"):
                app.check_update_async(silent=True)
                thread.return_value.start.assert_called_once()
        with patch.object(app, "_run_async") as run:
            app._handle_slash_command("/update")
            run.assert_called_once()

    def test_diagnostics_hide_cookie_values_and_proxy_passwords(self) -> None:
        cfg = Config(
            cookie="session=secret_value; other=12",
            proxy="http://example_user:example_password@[::1]:9000",
            rss_url="https://feed.example.com/?key=hidden_token",
        )
        save_config(cfg)
        for args in ((), ("--json",)):
            code, text = self.run_cli("config", "show", *args)
            self.assertEqual(code, 0)
            self.assertIn("session=***; other=***", text)
            self.assertIn("http://***@[::1]:9000", text)
            for secret in ("secret_value", "example_user", "example_password", "hidden_token"):
                self.assertNotIn(secret, text)
            if args:
                self.assertFalse(json.loads(text)["update_check"])
        self.assertNotIn("secret_value", repr(cfg))
        self.assertNotIn("example_password", repr(cfg))

    def test_curl_import_understands_browser_options_without_replaying_other_headers(self) -> None:
        for options in (
            "-H 'COOKIE: session=secret==' -A 'UA Example'",
            "-bsession=secret== -H'User-Agent: UA Example'",
            "--cookie='session=secret==' --user-agent='UA Example'",
            "--header='Cookie: session=secret==' --header='user-agent: UA Example'",
        ):
            cmd = f"curl '{DEFAULT_BASE_URL}/?q=x' -H 'Authorization: private' {options}"
            with self.subTest(options=options):
                self.assertEqual(extract_headers_from_curl(cmd), ("session=secret==", "UA Example"))
                code, text = self.run_cli("config", "import-curl", stdin=cmd)
                self.assertEqual(code, 0)
                self.assertNotIn("secret", text)
                self.assertNotIn("private", get_config_path().read_text())
                self.assertEqual(load_config().cookie, "session=secret==")
                self.assertEqual(load_config().user_agent, "UA Example")
        self.assertEqual(
            parse_login_input("Cookie: session=token==; a=b", base_url=DEFAULT_BASE_URL),
            ("session=token==; a=b", ""),
        )

    def test_bad_login_never_overwrites_a_valid_cookie(self) -> None:
        save_config(Config(cookie="session=keep"))
        app = NodeSeekTUI()
        with patch.object(app, "check_login_async") as check:
            for bad in (
                "curl 'https://www.nodeseek.com/?q=abc' -H 'accept: */*'",
                "curl 'https://www.nodeseek.com/' --data 'cookie=a=b'",
                "curl 'https://www.nodeseek.com/' --data-raw '-bunexpected=data'",
                "curl 'https://www.nodeseek.com.attacker.invalid' -b 'session=wrong'",
                "curl 'unrelated.example' -b 'session=wrong'",
                "curl 'file:///other' -b 'session=wrong'",
                "curl 'https://www.nodeseek.com:444/' --cookie=bad=test",
                "curl 'https://www.nodeseek.com/' -b '/tmp/cookiefile'",
                "curl 'https://www.nodeseek.com/' -b 'session=incomplete",
                "session=bad\r\nX-Test: header",
            ):
                with self.subTest(bad=bad):
                    app._save_login_input(bad)
                    self.assertEqual(app.cfg.cookie, "session=keep")
                    self.assertNotEqual(self.run_cli("config", "import-curl", stdin=bad)[0], 0)
                    self.assertEqual(load_config().cookie, "session=keep")
            check.assert_not_called()

    def test_changing_the_forum_cannot_silently_transfer_an_existing_session(self) -> None:
        save_config(Config(cookie="session=secret"))
        dest = "https://other.example.org"
        args = ("config", "set", "--base-url", dest)
        self.assertNotEqual(self.run_cli(*args)[0], 0)
        self.assertEqual(load_config().base_url, DEFAULT_BASE_URL)
        with patch.dict(os.environ, NODESEEK_COOKIE="session=fromenv"):
            self.assertNotEqual(self.run_cli(*args, "--cookie", "")[0], 0)
        self.assertEqual(self.run_cli(*args, "--cookie", "")[0], 0)
        self.assertEqual(load_config().base_url, dest)
        self.assertEqual(load_config().cookie, "")

    def test_tui_masks_login_and_clears_pastes_on_navigation(self) -> None:
        app = NodeSeekTUI()
        secret = "session=private_value"
        for prefix in ("", "/login ", "/AUTH "):
            app.view = "list" if prefix else "login"
            app.input_text = prefix
            app.cursor_pos = len(prefix)
            app._handle_event("paste", secret)
            lines, _ = app._render_input_box(100)
            self.assertNotIn("private_value", "".join(lines))
            self.assertIn("***", "".join(lines))
            if not prefix:
                app._handle_event("mouse_right_click", (2, 1))
                self.assertEqual((app.view, app.input_text, app.cursor_pos), ("list", "", 0))
            else:
                with patch.object(app, "check_login_async") as check:
                    app._execute_input()
                    check.assert_called_once()
                self.assertEqual(load_config().cookie, secret)
                self.assertNotIn("private_value", app.status_msg)
                self.assertEqual(app.input_text, "")

    def test_credential_paste_is_not_a_search_comment_or_message(self) -> None:
        save_config(Config(cookie="session=existing"))
        app = NodeSeekTUI()
        app.current_thread = MessageThread(peer_id=123, peer_name="peer")
        app.current_post = PostDetail(
            post_id=12, page=1, title="title", author="OP", category="daily", link="/post-12-1"
        )
        with (
            patch.object(app, "load_list_async") as search,
            patch.object(app, "do_comment_async") as comment,
            patch.object(app, "send_dm_async") as message,
        ):
            for view in ("list", "post", "message_thread", "compose"):
                app.view = view
                app._handle_event("paste", "curl 'https://www.nodeseek.com' -b 'session=private_value'")
                self.assertEqual(app.input_text, "")
                app._handle_event("paste", "sortBy=postTime; session=private_value")
                self.assertEqual(app.input_text, "")
                app.input_text = "/reply #2 session=private_value"
                app._execute_input()
                self.assertEqual(app.input_text, "")
                app.input_text = "session=private_value"
                app._execute_input()
                self.assertEqual(app.input_text, "")
                self.assertNotIn("private_value", app.status_msg)
            search.assert_not_called()
            comment.assert_not_called()
            message.assert_not_called()

    def test_logout_keeps_preferences_and_clears_session_state(self) -> None:
        save_config(
            Config(cookie="session=secret", theme="dark", notify_interval=300, proxy="http://localhost:9999")
        )
        with patch.dict(os.environ, NODESEEK_COOKIE="session=env"):
            app = NodeSeekTUI()
            app.view = "message_thread"
            app.thread_rendered_lines = ["private"]
            app._handle_slash_command("/logout")
            self.assertEqual(app.cfg.effective_cookie(), "")
            self.assertIn("NODESEEK_COOKIE", app.status_msg)
            self.assertFalse(app.thread_rendered_lines)
            self.assertEqual(app.view, "list")
        cfg = load_config()
        self.assertEqual(cfg.cookie, "")
        self.assertEqual(cfg.theme, "dark")
        self.assertEqual(cfg.notify_interval, 300)
        self.assertEqual(cfg.proxy, "http://localhost:9999")

    def test_atomic_save_keeps_previous_file_when_replacement_fails(self) -> None:
        path = save_config(Config(cookie="session=saved"))
        with patch("nodeseek_cli.config.os.replace", side_effect=OSError("failed")):
            with self.assertRaises(OSError):
                save_config(Config(cookie="session=changed"))
        self.assertEqual(load_config().cookie, "session=saved")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_browsing_survives_a_failed_cache_write_and_keeps_stdout_json(self) -> None:
        post = PostSummary(500, "Example", "author", "tech", "/post-500-1", "")
        app = NodeSeekTUI()
        app.all_posts = [post]
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch("nodeseek_cli.config.os.replace", side_effect=OSError("disk full")),
            patch("nodeseek_cli.cli.NodeSeekClient.fetch_rss", return_value=[post]),
            redirect_stdout(out), redirect_stderr(err),
        ):
            self.assertEqual(main(["list", "--rss", "--json"]), 0)
            app._apply_filters()
        self.assertEqual(app.posts, [post])
        self.assertIn("列表缓存未更新", app._render_status_line(100))
        self.assertIn("列表缓存未更新", err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["posts"][0]["post_id"], 500)

    def test_invalid_cache_never_renumbers_posts(self) -> None:
        path = get_list_cache_path()
        path.parent.mkdir(parents=True)
        path.write_text('{"items":[{"post_id":1},null,{"post_id":5}]}')
        self.assertEqual(load_list_cache(), [])

    def test_failed_login_save_reports_an_error_without_echoing_input(self) -> None:
        with patch("nodeseek_cli.config.os.replace", side_effect=OSError("disk full")):
            code, output = self.run_cli("config", "import-curl", stdin=f"curl {DEFAULT_BASE_URL} -b session=secret")
            self.assertEqual(code, 1)
            self.assertNotIn("secret", output)
            self.assertEqual(self.run_cli("config", "set", "--no-update-check")[0], 1)

    def test_owner_only_permissions_even_under_permissive_umask(self) -> None:
        old = os.umask(0)
        try:
            save_config(Config(cookie="session=private"))
            save_list_cache([{"post_id": 1}])
            append_checkin_history({"status": "test"})
            append_cli_log("checkin", "test", "ok")
        finally:
            os.umask(old)
        for path in (get_config_path(), get_list_cache_path(), get_history_path(), get_log_path()):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
