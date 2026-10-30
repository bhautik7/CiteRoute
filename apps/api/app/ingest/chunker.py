"""Structure-aware, token-bounded chunking.

Tokens are approximated offline (no tokenizer download): each word run or single
punctuation character is one token, which tracks sub-word BPE counts closely enough
for a ~500-token budget while staying deterministic and hermetic. Chunks never span
sections, so every chunk carries exactly one ``heading_path``. Chunk text is sliced
from the original section text, preserving whitespace and line breaks.
"""

import re
from dataclasses import dataclass

from app.ingest.parsers import ParsedDoc

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")


@dataclass
class Chunk:
    ord: int
    text: str
    heading_path: list[str]


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def count_tokens(text: str) -> int:
    return len(tokenize(text))


def chunk(doc: ParsedDoc, max_tokens: int = 500, overlap: int = 50) -> list[Chunk]:
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if not 0 <= overlap < max_tokens:
        raise ValueError("overlap must be >= 0 and < max_tokens")

    chunks: list[Chunk] = []
    stride = max_tokens - overlap
    for section in doc.sections:
        spans = [m.span() for m in _TOKEN_RE.finditer(section.text)]
        if not spans:
            continue
        start = 0
        while True:
            end = min(start + max_tokens, len(spans))
            text = section.text[spans[start][0] : spans[end - 1][1]]
            chunks.append(
                Chunk(ord=len(chunks), text=text, heading_path=list(section.heading_path))
            )
            if end == len(spans):
                break
            start += stride
    return chunks
