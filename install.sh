#!/usr/bin/env bash
set -euo pipefail

REPO="${NODESEEK_REPO:-realwuxiong/nodeseek-cli}"
BRANCH="${NODESEEK_BRANCH:-master}"
UNINSTALL=0
PURGE=0
CUSTOM_INSTALL_DIR=""
CUSTOM_BIN_DIR=""

info()  { printf "\033[1;36m==>\033[0m %s\n" "$*"; }
ok()    { printf "\033[1;32m✓\033[0m %s\n" "$*"; }
warn()  { printf "\033[1;33m!\033[0m %s\n" "$*"; }
err()   { printf "\033[1;31m✗\033[0m %s\n" "$*" >&2; }

usage() {
    cat <<EOF
NodeSeek CLI 一键安装 / 升级 / 卸载脚本

用法:
  curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/install.sh | bash -s -- [选项]

选项:
  --dir <路径>       指定安装目录（root 默认 /opt/nodeseek-cli，普通用户默认 ~/.local/share/nodeseek-cli）
  --bin-dir <路径>   指定可执行命令目录（root 默认 /usr/local/bin，普通用户默认 ~/.local/bin）
  --branch <分支>    指定安装分支（默认 ${BRANCH}）
  --uninstall        卸载 nodeseek-cli（保留本地 Cookie 与日志）
  --purge            配合 --uninstall，同时删除本地配置、Cookie 与日志
  -h, --help         显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dir)
            CUSTOM_INSTALL_DIR="${2:-}"
            shift 2
            ;;
        --bin-dir)
            CUSTOM_BIN_DIR="${2:-}"
            shift 2
            ;;
        --branch)
            BRANCH="${2:-master}"
            shift 2
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --purge)
            PURGE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            err "未知参数: $1"
            usage
            exit 1
            ;;
    esac
done

detect_default_dirs() {
    if [[ "$(id -u)" -eq 0 ]]; then
        DEFAULT_INSTALL_DIR="/opt/nodeseek-cli"
        DEFAULT_BIN_DIR="/usr/local/bin"
    else
        DEFAULT_INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/nodeseek-cli"
        DEFAULT_BIN_DIR="$HOME/.local/bin"
    fi

    # If already installed via wrapper, reuse its install directory by default
    if [[ -z "$CUSTOM_INSTALL_DIR" ]]; then
        local existing_bin=""
        if [[ -n "$CUSTOM_BIN_DIR" && -f "$CUSTOM_BIN_DIR/nodeseek" ]]; then
            existing_bin="$CUSTOM_BIN_DIR/nodeseek"
        elif [[ -f "$DEFAULT_BIN_DIR/nodeseek" ]]; then
            existing_bin="$DEFAULT_BIN_DIR/nodeseek"
        elif command -v nodeseek >/dev/null 2>&1; then
            existing_bin="$(command -v nodeseek)"
        fi
        if [[ -n "$existing_bin" && -f "$existing_bin" ]]; then
            local detected_dir
            detected_dir="$(sed -n 's/^sys\.path\.insert(0, "\([^"]*\)")/\1/p' "$existing_bin" 2>/dev/null | head -n 1 || true)"
            if [[ -n "$detected_dir" && -d "$detected_dir/nodeseek_cli" ]]; then
                DEFAULT_INSTALL_DIR="$detected_dir"
            fi
        fi
    fi

    INSTALL_DIR="${CUSTOM_INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
    BIN_DIR="${CUSTOM_BIN_DIR:-$DEFAULT_BIN_DIR}"
}

check_python() {
    if ! command -v python3 >/dev/null 2>&1; then
        err "未检测到 python3，请先安装 Python 3.10 或更高版本。"
        exit 1
    fi
    if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
        local ver
        ver="$(python3 --version 2>&1 || true)"
        err "Python 版本过低（当前: ${ver}），需要 Python 3.10+。"
        exit 1
    fi
}

download_file() {
    local url="$1"
    local out="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$out"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$out" "$url"
    else
        python3 -c 'import urllib.request, sys; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" "$out"
    fi
}

do_uninstall() {
    info "正在卸载 nodeseek-cli ..."

    # Stop background auto-checkin timer if present (only when uninstalling the active binary)
    if [[ -x "${BIN_DIR}/nodeseek" ]] && [[ "$(command -v nodeseek 2>/dev/null || true)" == "${BIN_DIR}/nodeseek" ]]; then
        "${BIN_DIR}/nodeseek" auto-checkin disable >/dev/null 2>&1 || true
    fi

    rm -f "${BIN_DIR}/nodeseek" "${BIN_DIR}/nscli"
    ok "已移除命令入口: ${BIN_DIR}/nodeseek, ${BIN_DIR}/nscli"

    if [[ -d "$INSTALL_DIR" && -d "$INSTALL_DIR/nodeseek_cli" ]]; then
        rm -rf "$INSTALL_DIR"
        ok "已移除安装目录: ${INSTALL_DIR}"
    fi

    if [[ "$PURGE" -eq 1 ]]; then
        local cfg_dir="${XDG_CONFIG_HOME:-$HOME/.config}/nodeseek-cli"
        local cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/nodeseek-cli"
        rm -rf "$cfg_dir" "$cache_dir"
        ok "已清除本地配置、Cookie 与日志目录"
    else
        warn "本地配置与日志已保留（如需一并删除请加 --purge）。"
    fi
    ok "卸载完成。"
}

install_from_git() {
    local repo_url="https://github.com/${REPO}.git"
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        info "检测到已有 Git 安装目录，正在拉取最新代码: ${INSTALL_DIR}"
        git -C "$INSTALL_DIR" fetch "$repo_url" "$BRANCH" --depth=1 2>/dev/null || git -C "$INSTALL_DIR" fetch origin "$BRANCH"
        git -C "$INSTALL_DIR" checkout "$BRANCH" 2>/dev/null || true
        if git -C "$INSTALL_DIR" diff --quiet && git -C "$INSTALL_DIR" diff --cached --quiet; then
            git -C "$INSTALL_DIR" merge --ff-only FETCH_HEAD
        else
            warn "目录 ${INSTALL_DIR} 存在本地未提交修改，跳过自动覆盖。"
        fi
    else
        info "正在从 GitHub 克隆 ${REPO} (${BRANCH}) 到 ${INSTALL_DIR} ..."
        mkdir -p "$(dirname "$INSTALL_DIR")"
        rm -rf "$INSTALL_DIR"
        git clone --depth=1 --branch "$BRANCH" "$repo_url" "$INSTALL_DIR"
    fi
}

install_from_tarball() {
    local tar_url="https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
    local tmp_dir
    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "${tmp_dir:-}"' EXIT

    info "正在下载源码包 ${tar_url} ..."
    download_file "$tar_url" "$tmp_dir/src.tar.gz"
    tar -xzf "$tmp_dir/src.tar.gz" -C "$tmp_dir"

    local extracted
    extracted="$(find "$tmp_dir" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    if [[ -z "$extracted" || ! -d "$extracted/nodeseek_cli" ]]; then
        err "解压源码包失败，未找到 nodeseek_cli 目录。"
        exit 1
    fi

    mkdir -p "$INSTALL_DIR"
    rm -rf "$INSTALL_DIR/nodeseek_cli" "$INSTALL_DIR/tests"
    cp -R "$extracted/nodeseek_cli" "$INSTALL_DIR/"
    [[ -d "$extracted/tests" ]] && cp -R "$extracted/tests" "$INSTALL_DIR/"
    for f in README.md pyproject.toml install.sh .gitignore; do
        [[ -f "$extracted/$f" ]] && cp "$extracted/$f" "$INSTALL_DIR/"
    done

    # Record remote commit metadata for update checks
    python3 - "$REPO" "$BRANCH" "$INSTALL_DIR" <<'PY'
import json, sys, urllib.request
from datetime import datetime, timezone
from pathlib import Path

repo, branch, inst_dir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
commit = ""
try:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/{branch}",
        headers={"User-Agent": "nodeseek-cli-installer", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        commit = str(data.get("sha") or "")
except Exception:
    pass

meta = {
    "repo": repo,
    "branch": branch,
    "commit": commit,
    "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "method": "tarball",
}
(inst_dir / ".install_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
PY
}

write_launchers() {
    mkdir -p "$BIN_DIR"
    local py_bin
    py_bin="$(command -v python3)"
    for name in nodeseek nscli; do
        cat > "${BIN_DIR}/${name}" <<EOF
#!${py_bin}
import sys

sys.path.insert(0, "${INSTALL_DIR}")

from nodeseek_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
EOF
        chmod +x "${BIN_DIR}/${name}"
    done
    ok "已安装命令入口: ${BIN_DIR}/nodeseek 与 ${BIN_DIR}/nscli"
}

main() {
    detect_default_dirs

    if [[ "$UNINSTALL" -eq 1 ]]; then
        do_uninstall
        exit 0
    fi

    check_python

    if command -v git >/dev/null 2>&1; then
        install_from_git || {
            warn "git 克隆失败，自动回退为源码压缩包安装..."
            install_from_tarball
        }
    else
        install_from_tarball
    fi

    write_launchers

    local ver
    ver="$("${BIN_DIR}/nodeseek" --version 2>/dev/null || echo "nodeseek-cli")"
    ok "安装完成！当前版本: ${ver}"
    echo ""
    echo "常用命令:"
    echo "  nodeseek                       # 启动全屏交互界面"
    echo "  nodeseek config import-curl    # 导入浏览器 Cookie"
    echo "  nodeseek auto-checkin enable   # 开启每天 00:00 + 0~30分随机自动签到"
    echo "  nodeseek update                # 检查并一键更新到最新版本"

    case ":${PATH}:" in
        *":${BIN_DIR}:"*) ;;
        *)
            echo ""
            warn "检测到 ${BIN_DIR} 尚未加入 PATH，请执行:"
            echo "  export PATH=\"${BIN_DIR}:\$PATH\""
            ;;
    esac
}

main "$@"
