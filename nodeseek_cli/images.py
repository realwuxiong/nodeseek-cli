"""Native terminal image protocol support (Kitty / iTerm2 / Sixel) with optional Pillow decoding."""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import io
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nodeseek_cli.config import Config, get_cache_dir

MAX_IMAGE_BYTES = 15 * 1024 * 1024      # 15 MiB per image download limit
MAX_IMAGE_CACHE_BYTES = 50 * 1024 * 1024  # 50 MiB total local image cache cap
SUPPORTED_PROTOCOLS = ("auto", "kitty", "iterm2", "sixel", "off")


class ImageRenderError(Exception):
    """Raised when an image cannot be downloaded, decoded, or encoded."""


@dataclass
class FetchedImage:
    url: str
    data: bytes
    content_type: str
    fmt: str  # "png" | "jpeg" | "gif" | "webp" | "svg" | "unknown"
    width: int | None = None
    height: int | None = None
    cached: bool = False


def get_image_cache_dir() -> Path:
    return get_cache_dir() / "images"


def detect_image_format(data: bytes, content_type: str = "", url: str = "") -> str:
    """Sniff image format from magic bytes, falling back to Content-Type / extension."""
    head = data[:64]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if len(head) >= 12 and head[4:8] == b"ftyp" and any(b in head[8:24] for b in (b"avif", b"avis", b"mif1")):
        return "avif"
    if head.startswith(b"BM"):
        return "bmp"
    low_head = head.lstrip().lower()
    if low_head.startswith((b"<svg", b"<?xml")) and b"<svg" in data[:1024].lower():
        return "svg"
    ct = (content_type or "").lower()
    if "svg" in ct:
        return "svg"
    if "png" in ct:
        return "png"
    if "jpeg" in ct or "jpg" in ct:
        return "jpeg"
    if "webp" in ct:
        return "webp"
    if "gif" in ct:
        return "gif"
    path_low = urllib.parse.urlparse(url).path.lower()
    for ext, fmt in ((".png", "png"), (".jpg", "jpeg"), (".jpeg", "jpeg"), (".webp", "webp"), (".gif", "gif"), (".svg", "svg")):
        if path_low.endswith(ext):
            return fmt
    return "unknown"


# ── Terminal Protocol Detection & Probing ────────────────────────


def detect_image_protocol(
    mode: str = "auto",
    *,
    env: dict[str, str] | None = None,
    probed: str | None = None,
    is_tty: bool | None = None,
) -> str:
    """Resolve effective native image protocol: 'kitty' | 'iterm2' | 'sixel' | 'none'."""
    m = (mode or "auto").strip().lower()
    if m in ("off", "none", "disabled", "false", "0"):
        return "none"
    tty_ok = sys.stdout.isatty() if is_tty is None else bool(is_tty)
    if m in ("kitty", "iterm2", "sixel"):
        return m if tty_ok else "none"
    if not tty_ok:
        return "none"
    if probed in ("kitty", "iterm2", "sixel"):
        return probed

    environ = env if env is not None else os.environ
    term = (environ.get("TERM") or "").lower()
    term_prog = (environ.get("TERM_PROGRAM") or "").lower()
    lc_term = (environ.get("LC_TERMINAL") or "").lower()

    # Kitty Graphics Protocol (Kitty, Ghostty, Konsole)
    if (
        environ.get("KITTY_WINDOW_ID")
        or "kitty" in term
        or "ghostty" in term
        or term_prog in ("ghostty", "konsole", "kitty")
    ):
        return "kitty"

    # iTerm2 Inline Images Protocol (iTerm2, WezTerm, Tabby, Mintty, Rio, Hyper)
    if (
        term_prog in ("iterm.app", "wezterm", "tabby", "mintty", "rio")
        or lc_term == "iterm2"
        or environ.get("ITERM_SESSION_ID")
        or environ.get("WEZTERM_PANE")
        or environ.get("WEZTERM_EXECUTABLE")
    ):
        return "iterm2"

    # Sixel Graphics (foot, mlterm, contour, yaft, xterm-sixel, blackbox)
    if (
        any(k in term for k in ("sixel", "mlterm", "yaft", "foot"))
        or term_prog in ("foot", "contour", "blackbox")
    ):
        return "sixel"

    return "none"


def terminal_probe_sequences() -> bytes:
    """Return non-destructive query escape sequences for Kitty, iTerm2, and Sixel (DA1)."""
    # 1. Kitty graphics query (id=31, 1x1 RGB)
    # 2. iTerm2 ReportCellSize query
    # 3. Primary Device Attributes (DA1) for Sixel attribute 4
    return (
        b"\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\"
        b"\x1b]1337;ReportCellSize\x07"
        b"\x1b[c"
    )


def parse_image_probe_reply(reply: str) -> str | None:
    """Parse terminal reply payloads (from KeyReader or quick TTY probe) into protocol name."""
    if not reply:
        return None
    if "Gi=31" in reply and "OK" in reply:
        return "kitty"
    if "1337;ReportCellSize=" in reply:
        return "iterm2"
    # DA1 response: ESC [ ? <p1>;<p2>;... c  where param '4' means Sixel support
    m = re.search(r"\?([0-9;]+)c", reply)
    if m:
        params = m.group(1).split(";")
        if "4" in params:
            return "sixel"
    return None


def probe_terminal_image_protocol(timeout: float = 0.08) -> str | None:
    """Quick, non-blocking TTY probe for CLI mode when env vars don't reveal terminal graphics."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except termios.error:
        return None
    buf = bytearray()
    try:
        tty.setraw(fd)
        os.write(sys.stdout.fileno(), terminal_probe_sequences())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.005, deadline - time.monotonic())
            ready, _, _ = select.select([fd], [], [], rem)
            if not ready:
                break
            try:
                chunk = os.read(fd, 512)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            # DA1 ends with 'c' after '?' and is sent last, so once we see it we got all replies
            if b"?" in buf and buf.endswith(b"c"):
                break
    except OSError:
        return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except termios.error:
            pass

    if not buf:
        return None
    text = buf.decode("ascii", errors="ignore")
    # Prefer Kitty > iTerm2 > Sixel when a terminal supports multiple
    if "Gi=31" in text and "OK" in text:
        return "kitty"
    if "1337;ReportCellSize=" in text:
        return "iterm2"
    return parse_image_probe_reply(text)


def protocol_display_name(proto: str) -> str:
    return {
        "kitty": "Kitty Graphics",
        "iterm2": "iTerm2 Inline",
        "sixel": "Sixel",
        "none": "不支持/已关闭",
    }.get(proto, proto)


# ── Image Downloading & Caching ──────────────────────────────────


def _enforce_image_cache_limit(cache_dir: Path, max_bytes: int = MAX_IMAGE_CACHE_BYTES) -> None:
    if not cache_dir.exists():
        return
    files: list[tuple[float, int, Path]] = []
    total = 0
    for p in cache_dir.iterdir():
        if not p.is_file():
            continue
        try:
            st = p.stat()
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        except OSError:
            continue
    if total <= max_bytes:
        return
    files.sort(key=lambda x: x[0])  # oldest first
    target = int(max_bytes * 0.75)
    for _, sz, p in files:
        if total <= target:
            break
        try:
            p.unlink()
            total -= sz
        except OSError:
            pass


def fetch_image(
    url: str,
    config: Config,
    *,
    timeout: int = 15,
    use_cache: bool = True,
) -> FetchedImage:
    """Download an image with disk caching, reusing proxy/UA/Referer."""
    clean_url = (url or "").strip()
    if not clean_url or not clean_url.startswith(("http://", "https://")):
        raise ImageRenderError(f"不支持的图片地址: {clean_url}")

    cache_dir = get_image_cache_dir()
    key = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:32]
    cache_path = cache_dir / f"{key}.bin"

    if use_cache and cache_path.exists():
        try:
            data = cache_path.read_bytes()
            if data:
                fmt = detect_image_format(data, url=clean_url)
                if not (fmt == "unknown" and data.lstrip().lower().startswith((b"<!doctype", b"<html"))):
                    os.utime(cache_path, None)
                    return FetchedImage(url=clean_url, data=data, content_type="", fmt=fmt, cached=True)
        except OSError:
            pass

    handlers: list[urllib.request.BaseHandler] = []
    proxy = config.effective_proxy()
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    base_headers = {
        "User-Agent": config.effective_user_agent(),
        # Omit image/avif so CDNs serve widely-supported PNG/JPEG/WebP instead of AVIF
        "Accept": "image/png,image/jpeg,image/webp,image/gif,*/*;q=0.8",
    }
    parsed_img = urllib.parse.urlparse(clean_url)
    img_origin = f"{parsed_img.scheme}://{parsed_img.netloc}/" if parsed_img.scheme and parsed_img.netloc else ""
    header_attempts = [
        {**base_headers, "Referer": f"{config.base_url}/"},
        dict(base_headers),  # Retry without Referer for anti-hotlink hosts (e.g. Sina/Weibo/OSS)
    ]
    if img_origin and img_origin.rstrip("/") != config.base_url.rstrip("/"):
        header_attempts.append({**base_headers, "Referer": img_origin})

    data = b""
    ct = ""
    last_http_err: urllib.error.HTTPError | None = None
    for idx_attempt, headers in enumerate(header_attempts):
        req = urllib.request.Request(clean_url, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                ct = resp.headers.get("Content-Type") or ""
                chunks: list[bytes] = []
                total = 0
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > MAX_IMAGE_BYTES:
                        raise ImageRenderError(f"图片超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 大小限制")
                    chunks.append(buf)
                data = b"".join(chunks)
                last_http_err = None
                break
        except urllib.error.HTTPError as exc:
            last_http_err = exc
            if exc.code in (401, 403) and idx_attempt + 1 < len(header_attempts):
                continue
            raise ImageRenderError(f"下载图片失败（HTTP {exc.code}）") from exc
        except urllib.error.URLError as exc:
            raise ImageRenderError(f"下载图片失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ImageRenderError("下载图片超时") from exc
    if last_http_err is not None:
        raise ImageRenderError(f"下载图片失败（HTTP {last_http_err.code}）") from last_http_err

    if not data:
        raise ImageRenderError("图片响应为空")

    fmt = detect_image_format(data, content_type=ct, url=clean_url)
    if fmt == "unknown" and ("text/html" in ct.lower() or data.lstrip().lower().startswith((b"<!doctype", b"<html"))):
        raise ImageRenderError("目标返回了网页而非图片（可能需要浏览器验证）")

    if use_cache:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(data)
            _enforce_image_cache_limit(cache_dir)
        except OSError:
            pass

    return FetchedImage(url=clean_url, data=data, content_type=ct, fmt=fmt, cached=False)


# ── Decoding / Resizing / PNG Encoding (Pillow + ctypes fallback) ─


def has_pillow() -> bool:
    try:
        import PIL.Image  # noqa: F401
        return True
    except ImportError:
        return False


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Minimal pure-Python RGBA -> PNG encoder using stdlib zlib."""
    if width <= 0 or height <= 0:
        raise ImageRenderError("无效的图片尺寸")
    stride = width * 4
    if len(rgba) < stride * height:
        raise ImageRenderError("RGBA 像素数据长度不匹配")

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        row_start = y * stride
        raw_rows.extend(rgba[row_start : row_start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8-bit RGBA
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _resize_rgba_nearest(width: int, height: int, rgba: bytes, max_w: int, max_h: int) -> tuple[int, int, bytes]:
    """Pure-Python proportional downscale when Pillow is unavailable."""
    if width <= max_w and height <= max_h:
        return width, height, rgba
    scale = min(max_w / max(1, width), max_h / max(1, height))
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    out = bytearray(new_w * new_h * 4)
    for ny in range(new_h):
        sy = min(height - 1, int(ny * height / new_h))
        src_row = sy * width * 4
        dst_row = ny * new_w * 4
        for nx in range(new_w):
            sx = min(width - 1, int(nx * width / new_w))
            sp = src_row + sx * 4
            dp = dst_row + nx * 4
            out[dp : dp + 4] = rgba[sp : sp + 4]
    return new_w, new_h, bytes(out)


def _extract_webp_first_frame(data: bytes) -> bytes | None:
    """Extract first frame from an animated WebP (VP8X + ANMF) as a standalone static WebP."""
    if len(data) < 28 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    pos = 12
    n = len(data)
    while pos + 8 <= n:
        fourcc = data[pos : pos + 4]
        chunk_len = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        payload_start = pos + 8
        payload_end = payload_start + chunk_len
        if payload_end > n:
            break
        if fourcc == b"ANMF" and chunk_len > 16:
            # Skip 16-byte ANMF header -> remaining bytes are sub-chunks (optional ALPH + VP8/VP8L)
            sub = data[payload_start + 16 : payload_end]
            # Parse sub-chunks to find VP8 / VP8L (and optional ALPH)
            spos = 0
            vp8_chunk: bytes | None = None
            alph_chunk: bytes | None = None
            while spos + 8 <= len(sub):
                sfcc = sub[spos : spos + 4]
                slen = struct.unpack("<I", sub[spos + 4 : spos + 8])[0]
                send = spos + 8 + slen + (slen & 1)
                if spos + 8 + slen > len(sub):
                    break
                raw_chunk = sub[spos : min(len(sub), send)]
                if sfcc == b"ALPH":
                    alph_chunk = raw_chunk
                elif sfcc in (b"VP8 ", b"VP8L"):
                    vp8_chunk = raw_chunk
                    break
                spos = send
            if vp8_chunk is not None:
                if alph_chunk is not None:
                    # Build a minimal VP8X static container with alpha flag (0x10)
                    # Frame width-1 / height-1 are 24-bit little-endian at ANMF offset 6..12
                    w_minus1 = sub_w = data[payload_start + 6 : payload_start + 9]
                    h_minus1 = sub_h = data[payload_start + 9 : payload_start + 12]
                    vp8x_body = b"\x10\x00\x00\x00" + w_minus1 + h_minus1
                    body = b"VP8X" + struct.pack("<I", 10) + vp8x_body + alph_chunk + vp8_chunk
                else:
                    body = vp8_chunk
                return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
        pos = payload_end + (chunk_len & 1)
    return None


def _decode_webp_ctypes(data: bytes) -> tuple[int, int, bytes] | None:
    libname = ctypes.util.find_library("webp")
    if not libname:
        return None
    try:
        lib = ctypes.CDLL(libname)
        lib.WebPDecodeRGBA.argtypes = [
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.WebPDecodeRGBA.restype = ctypes.c_void_p
        lib.WebPFree.argtypes = [ctypes.c_void_p]
        lib.WebPFree.restype = None

        candidates = [data]
        first_frame = _extract_webp_first_frame(data)
        if first_frame is not None:
            candidates.append(first_frame)

        for blob in candidates:
            w = ctypes.c_int(0)
            h = ctypes.c_int(0)
            ptr = lib.WebPDecodeRGBA(blob, len(blob), ctypes.byref(w), ctypes.byref(h))
            if ptr and w.value > 0 and h.value > 0:
                try:
                    rgba = ctypes.string_at(ptr, w.value * h.value * 4)
                finally:
                    lib.WebPFree(ptr)
                return w.value, h.value, rgba
        return None
    except Exception:
        return None


def _decode_gdk_pixbuf_ctypes(data: bytes) -> tuple[int, int, bytes] | None:
    libname = ctypes.util.find_library("gdk_pixbuf-2.0")
    gobj_name = ctypes.util.find_library("gobject-2.0")
    if not libname or not gobj_name:
        return None
    tmp_path = ""
    try:
        gdk = ctypes.CDLL(libname)
        gobj = ctypes.CDLL(gobj_name)

        gdk.gdk_pixbuf_new_from_file.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        gdk.gdk_pixbuf_new_from_file.restype = ctypes.c_void_p
        gdk.gdk_pixbuf_get_width.argtypes = [ctypes.c_void_p]
        gdk.gdk_pixbuf_get_width.restype = ctypes.c_int
        gdk.gdk_pixbuf_get_height.argtypes = [ctypes.c_void_p]
        gdk.gdk_pixbuf_get_height.restype = ctypes.c_int
        gdk.gdk_pixbuf_get_n_channels.argtypes = [ctypes.c_void_p]
        gdk.gdk_pixbuf_get_n_channels.restype = ctypes.c_int
        gdk.gdk_pixbuf_get_rowstride.argtypes = [ctypes.c_void_p]
        gdk.gdk_pixbuf_get_rowstride.restype = ctypes.c_int
        gdk.gdk_pixbuf_get_pixels.argtypes = [ctypes.c_void_p]
        gdk.gdk_pixbuf_get_pixels.restype = ctypes.c_void_p
        gobj.g_object_unref.argtypes = [ctypes.c_void_p]
        gobj.g_object_unref.restype = None

        with tempfile.NamedTemporaryFile(prefix="nsimg-", delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name

        pb = gdk.gdk_pixbuf_new_from_file(tmp_path.encode("utf-8"), None)
        if not pb:
            return None
        try:
            w = gdk.gdk_pixbuf_get_width(pb)
            h = gdk.gdk_pixbuf_get_height(pb)
            ch = gdk.gdk_pixbuf_get_n_channels(pb)
            stride = gdk.gdk_pixbuf_get_rowstride(pb)
            px_ptr = gdk.gdk_pixbuf_get_pixels(pb)
            if not px_ptr or w <= 0 or h <= 0 or ch not in (3, 4):
                return None
            raw = ctypes.string_at(px_ptr, stride * h)
        finally:
            gobj.g_object_unref(pb)

        if ch == 4 and stride == w * 4:
            return w, h, raw
        out = bytearray(w * h * 4)
        for y in range(h):
            row_off = y * stride
            dst_off = y * w * 4
            if ch == 4:
                out[dst_off : dst_off + w * 4] = raw[row_off : row_off + w * 4]
            else:
                for x in range(w):
                    sp = row_off + x * 3
                    dp = dst_off + x * 4
                    out[dp] = raw[sp]
                    out[dp + 1] = raw[sp + 1]
                    out[dp + 2] = raw[sp + 2]
                    out[dp + 3] = 255
        return w, h, bytes(out)
    except Exception:
        return None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _convert_to_png_subprocess(
    data: bytes,
    *,
    max_width: int = 1200,
    max_height: int = 900,
) -> bytes | None:
    """Zero-dependency fallback to convert JPEG/WebP/GIF/BMP -> PNG via OS tools (macOS sips / ffmpeg / magick)."""
    sips = shutil.which("sips")
    magick = shutil.which("magick") or shutil.which("convert")
    ffmpeg = shutil.which("ffmpeg")
    if not (sips or magick or ffmpeg):
        return None
    tmp_in = ""
    tmp_out = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="nsimg-in-", delete=False) as fin:
            fin.write(data)
            tmp_in = fin.name
        with tempfile.NamedTemporaryFile(prefix="nsimg-out-", suffix=".png", delete=False) as fout:
            tmp_out = fout.name

        max_dim = max(160, min(max_width, max_height))
        if sips:
            cmd = [sips, "-s", "format", "png", "-Z", str(max(max_width, max_height)), tmp_in, "--out", tmp_out]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            if res.returncode == 0:
                out_bytes = Path(tmp_out).read_bytes()
                if out_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    return out_bytes
        if magick:
            cmd = [magick, f"{tmp_in}[0]", "-auto-orient", "-resize", f"{max_width}x{max_height}>", f"png:{tmp_out}"]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            if res.returncode == 0:
                out_bytes = Path(tmp_out).read_bytes()
                if out_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    return out_bytes
        if ffmpeg:
            vf = f"scale='min({max_width},iw)':'min({max_height},ih)':force_original_aspect_ratio=decrease"
            cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", tmp_in, "-frames:v", "1", "-vf", vf, tmp_out]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            if res.returncode == 0:
                out_bytes = Path(tmp_out).read_bytes()
                if out_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    return out_bytes
        _ = max_dim
        return None
    except Exception:
        return None
    finally:
        for p in (tmp_in, tmp_out):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def decode_image_rgba(
    data: bytes,
    *,
    fmt: str = "",
    max_width: int = 1200,
    max_height: int = 900,
) -> tuple[int, int, bytes]:
    """Decode PNG/JPEG/WebP/GIF bytes into resized (width, height, rgba_bytes).

    Prefers Pillow when installed; falls back to system libwebp / gdk-pixbuf via ctypes.
    """
    detected = fmt or detect_image_format(data)
    if detected == "svg":
        raise ImageRenderError("SVG 矢量图暂不支持终端像素渲染，请点击上方链接查看")

    # 1. Pillow (best quality, EXIF orientation, all formats including CMYK/progressive/truncated JPEGs)
    try:
        from PIL import Image, ImageFile, ImageOps

        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(io.BytesIO(data)) as img:
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
            if img.mode != "RGBA":
                img = img.convert("RGBA")
            if img.width > max_width or img.height > max_height:
                img.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
            return img.width, img.height, img.tobytes()
    except ImportError:
        pass
    except Exception as exc:
        raise ImageRenderError(f"Pillow 解码图片失败: {exc}") from exc

    # 2. System libwebp via ctypes (handles NodeSeek's cdn.nodeimage.com WebP images!)
    if detected == "webp":
        res = _decode_webp_ctypes(data)
        if res is not None:
            w, h, rgba = res
            return _resize_rgba_nearest(w, h, rgba, max_width, max_height)

    # 3. System gdk-pixbuf via ctypes (handles PNG/JPEG/GIF/WebP on Linux desktops/servers)
    res = _decode_gdk_pixbuf_ctypes(data)
    if res is not None:
        w, h, rgba = res
        return _resize_rgba_nearest(w, h, rgba, max_width, max_height)

    raise ImageRenderError(
        f"当前环境无法解码 {detected.upper()} 图片，请安装可选依赖 `pip install Pillow` 后重试"
    )


def prepare_png_bytes(
    data: bytes,
    *,
    fmt: str = "",
    max_width: int = 1200,
    max_height: int = 900,
) -> bytes:
    """Return PNG bytes suitable for Kitty / iTerm2 protocols."""
    detected = fmt or detect_image_format(data)
    if detected == "svg":
        raise ImageRenderError("SVG 矢量图暂不支持终端像素渲染，请点击上方链接查看")

    # Fast path: if already PNG and Pillow is absent (or size is reasonable), pass through directly
    if detected == "png" and not has_pillow():
        return data

    # If Pillow is installed, resize oversized PNGs/JPEGs/WebPs smoothly to PNG
    try:
        from PIL import Image, ImageFile, ImageOps

        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(io.BytesIO(data)) as img:
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
            if detected == "png" and img.width <= max_width and img.height <= max_height:
                return data
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
            elif img.mode != "RGB":
                img = img.convert("RGB")
            if img.width > max_width or img.height > max_height:
                img.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except ImportError:
        pass
    except Exception as exc:
        if detected == "png":
            return data
        raise ImageRenderError(f"转换 PNG 失败: {exc}") from exc

    # No Pillow: try OS converter (macOS sips / magick / ffmpeg) first, then ctypes fallback
    converted = _convert_to_png_subprocess(data, max_width=max_width, max_height=max_height)
    if converted is not None:
        return converted

    w, h, rgba = decode_image_rgba(data, fmt=detected, max_width=max_width, max_height=max_height)
    return encode_png_rgba(w, h, rgba)


# ── Protocol Encoders (Kitty / iTerm2 / Sixel) ───────────────────


def _wrap_tmux_passthrough(seq: str, *, env: dict[str, str] | None = None) -> str:
    environ = env if env is not None else os.environ
    if not environ.get("TMUX"):
        return seq
    doubled = seq.replace("\x1b", "\x1b\x1b")
    return f"\x1bPtmux;{doubled}\x1b\\"


def clear_kitty_images(*, env: dict[str, str] | None = None) -> str:
    """Return Kitty Graphics delete-all escape sequence."""
    return _wrap_tmux_passthrough("\x1b_Ga=d,d=A,q=2\x1b\\", env=env)


def encode_kitty_png(
    png_bytes: bytes,
    *,
    cols: int | None = None,
    rows: int | None = None,
    image_id: int | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Encode PNG bytes into Kitty Graphics Protocol chunked APC sequence."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    chunk_size = 4096
    chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)] or [""]
    parts: list[str] = []
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            params = ["a=T", "f=100", "q=2"]
            if cols and cols > 0:
                params.append(f"c={int(cols)}")
            if rows and rows > 0:
                params.append(f"r={int(rows)}")
            if image_id and image_id > 0:
                params.append(f"i={int(image_id)}")
            params.append(f"m={more}")
            hdr = ",".join(params)
        else:
            hdr = f"m={more}"
        parts.append(_wrap_tmux_passthrough(f"\x1b_G{hdr};{chunk}\x1b\\", env=env))
    return "".join(parts)


def encode_iterm2_image(
    img_bytes: bytes,
    *,
    filename: str = "image.png",
    cols: int | None = None,
    rows: int | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Encode image bytes into iTerm2 OSC 1337 inline image escape sequence."""
    b64_data = base64.b64encode(img_bytes).decode("ascii")
    b64_name = base64.b64encode(filename.encode("utf-8")).decode("ascii")
    params = [
        f"name={b64_name}",
        f"size={len(img_bytes)}",
        "inline=1",
        "preserveAspectRatio=1",
    ]
    if cols and cols > 0:
        params.append(f"width={int(cols)}")
    if rows and rows > 0:
        params.append(f"height={int(rows)}")
    seq = f"\x1b]1337;File={';'.join(params)}:{b64_data}\x07"
    return _wrap_tmux_passthrough(seq, env=env)


def _rle_sixel(chars: list[str]) -> str:
    if not chars:
        return ""
    out: list[str] = []
    prev = chars[0]
    cnt = 1
    for ch in chars[1:]:
        if ch == prev:
            cnt += 1
        else:
            out.append(f"!{cnt}{prev}" if cnt >= 4 else prev * cnt)
            prev = ch
            cnt = 1
    out.append(f"!{cnt}{prev}" if cnt >= 4 else prev * cnt)
    return "".join(out)


def encode_sixel_rgba(
    width: int,
    height: int,
    rgba: bytes,
    *,
    env: dict[str, str] | None = None,
) -> str:
    """Encode RGBA pixels into a valid Sixel DCS sequence (uses Pillow quantizer if available)."""
    palette_rgb: list[tuple[int, int, int]] = []
    indexed: bytes

    used_pillow = False
    try:
        from PIL import Image

        im = Image.frombytes("RGBA", (width, height), rgba)
        # Composite onto neutral dark background for transparency
        bg = Image.new("RGBA", (width, height), (24, 24, 24, 255))
        comp = Image.alpha_composite(bg, im).convert("RGB")
        quant = comp.quantize(colors=256, method=Image.Quantize.MEDIANCUT)
        raw_pal = quant.getpalette() or []
        n_colors = min(256, len(raw_pal) // 3)
        for ci in range(n_colors):
            palette_rgb.append((raw_pal[ci * 3], raw_pal[ci * 3 + 1], raw_pal[ci * 3 + 2]))
        indexed = quant.tobytes()
        used_pillow = True
    except Exception:
        used_pillow = False

    if not used_pillow:
        # 6x6x6 RGB cube (216 colors) fast pure-Python quantization
        levels = (0, 51, 102, 153, 204, 255)
        for r in levels:
            for g in levels:
                for b in levels:
                    palette_rgb.append((r, g, b))
        idx_buf = bytearray(width * height)
        for i in range(width * height):
            p = i * 4
            r_q = (rgba[p] * 5 + 127) // 255
            g_q = (rgba[p + 1] * 5 + 127) // 255
            b_q = (rgba[p + 2] * 5 + 127) // 255
            idx_buf[i] = r_q * 36 + g_q * 6 + b_q
        indexed = bytes(idx_buf)

    parts: list[str] = [f'\x1bP0;1q"1;1;{width};{height}']
    for ci, (r, g, b) in enumerate(palette_rgb):
        parts.append(f"#{ci};2;{r * 100 // 255};{g * 100 // 255};{b * 100 // 255}")

    # Encode bands of 6 rows
    for y0 in range(0, height, 6):
        band_h = min(6, height - y0)
        # Find colors actually used in this 6-row band
        used_colors: set[int] = set()
        rows_slice = [indexed[(y0 + dy) * width : (y0 + dy + 1) * width] for dy in range(band_h)]
        for rbytes in rows_slice:
            used_colors.update(rbytes)

        first_color = True
        for ci in sorted(used_colors):
            if not first_color:
                parts.append("$")  # Carriage return to start of same 6-row band
            first_color = False
            sixel_chars: list[str] = []
            for x in range(width):
                bits = 0
                for dy in range(band_h):
                    if rows_slice[dy][x] == ci:
                        bits |= 1 << dy
                sixel_chars.append(chr(63 + bits))
            # Trim trailing empty '?' (zero bits) to shrink payload
            while sixel_chars and sixel_chars[-1] == "?":
                sixel_chars.pop()
            if sixel_chars:
                parts.append(f"#{ci}{_rle_sixel(sixel_chars)}")
        if y0 + 6 < height:
            parts.append("-")  # Graphics newline (advance 6 pixels)

    parts.append("\x1b\\")
    return _wrap_tmux_passthrough("".join(parts), env=env)


@dataclass
class EncodedImage:
    protocol: str
    payload: str
    cols: int
    rows: int
    fmt: str
    size_bytes: int
    cached: bool = False


def get_image_dimensions(data: bytes, fmt: str = "") -> tuple[int, int] | None:
    """Fast header-only image dimension parser for PNG, GIF, WebP, and JPEG."""
    detected = fmt or detect_image_format(data)
    n = len(data)
    if detected == "png" and n >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if (w > 0 and h > 0) else None

    if detected == "gif" and n >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if (w > 0 and h > 0) else None

    if detected == "webp" and n >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h) if (w > 0 and h > 0) else None
        if chunk == b"VP8 " and n >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            return (w, h) if (w > 0 and h > 0) else None
        if chunk == b"VP8L" and n >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if (w > 0 and h > 0) else None

    if detected == "jpeg" and n >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (w, h) if (w > 0 and h > 0) else None
                break
            i += seg_len

    # Fallback via Pillow if available
    try:
        from PIL import Image, ImageFile, ImageOps

        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(io.BytesIO(data)) as im:
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            return im.width, im.height
    except Exception:
        return None


def _png_dimensions(png_bytes: bytes) -> tuple[int, int] | None:
    return get_image_dimensions(png_bytes, fmt="png")


def _fit_cell_box(img_w: int, img_h: int, max_cols: int, max_rows: int) -> tuple[int, int]:
    """Compute aspect-ratio-preserving (cols, rows) fitting inside max_cols x max_rows (assuming ~1:2 cell ratio)."""
    if img_w <= 0 or img_h <= 0:
        return max(1, max_cols), max(1, max_rows)
    # Typical terminal font cell aspect: height ~= 2.0 * width
    aspect_cells = (img_w / img_h) * 2.0
    cols = max_cols
    rows = max(1, int(round(cols / aspect_cells)))
    if rows > max_rows:
        rows = max_rows
        cols = max(1, int(round(rows * aspect_cells)))
    return max(1, min(max_cols, cols)), max(1, min(max_rows, rows))


def encode_image_with_metrics(
    fetched: FetchedImage,
    protocol: str,
    *,
    max_cols: int = 72,
    max_rows: int = 24,
    filename: str = "image.png",
    env: dict[str, str] | None = None,
) -> EncodedImage:
    """Convert a FetchedImage into native terminal escape sequence + exact cell dimensions."""
    if protocol not in ("kitty", "iterm2", "sixel"):
        raise ImageRenderError(f"当前终端不支持原生图片协议（{protocol}）")
    if fetched.fmt == "svg":
        raise ImageRenderError("SVG 矢量图暂不支持原生像素渲染，请直接打开链接查看")

    # Estimate pixel bounds (~9px wide x 18px tall per character cell)
    max_px_w = max(160, min(1400, int(max_cols) * 10))
    max_px_h = max(120, min(1000, int(max_rows) * 20))

    if protocol == "kitty":
        png_bytes = prepare_png_bytes(
            fetched.data,
            fmt=fetched.fmt,
            max_width=max_px_w,
            max_height=max_px_h,
        )
        dims = get_image_dimensions(png_bytes, fmt="png")
        if dims:
            fit_cols, fit_rows = _fit_cell_box(dims[0], dims[1], max_cols, max_rows)
        else:
            fit_cols, fit_rows = max_cols, max_rows
        seq = encode_kitty_png(png_bytes, cols=fit_cols, rows=fit_rows, env=env)
        return EncodedImage(
            protocol=protocol,
            payload=seq,
            cols=fit_cols,
            rows=fit_rows,
            fmt=fetched.fmt,
            size_bytes=len(fetched.data),
            cached=fetched.cached,
        )

    if protocol == "iterm2":
        # iTerm2 natively supports PNG/JPEG/GIF; convert WebP (or oversized images if Pillow present) to PNG
        if fetched.fmt in ("png", "jpeg", "gif") and not has_pillow():
            img_bytes = fetched.data
            out_name = filename
            dims = get_image_dimensions(img_bytes, fmt=fetched.fmt)
        else:
            try:
                img_bytes = prepare_png_bytes(
                    fetched.data,
                    fmt=fetched.fmt,
                    max_width=max_px_w,
                    max_height=max_px_h,
                )
                out_name = filename if filename.lower().endswith(".png") else f"{filename}.png"
                dims = get_image_dimensions(img_bytes, fmt="png")
            except ImageRenderError:
                if fetched.fmt in ("png", "jpeg", "gif"):
                    img_bytes = fetched.data
                    out_name = filename
                    dims = get_image_dimensions(img_bytes, fmt=fetched.fmt)
                else:
                    raise
        if dims:
            fit_cols, fit_rows = _fit_cell_box(dims[0], dims[1], max_cols, max_rows)
        else:
            fit_cols, fit_rows = max_cols, max_rows
        seq = encode_iterm2_image(img_bytes, filename=out_name, cols=fit_cols, rows=fit_rows, env=env)
        return EncodedImage(
            protocol=protocol,
            payload=seq,
            cols=fit_cols,
            rows=fit_rows,
            fmt=fetched.fmt,
            size_bytes=len(fetched.data),
            cached=fetched.cached,
        )

    # Sixel requires decoded RGB/RGBA pixels sized directly to target pixel bounds
    sixel_w = min(800, max_px_w)
    sixel_h = min(600, max_px_h)
    w, h, rgba = decode_image_rgba(fetched.data, fmt=fetched.fmt, max_width=sixel_w, max_height=sixel_h)
    fit_cols, fit_rows = _fit_cell_box(w, h, max_cols, max_rows)
    seq = encode_sixel_rgba(w, h, rgba, env=env)
    return EncodedImage(
        protocol=protocol,
        payload=seq,
        cols=fit_cols,
        rows=fit_rows,
        fmt=fetched.fmt,
        size_bytes=len(fetched.data),
        cached=fetched.cached,
    )


def encode_image_for_protocol(
    fetched: FetchedImage,
    protocol: str,
    *,
    max_cols: int = 72,
    max_rows: int = 24,
    filename: str = "image.png",
    env: dict[str, str] | None = None,
) -> str:
    """Convert a FetchedImage into the native terminal escape sequence for the requested protocol."""
    return encode_image_with_metrics(
        fetched,
        protocol,
        max_cols=max_cols,
        max_rows=max_rows,
        filename=filename,
        env=env,
    ).payload
