"""Heading-aware, structure-preserving Markdown chunker for RAG indexing."""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

import markdown

from notes.render import MARKDOWN_EXTENSIONS, MARKDOWN_EXTENSION_CONFIGS

from .constants import (
    CHUNK_HARD_MAX_CHARS,
    CHUNK_OVERLAP_CHARS,
    CHUNK_TARGET_CHARS,
)

# Matches fenced code block delimiters (``` or ~~~, 3+ chars).
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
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


@dataclass(frozen=True)
class _Block:
    kind: str  # "heading" | "fence" | "math" | "table" | "list" | "admonition" | "blockquote" | "paragraph"
    text: str
    heading_level: int = 0
    heading_title: str = ""
    heading_slug: str = ""


_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
_LINK_REF = re.compile(r"(?<!!)\[([^\]]+)\](?:\[([^\]]*)\])?(?![:(])")
_DEFINITION = re.compile(r"^ {0,3}\[([^\]]+)\]:")
_SETEXT = re.compile(r"^(=+|-+) *$")


def _literal_blocks(lines):
    """Map opening lines to (kind, exclusive end). Unclosed delimiters stay prose."""
    spans = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE_OPEN_RE.match(line)
        if fence and fence[1][0] not in fence[2]:
            marker = fence[1]
            close = re.compile(rf"^ {{0,3}}{marker[0]}{{{len(marker)},}}\s*$")
            kind = "fence"
            stop = next(
                (j + 1 for j in range(i + 1, len(lines)) if close.match(lines[j])), None
            )
        elif line.strip().startswith("$$"):
            kind = "math"
            rest = line.strip()[2:]
            if "$$" in rest:
                stop = i + 1 if rest.endswith("$$") else None
            else:
                stop = next(
                    (
                        j + 1
                        for j in range(i + 1, len(lines))
                        if lines[j].strip().endswith("$$")
                    ),
                    None,
                )
        elif line.startswith(("    ", "\t")) and (i == 0 or not lines[i - 1].strip()):
            kind = "indented"
            stop = i + 1
            while stop < len(lines) and (
                not lines[stop].strip() or lines[stop].startswith(("    ", "\t"))
            ):
                stop += 1
        else:
            stop = None
        if stop:
            spans[i] = kind, stop
            i = stop
        else:
            i += 1
    return spans


def strip_image_links(raw_markdown: str) -> str:
    """Strip images in prose, retaining code examples and shared link definitions."""
    lines = raw_markdown.splitlines()
    spans = _literal_blocks(lines)
    images, links = set(), set()
    definitions = {}

    def clean(text):
        images.update((m[2] or m[1]).casefold() for m in _REF_IMAGE_RE.finditer(text))
        text = _REF_IMAGE_RE.sub(
            "", _INLINE_IMAGE_RE.sub("", _HTML_IMG_RE.sub("", text))
        )
        links.update((m[2] or m[1]).casefold() for m in _LINK_REF.finditer(text))
        return text

    i = 0
    while i < len(lines):
        if i in spans:
            i = spans[i][1]
            continue
        line = lines[i]
        if definition := _DEFINITION.match(line):
            definitions[i] = definition[1].casefold()
        else:
            pieces = []
            start = 0
            for match in _CODE_SPAN.finditer(line):
                pieces.extend([clean(line[start : match.start()]), match[0]])
                start = match.end()
            pieces.append(clean(line[start:]))
            result = "".join(pieces).rstrip()
            lines[i] = None if line.strip() and not result else result
        i += 1
    for index, label in definitions.items():
        if label in images and label not in links:
            lines[index] = None
    return "\n".join(line for line in lines if line is not None).strip("\n")


def _heading_ids(raw_markdown):
    # Use the same inline formatting, explicit IDs and collision rules as the note page.
    renderer = markdown.Markdown(
        extensions=MARKDOWN_EXTENSIONS, extension_configs=MARKDOWN_EXTENSION_CONFIGS
    )
    renderer.convert(raw_markdown)

    def flatten(tokens):
        for token in tokens:
            yield token["level"], token["id"]
            yield from flatten(token["children"])

    return list(flatten(renderer.toc_tokens))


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
    spans = _literal_blocks(lines)

    def starts_block(idx):
        line = lines[idx]
        return (
            idx in spans
            or _HEADING_RE.match(line)
            or _BLOCKQUOTE_RE.match(line)
            or _ADMONITION_RE.match(line)
            or _is_table_start(lines, idx)
        )

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if i in spans:
            kind, stop = spans[i]
            blocks.append(_Block(kind, "\n".join(lines[i:stop]).rstrip("\n")))
            i = stop
            continue
        heading = _HEADING_RE.match(line)
        underline = _SETEXT.match(lines[i + 1]) if i + 1 < n else None
        if heading or underline:
            level = (
                len(heading[1])
                if heading
                else (1 if underline[1].startswith("=") else 2)
            )
            title = heading[2].strip() if heading else line.strip()
            blocks.append(_Block("heading", line, level, title))
            i += 1 if heading else 2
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
                if not cur.startswith((" ", "\t")) and starts_block(i):
                    break
                buf.append(cur)
                i += 1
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
            if starts_block(i) or _LIST_ITEM_RE.match(cur):
                break
            buf.append(cur)
            i += 1
        blocks.append(_Block(kind="paragraph", text="\n".join(buf)))

    return blocks


def _split_block(block: _Block, limit: int, overlap: int) -> Iterator[str]:
    """Reserve space for repeated structure, then fit whole lines where possible."""
    text = block.text
    prefix = suffix = ""
    if block.kind == "fence":
        opener, *lines, closer = text.split("\n")
        prefix, suffix = opener + "\n", "\n" + closer
        body = "\n".join(lines)
    elif block.kind == "table":
        header, separator, *lines = text.split("\n")
        prefix = header + "\n" + separator + "\n"
        body = "\n".join(lines)
    elif block.kind == "math":
        prefix = suffix = "$$"
        body = text.strip()[2:-2]
    else:
        body = text
    width = limit - len(prefix) - len(suffix)
    if width <= 0 or not body:
        # An exceptional header can itself be larger than the entire budget.
        prefix = suffix = ""
        body, width = text, limit

    prose = block.kind in {"paragraph", "blockquote"}
    start = 0
    while start < len(body):
        end = min(start + width, len(body))
        resume = end
        if end < len(body):
            if prose:
                window = body[start : end + 1]
                spaces = list(re.finditer(r"\s+", window))
                sentences = [
                    m
                    for m in spaces
                    if m.start() >= width // 2 and window[m.start() - 1] in ".!?"
                ]
                if spaces and spaces[-1].start():
                    boundary = (sentences or spaces)[-1]
                    end = start + boundary.start()
                    resume = start + boundary.end()
                    tail = _overlap(body[start:end], min(overlap, (end - start) // 3))
                    if tail:
                        resume = end - len(tail)
            else:
                newline = body.rfind("\n", start + 1, end + 1)
                if newline > start:
                    end, resume = newline, newline + 1
        yield prefix + body[start:end] + suffix
        start = resume


def _overlap(text: str, size: int) -> str:
    if size <= 0:
        return ""
    if len(text) <= size:
        return text
    tail = text[-size:]
    if text[-size - 1].isspace():
        return tail.lstrip()
    match = re.search(r"\s+", tail)
    return tail[match.end() :] if match else ""


def _pack_section(
    blocks: list[_Block], heading: str, target: int, limit: int, overlap: int
) -> Iterator[str]:
    if not blocks and heading:
        blocks = [_Block("paragraph", heading)]
        heading = ""
    packed = ""
    previous = None
    for block in blocks:
        if len(block.text) > limit:
            if packed:
                yield packed
            yield from _split_block(block, limit, overlap)
            packed = heading = ""
            previous = None
            continue
        candidate = packed + "\n\n" + block.text if packed else block.text
        if packed and len(candidate) > target:
            yield packed
            candidate = block.text
            if previous.kind in {"paragraph", "blockquote"}:
                tail = _overlap(previous.text, overlap)
                if tail and len(tail) + 2 + len(candidate) <= limit:
                    candidate = tail + "\n\n" + candidate
        if heading and len(heading) + 2 + len(candidate) <= limit:
            candidate = heading + "\n\n" + candidate
        packed, previous, heading = candidate, block, ""
    if packed:
        yield packed


def _build_context_header(title: str, tags: Sequence[str]) -> str:
    """Format the metadata shared by all sections in a note."""
    clean_title = (title or "").strip() or "Untitled"
    header = f"Note: {clean_title}"
    sorted_tags = sorted({t.strip() for t in tags if t and t.strip()})
    if sorted_tags:
        header += f" | Tags: {', '.join(sorted_tags)[:512]}"
    return header


def chunk_markdown_note(
    *,
    title: str,
    raw_content: str,
    cleaned_content: str | None = None,
    tags: Sequence[str] = (),
    target_chars: int = CHUNK_TARGET_CHARS,
    hard_max_chars: int = CHUNK_HARD_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
) -> list[ChunkData]:
    """Split a Markdown note into heading-aware, structure-preserving chunks."""
    if target_chars < 1 or hard_max_chars < 1 or overlap_chars < 0:
        raise ValueError("Chunk sizes must be positive and overlap nonnegative.")
    # Indexing already cleaned the body for hashing. Keep raw Markdown for renderer IDs.
    if cleaned_content is None:
        cleaned_content = strip_image_links(raw_content)
    blocks = _parse_markdown_blocks(cleaned_content)
    headings = [b for b in blocks if b.kind == "heading"]
    ids = _heading_ids(raw_content) if headings else []
    # If an unsupported construct changed the heading sequence, link to the page.
    if [level for level, _ in ids] != [b.heading_level for b in headings]:
        ids = []
    slugs = iter(slug for _, slug in ids)
    note_header = _build_context_header(title, tags)
    stack = []
    section = []
    chunks = []

    def flush_section():
        if not section and not stack:
            return
        path = " > ".join(item.heading_title for item in stack)[:512]
        slug = stack[-1].heading_slug if stack else ""
        heading = (
            "#" * stack[-1].heading_level + " " + stack[-1].heading_title
            if stack
            else ""
        )
        header = f"{note_header} | Section: {path}" if path else note_header
        # Keep at least two thirds of the embedding budget available for the body.
        header = header[: max(0, hard_max_chars // 3 - 2)].rstrip()
        prefix = header + "\n\n" if header and hard_max_chars >= 12 else ""
        limit = hard_max_chars - len(prefix)
        for body in _pack_section(
            section, heading, min(target_chars, limit), limit, overlap_chars
        ):
            chunks.append(ChunkData(len(chunks), path, slug, body, prefix + body))
        section.clear()

    for block in blocks:
        if block.kind != "heading":
            section.append(block)
            continue
        flush_section()
        while stack and stack[-1].heading_level >= block.heading_level:
            stack.pop()
        slug = next(slugs, "")
        stack.append(replace(block, heading_slug=slug if len(slug) <= 256 else ""))
    flush_section()
    return chunks
