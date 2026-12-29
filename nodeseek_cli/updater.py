"""Version update checker and self-updater for nodeseek-cli (pure stdlib)."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nodeseek_cli import __version__
from nodeseek_cli.config import (
    Config,
    append_cli_log,
    get_cache_dir,
    load_config,
    write_private_file,
)
from nodeseek_cli.transport import build_opener, read_bounded

DEFAULT_REPO = "realwuxiong/nodeseek-cli"
DEFAULT_BRANCH = "master"
UPDATE_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours for background TUI check
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
COMMIT_PATTERN = re.compile(r"[a-f0-9]{40}")


class UpdateError(Exception):
    """Raised when checking or applying an update fails."""


@dataclass
class UpdateInfo:
    current_version: str
    latest_version: str = ""
    current_commit: str = ""
    latest_commit: str = ""
    latest_commit_message: str = ""
    latest_commit_date: str = ""
    has_update: bool = False
    install_dir: str = ""
    install_method: str = "unknown"  # "git" | "tarball" | "package" | "unknown"
    repo: str = DEFAULT_REPO
    branch: str = DEFAULT_BRANCH
    checked_at: str = ""
    from_cache: bool = False
    message: str = ""

    def current_label(self) -> str:
        c = f" ({self.current_commit[:7]})" if self.current_commit else ""
        return f"v{self.current_version}{c}"

    def latest_label(self) -> str:
        ver = self.latest_version or self.current_version
        c = f" ({self.latest_commit[:7]})" if self.latest_commit else ""
        return f"v{ver}{c}"

    def upgrade_hint(self, *, tui: bool = False) -> str:
        if self.install_method == "package":
            return "请使用原包管理器升级"
        return "输入 /update now 一键更新" if tui else "运行 nodeseek update 一键更新"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["current_label"] = self.current_label()
        d["latest_label"] = self.latest_label()
        return d


def get_update_cache_path() -> Path:
    return get_cache_dir() / "update_check.json"


def get_install_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def parse_version_tuple(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(x) for x in nums) if nums else (0,)


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
    if not remote_ver:
        return False
    r = parse_version_tuple(remote_ver)
    l = parse_version_tuple(local_ver)
    max_len = max(len(r), len(l))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l + (0,) * (max_len - len(l))
    return r_pad > l_pad


def extract_version_from_init(source_text: str) -> str:
    m = re.search(r"""__version__\s*=\s*["']([^"']+)["']""", source_text)
    return m.group(1).strip() if m else ""


def _http_get_bytes(url: str, *, cfg: Config | None = None, timeout: int = 12, accept: str = "*/*") -> bytes:
    opener = build_opener(cfg.effective_proxy() if cfg else "", redirects="public")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "NodeSeek-Updater",
            "Accept": accept,
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = read_bounded(resp, MAX_DOWNLOAD_BYTES)
            if len(data) > MAX_DOWNLOAD_BYTES:
                raise UpdateError("更新响应过大，已停止下载。")
            return data
    except urllib.error.HTTPError as exc:
        exc.close()
        raise UpdateError(f"请求失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"网络连接失败: {exc.reason}") from exc
    except TimeoutError as exc:
        raise UpdateError("检查更新超时，请检查网络或代理设置。") from exc
    except (OSError, ValueError, http.client.HTTPException):
        raise UpdateError("更新地址无效或连接中断。") from None


def _run_git(install_dir: Path, args: list[str], *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(install_dir), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("Git 操作超时，请检查网络或代理设置。") from exc
    except OSError as exc:
        raise UpdateError("无法运行 Git，请检查安装环境。") from exc


def _detect_local_install(install_dir: Path) -> tuple[str, str, str, str]:
    """Return (method, commit_sha, repo, branch)."""
    repo = os.environ.get("NODESEEK_REPO", "").strip() or DEFAULT_REPO
    branch = os.environ.get("NODESEEK_BRANCH", "").strip() or DEFAULT_BRANCH

    if (install_dir / ".git").exists() and shutil.which("git"):
        rev = _run_git(install_dir, ["rev-parse", "HEAD"])
        commit = rev.stdout.strip() if rev.returncode == 0 else ""
        br = _run_git(install_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
        if br.returncode == 0 and br.stdout.strip() and br.stdout.strip() != "HEAD":
            branch = br.stdout.strip()
        rem = _run_git(install_dir, ["config", "--get", "remote.origin.url"])
        if rem.returncode == 0 and rem.stdout.strip():
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", rem.stdout.strip())
            if m:
                repo = m.group(1)
        return "git", commit, repo, branch

    if install_dir.name in ("site-packages", "dist-packages") or any(install_dir.glob("nodeseek_cli-*.dist-info")):
        return "package", "", repo, branch

    meta_path = install_dir / ".install_meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                return (
                    str(meta.get("method") or "tarball"),
                    str(meta.get("commit") or ""),
                    str(meta.get("repo") or repo),
                    str(meta.get("branch") or branch),
                )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    return "tarball", "", repo, branch


def _load_update_cache(cache_path: Path | None = None) -> dict[str, Any] | None:
    p = cache_path or get_update_cache_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _save_update_cache(info: UpdateInfo, cache_path: Path | None = None) -> None:
    p = cache_path or get_update_cache_path()
    try:
        payload = {
            "checked_ts": time.time(),
            "info": asdict(info),
        }
        write_private_file(p, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError:
        pass


def check_for_updates(
    *,
    cfg: Config | None = None,
    use_cache: bool = False,
    cache_ttl: int = UPDATE_CACHE_TTL_SECONDS,
    timeout: int = 10,
    install_dir: Path | None = None,
    cache_path: Path | None = None,
) -> UpdateInfo:
    """Check GitHub for newer version / commit of nodeseek-cli."""
    if cfg is None:
        cfg = load_config()
    inst_dir = install_dir or get_install_dir()
    method, local_commit, repo, branch = _detect_local_install(inst_dir)

    if use_cache:
        cached = _load_update_cache(cache_path)
        if cached:
            ts = cached.get("checked_ts")
            raw_info = cached.get("info")
            if (
                isinstance(ts, (int, float))
                and 0 <= time.time() - ts < cache_ttl
                and isinstance(raw_info, dict)
                and raw_info.get("current_version") == __version__
                and raw_info.get("current_commit") == local_commit
                and raw_info.get("repo") == repo
                and raw_info.get("branch") == branch
                and raw_info.get("install_dir") == str(inst_dir)
            ):
                try:
                    info = UpdateInfo(**{k: v for k, v in raw_info.items() if k in UpdateInfo.__dataclass_fields__})
                    info.from_cache = True
                    return info
                except TypeError:
                    pass

    latest_commit = ""
    latest_msg = ""
    latest_date = ""
    api_err: Exception | None = None

    # Resolve the moving branch without reusing a cached HTTP response.
    freshness = f"_={time.time_ns()}"
    api_base = f"https://api.github.com/repos/{repo}"
    api_url = f"{api_base}/commits/{branch}?{freshness}"
    try:
        raw_api = _http_get_bytes(
            api_url,
            cfg=cfg,
            timeout=timeout,
            accept="application/vnd.github+json",
        )
        data = json.loads(raw_api.decode("utf-8", errors="replace"))
        if isinstance(data, dict):
            sha = str(data.get("sha") or "").strip().lower()
            if not COMMIT_PATTERN.fullmatch(sha):
                raise UpdateError("GitHub 返回的提交号无效。")
            latest_commit = sha
            commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
            raw_msg = str(commit_obj.get("message") or "").strip()
            latest_msg = raw_msg.splitlines()[0].strip() if raw_msg else ""
            committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
            latest_date = str(committer.get("date") or "").strip()
    except (UpdateError, json.JSONDecodeError) as exc:
        api_err = exc

    # Branch URLs may be cached independently of the commit API.
    version_ref = latest_commit or branch
    raw_init_url = f"https://raw.githubusercontent.com/{repo}/{version_ref}/nodeseek_cli/__init__.py"
    if not latest_commit:
        raw_init_url += f"?{freshness}"
    try:
        raw_init = _http_get_bytes(raw_init_url, cfg=cfg, timeout=timeout, accept="text/plain")
    except UpdateError as exc:
        if not latest_commit:
            raise UpdateError(f"无法连接 GitHub 检查更新：{api_err or exc}") from exc
        contents_ref = urllib.parse.urlencode({"ref": latest_commit})
        contents_url = f"{api_base}/contents/nodeseek_cli/__init__.py?{contents_ref}"
        try:
            raw_init = _http_get_bytes(
                contents_url, cfg=cfg, timeout=timeout, accept="application/vnd.github.raw+json"
            )
        except UpdateError as contents_err:
            raise UpdateError(f"无法读取远端提交 {latest_commit[:7]} 的版本号：{contents_err}") from contents_err

    latest_ver = extract_version_from_init(raw_init.decode("utf-8", errors="replace"))
    if not latest_ver:
        raise UpdateError("无法从远端 nodeseek_cli/__init__.py 读取版本号。")

    has_update = is_newer_version(latest_ver, __version__)
    if latest_commit and local_commit and latest_commit != local_commit:
        # A checkout can already contain the remote commit plus local work.
        # An unknown object in a shallow clone still warrants an update check.
        has_update = method != "git" or _run_git(
            inst_dir, ["merge-base", "--is-ancestor", latest_commit, "HEAD"]
        ).returncode != 0

    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    if has_update:
        msg = f"发现新版本 {latest_ver}"
        if latest_commit:
            msg += f" ({latest_commit[:7]})"
        if latest_msg:
            msg += f"：{latest_msg}"
    else:
        msg = "当前已是最新版本"

    info = UpdateInfo(
        current_version=__version__,
        latest_version=latest_ver,
        current_commit=local_commit,
        latest_commit=latest_commit,
        latest_commit_message=latest_msg,
        latest_commit_date=latest_date,
        has_update=has_update,
        install_dir=str(inst_dir),
        install_method=method,
        repo=repo,
        branch=branch,
        checked_at=now_iso,
        from_cache=False,
        message=msg,
    )
    _save_update_cache(info, cache_path)
    return info


def _unpack_source(raw: bytes, target: Path, info: UpdateInfo) -> Path:
    """Validate the downloaded source before replacing any installed files."""
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            commit = archive.pax_headers.get("comment", "").strip().lower()
            if COMMIT_PATTERN.fullmatch(commit):
                if info.latest_commit and info.latest_commit != commit:
                    raise UpdateError("源码包与检查时的提交号不一致，请重新检查更新。")
                info.latest_commit = commit
            size = 0
            for index, member in enumerate(archive):
                path = Path(member.name)
                if path.anchor or ".." in path.parts or not (member.isfile() or member.isdir()):
                    raise UpdateError("更新包包含不支持的路径或链接。")
                size += member.size
                if index >= 4096 or size > 64 * 1024 * 1024:
                    raise UpdateError("更新包解压后过大。")
            if hasattr(tarfile, "data_filter"):
                archive.extractall(target, filter="data")
            else:  # Older Python 3.10 builds only have the checks above.
                archive.extractall(target)
        roots = list(target.iterdir())
        if len(roots) != 1 or not (roots[0] / "nodeseek_cli" / "cli.py").is_file():
            raise UpdateError("源码包中缺少 nodeseek_cli/cli.py。")
        init = (roots[0] / "nodeseek_cli" / "__init__.py").read_text(encoding="utf-8")
        if extract_version_from_init(init) != info.latest_version:
            raise UpdateError("源码包版本与检查结果不一致，请重新检查更新。")
        return roots[0]
    except (OSError, UnicodeError, tarfile.TarError, EOFError, zlib.error) as exc:
        raise UpdateError("无法读取或解压更新包。") from exc


def perform_update(
    *,
    cfg: Config | None = None,
    force: bool = False,
    timeout: int = 30,
    install_dir: Path | None = None,
) -> tuple[bool, str, UpdateInfo]:
    """Replace the installed code with the remote branch or tarball."""
    inst_dir = install_dir or get_install_dir()

    method, local_commit, repo, branch = _detect_local_install(inst_dir)
    if method == "package":
        raise UpdateError("请使用安装此软件的包管理器升级 nodeseek-cli。")
    if method == "git":
        info = UpdateInfo(
            current_version=__version__, current_commit=local_commit, install_dir=str(inst_dir),
            install_method=method, repo=repo, branch=branch,
        )
        before_label = info.current_label()
        # Try configured remote first, then fall back to public HTTPS
        fetch_res = _run_git(inst_dir, ["fetch", "origin", branch], timeout=timeout)
        if fetch_res.returncode != 0:
            https_url = f"https://github.com/{repo}.git"
            fetch_res = _run_git(inst_dir, ["fetch", https_url, branch], timeout=timeout)
            if fetch_res.returncode != 0:
                raise UpdateError(f"拉取远端代码失败: {fetch_res.stderr.strip() or fetch_res.stdout.strip()}")

        target = _run_git(inst_dir, ["log", "-1", "--format=%H%n%cI%n%s", "FETCH_HEAD"])
        if target.returncode != 0:
            raise UpdateError(f"读取远端提交失败: {target.stderr.strip()}")
        info.latest_commit, info.latest_commit_date, subject = target.stdout.split("\n", 2)
        info.latest_commit_message = subject.strip()
        info.checked_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        if info.latest_commit == local_commit and not force:
            status = _run_git(inst_dir, ["status", "--porcelain", "--untracked-files=no"])
            if status.returncode == 0 and not status.stdout.strip():
                info.latest_version = info.current_version
                info.message = "当前已是最新版本"
                return False, f"当前已是最新版本 {info.current_label()}，无需更新。", info

        upd_res = _run_git(inst_dir, ["reset", "--hard", info.latest_commit], timeout=timeout)
        if upd_res.returncode != 0:
            raise UpdateError(f"覆盖更新失败: {upd_res.stderr.strip() or upd_res.stdout.strip()}")
    else:
        if cfg is None:
            cfg = load_config()
        info = check_for_updates(cfg=cfg, use_cache=False, timeout=min(15, timeout), install_dir=inst_dir)
        if not info.has_update and not force:
            return False, f"当前已是最新版本 {info.current_label()}，无需更新。", info
        before_label = info.current_label()
        # Tarball update (no git required)
        ref = info.latest_commit or f"refs/heads/{info.branch}"
        tar_url = f"https://github.com/{info.repo}/archive/{ref}.tar.gz"
        raw_tar = _http_get_bytes(tar_url, cfg=cfg, timeout=timeout)
        with tempfile.TemporaryDirectory(dir=inst_dir) as tmp:
            tmp_path = Path(tmp)
            src_root = _unpack_source(raw_tar, tmp_path, info)
            meta = {
                "repo": info.repo,
                "branch": info.branch,
                "commit": info.latest_commit,
                "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "method": "tarball",
            }
            (src_root / ".install_meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            # Stage on the same filesystem. Renames avoid copying the unpacked
            # tree again and keep the previous files available for rollback.
            backup = Path(tempfile.mkdtemp(dir=tmp))
            changes: list[Path] = []
            try:
                for name in (
                    "nodeseek_cli", "tests", "README.md", "pyproject.toml",
                    "install.sh", ".gitignore", ".install_meta.json",
                ):
                    src, dst = src_root / name, inst_dir / name
                    if not src.exists():
                        continue
                    if dst.exists() or dst.is_symlink():
                        dst.rename(backup / name)
                    changes.append(dst)
                    src.rename(dst)
            except OSError as exc:
                for dst in reversed(changes):
                    if dst.exists():
                        dst.rename(src_root / dst.name)
                    old = backup / dst.name
                    if old.exists() or old.is_symlink():
                        old.rename(dst)
                raise UpdateError("无法替换安装文件，已恢复原文件。") from exc

    # Re-read updated local version & commit
    new_ver = extract_version_from_init((inst_dir / "nodeseek_cli" / "__init__.py").read_text(encoding="utf-8"))
    _, new_commit, _, _ = _detect_local_install(inst_dir)
    info.current_version = new_ver or info.latest_version or __version__
    info.current_commit = new_commit or info.latest_commit
    if method == "git":
        info.latest_version = info.current_version
    info.has_update = False
    info.message = f"已更新至 {info.current_label()}"
    _save_update_cache(info)

    summary = f"更新成功：{before_label} -> {info.current_label()}"
    append_cli_log("update", "success", summary)
    return True, summary, info
