"""Structure-aware, token-bounded chunking.

Tokens are counted with tiktoken's ``cl100k_base`` BPE. The vocab is loaded from
tiktoken's cache (``TIKTOKEN_CACHE_DIR``, baked into the dev image and pre-fetched in
CI). If it cannot be loaded, a warning is logged and the chunker falls back to a regex
estimate (one token per word run or punctuation character), so ingestion keeps working.

Chunks never span sections, so every chunk has exactly one ``heading_path``. Windows of
``max_tokens`` advance by ``max_tokens - overlap``. Chunk text is sliced from the
original section text (whitespace kept), only at boundaries that do not split a
character, and is re-counted so it never exceeds ``max_tokens``.
"""

import logging
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache

import tiktoken

from app.ingest.parsers import ParsedDoc

logger = logging.getLogger(__name__)

ENCODING_NAME = "cl100k_base"
FALLBACK_NAME = "regex-estimate"
_TOKEN_RE = re.compile(r"\w+|[^\w\s]")
_SURROGATES = re.compile(r"[\ud800-\udfff]")
MAX_PIECE_CHARS = 200_000


@dataclass
class Chunk:
    ord: int
    text: str
    heading_path: list[str]


@lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding | None:
    try:
        return tiktoken.get_encoding(ENCODING_NAME)
    except Exception as exc:
        logger.warning(
            "tiktoken %s vocab unavailable (%s); falling back to regex token estimate",
            ENCODING_NAME,
            exc,
        )
        return None


def reset_tokenizer() -> None:
    _encoding.cache_clear()


def tokenizer_name() -> str:
    return ENCODING_NAME if _encoding() is not None else FALLBACK_NAME


def _scrub(text: str) -> str:
    """Lone surrogates cannot be UTF-8 encoded; replace them with U+FFFD."""
    return _SURROGATES.sub("\ufffd", text)


def _pieces(text: str, limit: int = MAX_PIECE_CHARS) -> list[str]:
    """Split very large sections at paragraph/line/word breaks so tokenising stays
    bounded in memory (windows do not overlap across these cuts)."""
    out: list[str] = []
    start, n = 0, len(text)
    while n - start > limit:
        stop = start + limit
        cut = -1
        for sep in ("\n\n", "\n", " "):
            cut = text.rfind(sep, start + limit // 2, stop)
            if cut != -1:
                cut += len(sep)
                break
        if cut == -1:
            cut = stop
        out.append(text[start:cut])
        start = cut
    out.append(text[start:])
    return out


def count_tokens(text: str) -> int:
    text = _scrub(text)
    enc = _encoding()
    if enc is None:
        return len(_TOKEN_RE.findall(text))
    return len(enc.encode(text, disallowed_special=()))


def _boundaries(text: str) -> list[int | None]:
    """Char offset of each token boundary 0..n (None where it splits a character).

    ``text[b[i]:b[j]]`` (both not None) is exactly tokens ``i..j-1``.
    """
    enc = _encoding()
    if enc is None:
        spans = [m.span() for m in _TOKEN_RE.finditer(text)]
        if not spans:
            return [0]
        starts: list[int | None] = [s for s, _ in spans]
        return [*starts, spans[-1][1]]

    # Walk token bytes, decoding incrementally: a boundary is clean once the pending
    # bytes decode as whole characters (memory stays O(tokens), no per-char map).
    bounds: list[int | None] = [0]
    char_pos = 0
    pending = b""
    for token in enc.encode(text, disallowed_special=()):
        pending += enc.decode_single_token_bytes(token)
        try:
            char_pos += len(pending.decode("utf-8"))
        except UnicodeDecodeError:
            bounds.append(None)  # token ends inside a multi-byte character
            continue
        pending = b""
        bounds.append(char_pos)
    return bounds


def tokenize(text: str) -> list[str]:
    """Token texts (tokens that split a character are merged so pieces stay valid)."""
    text = _scrub(text)
    bounds = [b for b in _boundaries(text) if b is not None]
    return [text[a:b] for a, b in zip(bounds, bounds[1:], strict=False) if a != b]


def _window_texts(text: str, max_tokens: int, overlap: int) -> list[str]:
    bounds = _boundaries(text)
    n = len(bounds) - 1
    ok = [i for i, b in enumerate(bounds) if b is not None]  # always includes 0 and n
    offset = [b for b in bounds if b is not None]  # offset[k] == bounds[ok[k]]

    def last_ok_in(lo: int, hi: int) -> int:
        """Largest clean boundary in (lo, hi], else the smallest one above lo."""
        k = bisect_right(ok, hi) - 1
        return ok[k] if ok[k] > lo else ok[bisect_right(ok, lo)]

    def slice_(a: int, b: int) -> str:
        return text[offset[bisect_left(ok, a)] : offset[bisect_left(ok, b)]]

    stride = max_tokens - overlap
    texts: list[str] = []
    start = 0
    while start < n:
        end = last_ok_in(start, start + max_tokens)
        piece = slice_(start, end)
        # re-tokenising a slice can differ at its edges; shrink until it fits
        while count_tokens(piece) > max_tokens:
            k = bisect_left(ok, end) - 1
            if ok[k] <= start:
                break
            end = ok[k]
            piece = slice_(start, end)
        if piece.strip():
            texts.append(piece)
        if end >= n:
            break
        start = min(last_ok_in(start, start + stride), end)
    return texts


def chunk(doc: ParsedDoc, max_tokens: int = 500, overlap: int = 50) -> list[Chunk]:
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if not 0 <= overlap < max_tokens:
        raise ValueError("overlap must be >= 0 and < max_tokens")

    chunks: list[Chunk] = []
    for section in doc.sections:
        windows = (
            w
            for part in _pieces(_scrub(section.text))
            for w in _window_texts(part, max_tokens, overlap)
        )
        for piece in windows:
            chunks.append(
                Chunk(ord=len(chunks), text=piece, heading_path=list(section.heading_path))
            )
    return chunks
