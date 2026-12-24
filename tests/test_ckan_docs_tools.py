"""Offline tests for the dataset document tools."""

import json

from aioresponses import aioresponses
from conftest import action_re
from fastmcp import Client

from ckan_mcp_server import server
from ckan_mcp_server.documents import CrawlResult, Page, SkippedUrl

PACKAGE = {"success": True, "result": {"information_url": "https://site.test/p0"}}


def _fake_pages(pages, skipped=None, unvisited=0):
    async def fake(seeds, max_pages=10, **_kwargs):
        return CrawlResult(pages=pages, skipped=list(skipped or []), unvisited=unvisited)

    return fake


async def test_fetch_dataset_docs_caps_total_output(monkeypatch):
    pages = [Page(f"https://site.test/p{i}", f"P{i}", "x" * 50_000, "html") for i in range(3)]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE)
        out = await server.ckan_fetch_dataset_docs("ds")
    assert server.MAX_DOCS_RESPONSE_CHARS == 60_000
    assert len(json.dumps(out)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert len(out["pages"][0]["text"]) == 30_000
    assert 0 < len(out["pages"][1]["text"]) < 30_000
    assert out["pages"][2]["text"] == ""
    assert [p["total_chars"] for p in out["pages"]] == [50_000, 50_000, 50_000]
    assert [p["truncated"] for p in out["pages"]] == [True, True, True]
    assert out["truncated"] is True
    assert "ckan_search_dataset_docs" in out["note"]


async def test_fetch_dataset_docs_respects_json_ceiling_with_escaped_chars_and_empty_pages(
    monkeypatch,
):
    pages = [
        Page("https://site.test/p0", "P0", "", "html"),
        Page("https://site.test/p1", "P1", ('"quoted\\line"\n' + "é" * 5) * 4000, "html"),
        Page("https://site.test/p2", "P2", "y" * 40_000, "html"),
    ]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE)
        out = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out["pages"][0]["truncated"] is False
    assert out["truncated"] is True


async def test_search_dataset_docs_clamps_k_and_caps_serialized_output(monkeypatch):
    # 15 distinct sections matching "bylaw", with heavy JSON escaping (\uXXXX expands 6x).
    sections_md = "\n\n".join(f"# Rule {i}\nbylaw clause {i} " + ("é" * 500) for i in range(15))
    pages = [Page("https://site.test/p0", "Rules", sections_md, "html")]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE, repeat=True)
        out_high = await server.ckan_search_dataset_docs("ds", "bylaw", k=50)
        out_low = await server.ckan_search_dataset_docs("ds", "bylaw", k=0)
        out_neg = await server.ckan_search_dataset_docs("ds", "bylaw", k=-5)

    assert len(out_high["results"]) <= server.MAX_SEARCH_RESULTS
    assert len(json.dumps(out_high)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert len(out_low["results"]) == 1
    assert len(out_neg["results"]) == 1


async def test_search_dataset_docs_enforces_30k_ceiling_with_large_escape_expansion(monkeypatch):
    # Each non-ASCII char expands 6x in json.dumps (ensure_ascii=True), so 10 x 1100 chars > 60k.
    sections_md = "\n\n".join(
        f"# Clause {i}\nheating clause {i} " + ("é" * 1100) for i in range(10)
    )
    pages = [Page("https://site.test/p0", "Rules", sections_md, "html")]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE)
        out = await server.ckan_search_dataset_docs("ds", "heating", k=10)

    assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert out.get("truncated") is True
    assert 1 <= len(out["results"]) < 10


async def test_fetch_dataset_docs_leaves_small_pages_whole(monkeypatch):
    pages = [Page("https://site.test/p0", "P0", "short text", "html")]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE)
        out = await server.ckan_fetch_dataset_docs("ds")
    assert out["pages"][0]["text"] == "short text"
    assert out["pages"][0]["truncated"] is False
    assert out["truncated"] is False
    assert "note" not in out
    assert out["coverage"] == {
        "fetched": 1,
        "skipped": 0,
        "unvisited": 0,
        "by_stage": {},
        "skipped_urls": [],
    }


async def test_dataset_doc_tools_surface_coverage_manifest(monkeypatch):
    skipped = [
        SkippedUrl("https://site.test/bylaw.pdf", "limit", "PDF exceeds the 100-page limit"),
        SkippedUrl("https://site.test/403", "fetch", "HTTP 403"),
    ]
    pages = [Page("https://site.test/p0", "Rules", "# Heating\nMinimum 21 degrees.", "html")]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped, unvisited=3)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE, repeat=True)
        fetched = await server.ckan_fetch_dataset_docs("ds")
        searched = await server.ckan_search_dataset_docs("ds", "heating")

    expected = {
        "fetched": 1,
        "skipped": 2,
        "unvisited": 3,
        "by_stage": {"fetch": 1, "limit": 1},
        "skipped_urls": [
            {
                "url": "https://site.test/bylaw.pdf",
                "stage": "limit",
                "reason": "PDF exceeds the 100-page limit",
            },
            {"url": "https://site.test/403", "stage": "fetch", "reason": "HTTP 403"},
        ],
    }
    assert fetched["coverage"] == expected
    assert searched["coverage"] == expected
    assert len(searched["results"]) == 1


async def test_dataset_doc_tools_enforce_json_ceiling_with_huge_seed_urls_and_query(monkeypatch):
    many_seeds = [
        f"https://site.test/very-long-documentation-path/segment-{i:04d}/doc.html"
        for i in range(900)
    ]
    pkg = {"success": True, "result": {"notes": " ".join(many_seeds)}}
    pages = [Page(many_seeds[0], "Rules", "# Heating\nMinimum 21 degrees Celsius.", "html")]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg, repeat=True)
        fetched = await server.ckan_fetch_dataset_docs("ds")
        searched = await server.ckan_search_dataset_docs("ds", "heating " + ("x" * 35_000))

    assert len(json.dumps(fetched)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert fetched.get("seed_urls_truncated") is True
    assert fetched["truncated"] is True
    assert len(fetched["pages"]) == 1

    assert len(json.dumps(searched)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert searched.get("seed_urls_truncated") is True
    assert searched.get("truncated") is True


async def test_search_dataset_docs_never_breaches_budget_near_30k_skipped_urls(monkeypatch):
    short_pkg = {"success": True, "result": {"information_url": "https://a.co"}}
    pages = [Page("https://a.co", "Rules", "# Heating\nMinimum 21 degrees Celsius.", "html")]
    # Sweep across counts that straddle the 30,000-char boundary both before and after
    # adding `"truncated": true` (including the 400-item reproducer).
    for count in (362, 363, 364, 365, 366, 367, 400):
        skipped = [
            SkippedUrl(f"https://example.org/p/{i:04d}/xx", "fetch", "HTTP 404")
            for i in range(count)
        ]
        monkeypatch.setattr(
            server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
        )
        with aioresponses() as m:
            m.get(action_re("package_show"), payload=short_pkg)
            out = await server.ckan_search_dataset_docs("ds", "heating")
        assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS, (
            f"count={count} exceeded budget: {len(json.dumps(out))}"
        )
        assert out["seed_urls"] == ["https://a.co"]
        assert "seed_urls_truncated" not in out
    assert out["truncated"] is True
    assert out["coverage"]["skipped_urls_truncated"] is True


async def test_search_dataset_docs_preserves_seed_urls_and_coverage_under_oversized_query(
    monkeypatch,
):
    pkg = {
        "success": True,
        "result": {
            "information_url": "https://site.test/p0",
            "notes": "See https://site.test/p1 for details.",
        },
    }
    skipped = [SkippedUrl("https://site.test/404", "fetch", "HTTP 404")]
    pages = [
        Page("https://site.test/p0", "Rules", "# Heating\nMinimum 21 degrees Celsius.", "html")
    ]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg)
        out = await server.ckan_search_dataset_docs("ds", "heating " + ("x" * 35_000))

    assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert out["seed_urls"] == ["https://site.test/p0", "https://site.test/p1"]
    assert "seed_urls_truncated" not in out
    assert out["coverage"]["skipped_urls"] == [
        {"url": "https://site.test/404", "stage": "fetch", "reason": "HTTP 404"}
    ]
    assert "skipped_urls_truncated" not in out["coverage"]
    assert out["truncated"] is True
    assert len(out["query"]) < 35_000
    assert len(out["results"]) == 1
    assert out["results"][0]["heading"] == "Heating"


async def test_fetch_dataset_docs_avoids_seed_metadata_growth_under_budget_pressure(monkeypatch):
    short_pkg = {"success": True, "result": {"information_url": "https://a.co"}}
    # Case 1: skipped_urls fills beyond 60k with a short seed URL.
    skipped = [
        SkippedUrl(f"https://example.org/p/{i:04d}/xx", "fetch", "HTTP 404") for i in range(850)
    ]
    pages_small = [Page("https://a.co", "Rules", "short body", "html")]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages_small, skipped=skipped)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=short_pkg)
        out_skipped = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out_skipped)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out_skipped["seed_urls"] == ["https://a.co"]
    assert "seed_urls_truncated" not in out_skipped
    assert out_skipped["coverage"]["skipped_urls_truncated"] is True

    # Case 2: oversized page metadata with a short seed URL (popping seed would grow JSON).
    pages_huge_meta = [Page(f"https://a.co/p/{i}", "T" * 7_000, "body", "html") for i in range(10)]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages_huge_meta))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=short_pkg)
        out_meta = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out_meta)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out_meta["seed_urls"] == ["https://a.co"]
    assert "seed_urls_truncated" not in out_meta
    assert out_meta["truncated"] is True


async def test_search_dataset_docs_caps_midrange_oversized_query_to_preserve_results(monkeypatch):
    pkg = {
        "success": True,
        "result": {
            "information_url": "https://site.test/p0",
            "notes": "See https://site.test/p1 for details.",
        },
    }
    skipped = [SkippedUrl("https://site.test/404", "fetch", "HTTP 404")]
    pages = [
        Page("https://site.test/p0", "Rules", "# Heating\nMinimum 21 degrees Celsius.", "html")
    ]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
    )
    # Queries between MAX_ECHOED_QUERY_CHARS and ~30k must cap echoed query before dropping results.
    for qlen in (29_680, 29_720, 29_750, 29_800):
        query = "heating " + ("x" * qlen)
        with aioresponses() as m:
            m.get(action_re("package_show"), payload=pkg)
            out = await server.ckan_search_dataset_docs("ds", query)
        assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
        assert len(out["results"]) == 1
        assert out["results"][0]["heading"] == "Heating"
        assert out["seed_urls"] == ["https://site.test/p0", "https://site.test/p1"]
        assert len(out["coverage"]["skipped_urls"]) == 1
        assert out["truncated"] is True
        assert len(out["query"]) < len(query)

    # A query over 1,000 chars that fits cleanly alongside all results stays untrimmed.
    moderate_query = "heating " + ("x" * 1_500)
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg)
        out_ok = await server.ckan_search_dataset_docs("ds", moderate_query)
    assert out_ok["query"] == moderate_query
    assert "truncated" not in out_ok
    assert len(out_ok["results"]) == 1


async def test_search_dataset_docs_sets_truncated_when_skipped_urls_trimmed_without_matches(
    monkeypatch,
):
    short_pkg = {"success": True, "result": {"information_url": "https://a.co"}}
    pages = [Page("https://a.co", "Rules", "# Heating\nMinimum 21 degrees Celsius.", "html")]
    skipped = [
        SkippedUrl(f"https://example.org/p/{i:04d}/xx", "fetch", "HTTP 404") for i in range(400)
    ]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=short_pkg)
        out = await server.ckan_search_dataset_docs("ds", "zzzznonexistent")

    assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert out["results"] == []
    assert out["truncated"] is True
    assert out["coverage"]["skipped_urls_truncated"] is True
    assert out["seed_urls"] == ["https://a.co"]
    assert "seed_urls_truncated" not in out


async def test_fetch_dataset_docs_preserves_seeds_and_coverage_when_page_metadata_exceeds_budget(
    monkeypatch,
):
    pkg = {
        "success": True,
        "result": {
            "information_url": "https://site.test/doc-guide-page-1",
            "notes": "Also see https://site.test/doc-guide-page-2",
        },
    }
    pages = [Page(f"https://site.test/p/{i}", "T" * 7_000, "body text", "html") for i in range(10)]
    skipped = [SkippedUrl("https://site.test/bylaw.pdf", "limit", "PDF exceeds 100-page limit")]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg)
        out = await server.ckan_fetch_dataset_docs("ds")

    assert len(json.dumps(out)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out["truncated"] is True
    assert out["seed_urls"] == [
        "https://site.test/doc-guide-page-1",
        "https://site.test/doc-guide-page-2",
    ]
    assert "seed_urls_truncated" not in out
    assert out["coverage"]["skipped_urls"] == [
        {
            "url": "https://site.test/bylaw.pdf",
            "stage": "limit",
            "reason": "PDF exceeds 100-page limit",
        }
    ]
    assert "skipped_urls_truncated" not in out["coverage"]
    assert len(out["pages"]) < 10

    # Two short seeds (30 bytes total vs 29-byte flag) must also survive oversized page metadata.
    two_short_pkg = {
        "success": True,
        "result": {"information_url": "https://a.co", "notes": "See https://b.co"},
    }
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=two_short_pkg)
        out_two = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out_two)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out_two["seed_urls"] == ["https://a.co", "https://b.co"]
    assert "seed_urls_truncated" not in out_two


async def test_search_dataset_docs_preserves_results_and_small_coverage_under_bloated_lists(
    monkeypatch,
):
    # Case 1: 400 skipped URLs must not starve matching search results down to empty.
    short_pkg = {"success": True, "result": {"information_url": "https://a.co"}}
    pages = [
        Page(
            "https://a.co",
            "Rules",
            "# Heating\n" + ("Minimum 21 degrees Celsius. " * 15),
            "html",
        )
    ]
    for count in (360, 365, 400):
        skipped = [
            SkippedUrl(f"https://example.org/p/{i:04d}/xx", "fetch", "HTTP 404")
            for i in range(count)
        ]
        monkeypatch.setattr(
            server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped)
        )
        with aioresponses() as m:
            m.get(action_re("package_show"), payload=short_pkg)
            out = await server.ckan_search_dataset_docs("ds", "heating")
        assert len(json.dumps(out)) <= server.MAX_SEARCH_RESPONSE_CHARS
        assert len(out["results"]) == 1
        assert out["results"][0]["heading"] == "Heating"
        assert out["seed_urls"] == ["https://a.co"]
        assert "seed_urls_truncated" not in out
        assert out["coverage"]["skipped_urls_truncated"] is True
        assert out["truncated"] is True

    # Case 2: 900 seed URLs must not wipe a single skipped bylaw PDF or starve search results.
    many_seeds = [f"https://site.test/seg-{i:04d}/doc" for i in range(900)]
    pkg_many = {"success": True, "result": {"notes": " ".join(many_seeds)}}
    skipped_bylaw = [
        SkippedUrl("https://site.test/bylaw.pdf", "limit", "PDF exceeds 100-page limit")
    ]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped_bylaw)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg_many)
        out_seeds = await server.ckan_search_dataset_docs("ds", "heating")
    assert len(json.dumps(out_seeds)) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert len(out_seeds["results"]) == 1
    assert out_seeds["seed_urls_truncated"] is True
    assert out_seeds["coverage"]["skipped_urls"] == [
        {
            "url": "https://site.test/bylaw.pdf",
            "stage": "limit",
            "reason": "PDF exceeds 100-page limit",
        }
    ]
    assert "skipped_urls_truncated" not in out_seeds["coverage"]


async def test_fetch_dataset_docs_preserves_small_coverage_at_page_boundary_and_under_bloated_lists(
    monkeypatch,
):
    # Case 1: 8 oversized-title pages landing near 60k must still preserve small seeds & coverage.
    pkg = {
        "success": True,
        "result": {
            "information_url": "https://site.test/doc-guide-page-1",
            "notes": "Also see https://site.test/doc-guide-page-2",
        },
    }
    pages_boundary = [
        Page(f"https://site.test/p/{i}", "T" * 7_330, "body text", "html") for i in range(10)
    ]
    skipped_one = [SkippedUrl("https://site.test/bylaw.pdf", "limit", "PDF exceeds 100-page limit")]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages_boundary, skipped=skipped_one)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=pkg)
        out = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out["seed_urls"] == [
        "https://site.test/doc-guide-page-1",
        "https://site.test/doc-guide-page-2",
    ]
    assert "seed_urls_truncated" not in out
    assert out["coverage"]["skipped_urls"] == [
        {
            "url": "https://site.test/bylaw.pdf",
            "stage": "limit",
            "reason": "PDF exceeds 100-page limit",
        }
    ]
    assert "skipped_urls_truncated" not in out["coverage"]
    assert out["pages"][0]["text"] == "body text"
    assert out["pages"][0]["truncated"] is False

    # Case 2: 850 skipped URLs must not starve real page text down to near-empty.
    short_pkg = {"success": True, "result": {"information_url": "https://a.co"}}
    skipped_many = [
        SkippedUrl(f"https://example.org/p/{i:04d}/xx", "fetch", "HTTP 404") for i in range(850)
    ]
    bylaw_text = "Section 12 heating rules. " * 400  # ~10,400 chars
    pages_bylaw = [Page("https://a.co", "Rules", bylaw_text, "html")]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages_bylaw, skipped=skipped_many)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=short_pkg)
        out_bylaw = await server.ckan_fetch_dataset_docs("ds")
    assert len(json.dumps(out_bylaw)) <= server.MAX_DOCS_RESPONSE_CHARS
    assert out_bylaw["pages"][0]["text"] == bylaw_text
    assert out_bylaw["pages"][0]["truncated"] is False
    assert out_bylaw["coverage"]["skipped_urls_truncated"] is True
    assert len(out_bylaw["coverage"]["skipped_urls"]) > 0


async def test_dataset_doc_tools_enforce_json_and_utf8_ceiling_with_astral_emoji(monkeypatch):
    # 4-byte UTF-8 astral emoji expand 12x in json.dumps (\ud83d\ude00).
    pages = [
        Page("https://site.test/p0", "Emoji", "# Heating\n" + ("😀" * 5_000), "html"),
        Page("https://site.test/p1", "Tail", "😀", "html"),
    ]
    monkeypatch.setattr(server.documents, "gather_dataset_pages", _fake_pages(pages))
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE, repeat=True)
        fetched = await server.ckan_fetch_dataset_docs("ds")
        searched = await server.ckan_search_dataset_docs("ds", "heating " + ("😀" * 200), k=5)

    fetched_json = json.dumps(fetched)
    assert len(fetched_json) <= server.MAX_DOCS_RESPONSE_CHARS
    assert len(json.dumps(fetched, ensure_ascii=False).encode("utf-8")) <= (
        server.MAX_DOCS_RESPONSE_CHARS
    )
    for page in fetched["pages"]:
        assert (len(page["text"]) < page["total_chars"]) == page["truncated"]

    searched_json = json.dumps(searched)
    assert len(searched_json) <= server.MAX_SEARCH_RESPONSE_CHARS
    assert len(json.dumps(searched, ensure_ascii=False).encode("utf-8")) <= (
        server.MAX_SEARCH_RESPONSE_CHARS
    )
    assert len(searched["results"]) >= 1


def test_fit_text_to_json_budget_exact_boundaries():
    # Budget <= 2 or empty input always returns empty string.
    assert server._fit_text_to_json_budget("abc", 2) == ""
    assert server._fit_text_to_json_budget("abc", 1) == ""
    assert server._fit_text_to_json_budget("abc", 0) == ""
    assert server._fit_text_to_json_budget("", 10) == ""

    # Exact-fit ASCII and escaped characters (no off-by-one under- or over-fit).
    assert server._fit_text_to_json_budget("abc", 5) == "abc"
    assert server._fit_text_to_json_budget("abc", 3) == "a"
    assert server._fit_text_to_json_budget("abcdef", 5) == "abc"
    assert server._fit_text_to_json_budget('ab"cd', 6) == 'ab"'
    assert server._json_len(server._fit_text_to_json_budget('ab"cd', 6)) == 6

    # Multi-byte leading character exceeding budget must return "" (catches lo=1 bugs).
    assert server._fit_text_to_json_budget("éabc", 5) == ""
    assert server._fit_text_to_json_budget("éabc", 8) == "é"
    assert server._fit_text_to_json_budget("😀abc", 13) == ""
    assert server._fit_text_to_json_budget("😀abc", 14) == "😀"


def test_trim_query_coverage_seeds_and_search_envelope_unit_boundaries():
    # _trim_query_to_budget: no-op when within budget or empty/non-string.
    small = {"query": "heating", "results": []}
    server._trim_query_to_budget(small, 100)
    assert small["query"] == "heating"

    empty_q = {"query": "", "pad": "x" * 100}
    server._trim_query_to_budget(empty_q, 50)
    assert empty_q["query"] == ""

    # _trim_query_to_budget: trims to exact longest fitting prefix.
    env = {"query": "abcdefghij", "pad": "x" * 20}
    target = server._json_len({"query": "abcd", "pad": "x" * 20})
    server._trim_query_to_budget(env, target)
    assert env["query"] == "abcd"
    assert server._json_len(env) == target

    # _trim_query_to_budget: trims multi-byte query and falls back to "" if overhead > budget.
    env_uni = {"query": "é" * 10, "pad": "x" * 20}
    target_uni = server._json_len({"query": "éé", "pad": "x" * 20}) + 2
    server._trim_query_to_budget(env_uni, target_uni)
    assert env_uni["query"] == "éé"
    assert server._json_len(env_uni) <= target_uni

    env_tiny = {"query": "heating", "pad": "x" * 200}
    server._trim_query_to_budget(env_tiny, 50)
    assert env_tiny["query"] == ""

    # _trim_coverage_to_budget rollback when flag overhead exceeds tiny entry size.
    orig_item = {"u": "a"}
    cov_env = {"pad": "x" * 200, "coverage": {"skipped_urls": [orig_item]}}
    server._trim_coverage_to_budget(cov_env, 100)
    assert cov_env["coverage"]["skipped_urls"] == [orig_item]
    assert "skipped_urls_truncated" not in cov_env["coverage"]

    # _trim_seeds_to_budget rollback when flag overhead exceeds short seed size.
    seed_env = {"pad": "x" * 200, "seed_urls": ["https://a.co"]}
    server._trim_seeds_to_budget(seed_env, 100)
    assert seed_env["seed_urls"] == ["https://a.co"]
    assert "seed_urls_truncated" not in seed_env

    # _trim_search_envelope_to_budget: oversized query alone trimmed to non-empty prefix,
    # preserving coverage/seeds.
    q_only = {
        "dataset_id": "ds",
        "query": "heating " + ("q" * 2_000),
        "seed_urls": ["https://site.test/doc"],
        "results": [],
        "coverage": {"skipped_urls": [{"url": "https://site.test/404", "stage": "fetch"}]},
    }
    server._trim_search_envelope_to_budget(q_only, 1_500)
    assert server._json_len(q_only) <= 1_500
    assert q_only["query"].startswith("heating ")
    assert server._json_len(q_only["query"]) <= server.MAX_ECHOED_QUERY_CHARS
    assert q_only["seed_urls"] == ["https://site.test/doc"]
    assert len(q_only["coverage"]["skipped_urls"]) == 1

    # _trim_search_envelope_to_budget: combined oversized query + oversized lists + short budget.
    combined = {
        "dataset_id": "ds",
        "query": "heating " + ("q" * 2_000),
        "seed_urls": [f"https://site.test/seed/{i:04d}" for i in range(60)],
        "results": [],
        "coverage": {
            "skipped_urls": [
                {"url": f"https://site.test/skip/{i:04d}", "stage": "fetch", "reason": "HTTP 404"}
                for i in range(60)
            ]
        },
    }
    server._trim_search_envelope_to_budget(combined, 1_500)
    assert server._json_len(combined) <= 1_500
    assert combined["query"].startswith("heating ")
    assert combined["coverage"].get("skipped_urls_truncated") is True
    assert combined.get("seed_urls_truncated") is True

    # Final _trim_query_to_budget fallback when even capped query exceeds tiny budget.
    tight = {
        "dataset_id": "d" * 200,
        "query": "heating rules for apartments",
        "seed_urls": [],
        "results": [],
        "coverage": {"skipped_urls": []},
    }
    target_tight = server._json_len({**tight, "query": "heating"})
    server._trim_search_envelope_to_budget(tight, target_tight)
    assert server._json_len(tight) == target_tight
    assert tight["query"] == "heating"


async def test_dataset_doc_tools_work_end_to_end_via_fastmcp_client(monkeypatch):
    skipped = [SkippedUrl("https://site.test/bylaw.pdf", "limit", "PDF exceeds 100-page limit")]
    pages = [
        Page(
            "https://site.test/p0",
            "Rules",
            "# Revocation\nThe municipality may revoke a registration for violations.",
            "html",
        )
    ]
    monkeypatch.setattr(
        server.documents, "gather_dataset_pages", _fake_pages(pages, skipped=skipped, unvisited=1)
    )
    with aioresponses() as m:
        m.get(action_re("package_show"), payload=PACKAGE, repeat=True)
        async with Client(server.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
            fetch_desc = tools["ckan_fetch_dataset_docs"].description or ""
            assert "PDF" in fetch_desc
            assert "coverage" in fetch_desc
            r_fetch = await client.call_tool("ckan_fetch_dataset_docs", {"dataset_id": "ds"})
            r_search = await client.call_tool(
                "ckan_search_dataset_docs",
                {"dataset_id": "ds", "query": "cancel permit", "k": 3},
            )

    fetch_data = json.loads(r_fetch.content[0].text)
    search_data = json.loads(r_search.content[0].text)
    assert fetch_data["coverage"]["by_stage"] == {"limit": 1}
    assert search_data["coverage"]["by_stage"] == {"limit": 1}
    assert search_data["results"][0]["heading"] == "Revocation"
