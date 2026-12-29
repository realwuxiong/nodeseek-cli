"""Shared HTTP policy for forum sessions and public downloads."""

from __future__ import annotations

import http.client
import urllib.request
from typing import Any, Literal
from urllib.parse import urlsplit

RedirectPolicy = Literal["same-origin", "public", "none"]


def valid_header_value(value: str) -> bool:
    """Reject control characters and values that http.client cannot encode."""
    return value.isprintable() and all(ord(ch) <= 255 for ch in value)


def read_bounded(response: Any, limit: int) -> bytes:
    """Read at most limit + 1 bytes, rejecting silently truncated fixed-size bodies."""
    data = response.read(limit + 1)
    size = response.headers.get("Content-Length", "")
    if (
        len(data) <= limit
        and size.isdecimal()
        and not response.headers.get("Transfer-Encoding")
        and len(data) < int(size)
    ):
        raise http.client.IncompleteRead(data, int(size) - len(data))
    return data


def http_origin(url: str) -> tuple[str, str, int]:
    """Compare the destination urllib will use, including non-default ports."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or "%" in parts.netloc
        or "\\" in parts.netloc
        or any(ch.isspace() or ord(ch) < 32 for ch in url)
    ):
        raise ValueError("无效的 HTTP(S) 地址")
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, port


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, policy: RedirectPolicy) -> None:
        self.policy = policy

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.policy == "none" or req.get_method() not in ("GET", "HEAD"):
            return None
        try:
            source = http_origin(req.full_url)
            target = http_origin(newurl)
        except ValueError:
            return None
        if source[0] == "https" and target[0] != "https":
            return None
        if source != target and self.policy != "public":
            return None

        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            # ProxyHandler decides whether to attach credentials again for this hop.
            redirected.remove_header("Proxy-authorization")
            if source != target:
                for name, _ in redirected.header_items():
                    if name.lower() not in ("accept", "accept-encoding"):
                        redirected.remove_header(name)
        return redirected


def build_opener(
    proxy: str = "", *, redirects: RedirectPolicy = "same-origin"
) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_RedirectHandler(redirects)]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    # Only send headers selected for this destination, without the interpreter version.
    opener.addheaders = []
    return opener
