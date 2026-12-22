"""Configuration, credential storage, cache, and cURL import helpers."""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_RSS_URL = "https://rss.nodeseek.com/"
DEFAULT_BASE_URL = "https://www.nodeseek.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_TOTAL_LOG_BYTES = 20 * 1024 * 1024  # Hard cap (20 MiB) across all CLI logs


def get_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base) / "nodeseek-cli"
    return Path.home() / ".config" / "nodeseek-cli"


def get_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "nodeseek-cli"
    return Path.home() / ".cache" / "nodeseek-cli"


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


def get_history_path() -> Path:
    return get_config_dir() / "checkin_history.json"


def get_log_path() -> Path:
    return get_config_dir() / "nodeseek.log"


def get_list_cache_path() -> Path:
    return get_cache_dir() / "last_list.json"


@dataclass
class Config:
    cookie: str = ""
    user_agent: str = DEFAULT_USER_AGENT
    proxy: str = ""
    random_checkin: bool = True
    rss_url: str = DEFAULT_RSS_URL
    base_url: str = DEFAULT_BASE_URL
    theme: str = "auto"  # "auto" | "light" | "dark"
    sort_by: str = ""  # "" (auto from cookie) | "postTime" | "replyTime"
    auto_checkin_time: str = "00:00"  # Daily start time in Asia/Shanghai (HH:MM)
    auto_checkin_delay: int = 30  # Random delay window in minutes (0..1440)
    auto_checkin_mode: str = ""  # "" (follow random_checkin) | "random" | "fixed"
    notify_bell: bool = True  # Ring terminal bell (\a) when new notifications arrive
    notify_interval: int = 60  # Background unread poll interval in seconds (0 disables)
    image_protocol: str = "auto"  # "auto" | "kitty" | "iterm2" | "sixel" | "off"

    def effective_cookie(self) -> str:
        return os.environ.get("NODESEEK_COOKIE", "").strip() or self.cookie.strip()

    def effective_user_agent(self) -> str:
        return (
            os.environ.get("NODESEEK_UA", "").strip()
            or os.environ.get("NODESEEK_USER_AGENT", "").strip()
            or self.user_agent.strip()
            or DEFAULT_USER_AGENT
        )

    def effective_proxy(self) -> str:
        return os.environ.get("NODESEEK_PROXY", "").strip() or self.proxy.strip()

    def effective_theme(self) -> str:
        val = (os.environ.get("NODESEEK_THEME", "").strip() or self.theme or "auto").lower()
        return val if val in ("auto", "light", "dark") else "auto"

    def effective_sort_by(self) -> str:
        env_val = os.environ.get("NODESEEK_SORT", "").strip()
        for candidate in (env_val, self.sort_by, parse_cookie_map(self.effective_cookie()).get("sortBy", "")):
            if candidate in ("postTime", "replyTime"):
                return candidate
        return "replyTime"

    def effective_notify_bell(self) -> bool:
        env_val = os.environ.get("NODESEEK_NOTIFY_BELL", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return False
        if env_val in ("1", "true", "yes", "on"):
            return True
        return bool(self.notify_bell)

    def effective_notify_interval(self) -> int:
        env_val = os.environ.get("NODESEEK_NOTIFY_INTERVAL", "").strip()
        val = self.notify_interval
        if env_val:
            try:
                val = int(env_val)
            except ValueError:
                pass
        if val <= 0:
            return 0
        return max(15, min(3600, int(val)))

    def effective_image_protocol(self) -> str:
        val = (
            os.environ.get("NODESEEK_IMAGE_PROTOCOL", "").strip()
            or self.image_protocol
            or "auto"
        ).lower()
        return val if val in ("auto", "kitty", "iterm2", "sixel", "off") else "auto"


def load_config(path: Path | None = None) -> Config:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return Config()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Config()
    if not isinstance(data, dict):
        return Config()
    raw_theme = str(data.get("theme", "auto") or "auto").lower()
    raw_sort = str(data.get("sort_by", "") or "")
    raw_auto_time = str(data.get("auto_checkin_time", "00:00") or "00:00").strip()
    try:
        raw_auto_delay = int(data.get("auto_checkin_delay", 30))
    except (TypeError, ValueError):
        raw_auto_delay = 30
    raw_auto_delay = max(0, min(1440, raw_auto_delay))
    raw_auto_mode = str(data.get("auto_checkin_mode", "") or "").lower().strip()
    raw_notify_bell = bool(data.get("notify_bell", True))
    raw_img_proto = str(data.get("image_protocol", "auto") or "auto").lower().strip()
    try:
        raw_notify_interval = int(data.get("notify_interval", 60))
    except (TypeError, ValueError):
        raw_notify_interval = 60
    if raw_notify_interval > 0:
        raw_notify_interval = max(15, min(3600, raw_notify_interval))
    else:
        raw_notify_interval = 0
    return Config(
        cookie=str(data.get("cookie", "") or ""),
        user_agent=str(data.get("user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT),
        proxy=str(data.get("proxy", "") or ""),
        random_checkin=bool(data.get("random_checkin", True)),
        rss_url=str(data.get("rss_url", DEFAULT_RSS_URL) or DEFAULT_RSS_URL),
        base_url=str(data.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/"),
        theme=raw_theme if raw_theme in ("auto", "light", "dark") else "auto",
        sort_by=raw_sort if raw_sort in ("postTime", "replyTime") else "",
        auto_checkin_time=raw_auto_time or "00:00",
        auto_checkin_delay=raw_auto_delay,
        auto_checkin_mode=raw_auto_mode if raw_auto_mode in ("", "random", "fixed") else "",
        notify_bell=raw_notify_bell,
        notify_interval=raw_notify_interval,
        image_protocol=raw_img_proto if raw_img_proto in ("auto", "kitty", "iterm2", "sixel", "off") else "auto",
    )


def save_config(cfg: Config, path: Path | None = None) -> Path:
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n"
    cfg_path.write_text(content, encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def clear_config(path: Path | None = None) -> bool:
    cfg_path = path or get_config_path()
    if cfg_path.exists():
        cfg_path.unlink()
        return True
    return False


def parse_cookie_map(cookie_str: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, val = part.split("=", 1)
        result[key.strip()] = val.strip()
    return result


def mask_cookie(cookie_str: str) -> str:
    if not cookie_str.strip():
        return "(未设置)"
    pairs = []
    for key, val in parse_cookie_map(cookie_str).items():
        if len(val) <= 8:
            masked = val[:2] + "***"
        else:
            masked = f"{val[:4]}...{val[-4:]}"
        pairs.append(f"{key}={masked}")
    if not pairs:
        return "(格式异常)"
    return "; ".join(pairs)


def extract_headers_from_curl(curl_text: str) -> tuple[str, str]:
    """Extract (cookie, user_agent) from a browser 'Copy as cURL' command."""
    # Join shell line continuations
    normalized = re.sub(r"\\\r?\n", " ", curl_text).strip()
    if not normalized:
        return "", ""

    try:
        tokens = shlex.split(normalized)
    except ValueError:
        tokens = []

    cookie = ""
    user_agent = ""

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            header = tokens[i + 1]
            if ":" in header:
                name, value = header.split(":", 1)
                low = name.strip().lower()
                val = value.strip()
                if low == "cookie" and val:
                    cookie = val
                elif low == "user-agent" and val:
                    user_agent = val
            i += 2
            continue
        if tok in ("-b", "--cookie") and i + 1 < len(tokens):
            val = tokens[i + 1].strip()
            if val:
                cookie = val
            i += 2
            continue
        if tok in ("-A", "--user-agent") and i + 1 < len(tokens):
            val = tokens[i + 1].strip()
            if val:
                user_agent = val
            i += 2
            continue
        i += 1

    # Fallback regex for PowerShell / Windows cmd curl copies if shlex missed headers
    if not cookie:
        m = re.search(r"""(?:cookie|-b)\s*[:= ]\s*["']?([^"'\r\n]+)["']?""", normalized, re.I)
        if m and "=" in m.group(1):
            cookie = m.group(1).strip()
    if not user_agent:
        m = re.search(r"""user-agent\s*:\s*([^"'\r\n]+)""", normalized, re.I)
        if m:
            user_agent = m.group(1).strip()

    return cookie, user_agent


def append_checkin_history(record: dict[str, Any], path: Path | None = None) -> None:
    hist_path = path or get_history_path()
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    history = load_checkin_history(hist_path)
    entry = {
        "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        **record,
    }
    history.insert(0, entry)
    history = history[:50]
    hist_path.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(hist_path, 0o600)
    except OSError:
        pass
    enforce_total_log_limit(
        log_path=hist_path.parent / "nodeseek.log" if path is not None else None,
        history_path=hist_path,
    )


def _iter_cli_log_files(
    *,
    log_path: Path | None = None,
    history_path: Path | None = None,
) -> list[Path]:
    """Collect all CLI log & history files to enforce the global 20 MiB cap."""
    primary_log = log_path or get_log_path()
    hist_file = history_path or get_history_path()
    seen: set[Path] = set()
    files: list[Path] = []
    for p in (primary_log, hist_file):
        rp = p.resolve() if p.exists() else p
        if rp not in seen:
            seen.add(rp)
            files.append(p)
    # Include any extra *.log files in config/cache directories (only when using default paths)
    if log_path is None and history_path is None:
        for base_dir in (get_config_dir(), get_cache_dir()):
            if base_dir.exists():
                for p in sorted(base_dir.glob("*.log")):
                    rp = p.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        files.append(p)
    return files


def get_total_log_bytes(
    *,
    log_path: Path | None = None,
    history_path: Path | None = None,
) -> int:
    total = 0
    for p in _iter_cli_log_files(log_path=log_path, history_path=history_path):
        try:
            if p.exists():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _trim_log_file_to_bytes(path: Path, max_bytes: int) -> None:
    """Keep the newest lines of a UTF-8 log file so its size stays within max_bytes."""
    if not path.exists():
        return
    try:
        raw = path.read_bytes()
    except OSError:
        return
    if len(raw) <= max_bytes:
        return
    if max_bytes <= 0:
        path.write_bytes(b"")
        return
    # Slice the tail and advance past the first partial line so lines remain intact
    tail = raw[-max_bytes:]
    nl = tail.find(b"\n")
    if nl != -1 and nl + 1 < len(tail):
        tail = tail[nl + 1 :]
    else:
        # Single very long line; decode safely and re-encode within max_bytes
        tail = tail.decode("utf-8", errors="ignore").encode("utf-8")[-max_bytes:]
    path.write_bytes(tail)


def enforce_total_log_limit(
    *,
    max_total_bytes: int = MAX_TOTAL_LOG_BYTES,
    log_path: Path | None = None,
    history_path: Path | None = None,
) -> int:
    """Ensure combined size of all CLI log files never exceeds max_total_bytes (default 20 MiB)."""
    total = get_total_log_bytes(log_path=log_path, history_path=history_path)
    if total <= max_total_bytes:
        return total

    primary_log = log_path or get_log_path()
    hist_file = history_path or get_history_path()
    all_files = _iter_cli_log_files(log_path=log_path, history_path=history_path)

    # First reserve space for non-log history file, trim to ~80% of remaining budget to avoid frequent rewrites
    non_log_bytes = 0
    log_files: list[Path] = []
    for p in all_files:
        if p == hist_file:
            try:
                non_log_bytes += p.stat().st_size if p.exists() else 0
            except OSError:
                pass
        elif p.exists():
            log_files.append(p)

    # Trim extra *.log files first, then primary log
    extra_logs = [p for p in log_files if p != primary_log]
    target_total = max(0, int(max_total_bytes * 0.8))
    excess = total - target_total

    for p in extra_logs:
        if excess <= 0:
            break
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        keep = max(0, sz - excess)
        _trim_log_file_to_bytes(p, keep)
        new_sz = p.stat().st_size if p.exists() else 0
        excess -= max(0, sz - new_sz)

    if primary_log.exists():
        # Hard-bound primary log so total <= max_total_bytes
        other_bytes = get_total_log_bytes(log_path=log_path, history_path=history_path) - primary_log.stat().st_size
        hard_cap = max(0, max_total_bytes - other_bytes)
        soft_cap = min(hard_cap, max(0, target_total - other_bytes))
        if primary_log.stat().st_size > hard_cap:
            _trim_log_file_to_bytes(primary_log, soft_cap)

    return get_total_log_bytes(log_path=log_path, history_path=history_path)


def append_cli_log(
    category: str,
    status: str,
    message: str,
    *,
    path: Path | None = None,
    max_total_bytes: int = MAX_TOTAL_LOG_BYTES,
) -> Path:
    """Append a single line to the local CLI log file while enforcing the 20 MiB total cap."""
    log_path = path or get_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +0800")
    clean_msg = " ".join(str(message).splitlines()).strip()
    line = f"{ts} [{category}] [{status}] {clean_msg}\n"
    line_bytes = line.encode("utf-8")

    # If single line itself somehow exceeded cap, truncate safely
    if len(line_bytes) > max_total_bytes:
        line_bytes = line_bytes[: max(0, max_total_bytes - 1)] + b"\n"

    with log_path.open("ab") as fh:
        fh.write(line_bytes)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass

    enforce_total_log_limit(
        max_total_bytes=max_total_bytes,
        log_path=log_path,
        history_path=log_path.parent / "checkin_history.json" if path is not None else None,
    )
    return log_path


def read_cli_logs(lines: int = 30, *, path: Path | None = None) -> list[str]:
    """Read the newest N lines from the local CLI log file."""
    log_path = path or get_log_path()
    if not log_path.exists():
        return []
    try:
        raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    n = max(1, int(lines))
    return [ln for ln in raw_lines[-n:] if ln.strip()]


def format_byte_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def load_checkin_history(path: Path | None = None) -> list[dict[str, Any]]:
    hist_path = path or get_history_path()
    if not hist_path.exists():
        return []
    try:
        data = json.loads(hist_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_list_cache(items: list[dict[str, Any]], path: Path | None = None) -> None:
    cache_path = path or get_list_cache_path()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "items": items,
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_list_cache(path: Path | None = None) -> list[dict[str, Any]]:
    cache_path = path or get_list_cache_path()
    if not cache_path.exists():
        return []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else []
        return items if isinstance(items, list) else []
    except (OSError, json.JSONDecodeError):
        return []
