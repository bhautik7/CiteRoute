# Model Routing with RouteLLM

Not every question needs the most capable model. "What port does Qdrant use?" can be answered by a small, fast model; "Compare the trade-offs of the two retry strategies across all documents" benefits from a stronger one. CiteRoute routes each question to one of two tiers to balance answer quality against cost and latency.

## The two tiers

- **Strong tier** - Gemini 2.5 Flash first, then Groq Llama 3.3 70B, then the weak chain.
- **Weak tier** - Groq Llama 3.1 8B Instant first, then Gemini 2.5 Flash-Lite.

## The RouteLLM contract

RouteLLM, an open-source project from LMSYS, frames routing as a prediction problem. A router gives each query a score: the probability that the strong model's answer would beat the weak model's answer, sometimes called the strong win rate. A threshold turns the score into a decision: if the score is greater than or equal to the threshold, the strong tier is used. CiteRoute keeps exactly this contract, with a default threshold of **0.5** (`ROUTER_THRESHOLD`). Raising the threshold sends fewer questions to the strong tier and lowers cost.

## Router backends

CiteRoute supports two scorers behind the same interface:

- **Heuristic scorer (default).** A pure-Python approximation of the strong win rate that needs no extra dependencies. Longer questions, multi-part questions, code or math keywords, requests to compare, analyse or synthesise, and retrieved context that spans many documents or covers few of the query's terms all push the score up.
- **RouteLLM scorer (optional).** Wraps the real RouteLLM controller with the matrix-factorisation (`mf`) router. It is enabled with `ROUTER_BACKEND=routellm` when the package is installed.

The heuristic is the default because the RouteLLM package pulls in PyTorch and large model files, and its matrix-factorisation router needs an external embedding API. That is too heavy for a free hosting tier.

## Safe fallback

If the configured scorer raises an error, is not installed, or returns a score outside the range 0 to 1, the heuristic scorer decides instead, using its own threshold (`ROUTER_HEURISTIC_THRESHOLD`), and the routing reason records that a fallback happened.

## Routing logs

Every saved answer gets a routing log row with the chosen tier, the router score, the model that actually served the answer, latency, input and output token counts, and an estimated cost. These logs feed the routing dashboard, which shows how often each tier is used and what the routing decisions save compared with always using the strong model.
