"""Optional local hybrid (BM25 + dense RRF) and cross-encoder reranking.

Kept strictly opt-in behind the `[hybrid]` optional extra and the
`CKAN_RETRIEVAL_MODE` environment variable (`lexical`, `hybrid`, or
`hybrid-rerank`, defaulting to `lexical`). ML packages are imported lazily on
first non-lexical call, and any missing dependency or model/inference error
falls back cleanly to lexical BM25 without polluting stdout.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
import time
from collections.abc import Sequence
from typing import Any, Protocol

logger = logging.getLogger("mcp-ckan-server.retrieval")

RETRIEVAL_MODE_LEXICAL = "lexical"
RETRIEVAL_MODE_HYBRID = "hybrid"
RETRIEVAL_MODE_HYBRID_RERANK = "hybrid-rerank"
VALID_RETRIEVAL_MODES = frozenset(
    {
        RETRIEVAL_MODE_LEXICAL,
        RETRIEVAL_MODE_HYBRID,
        RETRIEVAL_MODE_HYBRID_RERANK,
    }
)

DEFAULT_DENSE_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_RERANK_MODEL = "cross-encoder/ms-marco-MiniLM-L6-v2"

# Standard Reciprocal Rank Fusion constant and bounded candidate pool size.
RRF_K = 60
CANDIDATE_POOL_SIZE = 15
# Minimum cosine similarity for a dense-only candidate to enter fusion, calibrated
# for the default BAAI/bge-small-en-v1.5 encoder so unrelated queries return empty.
# Override via CKAN_MIN_DENSE_COSINE when switching dense encoders.
MIN_DENSE_COSINE = 0.60

# Cooldown (seconds) before retrying a model backend after a load failure, so
# unreachable Hub or offline runs fall back immediately instead of blocking every query.
LOAD_FAILURE_COOLDOWN = 60.0

# Per-section embedding cache matching the 30-minute document crawl TTL.
EMBED_CACHE_TTL = 1800
MAX_EMBED_CACHE_ENTRIES = 4096


class DenseBackend(Protocol):
    """Minimal interface for a local dense text encoder."""

    model_name: str

    def encode_queries(self, queries: list[str]) -> list[list[float]]: ...

    def encode_documents(self, texts: list[str]) -> list[list[float]]: ...


class RerankBackend(Protocol):
    """Minimal interface for a local query-passage cross-encoder reranker."""

    model_name: str

    def score(self, query: str, texts: list[str]) -> list[float]: ...


def _is_hf_offline() -> bool:
    return os.getenv("HF_HUB_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


def _parse_model_spec(model_spec: str) -> tuple[str, str | None]:
    """Split an optional `repo_id@revision` spec while preserving local filesystem paths."""
    spec = model_spec.strip()
    if not spec or os.path.exists(spec) or "@" not in spec:
        return spec, None
    repo_id, revision = spec.rsplit("@", 1)
    repo_id = repo_id.strip()
    revision = revision.strip()
    if repo_id and revision:
        return repo_id, revision
    return spec, None


class _SentenceTransformerDenseBackend:
    """Lazy SentenceTransformer wrapper (default: BAAI/bge-small-en-v1.5)."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._model: Any = None
        self._prompts: dict[str, str] = {}
        self._last_load_error: Exception | None = None
        self._last_load_failed_at: float | None = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            if (
                self._last_load_failed_at is not None
                and time.time() - self._last_load_failed_at < LOAD_FAILURE_COOLDOWN
            ):
                raise RuntimeError(
                    f"Dense model {self.model_name!r} load skipped during cooldown after "
                    f"previous failure: {self._last_load_error}"
                ) from self._last_load_error
            try:
                from sentence_transformers import SentenceTransformer

                repo_id, revision = _parse_model_spec(self.model_name)
                load_kwargs: dict[str, Any] = {}
                if revision is not None:
                    load_kwargs["revision"] = revision
                try:
                    model = SentenceTransformer(repo_id, local_files_only=True, **load_kwargs)
                except OSError:
                    if _is_hf_offline():
                        raise
                    model = SentenceTransformer(repo_id, **load_kwargs)
            except Exception as exc:
                self._last_load_error = exc
                self._last_load_failed_at = time.time()
                raise
            prompts = getattr(model, "prompts", None)
            self._prompts = dict(prompts) if isinstance(prompts, dict) else {}
            self._last_load_error = None
            self._last_load_failed_at = None
            self._model = model
            return self._model

    def _encode(self, texts: list[str], prompt_name: str) -> list[list[float]]:
        if not texts:
            return []
        model = self._load()
        kwargs: dict[str, Any] = {
            "normalize_embeddings": True,
            "show_progress_bar": False,
        }
        if prompt_name in self._prompts:
            kwargs["prompt_name"] = prompt_name
        with self._infer_lock:
            vectors = model.encode(texts, **kwargs)
        if hasattr(vectors, "tolist"):
            vectors = vectors.tolist()
        return [list(map(float, row)) for row in vectors]

    def encode_queries(self, queries: list[str]) -> list[list[float]]:
        return self._encode(queries, "query")

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, "document")


class _CrossEncoderRerankBackend:
    """Lazy SentenceTransformers CrossEncoder wrapper."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._model: Any = None
        self._last_load_error: Exception | None = None
        self._last_load_failed_at: float | None = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            if (
                self._last_load_failed_at is not None
                and time.time() - self._last_load_failed_at < LOAD_FAILURE_COOLDOWN
            ):
                raise RuntimeError(
                    f"Rerank model {self.model_name!r} load skipped during cooldown after "
                    f"previous failure: {self._last_load_error}"
                ) from self._last_load_error
            try:
                from sentence_transformers import CrossEncoder

                repo_id, revision = _parse_model_spec(self.model_name)
                load_kwargs: dict[str, Any] = {}
                if revision is not None:
                    load_kwargs["revision"] = revision
                try:
                    model = CrossEncoder(repo_id, local_files_only=True, **load_kwargs)
                except OSError:
                    if _is_hf_offline():
                        raise
                    model = CrossEncoder(repo_id, **load_kwargs)
            except Exception as exc:
                self._last_load_error = exc
                self._last_load_failed_at = time.time()
                raise
            self._last_load_error = None
            self._last_load_failed_at = None
            self._model = model
            return self._model

    def score(self, query: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        model = self._load()
        pairs = [(query, text) for text in texts]
        with self._infer_lock:
            scores = model.predict(pairs, show_progress_bar=False)
        if hasattr(scores, "tolist"):
            scores = scores.tolist()
        if isinstance(scores, (int, float)):
            return [float(scores)]
        return [float(s) for s in scores]


_BACKEND_LOCK = threading.Lock()
_DENSE_BACKENDS: dict[str, DenseBackend] = {}
_RERANK_BACKENDS: dict[str, RerankBackend] = {}
_ENCODE_LOCKS: dict[str, threading.Lock] = {}

_EMBED_CACHE_LOCK = threading.Lock()
# (model_name, content_digest) -> (timestamp, normalized_vector)
_EMBED_CACHE: dict[tuple[str, str], tuple[float, list[float]]] = {}


def get_retrieval_mode(mode: str | None = None) -> str:
    """Resolve the active retrieval mode, falling back to `lexical` on unknown values."""
    raw = os.getenv("CKAN_RETRIEVAL_MODE", RETRIEVAL_MODE_LEXICAL) if mode is None else mode
    normalized = (raw or "").strip().lower()
    if not normalized:
        return RETRIEVAL_MODE_LEXICAL
    if normalized not in VALID_RETRIEVAL_MODES:
        logger.warning(
            "Unknown CKAN_RETRIEVAL_MODE=%r; falling back to %r",
            raw,
            RETRIEVAL_MODE_LEXICAL,
        )
        return RETRIEVAL_MODE_LEXICAL
    return normalized


def get_dense_model_name() -> str:
    return (os.getenv("CKAN_DENSE_MODEL") or DEFAULT_DENSE_MODEL).strip() or DEFAULT_DENSE_MODEL


def get_rerank_model_name() -> str:
    return (os.getenv("CKAN_RERANK_MODEL") or DEFAULT_RERANK_MODEL).strip() or DEFAULT_RERANK_MODEL


def get_min_dense_cosine(min_cosine: float | None = None) -> float:
    """Resolve the minimum dense cosine threshold from an argument or CKAN_MIN_DENSE_COSINE."""
    if min_cosine is not None:
        return min_cosine
    raw = os.getenv("CKAN_MIN_DENSE_COSINE", "").strip()
    if not raw:
        return MIN_DENSE_COSINE
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "Invalid CKAN_MIN_DENSE_COSINE=%r; falling back to %s",
            raw,
            MIN_DENSE_COSINE,
        )
        return MIN_DENSE_COSINE
    if not math.isfinite(value) or not -1.0 <= value <= 1.0:
        logger.warning(
            "Out-of-range CKAN_MIN_DENSE_COSINE=%r; falling back to %s",
            raw,
            MIN_DENSE_COSINE,
        )
        return MIN_DENSE_COSINE
    return value


def _get_dense_backend(model_name: str | None = None) -> DenseBackend:
    name = model_name or get_dense_model_name()
    with _BACKEND_LOCK:
        backend = _DENSE_BACKENDS.get(name)
        if backend is None:
            backend = _SentenceTransformerDenseBackend(name)
            _DENSE_BACKENDS[name] = backend
        return backend


def _get_rerank_backend(model_name: str | None = None) -> RerankBackend:
    name = model_name or get_rerank_model_name()
    with _BACKEND_LOCK:
        backend = _RERANK_BACKENDS.get(name)
        if backend is None:
            backend = _CrossEncoderRerankBackend(name)
            _RERANK_BACKENDS[name] = backend
        return backend


def _get_encode_lock(model_name: str) -> threading.Lock:
    with _BACKEND_LOCK:
        lock = _ENCODE_LOCKS.get(model_name)
        if lock is None:
            lock = threading.Lock()
            _ENCODE_LOCKS[model_name] = lock
        return lock


def clear_caches() -> None:
    """Reset in-process embedding and model caches (intended for tests)."""
    with _EMBED_CACHE_LOCK:
        _EMBED_CACHE.clear()
    with _BACKEND_LOCK:
        _DENSE_BACKENDS.clear()
        _RERANK_BACKENDS.clear()
        _ENCODE_LOCKS.clear()


def _content_digest(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_vector(vec: Sequence[float]) -> list[float]:
    values = [float(v) for v in vec]
    if not all(math.isfinite(v) for v in values):
        raise ValueError("Dense backend returned non-finite vector component")
    norm = math.sqrt(sum(v * v for v in values))
    if not math.isfinite(norm):
        raise ValueError("Dense backend returned vector with non-finite norm")
    if norm <= 0.0:
        return [0.0 for _ in values]
    return [v / norm for v in values]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _encode_documents_cached(
    texts: list[str],
    backend: DenseBackend,
) -> list[list[float]]:
    """Return normalized document vectors using the 30-minute in-process TTL cache.

    Uses a per-model encode lock with double-checked cache lookup so concurrent
    cold queries on the same dataset encode missing chunks once, and deduplicates
    identical normalized texts within a single batch.
    """
    if not texts:
        return []

    digests = [_content_digest(text) for text in texts]
    resolved: dict[str, list[float]] = {}

    now = time.time()
    with _EMBED_CACHE_LOCK:
        for digest in digests:
            if digest in resolved:
                continue
            entry = _EMBED_CACHE.get((backend.model_name, digest))
            if entry is not None and now - entry[0] < EMBED_CACHE_TTL:
                resolved[digest] = entry[1]

    if len(resolved) < len(set(digests)):
        encode_lock = _get_encode_lock(backend.model_name)
        with encode_lock:
            now = time.time()
            missing_digests: list[str] = []
            missing_texts: list[str] = []
            seen_missing: set[str] = set()
            with _EMBED_CACHE_LOCK:
                for text, digest in zip(texts, digests, strict=True):
                    if digest in resolved or digest in seen_missing:
                        continue
                    entry = _EMBED_CACHE.get((backend.model_name, digest))
                    if entry is not None and now - entry[0] < EMBED_CACHE_TTL:
                        resolved[digest] = entry[1]
                    else:
                        seen_missing.add(digest)
                        missing_digests.append(digest)
                        missing_texts.append(text)

            if missing_texts:
                encoded = backend.encode_documents(missing_texts)
                if len(encoded) != len(missing_texts):
                    raise ValueError(
                        f"Dense backend returned {len(encoded)} vectors for "
                        f"{len(missing_texts)} documents"
                    )
                normalized = [_normalize_vector(vec) for vec in encoded]
                now = time.time()
                with _EMBED_CACHE_LOCK:
                    for digest, vec in zip(missing_digests, normalized, strict=True):
                        resolved[digest] = vec
                        _EMBED_CACHE[(backend.model_name, digest)] = (now, vec)
                    expired = [k for k, v in _EMBED_CACHE.items() if now - v[0] >= EMBED_CACHE_TTL]
                    for k in expired:
                        del _EMBED_CACHE[k]
                    while len(_EMBED_CACHE) > MAX_EMBED_CACHE_ENTRIES:
                        oldest = min(_EMBED_CACHE, key=lambda k: _EMBED_CACHE[k][0])
                        del _EMBED_CACHE[oldest]

    return [resolved[digest] for digest in digests]


def _lexical_rank(lexical_scores: Sequence[float], limit: int) -> list[int]:
    positive = [idx for idx, score in enumerate(lexical_scores) if score > 0]
    positive.sort(key=lambda idx: (-lexical_scores[idx], idx))
    return positive[:limit]


def _dense_rank(
    query: str,
    texts: list[str],
    backend: DenseBackend,
    limit: int,
    min_cosine: float = MIN_DENSE_COSINE,
) -> tuple[list[int], list[float]]:
    q_vecs = backend.encode_queries([query])
    if len(q_vecs) != 1:
        raise ValueError(f"Dense backend returned {len(q_vecs)} query vectors for 1 query")
    q_vec = _normalize_vector(q_vecs[0])
    doc_vecs = _encode_documents_cached(texts, backend)
    sims = [_dot(q_vec, d_vec) for d_vec in doc_vecs]
    ranked = [idx for idx, sim in enumerate(sims) if sim >= min_cosine]
    ranked.sort(key=lambda idx: (-sims[idx], idx))
    return ranked[:limit], sims


def rrf_fuse(
    lexical_indices: Sequence[int],
    dense_indices: Sequence[int],
    *,
    lexical_scores: Sequence[float],
    dense_scores: Sequence[float],
    limit: int,
    rrf_k: int = RRF_K,
) -> list[int]:
    """Fuse two ranked index lists using Reciprocal Rank Fusion (1 / (rrf_k + rank))."""
    scores: dict[int, float] = {}
    for rank, idx in enumerate(lexical_indices, start=1):
        scores[idx] = scores.get(idx, 0.0) + 1.0 / (rrf_k + rank)
    for rank, idx in enumerate(dense_indices, start=1):
        scores[idx] = scores.get(idx, 0.0) + 1.0 / (rrf_k + rank)

    ordered = sorted(
        scores,
        key=lambda idx: (-scores[idx], -lexical_scores[idx], -dense_scores[idx], idx),
    )
    return ordered[:limit]


def select_indices(
    texts: list[str],
    lexical_scores: Sequence[float],
    query: str,
    k: int,
    *,
    mode: str | None = None,
    candidate_pool: int = CANDIDATE_POOL_SIZE,
    min_dense_cosine: float | None = None,
    dense_backend: DenseBackend | None = None,
    rerank_backend: RerankBackend | None = None,
) -> list[int]:
    """Return up to `k` ranked section indices using the requested retrieval mode.

    Falls back cleanly to lexical BM25 when hybrid dependencies are unavailable
    or when model loading/inference fails.
    """
    if k <= 0 or not texts:
        return []

    resolved_mode = get_retrieval_mode(mode)
    pool = max(1, candidate_pool, k)
    lex_top = _lexical_rank(lexical_scores, limit=pool)

    if resolved_mode == RETRIEVAL_MODE_LEXICAL:
        return lex_top[:k]

    resolved_min_cosine = get_min_dense_cosine(min_dense_cosine)
    try:
        encoder = dense_backend or _get_dense_backend()
        dense_top, dense_sims = _dense_rank(
            query, texts, encoder, limit=pool, min_cosine=resolved_min_cosine
        )
    except Exception as exc:
        logger.warning(
            "Local dense retrieval unavailable (%s); falling back to lexical mode",
            exc,
        )
        return lex_top[:k]

    fused = rrf_fuse(
        lex_top,
        dense_top,
        lexical_scores=lexical_scores,
        dense_scores=dense_sims,
        limit=pool,
    )
    if not fused:
        return []

    if resolved_mode == RETRIEVAL_MODE_HYBRID:
        return fused[:k]

    # hybrid-rerank: rerank only the bounded top-15 fused candidates locally.
    try:
        reranker = rerank_backend or _get_rerank_backend()
        candidate_texts = [texts[idx] for idx in fused]
        rerank_scores = reranker.score(query, candidate_texts)
        if len(rerank_scores) != len(fused):
            raise ValueError(
                f"Reranker returned {len(rerank_scores)} scores for {len(fused)} candidates"
            )
        if not all(math.isfinite(s) for s in rerank_scores):
            raise ValueError("Reranker returned non-finite score")
    except Exception as exc:
        logger.warning(
            "Local reranker unavailable (%s); falling back to hybrid RRF results",
            exc,
        )
        return fused[:k]

    reranked = sorted(
        range(len(fused)),
        key=lambda pos: (-rerank_scores[pos], pos),
    )
    return [fused[pos] for pos in reranked[:k]]
