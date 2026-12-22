"""Background scheduled daily check-in management via systemd timers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nodeseek_cli.config import (
    MAX_TOTAL_LOG_BYTES,
    Config,
    format_byte_size,
    get_log_path,
    get_total_log_bytes,
    load_checkin_history,
    load_config,
    read_cli_logs,
    save_config,
)

UNIT_NAME = "nodeseek-checkin"
SERVICE_UNIT = f"{UNIT_NAME}.service"
TIMER_UNIT = f"{UNIT_NAME}.timer"
DEFAULT_AUTO_TIME = "00:00"
DEFAULT_RANDOM_DELAY_MINUTES = 30
DEFAULT_TIMEZONE = "Asia/Shanghai"

BJT_TZ = timezone(timedelta(hours=8))


class AutoCheckinError(Exception):
    """Raised when managing the background auto-checkin timer fails."""


@dataclass
class AutoCheckinStatus:
    supported: bool
    scope: str  # "system" | "user"
    enabled: bool
    active: bool
    installed: bool
    time_str: str = DEFAULT_AUTO_TIME
    timezone: str = DEFAULT_TIMEZONE
    random_delay_minutes: int = DEFAULT_RANDOM_DELAY_MINUTES
    mode: str = ""  # "" (default) | "random" | "fixed"
    next_run: str = ""
    next_run_relative: str = ""
    last_run: str = ""
    last_result: str = ""
    service_path: str = ""
    timer_path: str = ""
    log_path: str = ""
    total_log_bytes: int = 0
    max_log_bytes: int = MAX_TOTAL_LOG_BYTES
    message: str = ""

    @property
    def is_on(self) -> bool:
        return bool(self.enabled and self.active)

    def effective_random_mode(self, cfg: Config | None = None) -> bool:
        if self.mode == "fixed":
            return False
        if self.mode == "random":
            return True
        return cfg.random_checkin if cfg is not None else True

    def mode_label(self, cfg: Config | None = None) -> str:
        is_rand = self.effective_random_mode(cfg)
        base = "随机鸡腿 (?random=true)" if is_rand else "固定 5 鸡腿 (?random=false)"
        if not self.mode:
            return f"{base} [跟随默认]"
        return base

    def schedule_summary(self) -> str:
        if self.random_delay_minutes > 0:
            return f"每天 {self.time_str} + 0~{self.random_delay_minutes} 分钟随机延迟（北京时间）"
        return f"每天 {self.time_str} 准点执行（北京时间）"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["is_on"] = self.is_on
        d["schedule_summary"] = self.schedule_summary()
        return d


def normalize_time_str(raw: str) -> str:
    """Validate and normalize a HH:MM time string."""
    s = raw.strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", s)
    if not m:
        raise ValueError(f"无效的时间格式 '{raw}'，请使用 HH:MM（例如 00:00 或 08:30）。")
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围 '{raw}'，小时需为 00~23，分钟需为 00~59。")
    return f"{hour:02d}:{minute:02d}"


def normalize_delay_minutes(raw: int | str) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效的随机延迟分钟数 '{raw}'，请输入 0~1440 的整数。") from exc
    if not (0 <= val <= 1440):
        raise ValueError(f"随机延迟超出范围 ({val})，请输入 0~1440 之间的分钟数。")
    return val


def _systemd_scope() -> tuple[str, Path, list[str]]:
    """Use system scope for root (persists after SSH logout) and user scope otherwise."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "system", Path("/etc/systemd/system"), ["systemctl"]
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_cfg) if xdg_cfg else (Path.home() / ".config")
    return "user", base / "systemd" / "user", ["systemctl", "--user"]


def _systemd_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in (' ', '\t', '"', "'", "\\")):
        escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return arg


def _resolve_exec_command() -> list[str]:
    nodeseek_bin = shutil.which("nodeseek")
    if nodeseek_bin:
        return [nodeseek_bin]
    return [sys.executable, "-m", "nodeseek_cli"]


def render_service_unit(
    exec_cmd: list[str],
    *,
    home_dir: str,
    xdg_config_home: str = "",
    mode: str = "",
) -> str:
    cmd_parts = list(exec_cmd) + ["checkin", "--source", "auto"]
    if mode == "fixed":
        cmd_parts.append("--fixed")
    elif mode == "random":
        cmd_parts.append("--random")

    env_lines = [f"Environment={_systemd_quote(f'HOME={home_dir}')}"]
    if xdg_config_home:
        env_lines.append(f"Environment={_systemd_quote(f'XDG_CONFIG_HOME={xdg_config_home}')}")

    exec_str = " ".join(_systemd_quote(p) for p in cmd_parts)
    lines = [
        "[Unit]",
        "Description=NodeSeek CLI Automatic Daily Check-in",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        *env_lines,
        f"ExecStart={exec_str}",
        # Already checked-in / expired Cookie / CF challenge are logged locally without failing the timer
        "SuccessExitStatus=0 2 3",
        "TimeoutStartSec=45",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
    ]
    return "\n".join(lines)


def render_timer_unit(
    *,
    time_str: str = DEFAULT_AUTO_TIME,
    random_delay_minutes: int = DEFAULT_RANDOM_DELAY_MINUTES,
    tz: str = DEFAULT_TIMEZONE,
) -> str:
    norm_time = normalize_time_str(time_str)
    delay_min = normalize_delay_minutes(random_delay_minutes)
    delay_sec = delay_min * 60
    desc_suffix = f"{norm_time} + 0~{delay_min}m {tz}" if delay_min > 0 else f"{norm_time} {tz}"

    lines = [
        "[Unit]",
        f"Description=NodeSeek CLI Daily Check-in Timer ({desc_suffix})",
        "",
        "[Timer]",
        f"OnCalendar=*-*-* {norm_time}:00 {tz}",
        f"RandomizedDelaySec={delay_sec}",
        "AccuracySec=1min",
        "Persistent=true",
        f"Unit={SERVICE_UNIT}",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ]
    return "\n".join(lines)


def parse_timer_unit(text: str) -> tuple[str, int, str]:
    """Extract (time_str, random_delay_minutes, timezone) from a timer unit file."""
    time_str = DEFAULT_AUTO_TIME
    delay_minutes = DEFAULT_RANDOM_DELAY_MINUTES
    tz = DEFAULT_TIMEZONE

    m_cal = re.search(r"^\s*OnCalendar\s*=\s*\*\-\*\-\*\s+(\d{2}:\d{2})(?::\d{2})?(?:\s+(\S+))?", text, re.M)
    if m_cal:
        time_str = m_cal.group(1)
        if m_cal.group(2):
            tz = m_cal.group(2)

    m_delay = re.search(r"^\s*RandomizedDelaySec\s*=\s*(\d+)\s*([a-zA-Z]*)", text, re.M)
    if m_delay:
        num = int(m_delay.group(1))
        unit = m_delay.group(2).lower()
        if unit in ("m", "min", "mins", "minute", "minutes"):
            delay_minutes = num
        elif unit in ("h", "hr", "hour", "hours"):
            delay_minutes = num * 60
        else:
            delay_minutes = max(0, round(num / 60))

    return time_str, delay_minutes, tz


def parse_service_unit(text: str) -> str:
    """Extract check-in mode ('fixed' | 'random' | '') from service unit ExecStart."""
    m = re.search(r"^\s*ExecStart\s*=(.+)$", text, re.M)
    if not m:
        return ""
    line = m.group(1)
    if "--fixed" in line:
        return "fixed"
    if "--random" in line:
        return "random"
    return ""


def _run_cmd(cmd: list[str], *, timeout: int = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _format_systemd_timestamp(raw_ts: str) -> tuple[str, str]:
    """Parse systemd timestamp string (e.g. 'Tue 2026-12-22 16:14:22 UTC') into (BJT str, relative str)."""
    val = raw_ts.strip()
    if not val or val.lower() in ("n/a", "0", "infinity", ""):
        return "", ""

    # Systemd 'show --property=NextElapseUSecRealtime' typically outputs:
    # 'Tue 2026-12-22 16:14:22 UTC' or 'Wed 2026-12-23 00:14:22 CST'
    m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s*(\S*)", val)
    if not m:
        return val, ""
    dt_str = f"{m.group(1)} {m.group(2)}"
    tz_token = m.group(3).upper()
    try:
        naive = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return val, ""

    if tz_token in ("UTC", "GMT", "+0000", "Z"):
        dt = naive.replace(tzinfo=timezone.utc)
    elif tz_token in ("CST", "+0800", "ASIA/SHANGHAI"):
        dt = naive.replace(tzinfo=BJT_TZ)
    else:
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        dt = naive.replace(tzinfo=local_tz)

    dt_bjt = dt.astimezone(BJT_TZ)
    bjt_str = dt_bjt.strftime("%Y-%m-%d %H:%M:%S")

    now = datetime.now(timezone.utc)
    delta_sec = int((dt.astimezone(timezone.utc) - now).total_seconds())
    rel = _format_relative_seconds(delta_sec)
    return bjt_str, rel


def _format_relative_seconds(delta_sec: int) -> str:
    future = delta_sec >= 0
    sec = abs(delta_sec)
    if sec < 60:
        span = f"{sec}秒"
    elif sec < 3600:
        span = f"{sec // 60}分钟"
    elif sec < 86400:
        h = sec // 3600
        m = (sec % 3600) // 60
        span = f"{h}小时{m}分" if m else f"{h}小时"
    else:
        d = sec // 86400
        h = (sec % 86400) // 3600
        span = f"{d}天{h}小时" if h else f"{d}天"
    return f"{span}后" if future else f"{span}前"


def _systemd_available(systemctl_base: list[str]) -> tuple[bool, str]:
    if not shutil.which("systemctl"):
        return False, "当前系统未安装 systemd/systemctl，无法管理后台定时任务。"
    try:
        res = _run_cmd([*systemctl_base, "is-system-running"], timeout=5)
    except OSError as exc:
        return False, f"无法调用 systemctl: {exc}"
    state = (res.stdout or res.stderr).strip()
    # "running" and "degraded" both have a working systemd timer manager
    if state in ("running", "degraded", "starting"):
        return True, ""
    return False, f"systemd 未处于可用状态（{state or 'unknown'}）。"


def get_auto_checkin_status(cfg: Config | None = None) -> AutoCheckinStatus:
    """Inspect current systemd timer status and combine with saved config & history."""
    if cfg is None:
        cfg = load_config()
    scope, unit_dir, sc = _systemd_scope()
    svc_path = unit_dir / SERVICE_UNIT
    tmr_path = unit_dir / TIMER_UNIT
    installed = svc_path.exists() and tmr_path.exists()

    time_str = cfg.auto_checkin_time or DEFAULT_AUTO_TIME
    delay_min = cfg.auto_checkin_delay
    tz = DEFAULT_TIMEZONE
    mode = cfg.auto_checkin_mode

    if tmr_path.exists():
        try:
            time_str, delay_min, tz = parse_timer_unit(tmr_path.read_text(encoding="utf-8"))
        except OSError:
            pass
    if svc_path.exists():
        try:
            mode = parse_service_unit(svc_path.read_text(encoding="utf-8"))
        except OSError:
            pass

    supported, err_msg = _systemd_available(sc)
    if not supported:
        return AutoCheckinStatus(
            supported=False,
            scope=scope,
            enabled=False,
            active=False,
            installed=installed,
            time_str=time_str,
            timezone=tz,
            random_delay_minutes=delay_min,
            mode=mode,
            service_path=str(svc_path),
            timer_path=str(tmr_path),
            log_path=str(get_log_path()),
            total_log_bytes=get_total_log_bytes(),
            max_log_bytes=MAX_TOTAL_LOG_BYTES,
            message=err_msg,
        )

    enabled_res = _run_cmd([*sc, "is-enabled", TIMER_UNIT])
    enabled = enabled_res.returncode == 0 and enabled_res.stdout.strip() == "enabled"

    active_res = _run_cmd([*sc, "is-active", TIMER_UNIT])
    active = active_res.returncode == 0 and active_res.stdout.strip() == "active"

    next_run = ""
    next_rel = ""
    last_run = ""
    last_result = ""

    if installed or active or enabled:
        show_tmr = _run_cmd(
            [*sc, "show", TIMER_UNIT, "--property=NextElapseUSecRealtime,LastTriggerUSec"]
        )
        props: dict[str, str] = {}
        for line in show_tmr.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        if active and props.get("NextElapseUSecRealtime"):
            next_run, next_rel = _format_systemd_timestamp(props["NextElapseUSecRealtime"])
        if props.get("LastTriggerUSec"):
            last_run, _ = _format_systemd_timestamp(props["LastTriggerUSec"])

        show_svc = _run_cmd(
            [*sc, "show", SERVICE_UNIT, "--property=Result,ExecMainStatus,ExecMainExitTimestamp"]
        )
        sprops: dict[str, str] = {}
        for line in show_svc.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                sprops[k.strip()] = v.strip()
        if sprops.get("ExecMainExitTimestamp"):
            exit_ts, _ = _format_systemd_timestamp(sprops["ExecMainExitTimestamp"])
            if exit_ts:
                last_run = exit_ts
            res_str = sprops.get("Result", "")
            exit_code = sprops.get("ExecMainStatus", "")
            if res_str == "success":
                last_result = "执行成功"
            elif exit_code == "2":
                last_result = "失败（Cookie 无效或已过期）"
            elif exit_code == "3":
                last_result = "失败（触发 Cloudflare 验证）"
            elif res_str:
                last_result = f"失败（{res_str}, code={exit_code}）"

    # Enrich last_run / last_result from local auto-checkin history when available
    for row in load_checkin_history():
        if row.get("source") == "auto":
            ts = str(row.get("timestamp", ""))
            st = str(row.get("status", ""))
            gain = row.get("gain")
            msg = str(row.get("message", ""))
            if not last_run and ts:
                last_run = ts
            gain_part = f" +{gain}鸡腿" if gain is not None else ""
            last_result = f"[{st}]{gain_part} {msg}".strip()
            break

    return AutoCheckinStatus(
        supported=True,
        scope=scope,
        enabled=enabled,
        active=active,
        installed=installed,
        time_str=time_str,
        timezone=tz,
        random_delay_minutes=delay_min,
        mode=mode,
        next_run=next_run,
        next_run_relative=next_rel,
        last_run=last_run,
        last_result=last_result,
        service_path=str(svc_path),
        timer_path=str(tmr_path),
        log_path=str(get_log_path()),
        total_log_bytes=get_total_log_bytes(),
        max_log_bytes=MAX_TOTAL_LOG_BYTES,
    )


def enable_auto_checkin(
    *,
    time_str: str | None = None,
    random_delay_minutes: int | None = None,
    mode: str | None = None,
    tz: str = DEFAULT_TIMEZONE,
    cfg: Config | None = None,
) -> AutoCheckinStatus:
    """Install/update systemd service & timer and enable background daily check-in."""
    if cfg is None:
        cfg = load_config()
    scope, unit_dir, sc = _systemd_scope()
    supported, err_msg = _systemd_available(sc)
    if not supported:
        raise AutoCheckinError(err_msg)

    eff_time = normalize_time_str(time_str if time_str is not None else (cfg.auto_checkin_time or DEFAULT_AUTO_TIME))
    eff_delay = normalize_delay_minutes(
        random_delay_minutes if random_delay_minutes is not None else cfg.auto_checkin_delay
    )
    eff_mode = cfg.auto_checkin_mode if mode is None else mode.strip().lower()
    if eff_mode not in ("", "random", "fixed"):
        raise ValueError(f"不支持的签到模式 '{eff_mode}'，可选: random / fixed / default。")

    # Persist preferences in config.json
    cfg.auto_checkin_time = eff_time
    cfg.auto_checkin_delay = eff_delay
    cfg.auto_checkin_mode = eff_mode
    save_config(cfg)

    unit_dir.mkdir(parents=True, exist_ok=True)
    svc_path = unit_dir / SERVICE_UNIT
    tmr_path = unit_dir / TIMER_UNIT

    svc_content = render_service_unit(
        _resolve_exec_command(),
        home_dir=str(Path.home()),
        xdg_config_home=os.environ.get("XDG_CONFIG_HOME", ""),
        mode=eff_mode,
    )
    tmr_content = render_timer_unit(
        time_str=eff_time,
        random_delay_minutes=eff_delay,
        tz=tz,
    )

    try:
        svc_path.write_text(svc_content, encoding="utf-8")
        tmr_path.write_text(tmr_content, encoding="utf-8")
    except OSError as exc:
        raise AutoCheckinError(f"写入 systemd 单元文件失败: {exc}") from exc

    reload_res = _run_cmd([*sc, "daemon-reload"])
    if reload_res.returncode != 0:
        raise AutoCheckinError(f"systemctl daemon-reload 失败: {reload_res.stderr.strip()}")

    en_res = _run_cmd([*sc, "enable", "--now", TIMER_UNIT])
    if en_res.returncode != 0:
        raise AutoCheckinError(f"启用定时任务失败: {en_res.stderr.strip()}")

    # Restart timer so updated OnCalendar / RandomizedDelaySec immediately takes effect
    rst_res = _run_cmd([*sc, "restart", TIMER_UNIT])
    if rst_res.returncode != 0:
        raise AutoCheckinError(f"刷新定时任务失败: {rst_res.stderr.strip()}")

    return get_auto_checkin_status(cfg)


def disable_auto_checkin(*, cfg: Config | None = None) -> AutoCheckinStatus:
    """Disable and clean up systemd timer, service unit files, and persistent stamp file."""
    if cfg is None:
        cfg = load_config()
    scope, unit_dir, sc = _systemd_scope()
    supported, err_msg = _systemd_available(sc)
    if not supported:
        raise AutoCheckinError(err_msg)

    _run_cmd([*sc, "disable", "--now", TIMER_UNIT])
    svc_path = unit_dir / SERVICE_UNIT
    tmr_path = unit_dir / TIMER_UNIT
    if scope == "system":
        stamp_path = Path("/var/lib/systemd/timers") / f"stamp-{TIMER_UNIT}"
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        data_base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
        stamp_path = data_base / "systemd" / "timers" / f"stamp-{TIMER_UNIT}"

    for p in (tmr_path, svc_path, stamp_path):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    _run_cmd([*sc, "daemon-reload"])
    _run_cmd([*sc, "reset-failed", SERVICE_UNIT, TIMER_UNIT])
    return get_auto_checkin_status(cfg)


def toggle_auto_checkin(cfg: Config | None = None) -> tuple[bool, AutoCheckinStatus]:
    """Toggle auto-checkin on/off. Returns (now_enabled, status)."""
    if cfg is None:
        cfg = load_config()
    cur = get_auto_checkin_status(cfg)
    if cur.is_on:
        st = disable_auto_checkin(cfg=cfg)
        return False, st
    st = enable_auto_checkin(cfg=cfg)
    return True, st


def run_auto_checkin_now() -> tuple[bool, str]:
    """Trigger nodeseek-checkin.service once via systemd for testing."""
    _, _, sc = _systemd_scope()
    supported, err_msg = _systemd_available(sc)
    if not supported:
        raise AutoCheckinError(err_msg)
    res = _run_cmd([*sc, "start", SERVICE_UNIT], timeout=50)
    if res.returncode == 0:
        return True, "后台签到服务已执行完成。"
    msg = (res.stderr or res.stdout).strip()
    return False, msg or f"执行失败（退出码 {res.returncode}）"


def get_auto_checkin_logs(lines: int = 20) -> list[str]:
    """Read recent local CLI logs (falling back to journalctl if local log is empty)."""
    local_logs = read_cli_logs(lines=lines)
    if local_logs:
        return local_logs
    if not shutil.which("journalctl"):
        return []
    scope, _, _ = _systemd_scope()
    cmd = ["journalctl"]
    if scope == "user":
        cmd.append("--user")
    cmd.extend(["-u", SERVICE_UNIT, "-n", str(max(1, lines)), "--no-pager", "-o", "short-iso"])
    try:
        res = _run_cmd(cmd, timeout=8)
    except OSError:
        return []
    if res.returncode != 0:
        return []
    out = [ln for ln in res.stdout.splitlines() if ln.strip() and not ln.startswith("-- No entries")]
    return out
