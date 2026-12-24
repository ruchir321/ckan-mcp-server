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
