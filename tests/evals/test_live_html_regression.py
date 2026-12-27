"""Sanitized raw live-HTML regression snapshots and retrieval mode comparison.

Loads sanitized raw HTML captured from the City of Toronto short-term-rentals
documentation pages (`tests/evals/snapshots/short_term_rentals/`) through the
real `html_to_markdown -> split_sections -> rank_sections` pipeline.

Default offline checks run with zero ML dependencies. Opt-in real local model
evaluation (`BAAI/bge-small-en-v1.5` + `cross-encoder/ms-marco-MiniLM-L6-v2`) runs
when `CKAN_RUN_HYBRID_EVAL=1` and the `[hybrid]` extra is installed.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
from contextlib import redirect_stdout
from dataclasses import dataclass

import pytest

from ckan_mcp_server import documents as ds
from ckan_mcp_server import retrieval
from tests.evals.fixtures import CORPORA
from tests.evals.test_retrieval_eval import EVAL_TASKS

SNAPSHOT_DIR = pathlib.Path(__file__).parent / "snapshots" / "short_term_rentals"


@dataclass(frozen=True)
class LiveHtmlTask:
    task_id: str
    kind: str  # "colloquial" | "exact"
    query: str
    expected_heading_substr: str  # empty string means match by text alone across valid sections
    expected_text_substr: str


LIVE_STR_TASKS: tuple[LiveHtmlTask, ...] = (
    # Colloquial queries from live audit against short-term-rentals-registration:
    LiveHtmlTask(
        "live-colloquial-cancel-airbnb",
        "colloquial",
        "can the city cancel my airbnb permit",
        "Revocation of registrations",
        "revoke your short-term rental registration",
    ),
    LiveHtmlTask(
        "live-colloquial-host-tax",
        "colloquial",
        "how much tax do hosts owe",
        "Municipal Accommodation Tax",
        "6%",
    ),
    LiveHtmlTask(
        "live-colloquial-fight-revocation",
        "colloquial",
        "how long do I have to reply if the city wants to revoke my listing",
        "Revocation of registrations",
        "10 days",
    ),
    LiveHtmlTask(
        "live-colloquial-hst-limit",
        "colloquial",
        "do I need to charge HST on airbnb income under 30000",
        "HST and MAT",
        "$30,000",
    ),
    LiveHtmlTask(
        "live-colloquial-registration-cost",
        "colloquial",
        "how much does a short term rental permit cost per year",
        "Registration fee",
        "$390",
    ),
    # Exact-ID and exact-term regression checks on live HTML:
    LiveHtmlTask(
        "live-exact-revocation",
        "exact",
        "Revocation of registrations 10 days revoke",
        "Revocation of registrations",
        "10 days",
    ),
    LiveHtmlTask(
        "live-exact-mat-rate",
        "exact",
        "Municipal Accommodation Tax MAT 6 per cent quarterly",
        "",
        "six per cent (6%) Municipal Accommodation Tax (MAT)",
    ),
    LiveHtmlTask(
        "live-exact-str-id-format",
        "exact",
        "STR-0000-XXXXXX registration number MAT report",
        "",
        "STR-0000-XXXXXX",
    ),
    LiveHtmlTask(
        "live-exact-company-fee",
        "exact",
        "Application fee $10,816.00 $1.62 nightly fee",
        "Application fee",
        "$10,816.00",
    ),
    LiveHtmlTask(
        "live-exact-interest-overdue",
        "exact",
        "Interest overdue MAT payment 1.25 per cent NSF $40",
        "Interest",
        "1.25 per cent",
    ),
)


def load_live_str_pages() -> list[ds.Page]:
    """Load the sanitized raw live-HTML snapshots through real HTML extraction."""
    manifest = json.loads((SNAPSHOT_DIR / "manifest.json").read_text(encoding="utf-8"))
    pages: list[ds.Page] = []
    for entry in manifest:
        html = (SNAPSHOT_DIR / entry["file"]).read_text(encoding="utf-8")
        md = ds.html_to_markdown(html)
        title = ds._first_heading(md) or ds._title_from_url(entry["url"])
        pages.append(ds.Page(entry["url"], title, md, "html"))
    return pages


def _hit_rank(results: list[ds.Section], heading_substr: str, text_substr: str) -> int | None:
    h_sub = heading_substr.lower()
    t_sub = text_substr.lower()
    for rank, sec in enumerate(results, start=1):
        if (not h_sub or h_sub in sec.heading.lower()) and t_sub in sec.text.lower():
            return rank
    return None


def _grade_live_suite(pages: list[ds.Page], mode: str) -> dict[str, float]:
    hits_at_5 = 0
    mrr_sum = 0.0
    exact_r1 = 0
    exact_total = 0
    per_task: dict[str, int | None] = {}

    for task in LIVE_STR_TASKS:
        res = ds.rank_sections(pages, task.query, k=5, mode=mode)
        assert all(0 < len(s.text) <= ds.MAX_SECTION_CHARS for s in res), task.task_id
        assert len({ds._text_hash(s.text) for s in res}) == len(res), task.task_id

        rank = _hit_rank(res, task.expected_heading_substr, task.expected_text_substr)
        per_task[task.task_id] = rank
        if rank is not None:
            hits_at_5 += 1
            mrr_sum += 1.0 / rank
        if task.kind == "exact":
            exact_total += 1
            if rank == 1:
                exact_r1 += 1

    return {
        "recall_at_5": hits_at_5 / len(LIVE_STR_TASKS),
        "mrr": mrr_sum / len(LIVE_STR_TASKS),
        "exact_recall_at_1": exact_r1 / exact_total,
        "per_task": per_task,
    }


def _grade_25_task_suite(mode: str) -> dict[str, float]:
    exact_h5 = exact_r1 = exact_n = 0
    para_h5 = para_n = 0
    mrr_sum = 0.0

    for task in EVAL_TASKS:
        res = ds.rank_sections(CORPORA[task.corpus], task.query, k=5, mode=mode)
        rank = _hit_rank(res, task.expected_heading_substr, task.expected_text_substr)
        if rank is not None:
            mrr_sum += 1.0 / rank
        if task.kind == "exact":
            exact_n += 1
            if rank is not None:
                exact_h5 += 1
            if rank == 1:
                exact_r1 += 1
        else:
            para_n += 1
            if rank is not None:
                para_h5 += 1

    return {
        "exact_recall_at_5": exact_h5 / exact_n,
        "exact_recall_at_1": exact_r1 / exact_n,
        "para_recall_at_5": para_h5 / para_n,
        "mrr": mrr_sum / len(EVAL_TASKS),
    }


def test_sanitized_live_html_snapshots_extract_cleanly_and_pass_exact_lexical_checks():
    pages = load_live_str_pages()
    assert len(pages) == 5

    all_sections = [sec for pg in pages for sec in ds.split_sections(pg)]
    assert len(all_sections) >= 90
    assert all(0 < len(s.text) <= ds.MAX_SECTION_CHARS for s in all_sections)

    metrics = _grade_live_suite(pages, mode="lexical")
    # Every exact-ID / exact-term query on live HTML must hit Rank #1 even in lexical mode.
    assert metrics["exact_recall_at_1"] == 1.0
    # Lexical baseline misses the colloquial Airbnb revocation query on real live HTML.
    assert metrics["per_task"]["live-colloquial-cancel-airbnb"] is None
    # Unrelated query produces zero hits.
    assert ds.rank_sections(pages, "quantum entanglement banana", k=5, mode="lexical") == []


def test_live_html_colloquial_queries_recover_with_hybrid_fusion_and_rerank():
    """Deterministic zero-ML check on the real live HTML DOM."""
    pages = load_live_str_pages()

    class _TargetedDense:
        model_name = "test/targeted-dense"

        def encode_queries(self, queries: list[str]) -> list[list[float]]:
            out = []
            for q in queries:
                low = q.lower()
                if "cancel" in low and "airbnb" in low:
                    out.append([1.0, 0.0, 0.0])
                elif "tax" in low and "host" in low:
                    out.append([0.0, 1.0, 0.0])
                else:
                    out.append([0.0, 0.0, 1.0])
            return out

        def encode_documents(self, texts: list[str]) -> list[list[float]]:
            out = []
            for t in texts:
                if "Revocation of registrations" in t and "revoke your short-term rental" in t:
                    out.append([0.99, 0.01, 0.0])
                elif "Municipal Accommodation Tax" in t and "six per cent (6%)" in t:
                    out.append([0.01, 0.99, 0.0])
                else:
                    out.append([0.0, 0.0, 0.1])
            return out

    class _TargetedReranker:
        model_name = "test/targeted-rerank"

        def score(self, query: str, texts: list[str]) -> list[float]:
            low = query.lower()
            scores = []
            for t in texts:
                if "cancel" in low and t.startswith("Revocation of registrations\n"):
                    scores.append(9.0)
                elif "tax" in low and t.startswith("Municipal Accommodation Tax\n") and "6%" in t:
                    scores.append(9.0)
                else:
                    scores.append(-1.0)
            return scores

    retrieval.clear_caches()
    dense = _TargetedDense()
    reranker = _TargetedReranker()

    cancel_hyb = ds.rank_sections(
        pages, "can the city cancel my airbnb permit", k=5, mode="hybrid", dense_backend=dense
    )
    assert _hit_rank(cancel_hyb, "Revocation of registrations", "revoke") is not None

    tax_rr = ds.rank_sections(
        pages,
        "how much tax do hosts owe",
        k=5,
        mode="hybrid-rerank",
        dense_backend=dense,
        rerank_backend=reranker,
    )
    assert _hit_rank(tax_rr, "Municipal Accommodation Tax", "6%") == 1


@pytest.mark.hybrid_models
def test_real_local_dense_and_cross_encoder_eval():
    """Opt-in real local dense encoder + CrossEncoder comparison (CKAN_RUN_HYBRID_EVAL=1)."""
    if os.getenv("CKAN_RUN_HYBRID_EVAL", "").strip().lower() not in ("1", "true", "yes", "on"):
        pytest.skip("Set CKAN_RUN_HYBRID_EVAL=1 to run local dense + CrossEncoder eval")
    if importlib.util.find_spec("sentence_transformers") is None:
        pytest.skip("Optional [hybrid] dependencies not installed")

    pages = load_live_str_pages()
    stdout_buf = io.StringIO()
    with redirect_stdout(stdout_buf):
        live_lex = _grade_live_suite(pages, "lexical")
        live_hyb = _grade_live_suite(pages, "hybrid")
        live_rr = _grade_live_suite(pages, "hybrid-rerank")

        suite_lex = _grade_25_task_suite("lexical")
        suite_hyb = _grade_25_task_suite("hybrid")
        suite_rr = _grade_25_task_suite("hybrid-rerank")

        # Unrelated query must still return empty across all modes.
        for mode in ("lexical", "hybrid", "hybrid-rerank"):
            assert ds.rank_sections(pages, "quantum entanglement banana", k=5, mode=mode) == []

    # Stdio protocol safety: model loading and inference must never write to stdout.
    assert stdout_buf.getvalue() == ""

    # Live short-term-rentals HTML regression gates:
    assert live_hyb["recall_at_5"] == 1.0
    assert live_rr["recall_at_5"] == 1.0
    assert live_hyb["recall_at_5"] > live_lex["recall_at_5"]
    assert live_hyb["mrr"] > live_lex["mrr"]
    assert live_rr["mrr"] > live_lex["mrr"]
    assert live_hyb["exact_recall_at_1"] == 1.0
    assert live_rr["exact_recall_at_1"] == 1.0
    assert live_hyb["per_task"]["live-colloquial-cancel-airbnb"] is not None
    assert live_rr["per_task"]["live-colloquial-cancel-airbnb"] is not None
    assert live_hyb["per_task"]["live-colloquial-host-tax"] is not None
    assert live_rr["per_task"]["live-colloquial-host-tax"] == 1

    # 25-task exact-ID and paraphrase gates across all modes:
    for metrics in (suite_lex, suite_hyb, suite_rr):
        assert metrics["exact_recall_at_1"] == 1.0
        assert metrics["exact_recall_at_5"] == 1.0
        assert metrics["para_recall_at_5"] >= 0.90
