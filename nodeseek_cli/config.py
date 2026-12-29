"""Configuration, credential storage, cache, and cURL import helpers."""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nodeseek_cli.transport import http_origin, valid_header_value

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
    cookie: str = field(default="", repr=False)
    user_agent: str = DEFAULT_USER_AGENT
    proxy: str = field(default="", repr=False)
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
    update_check: bool = False  # Opt in to background GitHub requests on TUI startup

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
        return _env_bool("NODESEEK_NOTIFY_BELL", self.notify_bell)

    def effective_update_check(self) -> bool:
        return _env_bool("NODESEEK_UPDATE_CHECK", self.update_check)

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


def _env_bool(key: str, default: bool) -> bool:
    value = os.environ.get(key, "").strip().lower()
    if value in ("0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    return default


def load_config(path: Path | None = None) -> Config:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return Config()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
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
        update_check=data.get("update_check") is True,
    )


def write_private_file(path: Path, data: bytes) -> None:
    """Publish a complete owner-only file without exposing partial writes."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _write_json(path: Path, data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    write_private_file(path, text.encode("utf-8"))


def save_config(cfg: Config, path: Path | None = None) -> Path:
    cfg_path = path or get_config_path()
    _write_json(cfg_path, asdict(cfg))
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
    if not valid_cookie(cookie_str):
        return "(格式异常)"
    return "; ".join(f"{key}=***" for key in parse_cookie_map(cookie_str))


def mask_url(value: str, *, proxy: bool = False) -> str:
    """Hide userinfo, query strings and proxy paths in human and JSON diagnostics."""
    if not value:
        return "(未设置)"
    if not valid_header_value(value):
        return "(格式异常)"
    try:
        parts = urlsplit(value if "://" in value else "//" + value)
        if not parts.hostname:
            return "(格式异常)"
    except ValueError:
        return "(格式异常)"
    prefix = f"{parts.scheme}://" if parts.scheme else ""
    auth = "***@" if "@" in parts.netloc else ""
    host = parts.netloc.rsplit("@", 1)[-1]
    path = "" if proxy else parts.path
    return prefix + auth + host + path + ("?***" if parts.query else "")


def valid_cookie(cookie: str) -> bool:
    if not valid_header_value(cookie):
        return False
    parts = [part.strip() for part in cookie.split(";") if part.strip()]
    return bool(parts) and all(
        "=" in part and re.fullmatch(r"[!#$%&'*+\-.^_\x60|~a-zA-Z0-9]+", part.split("=", 1)[0].strip())
        for part in parts
    )


def extract_headers_from_curl(curl_text: str, *, base_url: str | None = None) -> tuple[str, str]:
    """Read only explicit cURL Cookie/UA arguments, never execute or expand them."""
    normalized = re.sub(r"(?:\\|\^|\x60)\r?\n", " ", curl_text).strip()
    if normalized.lower().startswith(("curl.exe ", "curl ^")):
        normalized = normalized.replace('^"', '"')
    try:
        tokens = iter(shlex.split(normalized))
    except ValueError:
        return "", ""

    cookie = ""
    user_agent = ""
    has_url = False
    for token in tokens:
        if token in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-e", "--referer"):
            next(tokens, None)
            continue
        if token in ("-H", "--header", "-b", "--cookie", "-A", "--user-agent", "--url"):
            opt, value = token, next(tokens, "")
        elif token.startswith(("--header=", "--cookie=", "--user-agent=", "--url=")):
            opt, value = token.split("=", 1)
        elif token.startswith(("-H", "-b", "-A")):
            opt, value = token[:2], token[2:]
        elif token.lower().startswith(("https://", "http://")):
            opt, value = "--url", token
        else:
            continue

        if opt == "--url":
            if base_url is not None:
                try:
                    if http_origin(value) != http_origin(base_url):
                        return "", ""
                except ValueError:
                    return "", ""
            has_url = True
            continue
        if opt in ("-H", "--header"):
            name, sep, value = value.partition(":")
            if not sep:
                continue
            opt = name.strip().lower()
            if opt not in ("cookie", "user-agent"):
                continue
        if opt in ("-b", "--cookie", "cookie"):
            cookie = value.strip()
        elif opt in ("-A", "--user-agent", "user-agent"):
            user_agent = value.strip()

    # A full cURL command must identify its origin. Bare Cookie headers
    # remain valid input when the user supplies them directly.
    if base_url is not None and not has_url and re.match(r"^curl(?:\.exe)?\s", normalized, re.I):
        return "", ""
    if not valid_cookie(cookie) or not valid_header_value(user_agent):
        return "", ""
    return cookie, user_agent


def parse_login_input(text: str, *, base_url: str) -> tuple[str, str]:
    """A missing cURL cookie must not turn a URL query or request body into a Cookie."""
    text = text.strip()
    if re.match(r"^(?:curl(?:\.exe)?\s|-(?:H|b|A)|--(?:cookie|header|user-agent))", text, re.I):
        return extract_headers_from_curl(text, base_url=base_url)
    raw = re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    return (raw, "") if valid_cookie(raw) else ("", "")


def append_checkin_history(record: dict[str, Any], path: Path | None = None) -> None:
    hist_path = path or get_history_path()
    history = load_checkin_history(hist_path)
    entry = {
        "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        **record,
    }
    history.insert(0, entry)
    history = history[:50]
    _write_json(hist_path, history)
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
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +0800")
    clean_msg = " ".join(str(message).splitlines()).strip()
    line = f"{ts} [{category}] [{status}] {clean_msg}\n"
    line_bytes = line.encode("utf-8")

    # If single line itself somehow exceeded cap, truncate safely
    if len(line_bytes) > max_total_bytes:
        line_bytes = line_bytes[: max(0, max_total_bytes - 1)] + b"\n"

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(log_path, flags, 0o600), "ab") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(line_bytes)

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
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []


def save_list_cache(items: list[dict[str, Any]], path: Path | None = None) -> bool:
    """An unwritable optional cache must not prevent browsing."""
    cache_path = path or get_list_cache_path()
    payload = {
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "items": items,
    }
    try:
        _write_json(cache_path, payload)
    except OSError:
        return False
    return True


def load_list_cache(path: Path | None = None) -> list[dict[str, Any]]:
    cache_path = path or get_list_cache_path()
    if not cache_path.exists():
        return []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else []
        # Dropping individual rows would silently change numbered post targets.
        if not isinstance(items, list) or not all(
            isinstance(row, dict) and type(row.get("post_id")) is int and row["post_id"] > 0
            and isinstance(row.get("pub_timestamp", 0), (int, float)) for row in items
        ):
            return []
        return items
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
