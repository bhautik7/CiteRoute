# CiteRoute Architecture Overview

CiteRoute is a document question-answering system built on retrieval-augmented generation (RAG). Users upload documents or submit URLs, ask questions in a chat interface, and receive streamed answers that cite the exact passages they were drawn from.

## Components

The system has five main parts:

- **Web app** - a Next.js frontend with a chat page and a document library. It talks to the API over HTTPS and keeps the sign-in token in the browser tab's session storage.
- **API** - a FastAPI service written in Python 3.12. It handles authentication, document uploads, URL ingestion, chat streaming and chat history.
- **Ingestion worker** - a Celery worker that parses, chunks, embeds and indexes documents in the background. Redis is the message broker.
- **Postgres** - stores document metadata, chat sessions, messages and per-answer routing logs.
- **Qdrant** - the vector database. Each chunk is stored with a dense embedding and a sparse BM25-style vector so that searches can combine semantic and keyword matching.

Raw uploaded files are kept in object storage: a local directory in development, or a Cloudflare R2 bucket (S3-compatible) in production.

## Request flow for a question

1. The browser sends the question to `POST /chat/stream`.
2. The API optionally rewrites the question using the recent chat history, so follow-up questions such as "what about the second one?" become standalone queries.
3. Hybrid retrieval fetches 30 candidate chunks from Qdrant, filtered to the caller's workspace.
4. A reranker narrows the candidates to the 6 most relevant passages.
5. The router decides whether the question needs the strong model tier or the cheaper weak tier.
6. The LLM client streams the answer token by token. The API forwards tokens to the browser as Server-Sent Events, followed by a citations event and a done event.

## Workspaces

Every document carries a workspace tag. There are two workspaces: `owner`, the private knowledge base of the single owner, and `demo`, a read-only sample collection used by public demo visitors. Every retrieval query filters on the workspace, so demo visitors can never see the owner's documents.

## Design goals

CiteRoute is designed to run entirely on free cloud tiers while still behaving like a production service: it degrades gracefully when an external provider fails, it records which model answered each question and what it cost, and it is instrumented with traces and metrics.
