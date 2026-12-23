"""Heading-aware, structure-preserving Markdown chunker for RAG indexing."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from markdown.extensions.toc import slugify as md_slugify

from .constants import (
    CHUNK_HARD_MAX_CHARS,
    CHUNK_OVERLAP_CHARS,
    CHUNK_TARGET_CHARS,
)

# Matches fenced code block delimiters (``` or ~~~, 3+ chars).
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)(?:\s+#+\s*)?$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*(?::?-{3,}:?\s*\|?)?\s*$")
_LIST_ITEM_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+")
_ADMONITION_RE = re.compile(r"^\s{0,3}(?:!{3}|\?{3}\+?)\s+\S+")
_BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>")

# Image-stripping patterns (applied outside fenced code blocks).
_INLINE_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\((?:[^()\s]|\([^()]*\))+(?:\s+[\"'][^\"']*[\"'])?\)"
)
_REF_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\[([^\]]*)\]")
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class ChunkData:
    """One chunk produced from a Note's Markdown source."""

    chunk_index: int
    heading_path: str
    heading_slug: str
    content: str
    contextual_text: str
    char_count: int


@dataclass(frozen=True)
class _Block:
    kind: str  # "heading" | "fence" | "math" | "table" | "list" | "admonition" | "blockquote" | "paragraph"
    text: str
    heading_level: int = 0
    heading_title: str = ""
    heading_slug: str = ""


def strip_image_links(raw_markdown: str) -> str:
    """Remove Markdown and HTML image links outside fenced code blocks."""
    if not raw_markdown:
        return ""

    lines = raw_markdown.splitlines()
    references = {
        (m[2] or m[1]).casefold() for m in _REF_IMAGE_RE.finditer(raw_markdown)
    }
    cleaned_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in lines:
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                cleaned_lines.append(line)
                continue
            definition = re.match(r"^ {0,3}\[([^\]]+)\]:", line)
            if definition and definition[1].casefold() in references:
                continue
            stripped = _INLINE_IMAGE_RE.sub("", line)
            stripped = _REF_IMAGE_RE.sub("", stripped)
            stripped = _HTML_IMG_RE.sub("", stripped)
            # Drop lines that existed solely for an image link.
            if line.strip() and not stripped.strip():
                continue
            cleaned_lines.append(stripped.rstrip())
        else:
            cleaned_lines.append(line)
            close_m = re.match(
                rf"^\s{{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$", line
            )
            if close_m:
                fence_char = None
                fence_len = 0

    text = "\n".join(cleaned_lines)
    return text.strip()


class _SlugTracker:
    """Replicates Python-Markdown's toc extension unique heading slug numbering."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def next_slug(self, heading_text: str) -> str:
        base = md_slugify(heading_text, "-") or "section"
        count = self._counts.get(base, 0)
        self._counts[base] = count + 1
        return base if count == 0 else f"{base}_{count}"


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    header = lines[idx]
    sep = lines[idx + 1]
    return "|" in header and bool(_TABLE_SEP_RE.match(sep))


def _parse_markdown_blocks(text: str) -> list[_Block]:
    """Parse cleaned Markdown into structure-preserving atomic blocks."""
    if not text:
        return []

    lines = text.splitlines()
    n = len(lines)
    i = 0
    blocks: list[_Block] = []
    slugs = _SlugTracker()

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        # 1. Fenced code / Mermaid block
        fence_m = _FENCE_OPEN_RE.match(line)
        if fence_m:
            f_char = fence_m.group(1)[0]
            f_len = len(fence_m.group(1))
            close_re = re.compile(rf"^\s{{0,3}}{re.escape(f_char)}{{{f_len},}}\s*$")
            buf = [line]
            i += 1
            while i < n:
                buf.append(lines[i])
                if close_re.match(lines[i]):
                    i += 1
                    break
                i += 1
            blocks.append(_Block(kind="fence", text="\n".join(buf)))
            continue

        # 2. Display math block ($$...$$)
        stripped = line.strip()
        if stripped.startswith("$$"):
            if len(stripped) > 2 and stripped.endswith("$$"):
                blocks.append(_Block(kind="math", text=line))
                i += 1
                continue
            buf = [line]
            i += 1
            while i < n:
                buf.append(lines[i])
                if lines[i].strip().endswith("$$"):
                    i += 1
                    break
                i += 1
            blocks.append(_Block(kind="math", text="\n".join(buf)))
            continue

        # 3. ATX Heading
        heading_m = _HEADING_RE.match(line)
        if heading_m:
            level = len(heading_m.group(1))
            title = heading_m.group(2).strip()
            blocks.append(
                _Block(
                    kind="heading",
                    text=line.strip(),
                    heading_level=level,
                    heading_title=title,
                    heading_slug=slugs.next_slug(title),
                )
            )
            i += 1
            continue

        # 4. GFM Table
        if _is_table_start(lines, i):
            buf = [lines[i], lines[i + 1]]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                buf.append(lines[i])
                i += 1
            blocks.append(_Block(kind="table", text="\n".join(buf)))
            continue

        # 5. Admonition block (pymdownx/python-markdown admonition)
        if _ADMONITION_RE.match(line):
            buf = [line]
            i += 1
            while i < n:
                cur = lines[i]
                if not cur.strip():
                    if i + 1 < n and (
                        lines[i + 1].startswith("    ") or lines[i + 1].startswith("\t")
                    ):
                        buf.append(cur)
                        i += 1
                        continue
                    break
                if cur.startswith("    ") or cur.startswith("\t"):
                    buf.append(cur)
                    i += 1
                    continue
                break
            blocks.append(_Block(kind="admonition", text="\n".join(buf)))
            continue

        # 6. List block (ordered / unordered / task list)
        if _LIST_ITEM_RE.match(line):
            buf = [line]
            i += 1
            while i < n:
                cur = lines[i]
                if not cur.strip():
                    # Keep loose list together if next non-blank line continues the list.
                    if i + 1 < n and (
                        _LIST_ITEM_RE.match(lines[i + 1])
                        or lines[i + 1].startswith(("  ", "\t"))
                    ):
                        buf.append(cur)
                        i += 1
                        continue
                    break
                if (
                    _LIST_ITEM_RE.match(cur)
                    or cur.startswith(("  ", "\t"))
                    or not (
                        _FENCE_OPEN_RE.match(cur)
                        or _HEADING_RE.match(cur)
                        or cur.strip().startswith("$$")
                        or _BLOCKQUOTE_RE.match(cur)
                        or _is_table_start(lines, i)
                    )
                ):
                    buf.append(cur)
                    i += 1
                    continue
                break
            blocks.append(_Block(kind="list", text="\n".join(buf)))
            continue

        # 7. Blockquote block
        if _BLOCKQUOTE_RE.match(line):
            buf = [line]
            i += 1
            while i < n and lines[i].strip() and _BLOCKQUOTE_RE.match(lines[i]):
                buf.append(lines[i])
                i += 1
            blocks.append(_Block(kind="blockquote", text="\n".join(buf)))
            continue

        # 8. Standard prose paragraph
        buf = [line]
        i += 1
        while i < n:
            cur = lines[i]
            if not cur.strip():
                break
            if (
                _FENCE_OPEN_RE.match(cur)
                or cur.strip().startswith("$$")
                or _HEADING_RE.match(cur)
                or _is_table_start(lines, i)
                or _LIST_ITEM_RE.match(cur)
                or _ADMONITION_RE.match(cur)
                or _BLOCKQUOTE_RE.match(cur)
            ):
                break
            buf.append(cur)
            i += 1
        blocks.append(_Block(kind="paragraph", text="\n".join(buf)))

    return blocks


def _split_oversized_text(text: str, *, max_chars: int) -> list[str]:
    """Split a single oversized block cleanly along line boundaries."""
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in text.splitlines():
        line_len = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + line_len > max_chars:
            parts.append("\n".join(current_lines))
            current_lines = []
            current_len = 0

        if len(line) > max_chars:
            # Extremely long single line: slice cleanly into bounded pieces.
            for start in range(0, len(line), max_chars):
                parts.append(line[start : start + max_chars])
        else:
            current_lines.append(line)
            current_len += len(line) + (1 if len(current_lines) > 1 else 0)

    if current_lines:
        parts.append("\n".join(current_lines))
    return parts


def build_contextual_text(
    *,
    title: str,
    tags: Sequence[str],
    heading_path: str,
    content: str,
) -> str:
    """Prepend note title, tags, and section hierarchy for embedding context."""
    clean_title = (title or "").strip() or "Untitled"
    header_parts = [f"Note: {clean_title}"]
    sorted_tags = sorted({t.strip() for t in tags if t and t.strip()})
    if sorted_tags:
        header_parts.append(f"Tags: {', '.join(sorted_tags)[:512]}")
    if heading_path:
        header_parts.append(f"Section: {heading_path}")
    return f"{' | '.join(header_parts)}\n\n{content}"


def _prose_overlap_tail(blocks: list[_Block], overlap_chars: int) -> str:
    """Return trailing overlap text only when the chunk ended with prose."""
    if not blocks or overlap_chars <= 0:
        return ""
    last = blocks[-1]
    if last.kind not in ("paragraph", "blockquote"):
        return ""
    tail = last.text[-overlap_chars:].lstrip()
    # Snap forward to a word boundary so we don't start mid-word.
    space_idx = tail.find(" ")
    if 0 < space_idx < len(tail) - 1 and len(last.text) > overlap_chars:
        tail = tail[space_idx + 1 :]
    return tail.strip()


def chunk_markdown_note(
    *,
    title: str,
    raw_content: str,
    tags: Sequence[str] = (),
    target_chars: int = CHUNK_TARGET_CHARS,
    hard_max_chars: int = CHUNK_HARD_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
) -> list[ChunkData]:
    """Split a Markdown note into heading-aware, structure-preserving chunks."""
    cleaned = strip_image_links(raw_content)
    if not cleaned:
        return []

    blocks = _parse_markdown_blocks(cleaned)
    if not blocks:
        return []

    heading_stack: list[tuple[int, str, str]] = []
    section_blocks: list[_Block] = []
    raw_chunks: list[tuple[str, str, str]] = []  # (heading_path, heading_slug, content)

    def current_heading() -> tuple[str, str]:
        if not heading_stack:
            return "", ""
        path = " > ".join(item[1] for item in heading_stack)[:512]
        slug = heading_stack[-1][2][:256]
        return path, slug

    def flush_section() -> None:
        if not section_blocks:
            return
        heading_path, heading_slug = current_heading()

        # Include the section heading at the top of its first chunk for readability.
        heading_prefix = (
            f"{'#' * heading_stack[-1][0]} {heading_stack[-1][1]}"
            if heading_stack
            else ""
        )

        packed: list[_Block] = []
        packed_len = 0
        carry_overlap = ""
        is_first_in_section = True

        def emit(chunk_blocks: list[_Block], overlap_prefix: str) -> None:
            nonlocal is_first_in_section
            parts: list[str] = []
            if is_first_in_section and heading_prefix:
                parts.append(heading_prefix)
            elif overlap_prefix:
                parts.append(overlap_prefix)
            parts.extend(b.text for b in chunk_blocks)
            body = "\n\n".join(p for p in parts if p).strip()
            if len(body) > hard_max_chars:
                body = "\n\n".join(b.text for b in chunk_blocks)
            if body:
                raw_chunks.append((heading_path, heading_slug, body))
            is_first_in_section = False

        for block in section_blocks:
            if len(block.text) > hard_max_chars:
                if packed:
                    emit(packed, carry_overlap)
                    carry_overlap = _prose_overlap_tail(packed, overlap_chars)
                    packed = []
                    packed_len = 0
                for sub_part in _split_oversized_text(
                    block.text, max_chars=hard_max_chars
                ):
                    sub_block = _Block(kind=block.kind, text=sub_part)
                    emit([sub_block], carry_overlap)
                    carry_overlap = ""
                continue

            prefix_len = (
                len(heading_prefix) + 2
                if (is_first_in_section and heading_prefix and not packed)
                else (len(carry_overlap) + 2 if (carry_overlap and not packed) else 0)
            )
            added_len = len(block.text) + (2 if packed else prefix_len)

            if packed and packed_len + added_len > target_chars:
                emit(packed, carry_overlap)
                carry_overlap = _prose_overlap_tail(packed, overlap_chars)
                packed = [block]
                packed_len = len(block.text) + (
                    len(carry_overlap) + 2 if carry_overlap else 0
                )
            else:
                if not packed:
                    packed_len = prefix_len + len(block.text)
                else:
                    packed_len += 2 + len(block.text)
                packed.append(block)

        if packed:
            emit(packed, carry_overlap)

        section_blocks.clear()

    for block in blocks:
        if block.kind == "heading":
            flush_section()
            while heading_stack and heading_stack[-1][0] >= block.heading_level:
                heading_stack.pop()
            heading_stack.append(
                (block.heading_level, block.heading_title, block.heading_slug)
            )
        else:
            section_blocks.append(block)

    flush_section()

    return [
        ChunkData(
            chunk_index=idx,
            heading_path=h_path,
            heading_slug=h_slug,
            content=content,
            contextual_text=build_contextual_text(
                title=title,
                tags=tags,
                heading_path=h_path,
                content=content,
            ),
            char_count=len(content),
        )
        for idx, (h_path, h_slug, content) in enumerate(raw_chunks)
    ]
