from pathlib import Path

import pytest

from app.ingest.parsers import ParseError, parse

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_parse_pdf_extracts_text() -> None:
    doc = parse(_read("sample.pdf"), "sample.pdf")
    assert doc.title == "Quarterly Revenue Report"
    full = "\n".join(s.text for s in doc.sections)
    assert "Revenue grew twelve percent" in full
    assert "continued growth" in full
    outlook = next(s for s in doc.sections if "continued growth" in s.text)
    assert outlook.heading_path == ["Quarterly Revenue Report", "Outlook"]


def test_parse_docx_headings_become_heading_path() -> None:
    doc = parse(_read("sample.docx"), "sample.docx")
    assert doc.title == "Employee Handbook"
    by_text = {s.text: s.heading_path for s in doc.sections}
    vacation = next(k for k in by_text if "paid vacation" in k)
    dental = next(k for k in by_text if "Dental" in k)
    conduct = next(k for k in by_text if "respectful" in k)
    assert by_text[vacation] == ["Benefits"]
    assert by_text[dental] == ["Benefits", "Health Insurance"]
    assert by_text[conduct] == ["Conduct"]


def test_parse_md_and_html() -> None:
    md = parse(_read("sample.md"), "sample.md")
    assert md.title == "Deployment Guide"
    env = next(s for s in md.sections if "JWT_SECRET" in s.text)
    assert env.heading_path == ["Deployment Guide", "Prerequisites", "Environment variables"]
    rollback = next(s for s in md.sections if "previous image" in s.text)
    assert rollback.heading_path == ["Deployment Guide", "Rollback"]

    html = parse(_read("sample.html"), "sample.html")
    assert html.title == "Caching Strategies"
    full = "\n".join(s.text for s in html.sections)
    assert "write-through cache updates" in full
    assert "Copyright footer" not in full  # boilerplate stripped by trafilatura
    inval = next(s for s in html.sections if "stale entries" in s.text)
    assert inval.heading_path[-1] == "Cache invalidation"

    txt = parse(b"plain text body\n", "notes.txt")
    assert txt.sections[0].text == "plain text body"
    assert txt.title == "notes"


@pytest.mark.parametrize("name", ["empty.txt", "empty.md", "empty.html"])
def test_parse_empty_raises_parse_error(name: str) -> None:
    with pytest.raises(ParseError, match="no extractable text"):
        parse(b"  \n\t \r\n  ", name)


def test_parse_unsupported_and_corrupt_raise_parse_error() -> None:
    with pytest.raises(ParseError, match="Unsupported"):
        parse(b"MZ\x90\x00", "virus.exe")
    with pytest.raises(ParseError):
        parse(b"not really a pdf", "broken.pdf")
    with pytest.raises(ParseError):
        parse(b"not a zip", "broken.docx")
    with pytest.raises(ParseError):
        parse(b"\x00\x01\x02binary", "binary.txt")


def test_parse_uses_fallback_title_instead_of_filename_stem() -> None:
    key = "owner/" + "a" * 64 + ".txt"
    assert parse(b"hello", key, fallback_title="meeting-notes").title == "meeting-notes"
    assert parse(b"# Real Title\n\nbody", "x.md", fallback_title="fb").title == "Real Title"
    assert parse(b"hello", "notes.txt").title == "notes"  # backward compatible


def test_parse_wraps_unexpected_parser_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ingest import parsers

    def explode(data: bytes, filename: str) -> parsers.ParsedDoc:
        raise KeyError("internal library bug")

    monkeypatch.setitem(parsers._PARSERS, ".txt", explode)
    with pytest.raises(ParseError, match="Could not parse"):
        parse(b"hello", "a.txt")
