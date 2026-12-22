"""Rich ANSI Markdown renderer for terminal CLI and TUI post/message display."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from nodeseek_cli.parsers import PostImage, is_sticker_image, sanitize_ansi_sgr_line, unwrap_nodeseek_url

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
ITALIC = "\x1b[3m"
UNDERLINE = "\x1b[4m"
STRIKE = "\x1b[9m"


@dataclass(frozen=True)
class MarkdownPalette:
    """Color/style tokens used to render Markdown in CLI or TUI themes."""

    enabled: bool = True
    text: str = ""
    muted: str = "\x1b[2m"
    divider: str = "\x1b[90m"
    heading1: str = "\x1b[1m\x1b[36m"
    heading2: str = "\x1b[1m\x1b[36m"
    heading3: str = "\x1b[1m\x1b[34m"
    heading4: str = "\x1b[1m\x1b[35m"
    link: str = "\x1b[34m"
    code_inline: str = "\x1b[33m"
    code_block: str = "\x1b[36m"
    code_border: str = "\x1b[90m"
    quote_bar: str = "\x1b[36m"
    quote_text: str = "\x1b[2m"
    list_bullet: str = "\x1b[36m"
    table_border: str = "\x1b[90m"
    table_header: str = "\x1b[1m\x1b[36m"
    mention: str = "\x1b[32m"
    sticker: str = "\x1b[33m"
    image_badge: str = "\x1b[1m\x1b[35m"
    image_hint: str = "\x1b[36m"


CLI_PALETTE_COLOR = MarkdownPalette(enabled=True)
CLI_PALETTE_PLAIN = MarkdownPalette(
    enabled=False,
    text="",
    muted="",
    divider="",
    heading1="",
    heading2="",
    heading3="",
    heading4="",
    link="",
    code_inline="",
    code_block="",
    code_border="",
    quote_bar="",
    quote_text="",
    list_bullet="",
    table_border="",
    table_header="",
    mention="",
    sticker="",
    image_badge="",
    image_hint="",
)


@dataclass
class RenderedLine:
    """One terminal output line, optionally bound to an image card."""

    text: str
    image: PostImage | None = None


# Matches SGR (\x1b[...m) or OSC 8 hyperlinks (\x1b]8;;...\x1b\\ or \x07)
_ANSI_TOKEN_RE = re.compile(r"(\x1b\[[0-9;]*m|\x1b\]8;[^;\x07\x1b]*;[^\x07\x1b]*(?:\x1b\\|\x07))")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})\s*([^\s`~]*)\s*$")
_QUOTE_RE = re.compile(r"^((?:>\s*)+)(.*)$")
_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?$|^\|?\s*:?-{2,}:?\s*\|$")
_MD_IMAGE_STANDALONE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>)\]]+")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_\u4e00-\u9fff-]{1,32}")


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("F", "W") else 1


def strip_ansi(text: str) -> str:
    return _ANSI_TOKEN_RE.sub("", text)


def visible_width(text: str) -> int:
    return sum(_char_width(ch) for ch in strip_ansi(text))


def _osc8_link(url: str, label: str, *, enabled: bool) -> str:
    if not enabled or not url:
        return label
    safe_url = url.replace("\x1b", "").replace("\x07", "")
    return f"\x1b]8;;{safe_url}\x1b\\{label}\x1b]8;;\x1b\\"


def _wrap_ansi(
    styled_text: str,
    max_width: int,
    *,
    first_prefix: str = "",
    cont_prefix: str = "",
    enabled: bool = True,
) -> list[str]:
    """Wrap ANSI-styled text cleanly to max_width columns while preserving SGR and OSC 8 across breaks."""
    first_w = visible_width(first_prefix)
    cont_w = visible_width(cont_prefix)
    avail_first = max(10, max_width - first_w)
    avail_cont = max(10, max_width - cont_w)

    tokens = _ANSI_TOKEN_RE.split(styled_text)
    lines: list[str] = []
    cur_parts: list[str] = [first_prefix]
    cur_w = 0
    limit = avail_first

    active_sgr: list[str] = []
    active_osc8: str = ""

    def flush_line() -> None:
        nonlocal cur_parts, cur_w, limit
        if enabled:
            if active_osc8:
                cur_parts.append("\x1b]8;;\x1b\\")
            if active_sgr:
                cur_parts.append(RESET)
        lines.append("".join(cur_parts))
        cur_parts = [cont_prefix]
        if enabled:
            if active_sgr:
                cur_parts.extend(active_sgr)
            if active_osc8:
                cur_parts.append(active_osc8)
        cur_w = 0
        limit = avail_cont

    for idx, tok in enumerate(tokens):
        if not tok:
            continue
        if idx % 2 == 1:
            # Escape token
            cur_parts.append(tok)
            if tok.startswith("\x1b]8;"):
                if tok in ("\x1b]8;;\x1b\\", "\x1b]8;;\x07"):
                    active_osc8 = ""
                else:
                    active_osc8 = tok
            elif tok in ("\x1b[0m", "\x1b[m"):
                active_sgr.clear()
            else:
                if tok.startswith("\x1b[0;"):
                    active_sgr.clear()
                active_sgr.append(tok)
            continue

        for ch in tok:
            cw = _char_width(ch)
            if cur_w + cw > limit and cur_w > 0:
                flush_line()
            cur_parts.append(ch)
            cur_w += cw

    if cur_parts or not lines:
        if enabled:
            if active_osc8:
                cur_parts.append("\x1b]8;;\x1b\\")
            if active_sgr:
                cur_parts.append(RESET)
        lines.append("".join(cur_parts))
    return lines


def _pad_ansi(styled_text: str, target_width: int, align: str = "left") -> str:
    w = visible_width(styled_text)
    pad = max(0, target_width - w)
    if align == "right":
        return (" " * pad) + styled_text
    if align == "center":
        left = pad // 2
        right = pad - left
        return (" " * left) + styled_text + (" " * right)
    return styled_text + (" " * pad)


class _InlineRenderer:
    """Render inline Markdown syntax (bold, italic, strike, code, links, mentions, stickers)."""

    def __init__(
        self,
        palette: MarkdownPalette,
        *,
        base_url: str = "https://www.nodeseek.com",
        image_lookup: dict[str, PostImage] | None = None,
        show_link_url: bool = True,
    ) -> None:
        self.p = palette
        self.base_url = base_url.rstrip("/")
        self.image_lookup = image_lookup or {}
        self.show_link_url = show_link_url

    def _s(self, code: str, inner: str, restore: str = "") -> str:
        if not self.p.enabled or not code:
            return inner
        return f"{code}{inner}{RESET}{restore}"

    def render(self, text: str, *, base_style: str = "") -> str:
        """Convert inline Markdown string to ANSI-styled text."""
        if not text:
            return ""
        out: list[str] = []
        i = 0
        n = len(text)
        en = self.p.enabled

        while i < n:
            ch = text[i]

            # Backslash escape
            if ch == "\\" and i + 1 < n and text[i + 1] in r"\`*_{}[]()#+-.!|~":
                out.append(text[i + 1])
                i += 2
                continue

            # Inline code `...` or ``...``
            if ch == "`":
                ticks = 1
                while i + ticks < n and text[i + ticks] == "`":
                    ticks += 1
                delim = "`" * ticks
                end = text.find(delim, i + ticks)
                if end != -1:
                    code_body = text[i + ticks : end].strip() if ticks > 1 else text[i + ticks : end]
                    if en:
                        out.append(f"{self.p.code_inline}`{code_body}`{RESET}{base_style}")
                    else:
                        out.append(f"`{code_body}`")
                    i = end + ticks
                    continue

            # Inline image ![alt](url) (when embedded inside paragraph or table cell)
            if ch == "!" and i + 1 < n and text[i + 1] == "[":
                m = _MD_IMAGE_STANDALONE_RE.match(text, i)
                if m:
                    alt = m.group(1).strip()
                    raw_url = m.group(2).strip()
                    if is_sticker_image(raw_url):
                        badge = f"[表情:{alt or 'sticker'}]"
                        out.append(self._s(self.p.sticker, badge, base_style))
                    else:
                        url = unwrap_nodeseek_url(raw_url, base_url=self.base_url)
                        img_obj = self.image_lookup.get(url)
                        tag = f"[🖼 图片 #{img_obj.index}]" if img_obj else "[🖼 图片]"
                        lbl = f"{tag} {alt}" if (alt and alt.lower() not in ("image", "img", "图片")) else tag
                        styled = self._s(self.p.image_badge, lbl, base_style)
                        out.append(_osc8_link(url, styled, enabled=en))
                    i = m.end()
                    continue

            # Markdown link [label](url) (supports nested brackets like [**bold**](url))
            if ch == "[":
                # Check sticker token [表情:xxx]
                if text.startswith("[表情:", i):
                    end_st = text.find("]", i)
                    if end_st != -1:
                        tok = text[i : end_st + 1]
                        out.append(self._s(self.p.sticker, tok, base_style))
                        i = end_st + 1
                        continue
                link_res = self._parse_md_link(text, i)
                if link_res is not None:
                    label_raw, raw_url, end_idx = link_res
                    url = unwrap_nodeseek_url(raw_url, base_url=self.base_url)
                    link_style = f"{base_style}{self.p.link}{UNDERLINE}" if en else ""
                    label_rendered = self.render(label_raw, base_style=link_style)
                    styled_label = (
                        f"{self.p.link}{UNDERLINE}{label_rendered}{RESET}{base_style}"
                        if en
                        else label_rendered
                    )
                    clickable = _osc8_link(url, styled_label, enabled=en)
                    out.append(clickable)
                    plain_label = strip_ansi(label_rendered).strip()
                    if (
                        self.show_link_url
                        and url
                        and plain_label != url
                        and plain_label != raw_url
                        and not raw_url.startswith("#")
                    ):
                        suffix = f" ({url})"
                        out.append(self._s(self.p.muted, suffix, base_style))
                    i = end_idx
                    continue

            # Bold + Italic ***...***
            if text.startswith("***", i):
                end = text.find("***", i + 3)
                if end != -1 and end > i + 3:
                    inner_style = f"{base_style}{BOLD}{ITALIC}" if en else ""
                    inner = self.render(text[i + 3 : end], base_style=inner_style)
                    out.append(self._s(f"{BOLD}{ITALIC}", inner, base_style))
                    i = end + 3
                    continue

            # Bold **...**
            if text.startswith("**", i):
                end = text.find("**", i + 2)
                if end != -1 and end > i + 2:
                    inner_style = f"{base_style}{BOLD}" if en else ""
                    inner = self.render(text[i + 2 : end], base_style=inner_style)
                    out.append(self._s(BOLD, inner, base_style))
                    i = end + 2
                    continue

            # Strikethrough ~~...~~
            if text.startswith("~~", i):
                end = text.find("~~", i + 2)
                if end != -1 and end > i + 2:
                    inner_style = f"{base_style}{STRIKE}{self.p.muted}" if en else ""
                    inner = self.render(text[i + 2 : end], base_style=inner_style)
                    out.append(self._s(f"{STRIKE}{self.p.muted}", inner, base_style))
                    i = end + 2
                    continue

            # Italic *...* (avoid matching lone "* " list-like or math spacing)
            if ch == "*" and i + 1 < n and text[i + 1] not in ("*", " "):
                end = self._find_single_delim(text, i + 1, "*")
                if end != -1 and end > i + 1 and text[end - 1] != " ":
                    inner_style = f"{base_style}{ITALIC}" if en else ""
                    inner = self.render(text[i + 1 : end], base_style=inner_style)
                    out.append(self._s(ITALIC, inner, base_style))
                    i = end + 1
                    continue

            # Bare URL https://...
            if ch == "h" and (text.startswith("https://", i) or text.startswith("http://", i)):
                m = _BARE_URL_RE.match(text, i)
                if m:
                    url = m.group(0).rstrip(".,;:!?)")
                    styled = self._s(f"{self.p.link}{UNDERLINE}", url, base_style)
                    out.append(_osc8_link(url, styled, enabled=en))
                    i += len(url)
                    continue

            # @mention
            if ch == "@":
                m = _MENTION_RE.match(text, i)
                if m:
                    tok = m.group(0)
                    out.append(self._s(f"{self.p.mention}{BOLD}", tok, base_style))
                    i = m.end()
                    continue

            out.append(ch)
            i += 1

        return "".join(out)

    @staticmethod
    def _find_single_delim(text: str, start: int, delim: str) -> int:
        i = start
        n = len(text)
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == delim:
                # Skip double delim **
                if i + 1 < n and text[i + 1] == delim:
                    i += 2
                    continue
                return i
            i += 1
        return -1

    @staticmethod
    def _parse_md_link(text: str, start: int) -> tuple[str, str, int] | None:
        n = len(text)
        depth = 0
        i = start
        close_br = -1
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "[":
                depth += 1
            elif text[i] == "]":
                depth -= 1
                if depth == 0:
                    close_br = i
                    break
            i += 1
        if close_br == -1 or close_br + 1 >= n or text[close_br + 1] != "(":
            return None
        # Find matching ')'
        p_depth = 0
        j = close_br + 1
        close_par = -1
        while j < n:
            if text[j] == "\\":
                j += 2
                continue
            if text[j] == "(":
                p_depth += 1
            elif text[j] == ")":
                p_depth -= 1
                if p_depth == 0:
                    close_par = j
                    break
            j += 1
        if close_par == -1:
            return None
        label = text[start + 1 : close_br]
        url_part = text[close_br + 2 : close_par].strip()
        # Strip optional title "title"
        url = url_part.split()[0] if url_part else ""
        if url.startswith("<") and url.endswith(">"):
            url = url[1:-1]
        if not url:
            return None
        return label, url, close_par + 1


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(s[i])
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _parse_table_alignments(sep_line: str) -> list[str]:
    aligns: list[str] = []
    for cell in _split_table_row(sep_line):
        c = cell.strip()
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def render_markdown_lines(
    markdown_text: str,
    width: int,
    *,
    palette: MarkdownPalette = CLI_PALETTE_COLOR,
    indent: str = "",
    base_url: str = "https://www.nodeseek.com",
    images: list[PostImage] | None = None,
    image_action_hint: str = "",
    show_link_url: bool = True,
) -> list[RenderedLine]:
    """Render Markdown text into wrapped ANSI-styled terminal lines.

    Standalone image lines are tagged with `RenderedLine.image` so CLI can emit
    native terminal graphics inline and TUI can register click hit-regions.
    """
    if not markdown_text:
        return []

    avail = max(20, width - visible_width(indent))
    p = palette
    en = p.enabled

    # Map image URL -> PostImage (supporting duplicate occurrences cleanly via queue)
    img_by_url: dict[str, list[PostImage]] = {}
    img_first_by_url: dict[str, PostImage] = {}
    for img in images or []:
        img_by_url.setdefault(img.url, []).append(img)
        img_first_by_url.setdefault(img.url, img)
    fallback_img_counter = (max((im.index for im in images), default=0) + 1) if images else 1

    def take_image(alt: str, raw_url: str) -> PostImage:
        nonlocal fallback_img_counter
        url = unwrap_nodeseek_url(raw_url, base_url=base_url)
        bucket = img_by_url.get(url)
        if bucket:
            return bucket.pop(0)
        obj = PostImage(index=fallback_img_counter, url=url, alt=alt)
        fallback_img_counter += 1
        return obj

    inline = _InlineRenderer(
        palette=p,
        base_url=base_url,
        image_lookup=img_first_by_url,
        show_link_url=show_link_url,
    )

    out: list[RenderedLine] = []
    raw_lines = markdown_text.splitlines()
    idx = 0
    total = len(raw_lines)

    def emit_image_card(img: PostImage) -> None:
        title_txt = img.label()
        badge = f"🖼 [图片 #{img.index}]"
        hint_part = f"  {image_action_hint.format(index=img.index)}" if image_action_hint else ""
        if en:
            card_top = (
                f"{indent}{p.image_badge}{badge}{RESET} "
                f"{BOLD}{p.text}{title_txt}{RESET}"
                f"{f'{p.image_hint}{hint_part}{RESET}' if hint_part else ''}"
            )
            url_styled = _osc8_link(img.url, f"{p.link}{UNDERLINE}{img.url}{RESET}", enabled=True)
            card_url = f"{indent}   {p.muted}↳ {RESET}{url_styled}"
        else:
            card_top = f"{indent}{badge} {title_txt}{hint_part}"
            card_url = f"{indent}   ↳ {img.url}"
        for ln in _wrap_ansi(card_top, width, first_prefix="", cont_prefix=indent + "   ", enabled=en):
            out.append(RenderedLine(text=ln, image=img))
        for ln in _wrap_ansi(card_url, width, first_prefix="", cont_prefix=indent + "     ", enabled=en):
            out.append(RenderedLine(text=ln, image=img))

    while idx < total:
        line = raw_lines[idx]
        stripped = line.strip()

        # Blank line (avoid consecutive duplicate blanks)
        if not stripped:
            if out and out[-1].text != "":
                out.append(RenderedLine(text=""))
            idx += 1
            continue

        # 1. Fenced code block ```lang ... ```
        m_fence = _FENCE_RE.match(stripped)
        if m_fence:
            fence_seq = m_fence.group(1)
            fence_ch = fence_seq[0]
            fence_len = len(fence_seq)
            lang = m_fence.group(2).strip()
            code_lines: list[str] = []
            idx += 1
            while idx < total:
                cur_s = raw_lines[idx].strip()
                if cur_s.startswith(fence_ch * fence_len) and cur_s.strip(fence_ch) == "":
                    idx += 1
                    break
                code_lines.append(raw_lines[idx])
                idx += 1

            box_w = max(16, avail - 2)
            if lang:
                hdr_lbl = f" {lang} "
                dashes = max(2, box_w - visible_width(hdr_lbl) - 1)
                top_bar = f"╭─{hdr_lbl}{'─' * dashes}"
            else:
                top_bar = f"╭{'─' * box_w}"
            bot_bar = f"╰{'─' * box_w}"

            if en:
                out.append(RenderedLine(text=f"{indent}{p.code_border}{top_bar}{RESET}"))
            else:
                out.append(RenderedLine(text=f"{indent}{top_bar}"))

            code_prefix = f"{indent}{p.code_border}│ {RESET}" if en else f"{indent}│ "
            code_cont = f"{indent}{p.code_border}│ {RESET}" if en else f"{indent}│ "
            is_ansi_block = lang.lower() == "ansi"
            for cl in code_lines:
                expanded = cl.replace("\t", "    ")
                if not expanded:
                    out.append(RenderedLine(text=code_prefix.rstrip()))
                    continue
                if is_ansi_block:
                    safe_ansi = sanitize_ansi_sgr_line(expanded)
                    styled_cl = f"{safe_ansi}{RESET}" if en else strip_ansi(safe_ansi)
                else:
                    styled_cl = f"{p.code_block}{expanded}{RESET}" if en else expanded
                for wl in _wrap_ansi(styled_cl, width, first_prefix=code_prefix, cont_prefix=code_cont, enabled=en):
                    out.append(RenderedLine(text=wl))

            if en:
                out.append(RenderedLine(text=f"{indent}{p.code_border}{bot_bar}{RESET}"))
            else:
                out.append(RenderedLine(text=f"{indent}{bot_bar}"))
            continue

        # 2. Horizontal rule --- / *** / ___
        if _HR_RE.match(stripped) and not stripped.startswith("|"):
            rule = "─" * min(avail, 56)
            out.append(RenderedLine(text=f"{indent}{p.divider}{rule}{RESET}" if en else f"{indent}{rule}"))
            idx += 1
            continue

        # 3. Heading # .. ######
        m_h = _HEADING_RE.match(stripped)
        if m_h:
            level = len(m_h.group(1))
            raw_title = m_h.group(2).strip().rstrip("#").strip()
            if level == 1:
                h_style = p.heading1
                prefix = "◆ "
            elif level == 2:
                h_style = p.heading2
                prefix = "▌ "
            elif level == 3:
                h_style = p.heading3
                prefix = "▎ "
            else:
                h_style = p.heading4
                prefix = "▪ "
            rendered_title = inline.render(raw_title, base_style=h_style if en else "")
            full_h = f"{h_style}{prefix}{rendered_title}{RESET}" if en else f"{prefix}{rendered_title}"
            for wl in _wrap_ansi(
                full_h,
                width,
                first_prefix=indent,
                cont_prefix=indent + "  ",
                enabled=en,
            ):
                out.append(RenderedLine(text=wl))
            if level in (1, 2):
                ul_ch = "═" if level == 1 else "─"
                ul_len = min(avail, max(12, visible_width(prefix + strip_ansi(rendered_title))))
                ul_str = ul_ch * ul_len
                out.append(
                    RenderedLine(text=f"{indent}{p.divider}{ul_str}{RESET}" if en else f"{indent}{ul_str}")
                )
            idx += 1
            continue

        # 4. GFM Table (header row + separator row)
        if "|" in stripped and idx + 1 < total and _TABLE_SEP_RE.match(raw_lines[idx + 1].strip()):
            header_cells = _split_table_row(stripped)
            aligns = _parse_table_alignments(raw_lines[idx + 1].strip())
            idx += 2
            body_rows: list[list[str]] = []
            while idx < total:
                row_s = raw_lines[idx].strip()
                if not row_s or "|" not in row_s:
                    break
                body_rows.append(_split_table_row(row_s))
                idx += 1

            ncols = max([len(header_cells)] + [len(r) for r in body_rows] + [len(aligns)])
            header_cells += [""] * (ncols - len(header_cells))
            aligns += ["left"] * (ncols - len(aligns))
            norm_body = [r + [""] * (ncols - len(r)) for r in body_rows]

            # Collect any images inside table cells so we can also expose clickable cards right below the table
            table_images: list[PostImage] = []
            for row in [header_cells] + norm_body:
                for cell in row:
                    for im_m in _MD_IMAGE_STANDALONE_RE.finditer(cell):
                        if not is_sticker_image(im_m.group(2)):
                            table_images.append(take_image(im_m.group(1).strip(), im_m.group(2).strip()))

            # Render styled cells
            styled_header = [
                inline.render(c, base_style=p.table_header if en else "")
                for c in header_cells
            ]
            if en:
                styled_header = [f"{p.table_header}{c}{RESET}" for c in styled_header]
            styled_body = [
                [inline.render(c, base_style=p.text if en else "") for c in row]
                for row in norm_body
            ]

            # Compute column widths within avail
            # Borders take: 1 + ncols * 3 chars (│ col │ col │)
            border_overhead = 1 + ncols * 3
            content_budget = max(ncols * 4, avail - border_overhead)
            col_widths = [
                max([4, visible_width(styled_header[c])] + [visible_width(r[c]) for r in styled_body])
                for c in range(ncols)
            ]
            while sum(col_widths) > content_budget:
                # Shrink the widest column above min width 6
                max_w_val = max(col_widths)
                if max_w_val <= 6:
                    break
                widest_i = col_widths.index(max_w_val)
                col_widths[widest_i] -= 1

            def border_line(left: str, mid: str, right: str, fill: str = "─") -> str:
                seg = mid.join(fill * (w_c + 2) for w_c in col_widths)
                raw_b = f"{left}{seg}{right}"
                return f"{indent}{p.table_border}{raw_b}{RESET}" if en else f"{indent}{raw_b}"

            def emit_table_row(cells: list[str]) -> None:
                wrapped_cols = [
                    _wrap_ansi(cells[c], col_widths[c], enabled=en) or [""]
                    for c in range(ncols)
                ]
                row_h = max(len(wc) for wc in wrapped_cols)
                vbar = f"{p.table_border}│{RESET}" if en else "│"
                for line_i in range(row_h):
                    parts = [f"{indent}{vbar}"]
                    for c in range(ncols):
                        cell_ln = wrapped_cols[c][line_i] if line_i < len(wrapped_cols[c]) else ""
                        parts.append(" " + _pad_ansi(cell_ln, col_widths[c], aligns[c]) + " ")
                        parts.append(vbar)
                    out.append(RenderedLine(text="".join(parts)))

            out.append(RenderedLine(text=border_line("┌", "┬", "┐")))
            emit_table_row(styled_header)
            if styled_body:
                out.append(RenderedLine(text=border_line("├", "┼", "┤")))
                for r_i, s_row in enumerate(styled_body):
                    emit_table_row(s_row)
                    if r_i + 1 < len(styled_body) and any(
                        len(_wrap_ansi(s_row[c], col_widths[c], enabled=en)) > 1 for c in range(ncols)
                    ):
                        out.append(RenderedLine(text=border_line("├", "┼", "┤")))
            out.append(RenderedLine(text=border_line("└", "┴", "┘")))

            for t_img in table_images:
                emit_image_card(t_img)
            continue

        # 5. Blockquote > ...
        m_q = _QUOTE_RE.match(stripped)
        if m_q:
            q_depth = m_q.group(1).count(">")
            q_body = m_q.group(2).strip()
            bar = ("┃ " if q_depth == 1 else "┃ " * min(q_depth, 3))
            q_prefix = f"{indent}{p.quote_bar}{bar}{RESET}" if en else f"{indent}{bar}"
            q_style = f"{p.quote_text}{ITALIC}" if en else ""
            rendered_q = inline.render(q_body, base_style=q_style)
            styled_q = f"{q_style}{rendered_q}{RESET}" if (en and rendered_q) else rendered_q
            if not styled_q:
                out.append(RenderedLine(text=q_prefix.rstrip()))
            else:
                for wl in _wrap_ansi(styled_q, width, first_prefix=q_prefix, cont_prefix=q_prefix, enabled=en):
                    out.append(RenderedLine(text=wl))
            idx += 1
            continue

        # 6. Unordered / Task list
        m_ul = _UL_RE.match(line)
        if m_ul:
            lead_spaces = len(m_ul.group(1).expandtabs(2))
            depth = min(3, lead_spaces // 2)
            item_body = m_ul.group(3).strip()
            m_task = _TASK_RE.match(item_body)
            if m_task:
                checked = m_task.group(1).lower() == "x"
                bullet_raw = "☑ " if checked else "☐ "
                item_body = m_task.group(2)
            else:
                bullets = ("• ", "◦ ", "▪ ", "‣ ")
                bullet_raw = bullets[depth]
            sub_indent = "  " * depth
            first_pref = (
                f"{indent}{sub_indent}{p.list_bullet}{bullet_raw}{RESET}"
                if en
                else f"{indent}{sub_indent}{bullet_raw}"
            )
            cont_pref = f"{indent}{sub_indent}{' ' * visible_width(bullet_raw)}"
            rendered_item = inline.render(item_body, base_style=p.text if en else "")
            styled_item = f"{p.text}{rendered_item}{RESET}" if (en and p.text) else rendered_item
            for wl in _wrap_ansi(styled_item, width, first_prefix=first_pref, cont_prefix=cont_pref, enabled=en):
                out.append(RenderedLine(text=wl))
            idx += 1
            continue

        # 7. Ordered list 1. ...
        m_ol = _OL_RE.match(line)
        if m_ol:
            lead_spaces = len(m_ol.group(1).expandtabs(2))
            depth = min(3, lead_spaces // 2)
            num_str = f"{m_ol.group(2)}. "
            item_body = m_ol.group(3).strip()
            sub_indent = "  " * depth
            first_pref = (
                f"{indent}{sub_indent}{p.list_bullet}{num_str}{RESET}"
                if en
                else f"{indent}{sub_indent}{num_str}"
            )
            cont_pref = f"{indent}{sub_indent}{' ' * visible_width(num_str)}"
            rendered_item = inline.render(item_body, base_style=p.text if en else "")
            styled_item = f"{p.text}{rendered_item}{RESET}" if (en and p.text) else rendered_item
            for wl in _wrap_ansi(styled_item, width, first_prefix=first_pref, cont_prefix=cont_pref, enabled=en):
                out.append(RenderedLine(text=wl))
            idx += 1
            continue

        # 8. Line containing one or more Markdown images ![alt](url)
        img_matches = list(_MD_IMAGE_STANDALONE_RE.finditer(stripped))
        non_sticker_matches = [m for m in img_matches if not is_sticker_image(m.group(2))]
        if non_sticker_matches:
            # Emit any surrounding text before/between images, and image cards for each image
            cursor = 0
            for m in non_sticker_matches:
                before = stripped[cursor : m.start()].strip()
                if before:
                    rendered = inline.render(before, base_style=p.text if en else "")
                    styled = f"{p.text}{rendered}{RESET}" if (en and p.text) else rendered
                    for wl in _wrap_ansi(styled, width, first_prefix=indent, cont_prefix=indent, enabled=en):
                        out.append(RenderedLine(text=wl))
                img_obj = take_image(m.group(1).strip(), m.group(2).strip())
                emit_image_card(img_obj)
                cursor = m.end()
            tail = stripped[cursor:].strip()
            if tail:
                rendered = inline.render(tail, base_style=p.text if en else "")
                styled = f"{p.text}{rendered}{RESET}" if (en and p.text) else rendered
                for wl in _wrap_ansi(styled, width, first_prefix=indent, cont_prefix=indent, enabled=en):
                    out.append(RenderedLine(text=wl))
            idx += 1
            continue

        # 9. Normal paragraph line
        rendered = inline.render(stripped, base_style=p.text if en else "")
        styled = f"{p.text}{rendered}{RESET}" if (en and p.text) else rendered
        for wl in _wrap_ansi(styled, width, first_prefix=indent, cont_prefix=indent, enabled=en):
            out.append(RenderedLine(text=wl))
        idx += 1

    # Strip trailing blank line
    while out and out[-1].text == "":
        out.pop()
    return out
