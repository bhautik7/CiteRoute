import itertools

import pytest
import tiktoken

from app.ingest import chunker
from app.ingest.chunker import chunk, count_tokens, tokenize
from app.ingest.parsers import ParsedDoc, Section

# Common English words that are each a single cl100k_base token (with a leading space),
# so token boundaries in the source and in every re-tokenised chunk line up exactly.
_WORDS = [
    "the",
    "quick",
    "brown",
    "fox",
    "jumps",
    "over",
    "a",
    "lazy",
    "dog",
    "while",
    "users",
    "read",
    "short",
    "reports",
    "about",
    "cloud",
    "storage",
    "and",
    "fast",
    "search",
    "with",
    "good",
    "results",
    "every",
    "day",
]

CL100K = tiktoken.get_encoding("cl100k_base")


def _prose(n_words: int) -> str:
    return " ".join(itertools.islice(itertools.cycle(_WORDS), n_words))


def test_chunker_uses_real_cl100k_tokenizer() -> None:
    assert chunker.tokenizer_name() == "cl100k_base"
    sample = "Tokenization of naïve café prices: €12.50 per kilowatt-hour!"
    assert count_tokens(sample) == len(CL100K.encode(sample))
    assert count_tokens("tokenization") == 2  # the regex estimate would say 1
    assert "".join(tokenize(sample)) == sample


def test_chunker_respects_max_tokens_and_overlap() -> None:
    text = _prose(1000)
    total = len(CL100K.encode(text))
    doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text=text)])
    chunks = chunk(doc, max_tokens=100, overlap=20)

    assert len(chunks) > 1
    assert [c.ord for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert len(CL100K.encode(c.text)) <= 100
    for c in chunks[:-1]:
        assert len(CL100K.encode(c.text)) == 100  # windows are filled, not under-used
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert CL100K.encode(prev.text)[-20:] == CL100K.encode(nxt.text)[:20]
    # windows advance by max_tokens - overlap and together cover the whole section
    assert len(chunks) == 1 + -(-(total - 100) // 80)
    assert text.startswith(chunks[0].text)
    assert text.endswith(chunks[-1].text)


def test_chunker_never_exceeds_max_tokens_on_unicode_and_code() -> None:
    text = (
        "日本語のテキストと emoji 🚀🔥 mixed with code `def f(x): return x**2` and "
        "naïve café — ¿qué tal? Ünïcödé ñ "
    ) * 40
    doc = ParsedDoc(title="t", sections=[Section(heading_path=["h"], text=text)])
    chunks = chunk(doc, max_tokens=37, overlap=5)
    assert len(chunks) > 5
    for c in chunks:
        assert 0 < len(CL100K.encode(c.text)) <= 37
        assert c.text in text
        assert "�" not in c.text  # never split a multi-byte character


def test_chunker_keeps_heading_path() -> None:
    doc = ParsedDoc(
        title="t",
        sections=[
            Section(heading_path=["Guide", "Install"], text=_prose(250)),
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


def test_chunker_falls_back_to_estimate_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def unavailable(name: str) -> tiktoken.Encoding:
        raise OSError("vocab not cached")

    monkeypatch.setattr(tiktoken, "get_encoding", unavailable)
    chunker.reset_tokenizer()
    try:
        with caplog.at_level("WARNING", logger="app.ingest.chunker"):
            assert chunker.tokenizer_name() == "regex-estimate"
        assert "falling back" in caplog.text
        assert count_tokens("tokenization") == 1
        doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text=_prose(300))])
        assert all(count_tokens(c.text) <= 50 for c in chunk(doc, max_tokens=50, overlap=5))
    finally:
        monkeypatch.undo()
        chunker.reset_tokenizer()
    assert chunker.tokenizer_name() == "cl100k_base"


def test_chunker_handles_multi_megabyte_single_section_quickly() -> None:
    import time

    text = _prose(600_000)  # ~3.5 MB, no headings, no paragraph breaks
    assert len(text) > 3_000_000
    doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text=text)])
    started = time.monotonic()
    chunks = chunk(doc, max_tokens=500, overlap=50)
    elapsed = time.monotonic() - started
    assert elapsed < 30
    assert len(chunks) > 1000
    assert all(len(CL100K.encode(c.text)) <= 500 for c in chunks)
    assert all(c.text in text for c in chunks[:50])


def test_chunker_tolerates_lone_surrogates() -> None:
    text = "before \ud800 after " * 50
    doc = ParsedDoc(title="t", sections=[Section(heading_path=[], text=text)])
    chunks = chunk(doc, max_tokens=20, overlap=5)
    assert chunks
    assert all(count_tokens(c.text) <= 20 for c in chunks)
    assert count_tokens("x \ud800 y") > 0
