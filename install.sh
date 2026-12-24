#!/usr/bin/env bash
set -euo pipefail

REPO="${NODESEEK_REPO:-realwuxiong/nodeseek-cli}"
BRANCH="${NODESEEK_BRANCH:-master}"
STANDALONE_PY_VER="${NODESEEK_PYTHON_VER:-3.12.16}"
STANDALONE_PY_TAG="${NODESEEK_PYTHON_TAG:-20261215}"

UNINSTALL=0
PURGE=0
FORCE_STANDALONE_PY=0
INSTALL_PILLOW="${NODESEEK_INSTALL_PILLOW:-1}"
CUSTOM_INSTALL_DIR=""
CUSTOM_BIN_DIR=""
PYTHON_BIN=""
INSTALLED_METHOD=""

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
  --dir <路径>          指定安装目录（root 默认 /opt/nodeseek-cli，普通用户默认 ~/.local/share/nodeseek-cli）
  --bin-dir <路径>      指定可执行命令目录（root 默认 /usr/local/bin，普通用户默认 ~/.local/bin）
  --branch <分支>       指定安装分支（默认 ${BRANCH}）
  --standalone-python   强制使用隔离便携版 Python（不修改系统 Python）
  --no-pillow           跳过默认安装 Pillow（保持零第三方依赖，仅纯标准库）
  --uninstall           卸载 nodeseek-cli（停用并清理定时任务，保留本地 Cookie 与日志）
  --purge               配合 --uninstall，同时彻底删除本地配置、Cookie、日志与缓存
  -h, --help            显示帮助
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
        --standalone-python)
            FORCE_STANDALONE_PY=1
            shift
            ;;
        --no-pillow)
            INSTALL_PILLOW=0
            shift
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

download_file() {
    local url="$1"
    local out="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$out"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$out" "$url"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import urllib.request, sys; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" "$out"
    else
        err "未找到 curl / wget，无法下载文件: $url"
        return 1
    fi
}

is_python_310_plus() {
    local py="$1"
    [[ -n "$py" && -x "$py" ]] || return 1
    "$py" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

find_existing_python() {
    local cand path
    # Prefer existing isolated portable Python if already installed
    if is_python_310_plus "${INSTALL_DIR}/.python/bin/python3"; then
        PYTHON_BIN="${INSTALL_DIR}/.python/bin/python3"
        return 0
    fi
    if [[ "$FORCE_STANDALONE_PY" -eq 1 ]]; then
        return 1
    fi
    # Reuse existing isolated virtualenv if already created
    if is_python_310_plus "${INSTALL_DIR}/.venv/bin/python3"; then
        PYTHON_BIN="${INSTALL_DIR}/.venv/bin/python3"
        return 0
    fi
    # Scan system Python candidates (3.13 -> 3.10 -> default python3)
    for cand in python3 python3.13 python3.12 python3.11 python3.10; do
        path="$(command -v "$cand" 2>/dev/null || true)"
        if [[ -n "$path" ]] && is_python_310_plus "$path"; then
            PYTHON_BIN="$path"
            return 0
        fi
    done
    # Also check common Homebrew / local paths
    for path in /opt/homebrew/bin/python3 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.10; do
        if is_python_310_plus "$path"; then
            PYTHON_BIN="$path"
            return 0
        fi
    done
    return 1
}

try_install_system_python() {
    local sudo_cmd=""
    if [[ "$(id -u)" -ne 0 ]]; then
        if command -v brew >/dev/null 2>&1; then
            info "尝试通过 Homebrew 安装 python3 ..."
            brew install python@3.12 >/dev/null 2>&1 || brew install python3 >/dev/null 2>&1 || return 1
            return 0
        fi
        if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
            sudo_cmd="sudo"
        else
            return 1
        fi
    fi

    if command -v apt-get >/dev/null 2>&1; then
        info "尝试通过 apt-get 安装 python3 ..."
        $sudo_cmd apt-get update -qq >/dev/null 2>&1 || true
        $sudo_cmd env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 >/dev/null 2>&1 || return 1
    elif command -v dnf >/dev/null 2>&1; then
        info "尝试通过 dnf 安装 python3 ..."
        $sudo_cmd dnf install -y -q python3 >/dev/null 2>&1 || return 1
    elif command -v yum >/dev/null 2>&1; then
        info "尝试通过 yum 安装 python3 ..."
        $sudo_cmd yum install -y -q python3 >/dev/null 2>&1 || return 1
    elif command -v apk >/dev/null 2>&1; then
        info "尝试通过 apk 安装 python3 ..."
        $sudo_cmd apk add --no-cache python3 >/dev/null 2>&1 || return 1
    elif command -v pacman >/dev/null 2>&1; then
        info "尝试通过 pacman 安装 python ..."
        $sudo_cmd pacman -Sy --noconfirm --needed python >/dev/null 2>&1 || return 1
    elif command -v zypper >/dev/null 2>&1; then
        info "尝试通过 zypper 安装 python3 ..."
        $sudo_cmd zypper --non-interactive install python3 >/dev/null 2>&1 || return 1
    else
        return 1
    fi
    return 0
}

detect_standalone_triple() {
    local os arch libc
    os="$(uname -s)"
    arch="$(uname -m)"

    case "$arch" in
        x86_64|amd64) arch="x86_64" ;;
        aarch64|arm64) arch="aarch64" ;;
        *) return 1 ;;
    esac

    case "$os" in
        Linux)
            libc="gnu"
            if [[ -f /etc/alpine-release ]] || (ldd --version 2>&1 | grep -qi musl); then
                libc="musl"
            fi
            echo "${arch}-unknown-linux-${libc}"
            ;;
        Darwin)
            echo "${arch}-apple-darwin"
            ;;
        *)
            return 1
            ;;
    esac
}

install_standalone_python() {
    local triple
    triple="$(detect_standalone_triple)" || {
        err "当前架构 ($(uname -s)/$(uname -m)) 暂不支持自动下载便携版 Python，请手动安装 Python 3.10+ 后重试。"
        return 1
    }

    local filename="cpython-${STANDALONE_PY_VER}+${STANDALONE_PY_TAG}-${triple}-install_only_stripped.tar.gz"
    local url="https://github.com/astral-sh/python-build-standalone/releases/download/${STANDALONE_PY_TAG}/cpython-${STANDALONE_PY_VER}%2B${STANDALONE_PY_TAG}-${triple}-install_only_stripped.tar.gz"
    local py_dir="${INSTALL_DIR}/.python"
    local tmp_dir
    tmp_dir="$(mktemp -d)"

    info "未找到系统 Python 3.10+，正在安装隔离便携版 Python ${STANDALONE_PY_VER} 到 ${py_dir}（不影响系统 Python）..."
    if ! download_file "$url" "$tmp_dir/${filename}"; then
        rm -rf "$tmp_dir"
        err "下载便携版 Python 失败: ${url}"
        return 1
    fi

    mkdir -p "$tmp_dir/extract"
    if ! tar -xzf "$tmp_dir/${filename}" -C "$tmp_dir/extract"; then
        rm -rf "$tmp_dir"
        err "解压便携版 Python 失败。"
        return 1
    fi

    if [[ ! -x "$tmp_dir/extract/python/bin/python3" ]]; then
        rm -rf "$tmp_dir"
        err "便携版 Python 压缩包结构异常。"
        return 1
    fi

    mkdir -p "$INSTALL_DIR"
    rm -rf "$py_dir"
    mv "$tmp_dir/extract/python" "$py_dir"
    rm -rf "$tmp_dir"

    if ! is_python_310_plus "${py_dir}/bin/python3"; then
        err "便携版 Python 无法正常运行（可能不兼容当前系统库）。"
        return 1
    fi

    PYTHON_BIN="${py_dir}/bin/python3"
    ok "已安装隔离便携版 Python: $("${PYTHON_BIN}" --version 2>&1)"
    return 0
}

ensure_python() {
    # 1. Reuse existing Python 3.10+ (0 extra download)
    if find_existing_python; then
        ok "检测到可用 Python: ${PYTHON_BIN} ($("${PYTHON_BIN}" --version 2>&1))"
        return 0
    fi

    # 2. Try system package manager when allowed (skip if --standalone-python forced)
    if [[ "$FORCE_STANDALONE_PY" -ne 1 ]]; then
        if try_install_system_python && find_existing_python; then
            ok "已通过系统包管理器准备 Python: ${PYTHON_BIN} ($("${PYTHON_BIN}" --version 2>&1))"
            return 0
        fi
    fi

    # 3. Fallback to isolated standalone Python inside INSTALL_DIR/.python
    install_standalone_python
}

has_pillow() {
    local py="$1"
    [[ -n "$py" && -x "$py" ]] || return 1
    if "$py" -c 'from PIL import Image' >/dev/null 2>&1; then
        return 0
    fi
    if [[ -d "${INSTALL_DIR}/.deps" ]]; then
        case "$py" in
            "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*) ;;
            *)
                PYTHONPATH="${INSTALL_DIR}/.deps${PYTHONPATH:+:$PYTHONPATH}" "$py" -c 'from PIL import Image' >/dev/null 2>&1 && return 0
                ;;
        esac
    fi
    return 1
}

get_pillow_version() {
    local py="$1"
    local ver=""
    ver="$("$py" -c 'import PIL; print(PIL.__version__)' 2>/dev/null || true)"
    if [[ -z "$ver" && -d "${INSTALL_DIR}/.deps" ]]; then
        case "$py" in
            "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*) ;;
            *)
                ver="$(PYTHONPATH="${INSTALL_DIR}/.deps${PYTHONPATH:+:$PYTHONPATH}" "$py" -c 'import PIL; print(PIL.__version__)' 2>/dev/null || true)"
                ;;
        esac
    fi
    printf '%s' "$ver"
}

pip_install_pillow_into_py() {
    local py="$1"
    if ! "$py" -m pip --version >/dev/null 2>&1; then
        "$py" -m ensurepip --upgrade >/dev/null 2>&1 || return 1
    fi
    "$py" -m pip install --quiet --disable-pip-version-check --prefer-binary "Pillow>=10.0" >/dev/null 2>&1 \
        || "$py" -m pip install --quiet --disable-pip-version-check --prefer-binary Pillow >/dev/null 2>&1
}

try_install_system_pillow() {
    local sudo_cmd=""
    if [[ "$(id -u)" -ne 0 ]]; then
        if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
            sudo_cmd="sudo"
        else
            return 1
        fi
    fi

    if command -v apt-get >/dev/null 2>&1; then
        info "尝试通过 apt-get 安装 python3-pil ..."
        $sudo_cmd apt-get update -qq >/dev/null 2>&1 || true
        $sudo_cmd env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-pil >/dev/null 2>&1 || return 1
    elif command -v dnf >/dev/null 2>&1; then
        info "尝试通过 dnf 安装 python3-pillow ..."
        $sudo_cmd dnf install -y -q python3-pillow >/dev/null 2>&1 || return 1
    elif command -v yum >/dev/null 2>&1; then
        info "尝试通过 yum 安装 python3-pillow ..."
        $sudo_cmd yum install -y -q python3-pillow >/dev/null 2>&1 || return 1
    elif command -v apk >/dev/null 2>&1; then
        info "尝试通过 apk 安装 py3-pillow ..."
        $sudo_cmd apk add --no-cache py3-pillow >/dev/null 2>&1 || return 1
    elif command -v pacman >/dev/null 2>&1; then
        info "尝试通过 pacman 安装 python-pillow ..."
        $sudo_cmd pacman -Sy --noconfirm --needed python-pillow >/dev/null 2>&1 || return 1
    elif command -v zypper >/dev/null 2>&1; then
        info "尝试通过 zypper 安装 python3-Pillow ..."
        $sudo_cmd zypper --non-interactive install python3-Pillow >/dev/null 2>&1 || return 1
    else
        return 1
    fi
    return 0
}

ensure_pillow() {
    if [[ "$INSTALL_PILLOW" -eq 0 ]]; then
        info "已跳过 Pillow 安装（--no-pillow），仅使用纯标准库。"
        return 0
    fi

    if has_pillow "$PYTHON_BIN"; then
        local pil_ver
        pil_ver="$(get_pillow_version "$PYTHON_BIN")"
        ok "检测到已安装 Pillow${pil_ver:+ (${pil_ver})}（支持终端内联图片全格式解码）"
        return 0
    fi

    info "正在安装 Pillow（用于终端内联图片 WebP/JPEG/GIF/PNG 高清解码）..."

    # 1. If already using an isolated Python owned by nodeseek-cli (.python or .venv), install directly into it
    case "$PYTHON_BIN" in
        "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*)
            if pip_install_pillow_into_py "$PYTHON_BIN" && has_pillow "$PYTHON_BIN"; then
                rm -rf "${INSTALL_DIR}/.deps"
                local pil_ver
                pil_ver="$(get_pillow_version "$PYTHON_BIN")"
                ok "已在隔离环境中安装 Pillow${pil_ver:+ (${pil_ver})}"
                return 0
            fi
            warn "自动安装 Pillow 失败（nodeseek-cli 仍可正常使用，仅部分 WebP/JPEG 图片回退链接显示）。"
            warn "如需手动启用，可执行: ${PYTHON_BIN} -m pip install Pillow"
            return 0
            ;;
    esac

    # 2. For system Python, prefer an isolated virtualenv inside INSTALL_DIR/.venv (PEP 668 safe, root & non-root)
    local venv_dir="${INSTALL_DIR}/.venv"
    local venv_py="${venv_dir}/bin/python3"
    if ! is_python_310_plus "$venv_py"; then
        rm -rf "$venv_dir"
        "${PYTHON_BIN}" -m venv "$venv_dir" >/dev/null 2>&1 || rm -rf "$venv_dir"
    fi
    if is_python_310_plus "$venv_py" && pip_install_pillow_into_py "$venv_py" && has_pillow "$venv_py"; then
        rm -rf "${INSTALL_DIR}/.deps"
        PYTHON_BIN="$venv_py"
        local pil_ver
        pil_ver="$(get_pillow_version "$PYTHON_BIN")"
        ok "已在隔离虚拟环境 ${venv_dir} 中安装 Pillow${pil_ver:+ (${pil_ver})}"
        return 0
    fi
    if [[ -d "$venv_dir" ]] && ! has_pillow "$venv_py"; then
        rm -rf "$venv_dir"
    fi

    # 3. Fallback: install into isolated INSTALL_DIR/.deps via pip --target (works without python3-venv & under PEP 668)
    if "${PYTHON_BIN}" -m pip --version >/dev/null 2>&1; then
        local deps_dir="${INSTALL_DIR}/.deps"
        mkdir -p "$deps_dir"
        if ("${PYTHON_BIN}" -m pip install --quiet --disable-pip-version-check --prefer-binary --target "$deps_dir" "Pillow>=10.0" >/dev/null 2>&1 \
            || "${PYTHON_BIN}" -m pip install --quiet --disable-pip-version-check --prefer-binary --target "$deps_dir" Pillow >/dev/null 2>&1) \
            && has_pillow "$PYTHON_BIN"; then
            local pil_ver
            pil_ver="$(get_pillow_version "$PYTHON_BIN")"
            ok "已在隔离依赖目录 ${deps_dir} 中安装 Pillow${pil_ver:+ (${pil_ver})}"
            return 0
        fi
        rm -rf "$deps_dir"
    fi

    # 4. Fallback: system package manager (for minimal Linux VPS without python3-venv / pip)
    if try_install_system_pillow && has_pillow "$PYTHON_BIN"; then
        local pil_ver
        pil_ver="$(get_pillow_version "$PYTHON_BIN")"
        ok "已通过系统包管理器安装 Pillow${pil_ver:+ (${pil_ver})}"
        return 0
    fi

    # 5. Graceful degradation: never fail the whole CLI installation
    warn "自动安装 Pillow 失败（nodeseek-cli 仍可正常使用，仅部分 WebP/JPEG 图片回退链接显示）。"
    warn "如需手动启用，可安装 python3-pil 或在运行环境中执行: pip install Pillow"
    return 0
}

cleanup_systemd_units_fallback() {
    # Safety net: remove unit files and 0-byte persistent stamp files cleanly
    if [[ "$(id -u)" -eq 0 ]]; then
        if command -v systemctl >/dev/null 2>&1; then
            systemctl disable --now nodeseek-checkin.timer >/dev/null 2>&1 || true
        fi
        rm -f /etc/systemd/system/nodeseek-checkin.timer \
              /etc/systemd/system/nodeseek-checkin.service \
              /var/lib/systemd/timers/stamp-nodeseek-checkin.timer
        if command -v systemctl >/dev/null 2>&1; then
            systemctl daemon-reload >/dev/null 2>&1 || true
            systemctl reset-failed nodeseek-checkin.service nodeseek-checkin.timer >/dev/null 2>&1 || true
        fi
    else
        local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
        local stamp_file="${XDG_DATA_HOME:-$HOME/.local/share}/systemd/timers/stamp-nodeseek-checkin.timer"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user disable --now nodeseek-checkin.timer >/dev/null 2>&1 || true
        fi
        rm -f "${unit_dir}/nodeseek-checkin.timer" \
              "${unit_dir}/nodeseek-checkin.service" \
              "${stamp_file}"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user daemon-reload >/dev/null 2>&1 || true
            systemctl --user reset-failed nodeseek-checkin.service nodeseek-checkin.timer >/dev/null 2>&1 || true
        fi
    fi
}

do_uninstall() {
    info "正在卸载 nodeseek-cli ..."

    # Stop background auto-checkin timer (works even when BIN_DIR is not in PATH)
    local active_bin
    active_bin="$(command -v nodeseek 2>/dev/null || true)"
    if [[ -z "$active_bin" || "$active_bin" == "${BIN_DIR}/nodeseek" ]]; then
        if [[ -x "${BIN_DIR}/nodeseek" ]]; then
            "${BIN_DIR}/nodeseek" auto-checkin disable >/dev/null 2>&1 || true
        fi
        if [[ -z "$CUSTOM_BIN_DIR" ]]; then
            cleanup_systemd_units_fallback
        fi
    fi

    local removed_names=("${BIN_DIR}/nodeseek" "${BIN_DIR}/nscli")
    if [[ -L "${BIN_DIR}/ns" || -e "${BIN_DIR}/ns" ]]; then
        if grep -q "nodeseek_cli\.cli" "${BIN_DIR}/ns" 2>/dev/null; then
            rm -f "${BIN_DIR}/ns"
            removed_names+=("${BIN_DIR}/ns")
        fi
    fi
    rm -f "${BIN_DIR}/nodeseek" "${BIN_DIR}/nscli"
    ok "已移除命令入口: ${removed_names[*]}"

    if [[ -d "$INSTALL_DIR" && -d "$INSTALL_DIR/nodeseek_cli" ]]; then
        rm -rf "$INSTALL_DIR"
        ok "已移除安装目录（含隔离 Python / 依赖环境若有）: ${INSTALL_DIR}"
    fi

    if [[ "$PURGE" -eq 1 ]]; then
        local cfg_dir="${XDG_CONFIG_HOME:-$HOME/.config}/nodeseek-cli"
        local cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/nodeseek-cli"
        rm -rf "$cfg_dir" "$cache_dir"
        ok "已彻底清除本地配置、Cookie、日志与缓存目录"
    else
        warn "本地配置与日志已保留（如需彻底清除请加 --purge）。"
    fi
    ok "卸载完成。"
}

install_from_git() {
    local repo_url="https://github.com/${REPO}.git"
    if [[ -e "$INSTALL_DIR/.git" ]]; then
        info "检测到已有 Git 安装目录，正在拉取最新代码: ${INSTALL_DIR}"
        if ! git -C "$INSTALL_DIR" fetch "$repo_url" "$BRANCH" 2>/dev/null; then
            git -C "$INSTALL_DIR" fetch origin "$BRANCH" || return 1
        fi
        git -C "$INSTALL_DIR" checkout --quiet --force -B "$BRANCH" FETCH_HEAD || return 1
    else
        info "正在从 GitHub 克隆 ${REPO} (${BRANCH}) 到 ${INSTALL_DIR} ..."
        local saved_runtime=""
        local rt
        for rt in .python .venv .deps; do
            if [[ -d "${INSTALL_DIR}/${rt}" ]]; then
                [[ -z "$saved_runtime" ]] && saved_runtime="$(mktemp -d)"
                mv "${INSTALL_DIR}/${rt}" "${saved_runtime}/${rt}"
            fi
        done
        mkdir -p "$(dirname "$INSTALL_DIR")"
        rm -rf "$INSTALL_DIR"
        git clone --depth=1 --branch "$BRANCH" "$repo_url" "$INSTALL_DIR"
        if [[ -n "$saved_runtime" ]]; then
            for rt in .python .venv .deps; do
                if [[ -d "${saved_runtime}/${rt}" ]]; then
                    mv "${saved_runtime}/${rt}" "${INSTALL_DIR}/${rt}"
                fi
            done
            rm -rf "$saved_runtime"
        fi
    fi
    INSTALLED_METHOD="git"
}

install_from_tarball() {
    local tar_url="https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
    local tmp_dir
    tmp_dir="$(mktemp -d)"

    info "正在下载源码包 ${tar_url} ..."
    if ! download_file "$tar_url" "$tmp_dir/src.tar.gz"; then
        rm -rf "$tmp_dir"
        exit 1
    fi
    tar -xzf "$tmp_dir/src.tar.gz" -C "$tmp_dir"

    local extracted
    extracted="$(find "$tmp_dir" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    if [[ -z "$extracted" || ! -d "$extracted/nodeseek_cli" ]]; then
        rm -rf "$tmp_dir"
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
    rm -rf "$tmp_dir"
    INSTALLED_METHOD="tarball"
}

write_tarball_meta() {
    [[ "$INSTALLED_METHOD" == "tarball" ]] || return 0
    "${PYTHON_BIN}" - "$REPO" "$BRANCH" "$INSTALL_DIR" <<'PY'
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
    local use_deps=0
    if [[ -d "${INSTALL_DIR}/.deps" ]]; then
        case "$PYTHON_BIN" in
            "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*) ;;
            *) use_deps=1 ;;
        esac
    fi
    local installed_names=()
    for name in nodeseek ns nscli; do
        local target="${BIN_DIR}/${name}"
        # Never follow or clobber a foreign symlink/binary for short alias `ns`
        if [[ "$name" == "ns" ]] && { [[ -L "$target" ]] || [[ -e "$target" ]]; }; then
            if ! grep -q "nodeseek_cli\.cli" "$target" 2>/dev/null; then
                warn "检测到 ${target} 已存在且属于其他程序，已保留原命令；请使用 nodeseek 或 nscli 启动。"
                continue
            fi
        fi
        rm -f "$target"
        {
            printf '#!%s\n' "${PYTHON_BIN}"
            printf 'import sys\n\n'
            printf 'sys.path.insert(0, "%s")\n' "${INSTALL_DIR}"
            if [[ "$use_deps" -eq 1 ]]; then
                printf 'sys.path.insert(1, "%s/.deps")\n' "${INSTALL_DIR}"
            fi
            printf '\nfrom nodeseek_cli.cli import main\n\n'
            printf 'if __name__ == "__main__":\n'
            printf '    raise SystemExit(main())\n'
        } > "$target"
        chmod +x "$target"
        installed_names+=("${target}")
    done
    ok "已安装命令入口: ${installed_names[*]}"
}

main() {
    detect_default_dirs

    if [[ "$UNINSTALL" -eq 1 ]]; then
        do_uninstall
        exit 0
    fi

    if command -v git >/dev/null 2>&1; then
        if [[ -e "$INSTALL_DIR/.git" ]]; then
            install_from_git
        else
            install_from_git || {
                warn "git 克隆失败，自动回退为源码压缩包安装..."
                install_from_tarball
            }
        fi
    else
        install_from_tarball
    fi

    ensure_python
    ensure_pillow
    write_tarball_meta
    write_launchers

    local ver
    ver="$("${BIN_DIR}/nodeseek" --version 2>/dev/null || echo "nodeseek-cli")"
    ok "安装完成！当前版本: ${ver}"
    echo ""
    echo "常用命令:"
    echo "  nodeseek                       # 启动全屏交互界面（也可直接用 ns / nscli）"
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
