# The Ingestion Pipeline

Ingestion turns an uploaded file or a fetched web page into searchable chunks. It runs asynchronously so that the upload request returns quickly.

## Accepting a document

A document enters the system in one of two ways:

- **File upload** through `POST /documents`, as a multipart form with a single `file` field. Supported formats are PDF, DOCX, Markdown, HTML and plain text. The upload is read as a bounded stream and rejected with HTTP 413 if it exceeds the configured limit (25 MB by default). Files with an unsupported extension are rejected with HTTP 415.
- **URL ingestion** through `POST /documents/url`. The API fetches the page itself, with protections against server-side request forgery described in the security guide.

## Deduplication by content hash

Before storing anything, the API computes the SHA-256 hash of the raw bytes. If a document with the same hash already exists in the same workspace, the existing document is returned instead of creating a duplicate, and the response status is 200 instead of 202. Uploading the same file twice under different names therefore never produces duplicate chunks. If the earlier attempt had failed, the document is retried under the same id.

## Document status

Each document moves through a small state machine:

- `pending` - stored and queued, not yet picked up by a worker.
- `processing` - a worker is parsing, chunking and embedding it.
- `ready` - all chunks are indexed and the document is searchable.
- `failed` - ingestion stopped; a short reason is stored in the `error` field.

The document library in the web app polls the list of documents every few seconds while any document is pending or processing, and stops polling once every document has reached `ready` or `failed`.

## Worker steps

The Celery task `ingest_document` performs these steps:

1. Load the stored bytes from object storage.
2. Parse them into sections. Each section keeps its heading path, for example `["Setup", "Linux"]`.
3. Split sections into chunks (see the chunking guide).
4. Embed the chunks in batches and upsert them into Qdrant together with sparse vectors.
5. Mark the document `ready`.

Transient errors, such as an embedding quota being exhausted, are retried up to three times with exponential backoff. Permanent errors, such as a file with no extractable text, mark the document `failed` immediately. Reasons shown to users never include raw exception text, because exception messages can leak keys, URLs or internal details.

## Deleting a document

`DELETE /documents/{id}` removes the document's chunks from Qdrant, deletes its row, and deletes the stored file unless another document shares it. Only the owner can delete documents.
