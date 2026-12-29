"""Exercise updates with isolated files and local source archives."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodeseek_cli import __version__
from nodeseek_cli.config import Config
from nodeseek_cli.updater import (
    UpdateError,
    UpdateInfo,
    check_for_updates,
    perform_update,
)


def make_archive(commit: str = "a" * 40, version: str = "1.0") -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", pax_headers={"comment": commit}) as archive:
        for name, content in (
            ("nodeseek_cli/cli.py", b"# new\n"),
            ("nodeseek_cli/__init__.py", f'__version__ = "{version}"\n'.encode()),
            ("README.md", b"new docs"),
        ):
            member = tarfile.TarInfo("src/" + name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return data.getvalue()


class TestUpdates(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.install = Path(temp.name)
        self.entry = self.install / "nodeseek_cli" / "cli.py"
        self.entry.parent.mkdir()
        self.entry.write_bytes(b"# old\n")
        (self.install / "README.md").write_bytes(b"old docs")
        self.info = UpdateInfo(
            current_version=__version__, latest_version="1.0", latest_commit="a" * 40,
            install_method="tarball", has_update=True,
        )

    def install_archive(self, data: bytes) -> None:
        with (
            patch("nodeseek_cli.updater.check_for_updates", return_value=self.info),
            patch("nodeseek_cli.updater._http_get_bytes", return_value=data) as download,
            patch("nodeseek_cli.updater._save_update_cache"),
            patch("nodeseek_cli.updater.append_cli_log"),
        ):
            changed, _, info = perform_update(cfg=Config(), install_dir=self.install)
            self.assertTrue(changed)
            self.assertEqual(info.current_version, "1.0")
            self.assertTrue(download.call_args.args[0].endswith(f"/archive/{'a' * 40}.tar.gz"))

    def test_successful_update_installs_checked_commit(self) -> None:
        self.install_archive(make_archive())
        self.assertEqual(self.entry.read_bytes(), b"# new\n")
        meta = json.loads((self.install / ".install_meta.json").read_text())
        self.assertEqual(meta["commit"], "a" * 40)

    def test_corrupt_and_mismatched_archives_leave_install_untouched(self) -> None:
        for data in (b"bad archive", make_archive("b" * 40), make_archive(version="0.1")):
            with self.assertRaises(UpdateError):
                self.install_archive(data)
            self.assertEqual(self.entry.read_bytes(), b"# old\n")
            self.assertFalse((self.install / ".install_meta.json").exists())

    def test_failed_replacement_restores_previous_files(self) -> None:
        rename = Path.rename

        def fail_docs(path: Path, dest: Path) -> Path:
            if path.parent.name == "src" and path.name == "README.md":
                raise OSError("simulated failure")
            return rename(path, dest)

        with patch.object(Path, "rename", fail_docs), self.assertRaisesRegex(UpdateError, "已恢复"):
            self.install_archive(make_archive())
        self.assertEqual(self.entry.read_bytes(), b"# old\n")
        self.assertEqual((self.install / "README.md").read_bytes(), b"old docs")

    def test_installed_package_does_not_modify_shared_directories(self) -> None:
        (self.install / "nodeseek_cli-1.0.dist-info").mkdir()
        with patch("nodeseek_cli.updater._http_get_bytes") as fetch, self.assertRaisesRegex(UpdateError, "包管理器"):
            perform_update(cfg=Config(), install_dir=self.install, force=True)
        fetch.assert_not_called()
        self.assertEqual(self.entry.read_bytes(), b"# old\n")

    def test_remote_commit_already_in_local_history_is_not_an_update(self) -> None:
        api = json.dumps({"sha": "a" * 40}).encode()
        version = f'__version__ = "{__version__}"'.encode()
        for status, expected in ((0, False), (1, True), (128, True)):
            with (
                self.subTest(status=status),
                patch("nodeseek_cli.updater._detect_local_install", return_value=("git", "b" * 40, "test/repo", "master")),
                patch("nodeseek_cli.updater._http_get_bytes", side_effect=[api, version]),
                patch("nodeseek_cli.updater._run_git") as git,
                patch("nodeseek_cli.updater._save_update_cache"),
            ):
                git.return_value.returncode = status
                info = check_for_updates(cfg=Config(), install_dir=self.install)
                self.assertEqual(info.has_update, expected)
                git.assert_called_once_with(self.install, ["merge-base", "--is-ancestor", "a" * 40, "HEAD"])

    def test_cache_is_scoped_to_install_branch_and_valid_time(self) -> None:
        cache = self.install / "updates.json"
        cache.write_text('{"checked_ts":"oops"}')
        with (
            patch("nodeseek_cli.updater._http_get_bytes", side_effect=[
                b"{}", f'__version__ = "{__version__}"'.encode(),
                b"{}", b'__version__ = "99.0"',
            ]) as fetch,
            patch("nodeseek_cli.updater._detect_local_install", return_value=("tarball", "", "test/repo", "master")) as detect,
        ):
            def check() -> UpdateInfo:
                return check_for_updates(cfg=Config(), install_dir=self.install, cache_path=cache, use_cache=True)

            self.assertFalse(check().from_cache)
            self.assertTrue(check().from_cache)
            self.assertEqual(fetch.call_count, 2)
            detect.return_value = ("tarball", "", "test/repo", "next")
            self.assertTrue(check().has_update)
            self.assertEqual(fetch.call_count, 4)
