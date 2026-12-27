"""Offline unit tests for optional local hybrid retrieval and reranking."""

from __future__ import annotations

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
