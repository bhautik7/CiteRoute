# Hybrid Retrieval

CiteRoute retrieves passages with hybrid search: it combines dense semantic vectors with sparse keyword vectors and fuses the two rankings.

## Dense vectors

Dense embeddings capture meaning. Chunks and queries are embedded with Google's `gemini-embedding-001` model at 768 dimensions. Documents are embedded with a document task type and queries with a query task type, which the model uses to optimise the two sides of the comparison. Dense search finds passages that say the same thing in different words, for example matching "how do I sign in" to a section titled "Authentication".

## Sparse vectors

Sparse vectors capture exact terms. Each chunk is also encoded as a BM25-style sparse vector computed locally, without any external service. Sparse search is strong where dense search is weak: product names, error codes, configuration keys such as `ROUTER_THRESHOLD`, and rare words that an embedding model may blur together.

## Fusion with Reciprocal Rank Fusion

Both searches run inside a single Qdrant query using its prefetch feature, and the results are combined with **Reciprocal Rank Fusion (RRF)**. RRF scores each passage by summing `1 / (k + rank)` over the rankings it appears in. Because it only uses ranks, not raw scores, it does not need the dense and sparse scores to be on the same scale. A passage that ranks well in both lists rises to the top.

## Candidate and final counts

Retrieval fetches **30 candidates** (`RETRIEVAL_CANDIDATES`) and the reranker keeps the **top 6** (`RETRIEVAL_TOP_K`). The larger candidate pool gives the reranker room to correct mistakes made by the cheaper first stage.

## Workspace filtering

Every search carries a filter on the workspace payload field. The filter is applied inside Qdrant, before ranking, so a query in the demo workspace cannot return owner chunks even if they would score higher.

## Query rewriting

In a multi-turn conversation, the latest message is often not a complete question on its own. Before retrieval, an optional rewriter turns the latest message plus recent history into a standalone query. If the rewriter fails or returns blank text, the original question is used unchanged.

## Degraded modes

If the embedding service is unavailable at query time, retrieval can still run the sparse half of the search, so keyword matches remain available instead of the request failing outright.
