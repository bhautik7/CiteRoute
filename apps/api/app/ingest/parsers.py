"""Turn raw document bytes into titled, heading-aware sections.

Dispatch is by (server-validated) file extension. Every failure mode — unsupported
type, corrupt file, encrypted PDF, no extractable text — raises ``ParseError`` with a
human-readable message, which the worker stores as ``Document.error``.
"""

import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath


class ParseError(Exception):
    """Permanent parse failure (never retried)."""


@dataclass
class Section:
    heading_path: list[str]
    text: str


@dataclass
class ParsedDoc:
    title: str
    sections: list[Section] = field(default_factory=list)


SUPPORTED_EXTENSIONS = frozenset({".pdf", ".docx", ".md", ".markdown", ".html", ".htm", ".txt"})

_BLANK_LINES = re.compile(r"\n\s*\n+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _clean(text: str) -> str:
    text = _SURROGATES.sub("\ufffd", text)
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [line.rstrip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _stem(filename: str) -> str:
    return PurePosixPath(filename).stem or "Untitled"


def _decode_text(data: bytes) -> str:
    if b"\x00" in data[:8192]:
        raise ParseError("File does not look like text (binary content)")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


class _SectionBuilder:
    """Accumulates text under a heading stack; one Section per heading change."""

    def __init__(self) -> None:
        self.sections: list[Section] = []
        self._stack: list[tuple[int, str]] = []
        self._buf: list[str] = []

    def heading(self, level: int, title: str) -> None:
        self.flush()
        title = " ".join(title.split())
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()
        if title:
            self._stack.append((level, title))

    def text(self, text: str) -> None:
        if text.strip():
            self._buf.append(text)

    def flush(self) -> None:
        body = _clean("\n\n".join(self._buf))
        self._buf = []
        if body:
            self.sections.append(Section(heading_path=[t for _, t in self._stack], text=body))


def _parse_markdown_text(text: str) -> tuple[str | None, list[Section]]:
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    builder = _SectionBuilder()
    first_h1: str | None = None
    in_heading: int | None = None
    for tok in tokens:
        if tok.type == "heading_open":
            in_heading = int(tok.tag[1:])
        elif tok.type == "heading_close":
            in_heading = None
        elif tok.type == "inline":
            if in_heading is not None:
                if in_heading == 1 and first_h1 is None:
                    first_h1 = tok.content.strip()
                builder.heading(in_heading, tok.content)
            else:
                builder.text(tok.content)
        elif tok.type in ("fence", "code_block"):
            builder.text(tok.content)
    builder.flush()
    return first_h1, builder.sections


def _parse_md(data: bytes, filename: str) -> ParsedDoc:
    h1, sections = _parse_markdown_text(_decode_text(data))
    return ParsedDoc(title=h1 or _stem(filename), sections=sections)


def _parse_txt(data: bytes, filename: str) -> ParsedDoc:
    body = _clean(_decode_text(data))
    sections = [Section(heading_path=[], text=body)] if body else []
    return ParsedDoc(title=_stem(filename), sections=sections)


def _parse_html(data: bytes, filename: str) -> ParsedDoc:
    import trafilatura

    if not data.strip():
        return ParsedDoc(title=_stem(filename))
    try:
        extracted = trafilatura.extract(
            data, output_format="markdown", include_formatting=True, include_tables=True
        )
        meta = trafilatura.extract_metadata(data)
    except Exception as exc:
        raise ParseError(f"Could not parse HTML: {exc}") from exc
    h1, sections = _parse_markdown_text(extracted or "")
    title = (meta.title if meta is not None else None) or h1 or _stem(filename)
    return ParsedDoc(title=title.strip(), sections=sections)


def _parse_docx(data: bytes, filename: str) -> ParsedDoc:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise ParseError(f"Could not open DOCX file: {exc}") from exc

    builder = _SectionBuilder()
    title = (document.core_properties.title or "").strip()
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            style = (block.style.name if block.style is not None else "") or ""
            text = block.text
            if style == "Title":
                title = title or text.strip()
                continue
            match = re.fullmatch(r"Heading (\d)", style)
            if match:
                builder.heading(int(match.group(1)), text)
            else:
                builder.text(text)
        elif isinstance(block, Table):
            rows = [" | ".join(cell.text.strip() for cell in row.cells) for row in block.rows]
            builder.text("\n".join(rows))
    builder.flush()
    return ParsedDoc(title=title or _stem(filename), sections=builder.sections)


def _parse_pdf(data: bytes, filename: str) -> ParsedDoc:
    import pymupdf

    try:
        pdf = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise ParseError(f"Could not open PDF file: {exc}") from exc
    with pdf:
        if pdf.needs_pass:
            raise ParseError("PDF is password-protected")
        # Heading path for each page from the outline (TOC): entries starting on or
        # before the page, maintained as a level stack.
        toc: list[list[object]] = pdf.get_toc(simple=True)
        sections: list[Section] = []
        stack: list[tuple[int, str]] = []
        toc_i = 0
        for page_no in range(1, pdf.page_count + 1):
            page = pdf.load_page(page_no - 1)  # type: ignore[no-untyped-call]
            while toc_i < len(toc) and int(str(toc[toc_i][2])) <= page_no:
                level, heading = int(str(toc[toc_i][0])), str(toc[toc_i][1]).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, heading))
                toc_i += 1
            text = _clean(page.get_text("text"))
            if text:
                sections.append(Section(heading_path=[t for _, t in stack], text=text))
        meta_title = ((pdf.metadata or {}).get("title") or "").strip()
        title = meta_title or (str(toc[0][1]).strip() if toc else "") or _stem(filename)
    return ParsedDoc(title=title, sections=sections)


_PARSERS: dict[str, Callable[[bytes, str], ParsedDoc]] = {
    ".pdf": _parse_pdf,
    ".docx": _parse_docx,
    ".md": _parse_md,
    ".markdown": _parse_md,
    ".html": _parse_html,
    ".htm": _parse_html,
    ".txt": _parse_txt,
}


def parse(data: bytes, filename: str, fallback_title: str | None = None) -> ParsedDoc:
    """Parse by ``filename``'s extension; ``fallback_title`` replaces the filename stem
    when the document has no title of its own (e.g. a storage key named by hash)."""
    ext = PurePosixPath(filename).suffix.lower()
    parser = _PARSERS.get(ext)
    if parser is None:
        raise ParseError(f"Unsupported file type {ext or '(none)'!r}")
    try:
        doc = parser(data, filename)
    except ParseError:
        raise
    except Exception as exc:  # library bugs on hostile input are permanent, not transient
        raise ParseError(f"Could not parse {ext} file: {type(exc).__name__}") from exc
    doc.sections = [s for s in doc.sections if s.text.strip()]
    if not doc.sections:
        raise ParseError("Document contains no extractable text")
    stem = _stem(filename)
    if fallback_title and doc.title == stem:
        doc.title = fallback_title
    doc.title = " ".join(doc.title.split())[:512] or fallback_title or stem
    return doc
