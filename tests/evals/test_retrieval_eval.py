"""25-task offline civic QA retrieval evaluation suite (PR-5, S2 and S7).

Grades Recall@5 across 12 exact-vocabulary queries and 13 paraphrased citizen
queries (including the 3 live misses and 1 partial hit recorded in the
2026-12-24 forensic audit), plus chunk-size and deduplication invariants.
"""

from dataclasses import dataclass

from ckan_mcp_server import documents as ds
from tests.evals.fixtures import CORPORA


@dataclass(frozen=True)
class EvalTask:
    task_id: str
    corpus: str
    kind: str  # "exact" | "paraphrase"
    query: str
    expected_heading_substr: str
    expected_text_substr: str


EVAL_TASKS: tuple[EvalTask, ...] = (
    # --- 12 Exact-vocabulary queries ---
    EvalTask(
        "exact-str-revocation",
        "short-term-rentals",
        "exact",
        "revocation of registrations grounds to revoke",
        "Revocation",
        "grounds to revoke",
    ),
    EvalTask(
        "exact-str-mat",
        "short-term-rentals",
        "exact",
        "Municipal Accommodation Tax MAT rate remit",
        "Municipal Accommodation Tax",
        "6 percent",
    ),
    EvalTask(
        "exact-str-principal",
        "short-term-rentals",
        "exact",
        "principal residence requirement mail bills",
        "Principal Residence",
        "principal residence",
    ),
    EvalTask(
        "exact-apt-threshold",
        "apartment-eval",
        "exact",
        "evaluation score threshold 50 percent audit follow up",
        "50%",
        "follow-up audit",
    ),
    EvalTask(
        "exact-apt-registration",
        "apartment-eval",
        "exact",
        "three or more storeys ten or more rental units register",
        "Building Registration",
        "three or more storeys",
    ),
    EvalTask(
        "exact-apt-heating",
        "apartment-eval",
        "exact",
        "heating standards 21 degrees Celsius September June",
        "Heating Standards",
        "21 degrees",
    ),
    EvalTask(
        "exact-nbh-visible-minority",
        "neighbourhood-profiles",
        "exact",
        "Visible Minority definition census glossary",
        "Visible Minority",
        "non-Caucasian",
    ),
    EvalTask(
        "exact-nbh-lim-at",
        "neighbourhood-profiles",
        "exact",
        "Low-Income Measure LIM-AT adjusted after-tax household income",
        "Low-Income Measure",
        "50 percent",
    ),
    EvalTask(
        "exact-nbh-suppression",
        "neighbourhood-profiles",
        "exact",
        "data suppression random rounding base of 5",
        "Data Suppression",
        "base of 5",
    ),
    EvalTask(
        "exact-950-bicycle-lanes",
        "traffic-bylaw",
        "exact",
        "950-16 bicycle lanes motor vehicle",
        "950-16",
        "bicycle lane",
    ),
    EvalTask(
        "exact-950-towing",
        "traffic-bylaw",
        "exact",
        "950-54 towing impounded vehicle",
        "950-54",
        "impounded",
    ),
    EvalTask(
        "exact-cycling-methodology",
        "cycling-readme",
        "exact",
        "1.2 sensor methodology inductive loops 15-minute bins",
        "1.2 Sensor Methodology",
        "inductive loops",
    ),
    # --- 13 Paraphrased citizen-vocabulary queries ---
    # Live audit miss #1:
    EvalTask(
        "para-str-cancel-airbnb-permit",
        "short-term-rentals",
        "paraphrase",
        "can the city cancel my airbnb permit",
        "Revocation",
        "revoke",
    ),
    # Live audit miss #2:
    EvalTask(
        "para-str-host-tax",
        "short-term-rentals",
        "paraphrase",
        "how much tax do hosts owe",
        "Municipal Accommodation Tax",
        "6 percent",
    ),
    # Live audit miss #3:
    EvalTask(
        "para-apt-landlord-bad-inspection",
        "apartment-eval",
        "paraphrase",
        "what happens if a landlord fails inspection with a bad score",
        "50%",
        "follow-up audit",
    ),
    # Live audit partial hit #4:
    EvalTask(
        "para-nbh-racialized-group",
        "neighbourhood-profiles",
        "paraphrase",
        "what counts as a racialized group in the census",
        "Visible Minority",
        "Visible Minority",
    ),
    EvalTask(
        "para-str-fight-cancellation",
        "short-term-rentals",
        "paraphrase",
        "how do I fight a registration cancellation decision",
        "Tribunal Hearing",
        "14 days",
    ),
    EvalTask(
        "para-apt-cockroaches",
        "apartment-eval",
        "paraphrase",
        "what should I do if my apartment has bugs or cockroaches",
        "Pest Management",
        "72 hours",
    ),
    EvalTask(
        "para-apt-owner-heat",
        "apartment-eval",
        "paraphrase",
        "does my landlord have to keep the building warm",
        "Heating Standards",
        "21 degrees",
    ),
    EvalTask(
        "para-nbh-privacy-hidden",
        "neighbourhood-profiles",
        "paraphrase",
        "why are small neighbourhood numbers hidden for privacy",
        "Data Suppression",
        "confidentiality",
    ),
    EvalTask(
        "para-nbh-affordable-rent",
        "neighbourhood-profiles",
        "paraphrase",
        "what is the rent affordability threshold in census data",
        "Shelter-Cost-to-Income",
        "30 percent",
    ),
    EvalTask(
        "para-950-car-bike-lane",
        "traffic-bylaw",
        "paraphrase",
        "can I drive my car in a bike lane",
        "950-16",
        "bicycle lane",
    ),
    EvalTask(
        "para-950-car-towed",
        "traffic-bylaw",
        "paraphrase",
        "when will my parked car get towed away",
        "950-54",
        "impounded",
    ),
    EvalTask(
        "para-950-ticket-breaking-rules",
        "traffic-bylaw",
        "paraphrase",
        "what is the ticket penalty for breaking traffic rules",
        "950-60",
        "liable to a fine",
    ),
    EvalTask(
        "para-cycling-broken-counter",
        "cycling-readme",
        "paraphrase",
        "what happens when a bike counter breaks or stops working",
        "2.2 Missing Data Flags",
        "outage",
    ),
)


def _is_hit(task: EvalTask, results: list[ds.Section]) -> bool:
    h_sub = task.expected_heading_substr.lower()
    t_sub = task.expected_text_substr.lower()
    return any(h_sub in sec.heading.lower() and t_sub in sec.text.lower() for sec in results)


def test_eval_suite_has_25_tasks_and_meets_recall_at_5_gates():
    assert len(EVAL_TASKS) == 25

    exact_tasks = [t for t in EVAL_TASKS if t.kind == "exact"]
    para_tasks = [t for t in EVAL_TASKS if t.kind == "paraphrase"]
    assert len(exact_tasks) >= 10
    assert len(para_tasks) >= 10

    exact_hits = 0
    para_hits = 0
    misses: list[str] = []

    for task in EVAL_TASKS:
        pages = CORPORA[task.corpus]
        results = ds.rank_sections(pages, task.query, k=5)

        # Invariants across every eval task: hard chunk ceiling and unique slots.
        assert all(0 < len(s.text) <= ds.MAX_SECTION_CHARS for s in results), task.task_id
        assert len({ds._text_hash(s.text) for s in results}) == len(results), task.task_id

        hit = _is_hit(task, results)
        if hit:
            if task.kind == "exact":
                exact_hits += 1
            else:
                para_hits += 1
        else:
            misses.append(f"{task.task_id} ({[s.heading for s in results]})")

    exact_recall = exact_hits / len(exact_tasks)
    para_recall = para_hits / len(para_tasks)

    assert exact_recall >= 0.90, f"Exact Recall@5={exact_recall:.2f} < 0.90; misses={misses}"
    assert para_recall >= 0.75, f"Paraphrase Recall@5={para_recall:.2f} < 0.75; misses={misses}"


def test_audit_live_paraphrase_misses_all_recover_in_top_5():
    audit_ids = {
        "para-str-cancel-airbnb-permit",
        "para-str-host-tax",
        "para-apt-landlord-bad-inspection",
        "para-nbh-racialized-group",
    }
    for task in EVAL_TASKS:
        if task.task_id not in audit_ids:
            continue
        results = ds.rank_sections(CORPORA[task.corpus], task.query, k=5)
        assert _is_hit(task, results), (
            f"Audit paraphrase {task.task_id} missed; got {[s.heading for s in results]}"
        )


def test_eval_fixtures_integrity_and_determinism():
    task_ids = [t.task_id for t in EVAL_TASKS]
    assert len(task_ids) == len(set(task_ids))
    for task in EVAL_TASKS:
        assert task.corpus in CORPORA
        assert task.kind in {"exact", "paraphrase"}
        pages = CORPORA[task.corpus]
        all_sections = [s for p in pages for s in ds.split_sections(p)]
        assert _is_hit(task, all_sections), (
            f"Expected passage missing from corpus for {task.task_id}"
        )
        run_a = ds.rank_sections(pages, task.query, k=5)
        run_b = ds.rank_sections(pages, task.query, k=5)
        assert [(s.url, s.heading, s.text) for s in run_a] == [
            (s.url, s.heading, s.text) for s in run_b
        ]
