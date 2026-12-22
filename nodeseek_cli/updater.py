"""Version update checker and self-updater for nodeseek-cli (pure stdlib)."""

from __future__ import annotations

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
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nodeseek_cli import __version__
from nodeseek_cli.config import Config, append_cli_log, get_cache_dir, load_config

DEFAULT_REPO = "realwuxiong/nodeseek-cli"
DEFAULT_BRANCH = "master"
UPDATE_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours for background TUI check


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
    install_method: str = "unknown"  # "git" | "tarball" | "unknown"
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


def _build_opener(cfg: Config | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    proxy = cfg.effective_proxy() if cfg is not None else ""
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def _http_get_bytes(url: str, *, cfg: Config | None = None, timeout: int = 12, accept: str = "*/*") -> bytes:
    opener = _build_opener(cfg)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"nodeseek-cli/{__version__}",
            "Accept": accept,
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"请求失败（HTTP {exc.code}）: {url}") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"网络连接失败: {exc.reason}") from exc
    except TimeoutError as exc:
        raise UpdateError("检查更新超时，请检查网络或代理设置。") from exc


def _run_git(install_dir: Path, args: list[str], *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(install_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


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
        except (OSError, json.JSONDecodeError):
            pass

    return "tarball", "", repo, branch


def _load_update_cache(cache_path: Path | None = None) -> dict[str, Any] | None:
    p = cache_path or get_update_cache_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_update_cache(info: UpdateInfo, cache_path: Path | None = None) -> None:
    p = cache_path or get_update_cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "checked_ts": time.time(),
            "info": asdict(info),
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
            ts = float(cached.get("checked_ts") or 0.0)
            raw_info = cached.get("info")
            if (
                time.time() - ts < cache_ttl
                and isinstance(raw_info, dict)
                and raw_info.get("current_version") == __version__
                and raw_info.get("current_commit") == local_commit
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
            latest_commit = str(data.get("sha") or "").strip()
            commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
            raw_msg = str(commit_obj.get("message") or "").strip()
            latest_msg = raw_msg.splitlines()[0].strip() if raw_msg else ""
            committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
            latest_date = str(committer.get("date") or "").strip()
    except Exception as exc:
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

    has_update = False
    if is_newer_version(latest_ver, __version__):
        has_update = True
    elif latest_commit and local_commit and latest_commit != local_commit:
        has_update = True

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
        tar_url = f"https://github.com/{info.repo}/archive/refs/heads/{info.branch}.tar.gz"
        raw_tar = _http_get_bytes(tar_url, cfg=cfg, timeout=timeout)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tar_file = tmp_path / "src.tar.gz"
            tar_file.write_bytes(raw_tar)
            with tarfile.open(tar_file, "r:gz") as tf:
                try:
                    tf.extractall(tmp_path, filter="data")
                except TypeError:
                    tf.extractall(tmp_path)
            dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
            if not dirs or not (dirs[0] / "nodeseek_cli").is_dir():
                raise UpdateError("下载的更新包结构异常，未找到 nodeseek_cli 目录。")
            src_root = dirs[0]
            pkg_dst = inst_dir / "nodeseek_cli"
            pkg_tmp = inst_dir / ".nodeseek_cli_new"
            if pkg_tmp.exists():
                shutil.rmtree(pkg_tmp)
            shutil.copytree(src_root / "nodeseek_cli", pkg_tmp)
            if pkg_dst.exists():
                shutil.rmtree(pkg_dst)
            pkg_tmp.rename(pkg_dst)

            for extra in ("README.md", "pyproject.toml", "install.sh", ".gitignore"):
                if (src_root / extra).exists():
                    shutil.copy2(src_root / extra, inst_dir / extra)
            if (src_root / "tests").is_dir():
                tests_dst = inst_dir / "tests"
                if tests_dst.exists():
                    shutil.rmtree(tests_dst)
                shutil.copytree(src_root / "tests", tests_dst)

            meta = {
                "repo": info.repo,
                "branch": info.branch,
                "commit": info.latest_commit,
                "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "method": "tarball",
            }
            (inst_dir / ".install_meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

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
