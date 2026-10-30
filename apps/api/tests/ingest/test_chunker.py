import pytest

from app.ingest.chunker import chunk, count_tokens, tokenize
from app.ingest.parsers import ParsedDoc, Section


def _words(n: int, prefix: str = "w") -> str:
    return " ".join(f"{prefix}{i}" for i in range(n))


def test_chunker_respects_max_tokens_and_overlap() -> None:
    doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text=_words(1000))])
    chunks = chunk(doc, max_tokens=100, overlap=20)

    assert len(chunks) > 1
    assert [c.ord for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert count_tokens(c.text) <= 100
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert tokenize(prev.text)[-20:] == tokenize(nxt.text)[:20]
    # every token of the source is covered
    covered = set()
    for c in chunks:
        covered.update(tokenize(c.text))
    assert covered == set(tokenize(_words(1000)))


def test_chunker_keeps_heading_path() -> None:
    doc = ParsedDoc(
        title="t",
        sections=[
            Section(heading_path=["Guide", "Install"], text=_words(250, "a")),
            Section(heading_path=["Guide", "Usage"], text="short usage section"),
        ],
    )
    chunks = chunk(doc, max_tokens=100, overlap=10)

    install = [c for c in chunks if c.heading_path == ["Guide", "Install"]]
    usage = [c for c in chunks if c.heading_path == ["Guide", "Usage"]]
    assert len(install) >= 3
    assert len(usage) == 1
    assert usage[0].text == "short usage section"
    # chunks never mix sections
    assert all("usage" not in c.text for c in install)


def test_chunker_rejects_bad_params() -> None:
    doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text="x")])
    with pytest.raises(ValueError):
        chunk(doc, max_tokens=10, overlap=10)
    with pytest.raises(ValueError):
        chunk(doc, max_tokens=0, overlap=0)
