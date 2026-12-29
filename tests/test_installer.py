"""Run the installer with local fixtures and no external downloads."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from nodeseek_cli import __version__

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("bash") and shutil.which("tar"), "requires Bash and tar")
class TestInstaller(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.install = self.home / "install"
        self.bin = self.home / "bin"
        self.bin.mkdir()
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        for name, script in {
            "git": 'echo clone >> "$HOME/attempts"\nexit 1',
            "curl": (
                'echo "$*" >> "$HOME/attempts"\n'
                'while [ "$#" -gt 1 ] && [ "$1" != "-o" ]; do shift; done\n'
                'cp "$HOME/fixture.tar.gz" "$2"'
            ),
        }.items():
            path = tools / name
            path.write_text(f"#!/bin/sh\nset -eu\n{script}\n")
            path.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}

    def run_install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), "--dir", str(self.install), "--bin-dir", str(self.bin), "--no-pillow"],
            env=self.env, cwd=self.home, capture_output=True, text=True, timeout=20, check=False,
        )

    def test_clone_failure_installs_exact_archive_and_preserves_other_ns(self) -> None:
        with tarfile.open(self.home / "fixture.tar.gz", "w:gz", pax_headers={"comment": "a" * 40}) as archive:
            for path in (ROOT / "nodeseek_cli").glob("*.py"):
                archive.add(path, arcname=f"fixture/nodeseek_cli/{path.name}")
        (self.bin / "ns").write_text("another program\n")
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.bin / "ns").read_text(), "another program\n")
        meta = json.loads((self.install / ".install_meta.json").read_text())
        self.assertEqual(meta["method"], "tarball")
        self.assertEqual(meta["commit"], "a" * 40)
        version = subprocess.check_output([self.bin / "nscli", "--version"], env=self.env, cwd=self.home, text=True)
        self.assertIn(__version__, version)
        attempts = (self.home / "attempts").read_text().splitlines()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], "clone")
        self.assertIn("-A NodeSeek-Updater ", attempts[1])
        runtime = self.install / ".deps"
        runtime.mkdir()
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(runtime.is_dir())
        self.assertEqual((self.home / "attempts").read_text().splitlines().count("clone"), 1)

    def test_failed_download_does_not_publish_launchers(self) -> None:
        result = self.run_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("安装完成", result.stdout)
        self.assertEqual(list(self.bin.iterdir()), [])

    def test_refuses_unrelated_nonempty_install_dir(self) -> None:
        self.install.mkdir()
        keep = self.install / "important.txt"
        keep.write_text("preserve")
        self.assertNotEqual(self.run_install().returncode, 0)
        self.assertEqual(keep.read_text(), "preserve")
        self.assertFalse((self.home / "attempts").exists())
