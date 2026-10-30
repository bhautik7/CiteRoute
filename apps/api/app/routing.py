"""Query routing: pick the ``weak`` or ``strong`` LLM tier for a question (RouteLLM contract).

RouteLLM (lm-sys) frames routing as: a router scores a query with the probability that
the *strong* model's answer beats the weak model's ("strong win rate", in [0, 1]); a
threshold turns that into a decision (score >= threshold -> strong). This module keeps
that contract behind the ``RouterScorer`` protocol:

* ``HeuristicScorer`` (default and fallback; pure Python, no deps). It approximates the
  win rate from text features: longer queries, multi-part questions, code/math keywords,
  comparison/analysis/synthesis requests, and retrieval context that spans many documents
  or covers few of the query's terms all push the score up. It uses only counts and text
  of the retrieved hits, never ``Hit.score``: scores from different rerankers (and the
  fusion stage) have different scales and are not comparable.
* ``RouteLLMScorer`` (optional adapter). Wraps the real ``routellm`` ``Controller`` with
  the matrix-factorisation ("mf") router and a configurable checkpoint. It is imported
  lazily and only used when ``ROUTER_BACKEND=routellm`` and the package is installed.

Why not RouteLLM by default: the ``routellm`` package pulls torch and large model files
(and its MF router embeds prompts with an OpenAI embedding model, which needs an
``OPENAI_API_KEY`` and network). That is too heavy for a free Hugging Face Space, so the
heuristic is the default; the adapter stays available for a bigger host.

If the configured scorer raises, is unavailable, or returns a score outside [0, 1], the
heuristic decides instead (with ``ROUTER_HEURISTIC_THRESHOLD``) and ``Route.reason`` says
so. ``ROUTER_THRESHOLD`` applies to the configured backend; RouteLLM thresholds must be
calibrated per router (its ``calibrate_threshold`` tool). The heuristic always uses
``ROUTER_HEURISTIC_THRESHOLD`` (default 0.3, set from the eval harness: see README).
"""

import importlib
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol

from app.config import get_settings
from app.sparse import tokens
from app.vectorstore import Hit

log = logging.getLogger(__name__)

Tier = Literal["weak", "strong"]


@dataclass(frozen=True)
class Route:
    tier: Tier
    score: float  # estimated P(strong model wins), in [0, 1]
    reason: str


class RouterScorer(Protocol):
    name: str

    def score(self, query: str, hits: list[Hit]) -> float: ...


class RouterUnavailable(RuntimeError):
    """The scorer cannot run at all (package missing, model failed to load)."""


# -- heuristic ------------------------------------------------------------------------

_CODE_MATH = re.compile(
    r"```|`[^`]+`|\b((?<!status )code|function|method|class|python|javascript|typescript|java|"
    r"sql|regex|"
    r"algorithm|implement\w*|debug\w*|bug|stack ?trace|exception|compile\w*|script|refactor\w*|"
    r"calculat\w*|comput\w*|equation|formula|integral|derivative|probabilit\w*|prove|proof|"
    r"solve|statistic\w*)\b|\d+\s*[+*/^=]\s*\d+",  # no "-": dates/ranges
    re.IGNORECASE,
)
_ANALYSIS = re.compile(
    r"\b(compar\w*|contrast\w*|versus|vs\.?|differences?|differs?|differentiat\w*|"
    r"trade-?offs?|pros and cons|analy[sz]\w*|evaluat\w*|assess\w*|synthes\w*|"
    r"implications?|critique|explain (why|how)|step[- ]by[- ]step|"
    r"summari[sz]e|walk (me )?through|describe how|how would|"
    r"(and|but) (why|how)|why (does|do|is|are|would|did)|across (all|the)|"
    r"cover(ing)?|including)\b",
    re.IGNORECASE,
)
_PART_MARKERS = re.compile(
    r"\b(also|additionally|furthermore|as well as|and then|then)\b|^\s*(\d+[.)]|[-*])\s",
    re.IGNORECASE | re.MULTILINE,
)
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "please",
        "tell",
        "that",
        "the",
        "their",
        "there",
        "this",
        "to",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    ]
)

BASE = 0.05
LONG_WORDS, VERY_LONG_WORDS = 20, 50
W_LONG, W_VERY_LONG = 0.15, 0.3
W_MULTI_PART = 0.2
W_CODE_MATH = 0.25
W_ANALYSIS = 0.25
MANY_SOURCES = 5  # of the usual ~6 reranked hits: broad context, not just a few related docs
W_MANY_SOURCES = 0.1
LOW_COVERAGE_MIN_HITS, LOW_COVERAGE = 3, 0.5
W_LOW_COVERAGE = 0.15


class HeuristicScorer:
    """Feature-based estimate of the strong model's win rate (see module docstring)."""

    name = "heuristic"

    def score(self, query: str, hits: list[Hit]) -> float:
        return self.explain(query, hits)[0]

    def explain(self, query: str, hits: list[Hit]) -> tuple[float, list[str]]:
        score = BASE
        why: list[str] = []
        words = tokens(query)
        if len(words) >= VERY_LONG_WORDS:
            score += W_VERY_LONG
            why.append("very long")
        elif len(words) >= LONG_WORDS:
            score += W_LONG
            why.append("long")
        parts = query.count("?") + len(_PART_MARKERS.findall(query))
        if parts >= 2:
            score += W_MULTI_PART
            why.append("multi-part")
        if _CODE_MATH.search(query):
            score += W_CODE_MATH
            why.append("code/math")
        if _ANALYSIS.search(query):
            score += W_ANALYSIS
            why.append("comparison/analysis")
        if len({h.doc_id for h in hits}) >= MANY_SOURCES:
            score += W_MANY_SOURCES
            why.append("many sources")
        if len(hits) >= LOW_COVERAGE_MIN_HITS and _coverage(words, hits) < LOW_COVERAGE:
            score += W_LOW_COVERAGE
            why.append("low context coverage")
        return min(1.0, max(0.0, score)), why


def _coverage(query_words: list[str], hits: list[Hit]) -> float:
    """Fraction of the query's content words that occur in any retrieved hit's text."""
    terms = {w for w in query_words if w not in _STOPWORDS}
    if not terms:
        return 1.0
    seen: set[str] = set()
    for h in hits:
        seen.update(tokens(h.text))
    return len(terms & seen) / len(terms)


# -- RouteLLM adapter -----------------------------------------------------------------


class RouteLLMScorer:
    """Adapter over ``routellm.controller.Controller`` (optional dependency, lazy).

    The controller is built on first use; if the package is missing or the router fails
    to load, ``RouterUnavailable`` is raised on every call (until restart) so the router
    falls back to the heuristic without retrying a slow load per request.

    Blocking: ``score`` is synchronous and may load model weights and do network I/O (the
    MF router embeds the prompt via a remote embedding API). Never call it on the event
    loop; async callers go through ``Router.route`` in a threadpool.
    """

    name = "routellm"

    def __init__(
        self,
        router: str = "mf",
        checkpoint: str = "routellm/mf_gpt4_augmented",
        strong_model: str = "strong",
        weak_model: str = "weak",
        importer: Callable[[str], Any] = importlib.import_module,
    ) -> None:
        self._router = router
        self._checkpoint = checkpoint
        self._strong = strong_model
        self._weak = weak_model
        self._import = importer
        self._impl: Any = None
        self._unavailable = ""

    def _load(self) -> Any:
        if self._unavailable:
            raise RouterUnavailable(self._unavailable)
        if self._impl is None:
            try:
                module = self._import("routellm.controller")
            except ImportError:
                self._unavailable = "routellm package not installed"
                raise RouterUnavailable(self._unavailable) from None
            try:
                controller = module.Controller(
                    routers=[self._router],
                    strong_model=self._strong,
                    weak_model=self._weak,
                    config={self._router: {"checkpoint_path": self._checkpoint}},
                )
                self._impl = controller.routers[self._router]
            except Exception as exc:
                self._unavailable = f"router failed to load: {type(exc).__name__}"
                raise RouterUnavailable(self._unavailable) from None
        return self._impl

    def score(self, query: str, hits: list[Hit]) -> float:
        return float(self._load().calculate_strong_win_rate(query))


# -- router ---------------------------------------------------------------------------


class Router:
    """``route(query, hits)`` -> ``Route``. ``scorer=None`` means heuristic only."""

    def __init__(
        self,
        scorer: RouterScorer | None = None,
        threshold: float | None = None,
        heuristic_threshold: float | None = None,
    ) -> None:
        settings = get_settings()
        self._scorer = scorer
        self._threshold = settings.router_threshold if threshold is None else threshold
        self._heuristic_threshold = (
            settings.router_heuristic_threshold
            if heuristic_threshold is None
            else heuristic_threshold
        )
        self._heuristic = HeuristicScorer()

    def route(self, query: str, hits: list[Hit]) -> Route:
        """Score ``query`` and pick a tier. Never raises for scorer failures.

        Synchronous. With the default heuristic it is pure CPU and fast, but with the
        ``routellm`` backend it may block on model loading and network I/O, so async
        callers must run it in a threadpool (e.g. ``await run_in_threadpool(router.route,
        query, hits)``) rather than on the event loop.
        """
        if self._scorer is None:
            return self._by_heuristic(query, hits, self._heuristic_threshold, "")
        name = self._scorer.name
        try:
            score = float(self._scorer.score(query, hits))
        except RouterUnavailable as exc:
            prefix = f"{name} unavailable ({exc})"
        except Exception as exc:
            # type only: messages could embed request details
            prefix = f"{name} failed ({type(exc).__name__})"
        else:
            if math.isfinite(score) and 0.0 <= score <= 1.0:
                tier: Tier = "strong" if score >= self._threshold else "weak"
                reason = f"{name}: p_strong={score:.2f} vs threshold {self._threshold:.2f}"
                return Route(tier, score, reason)
            prefix = f"{name} returned invalid score"
        log.warning("router %s; using heuristic", prefix)
        return self._by_heuristic(query, hits, self._heuristic_threshold, prefix + "; ")

    def _by_heuristic(self, query: str, hits: list[Hit], threshold: float, prefix: str) -> Route:
        score, why = self._heuristic.explain(query, hits)
        tier: Tier = "strong" if score >= threshold else "weak"
        features = ", ".join(why) if why else "simple query"
        reason = f"{prefix}heuristic: {features} (score {score:.2f} vs threshold {threshold:.2f})"
        return Route(tier, score, reason)


@lru_cache(maxsize=1)
def get_router() -> Router:
    s = get_settings()
    scorer: RouterScorer | None = None
    if s.router_backend == "routellm":
        scorer = RouteLLMScorer(
            router=s.routellm_router,
            checkpoint=s.routellm_checkpoint,
            strong_model=s.gemini_strong_model,
            weak_model=s.groq_weak_model,
        )
    elif s.router_backend != "heuristic":
        log.warning("unknown ROUTER_BACKEND %r; using heuristic", s.router_backend)
    return Router(scorer=scorer)
