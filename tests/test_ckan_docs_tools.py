"""Offline tests for the dataset document tools."""

import json

from aioresponses import aioresponses
from conftest import action_re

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
    sections_md = "\n\n".join(f"# Clause {i}\nheating " + ("é" * 1100) for i in range(10))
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
