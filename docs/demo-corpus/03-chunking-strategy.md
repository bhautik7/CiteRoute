# Chunking Strategy

Retrieval works on chunks, not whole documents. A good chunk is small enough to be specific and large enough to carry a complete thought. CiteRoute uses structure-aware, token-bounded chunking.

## Token budget

Chunks are measured in tokens using the `cl100k_base` byte-pair encoding from the tiktoken library. The default maximum chunk size is **500 tokens**, with an **overlap of 50 tokens** between consecutive chunks of the same section. Windows therefore advance by 450 tokens at a time. The overlap keeps a sentence that straddles a boundary visible in both neighbouring chunks.

If the tokenizer vocabulary cannot be loaded, for example on a machine without network access and without a cached vocabulary, the chunker logs a warning and falls back to a simple regex estimate that counts one token per word or punctuation character. Ingestion keeps working, only with slightly less accurate chunk sizes.

## Respecting document structure

Chunks never span two sections. When a parser reads a Markdown, HTML, DOCX or PDF document it records, for each section, the path of headings above it. Every chunk inherits exactly one heading path. This has two benefits:

- Citations can show where a passage came from, for example "Deployment > Environment variables".
- A chunk never mixes the end of one topic with the start of an unrelated one, which makes embeddings more focused.

## Safe slicing

Chunk text is sliced from the original section text so that whitespace and formatting are preserved. Cuts are only made at positions that do not split a character, and every chunk is re-counted after slicing to guarantee it never exceeds the token budget.

## Why not fixed-size character chunks?

Fixed-size character windows are simpler, but they ignore both the model's real unit of cost (tokens) and the document's own structure. Token-bounded chunks make the context budget for the prompt predictable, and heading-aware chunks make citations meaningful.

## Chunk identity

Each chunk is identified by its document id and its ordinal position (`ord`). Indexing is idempotent per `(document id, ord)`: if a worker crashes halfway and the task is retried, re-indexing overwrites the same points instead of adding duplicates, and stale points from an older version of the document are pruned at the end.
