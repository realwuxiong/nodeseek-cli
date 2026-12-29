"""Check notification traffic and the ordering of background TUI results."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, call, patch

from nodeseek_cli.cli import main
from nodeseek_cli.client import AuthRequiredError, CloudflareChallengeError, LoginStatus, NodeSeekError
from nodeseek_cli.config import Config
from nodeseek_cli.parsers import MessageThread, PostDetail, UnreadCounts, UserProfile
from nodeseek_cli.tui import NodeSeekTUI


class TestNotificationTraffic(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cfg = Config(cookie="session=test")
        self.client = Mock()
        self.client.fetch_at_me_notifications.return_value = []
        self.client.fetch_reply_notifications.return_value = []
        self.client.fetch_message_conversations.return_value = []
        self.client.fetch_unread_counts.return_value = UnreadCounts()
        self.client.fetch_login_status.return_value = LoginStatus(True, "logged_in", UserProfile(1, "me"))

    def run_notify(self, *args: str, expected: int = 0) -> str:
        output = io.StringIO()
        with (
            patch("nodeseek_cli.cli.load_config", return_value=self.cfg),
            patch("nodeseek_cli.cli.load_list_cache", return_value=[]),
            patch("nodeseek_cli.cli.NodeSeekClient", return_value=self.client),
            patch("nodeseek_cli.cli.time.sleep", side_effect=KeyboardInterrupt),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            self.assertEqual(main(["notify", *args]), expected)
        return output.getvalue()

    def test_zero_unread_list_and_watch_only_fetch_counts(self) -> None:
        data = json.loads(self.run_notify("-u", "--json"))
        for key in ("at_me", "reply", "message"):
            self.assertEqual(data[key], [])
        self.run_notify("watch")
        self.assertEqual(self.client.method_calls, [call.fetch_unread_counts()] * 2)

    def test_only_fetch_categories_with_unread_items(self) -> None:
        self.client.fetch_unread_counts.return_value = UnreadCounts(reply=1, total=1)
        self.run_notify("-u", "--json")
        self.assertEqual(
            self.client.method_calls, [call.fetch_unread_counts(), call.fetch_reply_notifications()]
        )

    def test_legacy_total_or_full_inbox_still_loads_all_categories(self) -> None:
        self.client.fetch_unread_counts.return_value = UnreadCounts(total=1)
        self.run_notify("-u", "--json")
        self.client.fetch_unread_counts.return_value = UnreadCounts()
        self.run_notify("--json")
        self.assertEqual(self.client.fetch_at_me_notifications.call_count, 2)
        self.assertEqual(self.client.fetch_reply_notifications.call_count, 2)
        self.assertEqual(self.client.fetch_message_conversations.call_args_list, [call(my_uid=1)] * 2)

    def test_watch_stops_on_verification(self) -> None:
        self.client.fetch_unread_counts.side_effect = CloudflareChallengeError("challenge")
        self.run_notify("watch", expected=3)
        self.assertEqual(self.client.method_calls, [call.fetch_unread_counts()])

    def make_app(self) -> NodeSeekTUI:
        with patch("nodeseek_cli.tui.load_config", return_value=self.cfg):
            app = NodeSeekTUI()
        app.client = self.client
        app.login_status = self.client.fetch_login_status.return_value
        return app

    def test_poll_handles_expiration_challenges_and_transient_errors(self) -> None:
        for error, state in (
            (AuthRequiredError(), "expired"),
            (CloudflareChallengeError(), "cloudflare"),
            (NodeSeekError(), "logged_in"),
        ):
            app = self.make_app()
            self.client.reset_mock()
            self.client.fetch_unread_counts.side_effect = error
            with self.subTest(state=state), patch("nodeseek_cli.tui.threading.Thread") as thread:
                app.poll_unread_async()
                app.poll_unread_async()
                thread.assert_called_once()
                thread.call_args.kwargs["target"]()
                self.assertFalse(app._unread_poll_inflight)
                self.assertEqual(app.login_status.state, state)
                app.poll_unread_async()
                self.assertEqual(thread.call_count, 2 if state == "logged_in" else 1)

    def test_poll_refreshes_an_open_inbox_without_fetching_counts_twice(self) -> None:
        app = self.make_app()
        app.view = "notifications"
        self.client.fetch_unread_counts.return_value = UnreadCounts(at_me=1, total=1)
        with (
            patch("nodeseek_cli.tui.threading.Thread") as thread,
            patch.object(app, "_run_async", side_effect=lambda _, task: task()),
        ):
            app.poll_unread_async()
            thread.call_args.kwargs["target"]()
        self.client.fetch_unread_counts.assert_called_once()
        self.client.fetch_at_me_notifications.assert_called_once()
        self.assertEqual(app.unread_counts.total, 1)

    def test_stale_login_and_private_message_cannot_restore_a_previous_session(self) -> None:
        app = self.make_app()
        with patch.object(app, "_run_async") as schedule:
            app.check_login_async()
            login = schedule.call_args.args[1]
            app.open_message_thread_async(2)
            thread = schedule.call_args.args[1]
        self.client.fetch_message_thread.return_value = MessageThread(peer_id=2, peer_name="old")
        with patch("nodeseek_cli.tui.save_config"):
            app._handle_slash_command("/logout")
        login()
        thread()
        self.assertFalse(app.login_status.logged_in)
        self.assertIsNone(app.current_thread)
        self.assertEqual(app.view, "list")

    def test_late_post_response_does_not_overwrite_the_new_selection(self) -> None:
        app = self.make_app()

        def finish_second_first(post_id: int, **kwargs) -> PostDetail:
            if post_id == 1:
                app.open_post_async(2)
            return PostDetail(post_id, 1, "title", "OP", "daily", f"/post-{post_id}-1")

        self.client.fetch_post.side_effect = finish_second_first
        with patch.object(app, "_run_async", side_effect=lambda _, task: task()):
            app.open_post_async(1)
        self.assertEqual(app.current_post.post_id, 2)
