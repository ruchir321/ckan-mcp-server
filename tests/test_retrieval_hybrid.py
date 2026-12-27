"""Offline unit tests for optional local hybrid retrieval and reranking."""

from __future__ import annotations

import gc
import json
import subprocess
import sys
import threading
import time
import types

import pytest
from aioresponses import aioresponses
from conftest import action_re

from ckan_mcp_server import documents as ds
from ckan_mcp_server import retrieval, server
from ckan_mcp_server.documents import CrawlResult, Page


class _FakeDenseBackend:
    """Deterministic keyword-vector dense encoder for zero-ML unit tests."""

    def __init__(self, vocab: list[str], model_name: str = "fake/dense") -> None:
        self.vocab = [v.lower() for v in vocab]
        self.model_name = model_name
        self.query_calls: list[list[str]] = []
        self.doc_calls: list[list[str]] = []

    def _embed(self, text: str) -> list[float]:
        low = text.lower()
        return [1.0 if term in low else 0.0 for term in self.vocab]

    def encode_queries(self, queries: list[str]) -> list[list[float]]:
        self.query_calls.append(list(queries))
        return [self._embed(q) for q in queries]

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        self.doc_calls.append(list(texts))
        return [self._embed(t) for t in texts]


class _MappedDenseBackend:
    """Explicit vector map for testing exact cosine/RRF behavior."""

    def __init__(
        self,
        query_vec: list[float],
        doc_vectors: dict[str, list[float]],
        model_name: str = "fake/mapped",
    ) -> None:
        self.model_name = model_name
        self._query_vec = query_vec
        self._doc_vectors = doc_vectors
        self.doc_calls: list[list[str]] = []

    def encode_queries(self, queries: list[str]) -> list[list[float]]:
        return [list(self._query_vec) for _ in queries]

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        self.doc_calls.append(list(texts))
        out = []
        for text in texts:
            matched = next((v for key, v in self._doc_vectors.items() if key in text), None)
            out.append(list(matched) if matched is not None else [0.0] * len(self._query_vec))
        return out


class _FakeReranker:
    """Deterministic cross-encoder stub recording exact candidate batches."""

    def __init__(
        self, score_fn, model_name: str = "fake/reranker", fail_with: Exception | None = None
    ) -> None:
        self.model_name = model_name
        self._score_fn = score_fn
        self._fail_with = fail_with
        self.calls: list[tuple[str, list[str]]] = []

    def score(self, query: str, texts: list[str]) -> list[float]:
        self.calls.append((query, list(texts)))
        if self._fail_with is not None:
            raise self._fail_with
        return [float(self._score_fn(query, t)) for t in texts]


class _FailingDenseBackend:
    model_name = "fake/broken"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def encode_queries(self, queries: list[str]) -> list[list[float]]:
        raise self._exc

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        raise self._exc


@pytest.fixture(autouse=True)
def _reset_retrieval_caches():
    retrieval.clear_caches()
    yield
    retrieval.clear_caches()


def test_get_retrieval_mode_parsing_and_fallback(monkeypatch, caplog):
    monkeypatch.delenv("CKAN_RETRIEVAL_MODE", raising=False)
    assert retrieval.get_retrieval_mode() == "lexical"

    monkeypatch.setenv("CKAN_RETRIEVAL_MODE", "  HYBRID ")
    assert retrieval.get_retrieval_mode() == "hybrid"

    monkeypatch.setenv("CKAN_RETRIEVAL_MODE", "hybrid-rerank")
    assert retrieval.get_retrieval_mode() == "hybrid-rerank"

    monkeypatch.setenv("CKAN_RETRIEVAL_MODE", "")
    assert retrieval.get_retrieval_mode() == "lexical"

    monkeypatch.setenv("CKAN_RETRIEVAL_MODE", "invalid-mode")
    with caplog.at_level("WARNING"):
        assert retrieval.get_retrieval_mode() == "lexical"
    assert "Unknown CKAN_RETRIEVAL_MODE" in caplog.text

    # Explicit mode overrides env var.
    assert retrieval.get_retrieval_mode("hybrid") == "hybrid"


def test_rrf_fuse_promotes_shared_hits_and_breaks_ties_deterministically():
    fused = retrieval.rrf_fuse(
        lexical_indices=[0, 1, 2],
        dense_indices=[2, 1, 3],
        lexical_scores=[5.0, 3.0, 1.0, 0.0],
        dense_scores=[0.1, 0.7, 0.9, 0.5],
        limit=4,
        rrf_k=60,
    )
    # idx 1: 1/62 + 1/62 = 0.032258; idx 2: 1/63 + 1/61 = 0.032266 (highest).
    assert fused[0] == 2
    assert fused[1] == 1
    assert set(fused) == {0, 1, 2, 3}


def test_rrf_fuse_prefers_exact_lexical_match_on_equal_rrf_score():
    # idx 0 is lexical #1 (opaque exact ID); idx 1 is dense-only #1 (zero lexical overlap).
    # Both receive 1 / (60 + 1); exact lexical match must win the tie.
    fused = retrieval.rrf_fuse(
        lexical_indices=[0],
        dense_indices=[1],
        lexical_scores=[12.5, 0.0],
        dense_scores=[0.20, 0.35],
        limit=5,
        rrf_k=60,
    )
    assert fused == [0, 1]


def test_parse_model_spec_and_revision_forwarding(tmp_path, monkeypatch):
    assert retrieval._parse_model_spec("lightonai/DenseOn") == ("lightonai/DenseOn", None)
    assert retrieval._parse_model_spec(
        "lightonai/DenseOn@cb9947ebccb33862d24e3c7ca2edb25e51acd887"
    ) == ("lightonai/DenseOn", "cb9947ebccb33862d24e3c7ca2edb25e51acd887")

    local_dir = tmp_path / "model@v1"
    local_dir.mkdir()
    assert retrieval._parse_model_spec(str(local_dir)) == (str(local_dir), None)

    captured: list[tuple[str, str, dict]] = []

    class _StubST:
        prompts = {"query": "query: ", "document": "document: "}

        def __init__(self, repo_id: str, **kwargs):
            captured.append(("st", repo_id, kwargs))

        def encode(self, texts, **kwargs):
            return [[1.0, 0.0] for _ in texts]

    class _StubCE:
        def __init__(self, repo_id: str, **kwargs):
            captured.append(("ce", repo_id, kwargs))

        def predict(self, pairs, **kwargs):
            return 0.75 if len(pairs) == 1 else [0.5 for _ in pairs]

    fake_mod = types.SimpleNamespace(SentenceTransformer=_StubST, CrossEncoder=_StubCE)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_mod)

    dense = retrieval._SentenceTransformerDenseBackend("lightonai/DenseOn@abc123")
    assert dense.encode_queries(["hi"]) == [[1.0, 0.0]]
    rerank = retrieval._CrossEncoderRerankBackend("cross-encoder/test@def456")
    assert rerank.score("hi", ["one candidate"]) == [0.75]

    assert captured[0] == (
        "st",
        "lightonai/DenseOn",
        {"local_files_only": True, "revision": "abc123"},
    )
    assert captured[1] == (
        "ce",
        "cross-encoder/test",
        {"local_files_only": True, "revision": "def456"},
    )


def test_embedding_cache_deduplicates_within_batch_and_across_concurrent_cold_calls():
    class _SlowCountingDense:
        model_name = "fake/slow-counting"

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def encode_queries(self, queries: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in queries]

        def encode_documents(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(list(texts))
            time.sleep(0.05)
            return [[1.0, 0.0] for _ in texts]

    # Single-batch duplicate texts should be encoded once.
    b1 = _SlowCountingDense()
    vecs = retrieval._encode_documents_cached(["dup text", "dup   text", "other"], b1)
    assert len(vecs) == 3
    assert len(b1.calls) == 1
    assert len(b1.calls[0]) == 2

    # Two concurrent cold callers on the same dataset should encode only once.
    retrieval.clear_caches()
    b2 = _SlowCountingDense()
    barrier = threading.Barrier(2)
    results: list[list[list[float]]] = []

    def _worker() -> None:
        barrier.wait()
        results.append(retrieval._encode_documents_cached(["doc a", "doc b", "doc c"], b2))

    threads = [threading.Thread(target=_worker), threading.Thread(target=_worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 2
    assert len(b2.calls) == 1
    assert len(b2.calls[0]) == 3


def test_non_finite_dense_vectors_and_rerank_scores_fall_back_cleanly(caplog):
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            "# Revocation\nCity may revoke registrations.\n# Other\nGeneral info.",
            "html",
        )
    ]

    class _NanDense:
        model_name = "fake/nan-dense"

        def encode_queries(self, queries: list[str]) -> list[list[float]]:
            return [[float("nan"), 1.0] for _ in queries]

        def encode_documents(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    with caplog.at_level("WARNING"):
        hits = ds.rank_sections(
            pages, "revoke registration", k=2, mode="hybrid", dense_backend=_NanDense()
        )
    assert [h.heading for h in hits] == ["Revocation"]
    assert "falling back to lexical mode" in caplog.text

    caplog.clear()
    dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={"Revocation": [0.99, 0.01], "Other": [0.6, 0.8]},
    )
    nan_reranker = _FakeReranker(lambda _q, text: float("nan") if "Other" in text else 1.0)
    with caplog.at_level("WARNING"):
        hits = ds.rank_sections(
            pages,
            "revoke registration",
            k=2,
            mode="hybrid-rerank",
            dense_backend=dense,
            rerank_backend=nan_reranker,
        )
    assert [h.heading for h in hits] == ["Revocation", "Other"]
    assert "falling back to hybrid RRF results" in caplog.text


def test_lexical_mode_never_invokes_ml_backends():
    pages = [Page("https://site.test/p", "Rules", "# Heat\nKeep units warm in winter.", "html")]
    broken = _FailingDenseBackend(AssertionError("dense backend must not run in lexical mode"))
    hits = ds.rank_sections(pages, "heat", k=3, mode="lexical", dense_backend=broken)
    assert len(hits) == 1
    assert hits[0].heading == "Heat"


def test_hybrid_mode_recovers_semantic_match_missed_by_bm25():
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            (
                "# Voluntary Opt-Out\n"
                "You may email staff if you choose to close your listing.\n\n"
                "# Administrative Removal\n"
                "The municipality may terminate an operator entry after bylaw breaches.\n\n"
                "# Parking\n"
                "Residential driveway standards apply.\n"
            ),
            "html",
        )
    ]
    # Query has zero lexical overlap with Administrative Removal, high dense similarity.
    dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={
            "Administrative Removal": [0.95, 0.05],
            "Voluntary Opt-Out": [0.1, 0.9],
            "Parking": [0.0, 1.0],
        },
    )
    lex_hits = ds.rank_sections(pages, "airbnb shutdown", k=3, mode="lexical")
    assert lex_hits == []

    hyb_hits = ds.rank_sections(pages, "airbnb shutdown", k=3, mode="hybrid", dense_backend=dense)
    assert len(hyb_hits) == 1
    assert hyb_hits[0].heading == "Administrative Removal"


def test_hybrid_mode_respects_min_dense_cosine_for_unrelated_queries():
    pages = [
        Page("https://site.test/str", "STR", "# Taxes\nRemit 6 percent quarterly.", "html"),
    ]
    dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={"Taxes": [0.1, 0.99]},  # cosine ~ 0.10 < MIN_DENSE_COSINE
    )
    hits = ds.rank_sections(pages, "quantum banana", k=5, mode="hybrid", dense_backend=dense)
    assert hits == []


def test_get_min_dense_cosine_parsing_and_fallback(monkeypatch, caplog):
    monkeypatch.delenv("CKAN_MIN_DENSE_COSINE", raising=False)
    assert retrieval.get_min_dense_cosine() == retrieval.MIN_DENSE_COSINE

    monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", "0.35")
    assert retrieval.get_min_dense_cosine() == pytest.approx(0.35)

    monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", "not-a-float")
    with caplog.at_level("WARNING"):
        assert retrieval.get_min_dense_cosine() == retrieval.MIN_DENSE_COSINE
    assert "Invalid CKAN_MIN_DENSE_COSINE" in caplog.text

    caplog.clear()
    monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", "1.5")
    with caplog.at_level("WARNING"):
        assert retrieval.get_min_dense_cosine() == retrieval.MIN_DENSE_COSINE
    assert "Out-of-range CKAN_MIN_DENSE_COSINE" in caplog.text

    # Explicit argument overrides env var.
    monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", "0.35")
    assert retrieval.get_min_dense_cosine(0.25) == pytest.approx(0.25)


def test_load_failure_cooldown_skips_repeat_retries_until_expired(monkeypatch):
    calls = {"st": 0, "ce": 0}
    now = [1000.0]
    monkeypatch.setattr(retrieval.time, "time", lambda: now[0])

    class _FailingST:
        def __init__(self, repo_id: str, **kwargs):
            calls["st"] += 1
            raise OSError("network unreachable")

    class _FailingCE:
        def __init__(self, repo_id: str, **kwargs):
            calls["ce"] += 1
            raise OSError("network unreachable")

    fake_mod = types.SimpleNamespace(SentenceTransformer=_FailingST, CrossEncoder=_FailingCE)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_mod)

    dense = retrieval._SentenceTransformerDenseBackend("BAAI/bge-small-en-v1.5")
    rerank = retrieval._CrossEncoderRerankBackend("cross-encoder/ms-marco-MiniLM-L6-v2")

    # First failed load attempts local_files_only=True then online fallback (2 attempts).
    with pytest.raises(OSError):
        dense.encode_queries(["q"])
    assert calls["st"] == 2

    # Second call within cooldown raises immediately without retrying SentenceTransformer.
    with pytest.raises(RuntimeError, match="cooldown"):
        dense.encode_queries(["q"])
    assert calls["st"] == 2

    # Advancing past LOAD_FAILURE_COOLDOWN allows a retry.
    now[0] += retrieval.LOAD_FAILURE_COOLDOWN + 1.0
    with pytest.raises(OSError):
        dense.encode_queries(["q"])
    assert calls["st"] == 4

    with pytest.raises(OSError):
        rerank.score("q", ["doc"])
    assert calls["ce"] == 2
    with pytest.raises(RuntimeError, match="cooldown"):
        rerank.score("q", ["doc"])
    assert calls["ce"] == 2


def test_hybrid_rerank_only_reranks_bounded_pool_and_returns_k():
    sections_md = "\n\n".join(
        f"# Clause {i:02d}\nShort-term rental compliance clause {i:02d} details." for i in range(50)
    )
    pages = [Page("https://site.test/str", "STR", sections_md, "html")]
    dense = _FakeDenseBackend(["short-term", "clause", "compliance"])
    reranker = _FakeReranker(lambda _q, text: 100.0 if "Clause 07" in text else 1.0)

    hits = ds.rank_sections(
        pages,
        "short-term compliance",
        k=5,
        mode="hybrid-rerank",
        dense_backend=dense,
        rerank_backend=reranker,
    )
    assert len(hits) == 5
    assert len(reranker.calls) == 1
    assert len(reranker.calls[0][1]) == retrieval.CANDIDATE_POOL_SIZE
    assert hits[0].heading == "Clause 07"


@pytest.mark.parametrize(
    "exc",
    [
        ModuleNotFoundError("No module named 'sentence_transformers'"),
        OSError("Model weights unavailable offline"),
        RuntimeError("Simulated inference error"),
    ],
)
def test_hybrid_falls_back_cleanly_to_lexical_when_dense_fails(exc, caplog):
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            "# Revocation\nCity may revoke registrations.\n# Other\nGeneral info.",
            "html",
        )
    ]
    with caplog.at_level("WARNING"):
        hits = ds.rank_sections(
            pages,
            "revoke registration",
            k=3,
            mode="hybrid",
            dense_backend=_FailingDenseBackend(exc),
        )
    assert [h.heading for h in hits] == ["Revocation"]
    assert "falling back to lexical mode" in caplog.text


def test_hybrid_rerank_falls_back_to_hybrid_when_only_reranker_fails(caplog):
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            "# Voluntary\nEmail to cancel.\n# Revocation\nCity terminates approval.",
            "html",
        )
    ]
    dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={"Revocation": [0.99, 0.01], "Voluntary": [0.05, 0.99]},
    )
    broken_reranker = _FakeReranker(lambda _q, _t: 0.0, fail_with=RuntimeError("rerank OOM"))
    with caplog.at_level("WARNING"):
        hits = ds.rank_sections(
            pages,
            "airbnb shutdown",
            k=2,
            mode="hybrid-rerank",
            dense_backend=dense,
            rerank_backend=broken_reranker,
        )
    assert [h.heading for h in hits] == ["Revocation"]
    assert "falling back to hybrid RRF results" in caplog.text


def test_embedding_cache_reuses_vectors_and_respects_ttl_and_bound(monkeypatch):
    pages = [
        Page("https://site.test/a", "A", "# S1\nTax rate is 6%.\n# S2\nFee is $390.", "html"),
    ]
    dense = _FakeDenseBackend(["tax", "fee", "rate"])

    now = [1000.0]
    monkeypatch.setattr(retrieval.time, "time", lambda: now[0])

    ds.rank_sections(pages, "tax rate", k=2, mode="hybrid", dense_backend=dense)
    assert len(dense.doc_calls) == 1
    assert len(dense.doc_calls[0]) == 2

    # Second query within 30-minute TTL hits embedding cache with zero doc re-encoding.
    ds.rank_sections(pages, "fee", k=2, mode="hybrid", dense_backend=dense)
    assert len(dense.doc_calls) == 1

    # Advancing past EMBED_CACHE_TTL invalidates cached vectors.
    now[0] += retrieval.EMBED_CACHE_TTL + 1
    ds.rank_sections(pages, "fee", k=2, mode="hybrid", dense_backend=dense)
    assert len(dense.doc_calls) == 2

    # Cache stays bounded at MAX_EMBED_CACHE_ENTRIES.
    monkeypatch.setattr(retrieval, "MAX_EMBED_CACHE_ENTRIES", 2)
    extra = Page("https://site.test/b", "B", "# S3\nExtra tax note.", "html")
    ds.rank_sections(pages + [extra], "tax", k=2, mode="hybrid", dense_backend=dense)
    assert len(retrieval._EMBED_CACHE) <= 2


async def test_search_dataset_docs_hybrid_mode_env_and_budget_enforcement(monkeypatch):
    package = {"success": True, "result": {"information_url": "https://site.test/p0"}}
    sections_md = "\n\n".join(
        f"# Rule {i}\nShort-term rental compliance clause {i} " + ("é" * 900) for i in range(15)
    )
    pages = [Page("https://site.test/p0", "Rules", sections_md, "html")]

    async def fake_gather(seeds, max_pages=10, **_kwargs):
        return CrawlResult(pages=pages)

    dense = _FakeDenseBackend(["short-term", "compliance", "rule"])
    reranker = _FakeReranker(lambda _q, text: 50.0 if "Rule 3" in text else 1.0)

    monkeypatch.setattr(server.documents, "gather_dataset_pages", fake_gather)
    monkeypatch.setattr(retrieval, "_get_dense_backend", lambda model_name=None: dense)
    monkeypatch.setattr(retrieval, "_get_rerank_backend", lambda model_name=None: reranker)
    monkeypatch.setenv("CKAN_RETRIEVAL_MODE", "hybrid-rerank")

    with aioresponses() as m:
        m.get(action_re("package_show"), payload=package)
        out = await server.ckan_search_dataset_docs("ds", "short-term compliance", k=10)

    assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert 1 <= len(out["results"]) < 10
    assert out["truncated"] is True
    assert out["results"][0]["heading"] == "Rule 3"
    assert json.loads(server.get_config())["retrieval_mode"] == "hybrid-rerank"


def test_default_backend_falls_back_when_sentence_transformers_missing(monkeypatch, caplog):
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            "# Revocation\nCity may revoke registrations.\n# Other\nGeneral info.",
            "html",
        )
    ]
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    with caplog.at_level("WARNING"):
        hits = ds.rank_sections(pages, "revoke registration", k=3, mode="hybrid-rerank")
    assert [h.heading for h in hits] == ["Revocation"]
    assert "falling back to lexical mode" in caplog.text


def test_importing_server_does_not_eagerly_import_ml_packages():
    code = (
        "import sys; "
        "import ckan_mcp_server.server, ckan_mcp_server.documents, ckan_mcp_server.retrieval; "
        "loaded = [m for m in ('torch', 'sentence_transformers', 'transformers') "
        "if m in sys.modules]; "
        "assert not loaded, f'eager ML imports: {loaded}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stdout == ""


def test_rrf_fuse_determinism_with_non_finite_scores_empty_lists_duplicates_and_bounds():
    # Equal RRF scores with NaN lexical score must produce identical ordering
    # regardless of which list carries index 0 vs index 1.
    order_a = retrieval.rrf_fuse(
        [0], [1], lexical_scores=[float("nan"), 1.0], dense_scores=[0.5, 0.5], limit=2
    )
    order_b = retrieval.rrf_fuse(
        [1], [0], lexical_scores=[float("nan"), 1.0], dense_scores=[0.5, 0.5], limit=2
    )
    assert order_a == [1, 0]
    assert order_b == [1, 0]

    # Tied RRF buckets with NaN lexical scores stay deterministic across input order,
    # and double-NaN lexical ties fall through cleanly to dense cosine score.
    r1 = retrieval.rrf_fuse(
        [0, 1],
        [2, 3],
        lexical_scores=[1.0, float("nan"), 2.0, 0.5],
        dense_scores=[0.5, 0.9, 0.5, 0.1],
        limit=4,
    )
    r2 = retrieval.rrf_fuse(
        [2, 3],
        [0, 1],
        lexical_scores=[1.0, float("nan"), 2.0, 0.5],
        dense_scores=[0.5, 0.9, 0.5, 0.1],
        limit=4,
    )
    assert r1 == [2, 0, 3, 1]
    assert r2 == [2, 0, 3, 1]

    both_nan_a = retrieval.rrf_fuse(
        [0],
        [1],
        lexical_scores=[float("nan"), float("nan")],
        dense_scores=[0.4, 0.8],
        limit=2,
    )
    both_nan_b = retrieval.rrf_fuse(
        [1],
        [0],
        lexical_scores=[float("nan"), float("nan")],
        dense_scores=[0.4, 0.8],
        limit=2,
    )
    assert both_nan_a == [1, 0]
    assert both_nan_b == [1, 0]

    # +inf / -inf in lexical or dense scores must sort behind valid finite scores.
    assert retrieval.rrf_fuse(
        [0], [1], lexical_scores=[float("inf"), 1.0], dense_scores=[0.9, 0.1], limit=2
    ) == [1, 0]
    assert retrieval.rrf_fuse(
        [0],
        [1],
        lexical_scores=[0.0, 0.0],
        dense_scores=[float("nan"), 0.7],
        limit=2,
    ) == [1, 0]
    assert retrieval.rrf_fuse(
        [0],
        [1],
        lexical_scores=[0.0, 0.0],
        dense_scores=[float("inf"), 0.7],
        limit=2,
    ) == [1, 0]

    # Empty dense, empty lexical, or both empty.
    assert retrieval.rrf_fuse(
        [2, 0], [], lexical_scores=[1.0, 0.0, 5.0], dense_scores=[0, 0, 0], limit=5
    ) == [2, 0]
    assert retrieval.rrf_fuse(
        [], [1, 0], lexical_scores=[0, 0], dense_scores=[0.7, 0.9], limit=5
    ) == [1, 0]
    assert retrieval.rrf_fuse([], [], lexical_scores=[], dense_scores=[], limit=5) == []

    # Duplicate indices within one ranked list must not inflate RRF score.
    assert retrieval.rrf_fuse(
        [1, 0, 0],
        [],
        lexical_scores=[1.0, 10.0],
        dense_scores=[0.0, 0.0],
        limit=2,
    ) == [1, 0]

    # Non-positive limit returns empty; negative rrf_k raises ValueError.
    assert (
        retrieval.rrf_fuse([0, 1], [0], lexical_scores=[2.0, 1.0], dense_scores=[0.8, 0.7], limit=0)
        == []
    )
    assert (
        retrieval.rrf_fuse(
            [0, 1], [0], lexical_scores=[2.0, 1.0], dense_scores=[0.8, 0.7], limit=-1
        )
        == []
    )
    with pytest.raises(ValueError, match="rrf_k"):
        retrieval.rrf_fuse([0], [], lexical_scores=[1.0], dense_scores=[0.0], limit=1, rrf_k=-1)

    # _lexical_rank excludes non-finite scores, keeps fractional positive scores (> 0),
    # sorts descending with index tie-break, and respects limit <= 0.
    assert retrieval._lexical_rank([10.0, float("inf"), float("nan"), 0.25], limit=4) == [0, 3]
    assert retrieval._lexical_rank([0.25, 5.0, 5.0, 2.0, 0.0], limit=5) == [1, 2, 3, 0]
    assert retrieval._lexical_rank([10.0, 5.0], limit=-1) == []

    # _dense_rank sorts descending by cosine similarity with ascending index tie-break,
    # and _normalize_vector divides by Euclidean norm (not multiplies).
    assert retrieval._normalize_vector([3.0, 4.0]) == pytest.approx([0.6, 0.8])
    assert retrieval._normalize_vector([0.0, 0.0]) == [0.0, 0.0]
    order_dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={
            "low": [0.65, 0.76],
            "high": [0.99, 0.14],
            "midA": [0.80, 0.60],
            "midB": [0.80, 0.60],
        },
        model_name="fake/dense-order",
    )
    ranked_dense, _ = retrieval._dense_rank(
        "q", ["low", "midA", "high", "midB"], order_dense, limit=4, min_cosine=0.6
    )
    assert ranked_dense == [2, 1, 3, 0]

    # RRF rank decay (rrf_k + rank), dense tie-break on equal lexical scores, and index tie-break.
    assert retrieval.rrf_fuse(
        [0, 1],
        [],
        lexical_scores=[5.0, 5.0],
        dense_scores=[0.5, 0.5],
        limit=2,
        rrf_k=60,
    ) == [0, 1]
    assert retrieval.rrf_fuse(
        [0],
        [1],
        lexical_scores=[2.0, 2.0],
        dense_scores=[0.6, 0.9],
        limit=2,
        rrf_k=60,
    ) == [1, 0]
    assert retrieval.rrf_fuse(
        [1],
        [0],
        lexical_scores=[2.0, 2.0],
        dense_scores=[0.7, 0.7],
        limit=2,
        rrf_k=60,
    ) == [0, 1]
    # Cross-list rank-1 beats rank-2 regardless of list (guards against non-zero init in RRF).
    assert retrieval.rrf_fuse(
        [2, 0],
        [1],
        lexical_scores=[5.0, 0.0, 10.0],
        dense_scores=[0.0, 0.9, 0.0],
        limit=3,
        rrf_k=60,
    ) == [2, 1, 0]
    assert retrieval.rrf_fuse(
        [0],
        [2, 1],
        lexical_scores=[5.0, 0.0, 0.0],
        dense_scores=[0.0, 0.8, 0.9],
        limit=3,
        rrf_k=60,
    ) == [0, 2, 1]

    # select_indices validates lexical_scores length and breaks equal reranker ties by RRF order.
    with pytest.raises(ValueError, match="length"):
        retrieval.select_indices(["a", "b"], [1.0], "q", k=2, mode="lexical")

    dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={"A": [0.95, 0.05], "B": [0.85, 0.15]},
    )
    tied_reranker = _FakeReranker(lambda _q, _t: 5.0)
    assert retrieval.select_indices(
        ["B text", "A text"],
        [0.0, 2.0],
        "q",
        k=2,
        mode="hybrid-rerank",
        dense_backend=dense,
        rerank_backend=tied_reranker,
    ) == [1, 0]


def test_model_load_fallback_for_offline_timeout_network_bad_revision_and_oom(monkeypatch, caplog):
    # HF_HUB_OFFLINE=1 must skip online fallback after local_files_only=True OSError.
    calls = {"st": 0, "ce": 0}
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    class _OfflineST:
        def __init__(self, repo_id: str, **kwargs):
            calls["st"] += 1
            assert kwargs.get("local_files_only") is True
            raise OSError("not in local cache")

    class _OfflineCE:
        def __init__(self, repo_id: str, **kwargs):
            calls["ce"] += 1
            assert kwargs.get("local_files_only") is True
            raise OSError("not in local cache")

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_OfflineST, CrossEncoder=_OfflineCE),
    )
    with pytest.raises(OSError):
        retrieval._SentenceTransformerDenseBackend("BAAI/bge-small-en-v1.5").encode_queries(["q"])
    with pytest.raises(OSError):
        retrieval._CrossEncoderRerankBackend("cross-encoder/test").score("q", ["doc"])
    assert calls == {"st": 1, "ce": 1}

    # Online fallback after local_files_only=True OSError must preserve revision pinning.
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    online_calls: list[tuple[str, str, dict]] = []

    class _FallbackST:
        prompts = {}

        def __init__(self, repo_id: str, **kwargs):
            online_calls.append(("st", repo_id, dict(kwargs)))
            if kwargs.get("local_files_only"):
                raise OSError("not cached locally")

        def encode(self, texts, **kwargs):
            return [[1.0, 0.0] for _ in texts]

    class _FallbackCE:
        def __init__(self, repo_id: str, **kwargs):
            online_calls.append(("ce", repo_id, dict(kwargs)))
            if kwargs.get("local_files_only"):
                raise OSError("not cached locally")

        def predict(self, pairs, **kwargs):
            return [0.5 for _ in pairs]

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_FallbackST, CrossEncoder=_FallbackCE),
    )
    assert retrieval._SentenceTransformerDenseBackend("org/dense@rev111").encode_queries(["q"]) == [
        [1.0, 0.0]
    ]
    assert retrieval._CrossEncoderRerankBackend("org/rerank@rev222").score("q", ["d"]) == [0.5]
    assert online_calls == [
        ("st", "org/dense", {"local_files_only": True, "revision": "rev111"}),
        ("st", "org/dense", {"revision": "rev111"}),
        ("ce", "org/rerank", {"local_files_only": True, "revision": "rev222"}),
        ("ce", "org/rerank", {"revision": "rev222"}),
    ]

    # Timeout, ConnectionError, bad revision ValueError, and OOM fall back cleanly.
    pages = [
        Page(
            "https://site.test/str",
            "STR",
            "# Revocation\nCity may revoke registrations.\n# Other\nGeneral info.",
            "html",
        )
    ]
    for exc in (
        TimeoutError("hub request timed out"),
        ConnectionError("connection reset"),
        ValueError("invalid revision spec"),
        MemoryError("out of memory"),
    ):
        retrieval.clear_caches()

        class _BoomST:
            _error = exc

            def __init__(self, repo_id: str, **kwargs):
                raise self._error

        monkeypatch.setitem(
            sys.modules,
            "sentence_transformers",
            types.SimpleNamespace(SentenceTransformer=_BoomST, CrossEncoder=_BoomST),
        )
        with caplog.at_level("WARNING"):
            hits = ds.rank_sections(pages, "revoke registration", k=2, mode="hybrid")
        assert [h.heading for h in hits] == ["Revocation"]

    # Backwards clock jump must not freeze a backend in cooldown.
    now = [2000.0]
    monkeypatch.setattr(retrieval.time, "time", lambda: now[0])
    attempts = {"n": 0}

    class _FlakyST:
        def __init__(self, repo_id: str, **kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise OSError("transient")

        def encode(self, texts, **kwargs):
            # Also verify 1D single-vector return handling.
            return [1.0, 0.0] if len(texts) == 1 else [[1.0, 0.0] for _ in texts]

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_FlakyST),
    )
    backend = retrieval._SentenceTransformerDenseBackend("test/flaky")
    with pytest.raises(OSError):
        backend.encode_queries(["q"])
    now[0] = 1500.0  # wall clock jumped backwards
    assert backend.encode_queries(["q"]) == [[1.0, 0.0]]

    # Non-finite or empty document vectors fall back cleanly without polluting _EMBED_CACHE.
    retrieval.clear_caches()
    for bad_vec in ([], [float("nan"), 1.0], [float("inf"), 0.0], [1e200, 1e200]):

        class _BadDocDense:
            model_name = "fake/bad-doc"
            _vec = bad_vec

            def encode_queries(self, queries: list[str]) -> list[list[float]]:
                return [[1.0, 0.0] for _ in queries]

            def encode_documents(self, texts: list[str]) -> list[list[float]]:
                return [list(self._vec) for _ in texts]

        hits = ds.rank_sections(
            pages, "revoke registration", k=2, mode="hybrid", dense_backend=_BadDocDense()
        )
        assert [h.heading for h in hits] == ["Revocation"]
        assert len(retrieval._EMBED_CACHE) == 0


def test_embedding_cache_mutation_isolation_corrupt_self_healing_and_concurrency():
    dense = _FakeDenseBackend(["tax", "fee"], model_name="fake/iso")
    vecs = retrieval._encode_documents_cached(["tax rules"], dense)
    assert len(dense.doc_calls) == 1

    # External mutation of returned list must not corrupt cached vector.
    vecs[0][0] = float("nan")
    vecs[0].append(999.0)
    vecs_again = retrieval._encode_documents_cached(["tax rules"], dense)
    assert len(dense.doc_calls) == 1
    assert vecs_again[0] == [1.0, 0.0]

    # Inject corrupt entries (non-finite, wrong shape, wrong dim, future timestamp);
    # cache must evict and self-heal on next read.
    key = (dense.model_name, retrieval._content_digest("tax rules"))
    for corrupt in (
        "not-a-tuple",
        (time.time(), (float("nan"), 0.0)),
        (time.time(), ()),
        (time.time() + 3600.0, (1.0, 0.0)),
    ):
        retrieval._EMBED_CACHE[key] = corrupt  # type: ignore[assignment]
        healed = retrieval._encode_documents_cached(["tax rules"], dense)
        assert healed == [[1.0, 0.0]]

    # Wrong dimension cached entry self-heals when _dense_rank supplies expected_dim.
    retrieval._EMBED_CACHE[key] = (time.time(), (1.0, 0.0, 0.0))
    ranked, sims = retrieval._dense_rank("tax", ["tax rules"], dense, limit=2, min_cosine=0.5)
    assert ranked == [0]
    assert sims[0] == pytest.approx(1.0)

    # Concurrent mixed warm reads and cold writes stay thread-safe and error-free.
    retrieval.clear_caches()
    shared = _FakeDenseBackend(["alpha", "beta", "gamma"], model_name="fake/concurrent")
    barrier = threading.Barrier(6)
    errors: list[Exception] = []

    def _runner(worker_id: int) -> None:
        try:
            barrier.wait()
            for step in range(8):
                docs = [f"alpha {step}", f"beta {worker_id % 2}", f"gamma {step}"]
                out = retrieval._encode_documents_cached(docs, shared)
                assert len(out) == 3
                assert all(len(v) == 3 for v in out)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_runner, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_memory_bounds_for_embed_cache_model_backends_and_encode_locks(monkeypatch):
    # LRU eviction keeps frequently accessed entry and evicts least-recently-used.
    monkeypatch.setattr(retrieval, "MAX_EMBED_CACHE_ENTRIES", 2)
    dense = _FakeDenseBackend(["a", "b", "c"], model_name="fake/lru")
    retrieval._encode_documents_cached(["a", "b"], dense)
    assert len(dense.doc_calls) == 1
    assert len(retrieval._EMBED_CACHE) == 2  # exact cap must not evict prematurely
    # Touch "a" so "b" becomes LRU.
    retrieval._encode_documents_cached(["a"], dense)
    assert len(dense.doc_calls) == 1
    # Insert "c" -> "b" is evicted, "a" remains cached.
    retrieval._encode_documents_cached(["c"], dense)
    assert len(retrieval._EMBED_CACHE) == 2
    retrieval._encode_documents_cached(["a"], dense)
    assert len(dense.doc_calls) == 2  # "a" was still a cache hit
    retrieval._encode_documents_cached(["b"], dense)
    assert len(dense.doc_calls) == 3  # "b" was evicted and had to be re-encoded

    # Single batch larger than MAX_EMBED_CACHE_ENTRIES returns all vectors while bounding cache.
    out = retrieval._encode_documents_cached(["a1", "b2", "c3", "d4", "e5"], dense)
    assert len(out) == 5
    assert len(retrieval._EMBED_CACHE) <= 2

    # Zero and negative MAX_EMBED_CACHE_ENTRIES do not crash and keep cache empty.
    for cap in (0, -1):
        monkeypatch.setattr(retrieval, "MAX_EMBED_CACHE_ENTRIES", cap)
        out_zero = retrieval._encode_documents_cached(["a", "b"], dense)
        assert len(out_zero) == 2
        assert len(retrieval._EMBED_CACHE) == 0

    # _DENSE_BACKENDS and _RERANK_BACKENDS stay bounded at MAX_MODEL_BACKENDS (LRU).
    monkeypatch.setattr(retrieval, "MAX_MODEL_BACKENDS", 2)
    d1 = retrieval._get_dense_backend("org/d1")
    retrieval._get_dense_backend("org/d2")
    assert retrieval._get_dense_backend("org/d1") is d1  # refresh d1 to MRU
    retrieval._get_dense_backend("org/d3")
    assert set(retrieval._DENSE_BACKENDS) == {"org/d1", "org/d3"}

    r1 = retrieval._get_rerank_backend("org/r1")
    retrieval._get_rerank_backend("org/r2")
    assert retrieval._get_rerank_backend("org/r1") is r1
    retrieval._get_rerank_backend("org/r3")
    assert set(retrieval._RERANK_BACKENDS) == {"org/r1", "org/r3"}

    # _ENCODE_LOCKS self-reclaims once encode calls complete.
    for i in range(10):
        retrieval._encode_documents_cached(
            ["doc"], _FakeDenseBackend(["doc"], model_name=f"ephemeral/{i}")
        )
    gc.collect()
    assert len(retrieval._ENCODE_LOCKS) == 0


def test_env_var_and_argument_validation_edges(monkeypatch, caplog):
    for bad in ("nan", "inf", "-inf", "-1.01", "-1.5", "1.01", "1.5", "  "):
        monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", bad)
        assert retrieval.get_min_dense_cosine() == retrieval.MIN_DENSE_COSINE

    for boundary in ("-1.0", "0.0", "1.0"):
        monkeypatch.setenv("CKAN_MIN_DENSE_COSINE", boundary)
        assert retrieval.get_min_dense_cosine() == pytest.approx(float(boundary))

    # Explicit min_cosine argument also validates finiteness and [-1.0, 1.0] range.
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert retrieval.get_min_dense_cosine(float("nan")) == retrieval.MIN_DENSE_COSINE
        assert retrieval.get_min_dense_cosine(float("inf")) == retrieval.MIN_DENSE_COSINE
        assert retrieval.get_min_dense_cosine(2.5) == retrieval.MIN_DENSE_COSINE
        assert retrieval.get_min_dense_cosine(-1.5) == retrieval.MIN_DENSE_COSINE
    assert "Out-of-range min_dense_cosine" in caplog.text

    # Model env vars and backend lookups strip whitespace, reject blank overrides,
    # and honor non-empty custom model names.
    monkeypatch.setenv("CKAN_DENSE_MODEL", "   ")
    monkeypatch.setenv("CKAN_RERANK_MODEL", "   ")
    assert retrieval.get_dense_model_name() == retrieval.DEFAULT_DENSE_MODEL
    assert retrieval.get_rerank_model_name() == retrieval.DEFAULT_RERANK_MODEL
    assert retrieval._get_dense_backend("   ").model_name == retrieval.DEFAULT_DENSE_MODEL
    assert retrieval._get_rerank_backend("   ").model_name == retrieval.DEFAULT_RERANK_MODEL
    assert retrieval._get_dense_backend(
        f"  {retrieval.DEFAULT_DENSE_MODEL}  "
    ) is retrieval._get_dense_backend(retrieval.DEFAULT_DENSE_MODEL)
    monkeypatch.setenv("CKAN_DENSE_MODEL", "  custom/dense@rev1  ")
    monkeypatch.setenv("CKAN_RERANK_MODEL", "  custom/rerank@rev2  ")
    assert retrieval.get_dense_model_name() == "custom/dense@rev1"
    assert retrieval.get_rerank_model_name() == "custom/rerank@rev2"

    # HF_HUB_OFFLINE parsing (case-insensitive truthy vs falsy).
    for truthy in ("1", "TRUE", "Yes", "on", "  true "):
        monkeypatch.setenv("HF_HUB_OFFLINE", truthy)
        assert retrieval._is_hf_offline() is True
    for falsy in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("HF_HUB_OFFLINE", falsy)
        assert retrieval._is_hf_offline() is False

    # _parse_model_spec handles malformed @ edges and rsplit on multiple @ signs.
    assert retrieval._parse_model_spec("org/repo@") == ("org/repo@", None)
    assert retrieval._parse_model_spec("@rev") == ("@rev", None)
    assert retrieval._parse_model_spec("org@team/repo@rev1") == ("org@team/repo", "rev1")


def test_backend_inference_kwargs_tolist_and_select_indices_bounds(monkeypatch):
    encode_calls: list[tuple[list[str], dict]] = []
    predict_calls: list[tuple[list[tuple[str, str]], dict]] = []

    class _ArrayLike:
        def __init__(self, data):
            self._data = data

        def tolist(self):
            return self._data

    class _StrictST:
        prompts = {"query": "q: ", "document": "d: "}

        def __init__(self, repo_id: str, **kwargs):
            pass

        def encode(self, texts, **kwargs):
            encode_calls.append((list(texts), dict(kwargs)))
            return _ArrayLike([[1.0, 0.0] for _ in texts])

    class _StrictCE:
        def __init__(self, repo_id: str, **kwargs):
            pass

        def predict(self, pairs, **kwargs):
            predict_calls.append((list(pairs), dict(kwargs)))
            return _ArrayLike([0.9 for _ in pairs])

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_StrictST, CrossEncoder=_StrictCE),
    )

    dense_b = retrieval._SentenceTransformerDenseBackend("org/strict-dense")
    assert dense_b.encode_queries([]) == []
    assert dense_b.encode_documents([]) == []
    assert dense_b.encode_queries(["q"]) == [[1.0, 0.0]]
    assert dense_b.encode_documents(["d1", "d2"]) == [[1.0, 0.0], [1.0, 0.0]]
    assert encode_calls[0][1] == {
        "normalize_embeddings": True,
        "show_progress_bar": False,
        "prompt_name": "query",
    }
    assert encode_calls[1][1] == {
        "normalize_embeddings": True,
        "show_progress_bar": False,
        "prompt_name": "document",
    }

    rerank_b = retrieval._CrossEncoderRerankBackend("org/strict-rerank")
    assert rerank_b.score("q", []) == []
    assert rerank_b.score("q", ["d1", "d2"]) == [0.9, 0.9]
    assert predict_calls[0][1] == {"show_progress_bar": False}

    # select_indices honors k=1, k > candidate_pool, min_dense_cosine, and bounded pool.
    texts = [f"doc {i}" for i in range(6)]
    lex = [float(i + 1) for i in range(6)]
    assert retrieval.select_indices(texts, lex, "q", k=1, mode="lexical") == [5]
    assert retrieval.select_indices(texts, lex, "q", k=0, mode="lexical") == []
    assert (
        len(retrieval.select_indices(texts, lex, "q", k=5, candidate_pool=2, mode="lexical")) == 5
    )

    # min_dense_cosine argument filters/admits a dense-only candidate (cosine ~ 0.40).
    mid_dense = _MappedDenseBackend(
        query_vec=[1.0, 0.0],
        doc_vectors={"doc 0": [0.4, 0.9165]},
        model_name="fake/mid-cos",
    )
    assert (
        retrieval.select_indices(
            ["doc 0"], [0.0], "q", k=1, mode="hybrid", min_dense_cosine=0.6, dense_backend=mid_dense
        )
        == []
    )
    assert retrieval.select_indices(
        ["doc 0"], [0.0], "q", k=1, mode="hybrid", min_dense_cosine=0.3, dense_backend=mid_dense
    ) == [0]

    # Candidate pool bounds the number of items sent to the cross-encoder reranker.
    pool_dense = _FakeDenseBackend(["doc"], model_name="fake/pool-bound")
    pool_reranker = _FakeReranker(lambda _q, t: float(t.split()[-1]))
    top = retrieval.select_indices(
        texts,
        lex,
        "doc",
        k=2,
        mode="hybrid-rerank",
        candidate_pool=3,
        dense_backend=pool_dense,
        rerank_backend=pool_reranker,
    )
    assert len(top) == 2
    assert len(pool_reranker.calls[0][1]) == 3
