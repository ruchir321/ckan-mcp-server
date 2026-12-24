"""Offline tests for document_scraper (crawler / extraction / ranking)."""

import asyncio
import socket

import pytest
from aioresponses import aioresponses

from ckan_mcp_server import documents as ds
from ckan_mcp_server.documents import Page


def _resolves_to(ip):
    return lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


# --- Minimal valid PDF builder (text-extractable) ---


def _make_pdf_pages(texts: list[str]) -> bytes:
    """Build a minimal valid multi-page text-extractable PDF."""
    n = len(texts)
    # 1: Catalog, 2: Pages, 3: Font, then per-page: Page obj + Contents stream obj
    font_obj_num = 3
    page_nums = [4 + 2 * i for i in range(n)]
    kids = b" ".join(f"{num} 0 R".encode() for num in page_nums)
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[" + kids + b"]/Count " + str(n).encode() + b">>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    for i, text in enumerate(texts):
        content_num = 5 + 2 * i
        objs.append(
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents "
            + str(content_num).encode()
            + b" 0 R/Resources<</Font<</F1 "
            + str(font_obj_num).encode()
            + b" 0 R>>>>>>"
        )
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = b"BT /F1 18 Tf 20 100 Td (" + safe.encode("latin-1") + b") Tj ET"
        objs.append(
            b"<</Length " + str(len(stream)).encode() + b">>\nstream\n" + stream + b"\nendstream"
        )

    pdf = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(pdf))
        pdf += str(i).encode() + b" 0 obj" + body + b"endobj\n"
    xref_pos = len(pdf)
    pdf += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
    for off in offsets:
        pdf += f"{off:010d} 00000 n \n".encode()
    pdf += (
        b"trailer<</Size " + str(len(objs) + 1).encode() + b"/Root 1 0 R>>\n"
        b"startxref\n" + str(xref_pos).encode() + b"\n%%EOF"
    )
    return pdf


def _make_pdf(text: str) -> bytes:
    return _make_pdf_pages([text])


# --- Pure helpers ---


def test_discover_doc_urls_dedups_and_orders():
    pkg = {
        "information_url": "https://x.test/a/",
        "notes": "see [bylaw](https://x.test/a/b) and again [dup](https://x.test/a/)",
    }
    assert ds.discover_doc_urls(pkg) == ["https://x.test/a/", "https://x.test/a/b"]


def test_discover_doc_urls_empty():
    assert ds.discover_doc_urls({"notes": "no links here"}) == []


def test_discover_doc_urls_includes_documentation_pdf_resources():
    pkg = {
        "information_url": "https://x.test/overview/",
        "notes": "See https://x.test/docs/readme.pdf",
        "resources": [
            {
                "name": "Trips Data 2024",
                "format": "CSV",
                "url": "https://x.test/data/readme_trips.csv",
            },
            {
                "name": "Tile Locator Map",
                "format": "PDF",
                "url": "https://x.test/maps/tile_locator_map.pdf",
            },
            {
                "name": "Trips and Summary Readme",
                "format": "PDF",
                "url": "https://x.test/files/trips_and_summary_readme.pdf",
            },
            {
                "name": "XML Feed Specification",
                "description": "Technical documentation for feed fields.",
                "format": "PDF",
                "url": "https://x.test/files/feed_v1.pdf",
            },
            {
                "name": "Field Data Dictionary",
                "format": "",
                "url": "https://x.test/files/data_dictionary.pdf",
            },
            {
                "name": "Duplicate Readme",
                "format": "PDF",
                "url": "https://x.test/docs/readme.pdf?utm_source=portal",
            },
        ],
    }
    urls = ds.discover_doc_urls(pkg)
    assert urls == [
        "https://x.test/overview/",
        "https://x.test/docs/readme.pdf",
        "https://x.test/files/trips_and_summary_readme.pdf",
        "https://x.test/files/feed_v1.pdf",
        "https://x.test/files/data_dictionary.pdf",
    ]
    assert ds.discover_doc_urls(pkg, include_resource_docs=False) == [
        "https://x.test/overview/",
        "https://x.test/docs/readme.pdf",
    ]


def test_html_to_markdown_strips_boilerplate():
    html = "<nav>menu</nav><h1>Title</h1><p>Body text.</p><script>x()</script><footer>f</footer>"
    md = ds.html_to_markdown(html)
    assert "# Title" in md
    assert "Body text." in md
    assert "menu" not in md and "x()" not in md and "f" not in md.replace("Title", "")


def test_pdf_to_text():
    text = ds.pdf_to_text(_make_pdf("Hello PDF"))
    assert "Hello" in text


def test_scope_helpers():
    prefixes = [ds._scope_prefix("https://site.test/a/")]
    assert ds._in_any_scope("https://site.test/a/b", prefixes)
    assert not ds._in_any_scope("https://site.test/other/", prefixes)
    assert not ds._in_any_scope("https://elsewhere.test/a/", prefixes)


# --- Tier 1 ranking ---


def test_split_sections():
    page = Page(
        "u", "T", "# Heating\nLandlords must provide heat.\n# Pests\nNo cockroaches.", "html"
    )
    secs = ds.split_sections(page)
    headings = [s.heading for s in secs]
    assert headings == ["Heating", "Pests"]
    assert "heat" in secs[0].text


def test_split_sections_strips_markdown_links_from_headings():
    page = Page("u", "T", "# [Standards](https://x.ca/standards)\nBody text here.", "html")
    secs = ds.split_sections(page)
    assert secs[0].heading == "Standards"


def test_clean_heading_leaves_plain_text_untouched():
    assert ds._clean_heading("Plain Heading") == "Plain Heading"


def test_first_heading_strips_markdown_links():
    assert ds._first_heading("# [RentSafeTO](https://toronto.ca)\n\ntext") == "RentSafeTO"


def test_stem_and_spelling_normalization():
    assert ds._stem_token("revocation") == ds._stem_token("revoke")
    assert ds._stem_token("registrations") == ds._stem_token("register")
    assert ds._stem_token("registered") == ds._stem_token("register")
    assert ds._stem_token("registering") == ds._stem_token("register")
    assert ds._stem_token("evaluated") == ds._stem_token("evaluation")
    assert ds._stem_token("evaluating") == ds._stem_token("evaluate")
    assert ds._stem_token("applied") == ds._stem_token("apply")
    assert ds._stem_token("application") == ds._stem_token("apply")
    assert ds._stem_token("violated") == ds._stem_token("violation")
    assert ds._stem_token("operating") == ds._stem_token("operator")
    assert ds._stem_token("located") == ds._stem_token("location")
    assert ds._stem_token("administered") == ds._stem_token("administration")
    assert ds._stem_token("offences") == ds._stem_token("offenses")
    assert ds._stem_token("licences") == ds._stem_token("license")
    assert ds._stem_token("storeys") == ds._stem_token("story")
    assert ds._stem_token("cancelled") == ds._stem_token("cancellation")
    # Guard against 4-letter silent-e collisions (rate vs rat).
    assert ds._stem_token("rate") != ds._stem_token("rat")


def test_rank_sections_prefers_exact_matches_over_synonym_only_matches():
    pages = [
        Page(
            "u",
            "Rules",
            (
                "# Revocation\nThe municipality may revoke a permit for violations.\n"
                "# Cancellation\nAn applicant may cancel a permit before issue.\n"
            ),
            "html",
        )
    ]
    hits = ds.rank_sections(pages, "cancel permit", k=2)
    assert len(hits) == 2
    assert hits[0].heading == "Cancellation"
    assert hits[1].heading == "Revocation"


def test_rank_sections_returns_relevant_section():
    pages = [
        Page("u1", "Standards", "# Heating\nLandlords must provide heat between months.", "html"),
        Page(
            "u1",
            "Standards",
            "# Registration\nBuildings of three or more storeys must register.",
            "html",
        ),
    ]
    results = ds.rank_sections(pages, "how many storeys to register", k=1)
    assert len(results) == 1
    assert results[0].heading == "Registration"


def test_rank_sections_no_match_returns_empty():
    pages = [Page("u", "T", "# Heating\nLandlords must provide heat.", "html")]
    assert ds.rank_sections(pages, "zzzznonexistentterm", k=3) == []


def test_rank_sections_punctuation_only_document_returns_empty():
    assert ds.rank_sections([Page("u", "---", "... !!!", "html")], "heat") == []


@pytest.mark.parametrize("query,k", [("heat", 0), ("heat", -1), ("!!!", 5), ("", 5)])
def test_rank_sections_empty_query_or_nonpositive_limit(query, k):
    pages = [Page("u", "Heating", "Heat must be provided.", "html")]
    assert ds.rank_sections(pages, query, k=k) == []


def test_rank_sections_mixed_empty_and_searchable_sections():
    pages = [
        Page("u", "---", "!!!", "html"),
        Page("v", "Heating", "Heat must be provided.", "html"),
    ]
    results = ds.rank_sections(pages, "heat")
    assert len(results) == 1
    assert results[0].url == "v"


def test_rank_sections_single_section_corpus():
    # Degenerate one-section corpus: BM25 IDF collapses, overlap floor must retrieve.
    pages = [
        Page(
            "u",
            "Standards",
            "# Registration\nBuildings of three or more storeys must register.",
            "html",
        )
    ]
    results = ds.rank_sections(pages, "storeys register", k=3)
    assert results and "storeys" in results[0].text


def test_rank_sections_term_in_all_sections_still_returns():
    # 'heat' appears in every section -> BM25 IDF -> 0; the overlap floor saves it.
    pages = [
        Page("u", "T", "# Winter\nLandlords must provide heat in winter.", "html"),
        Page("u", "T", "# Summer\nLandlords must provide heat in summer too.", "html"),
    ]
    results = ds.rank_sections(pages, "heat", k=5)
    assert len(results) >= 1


def test_split_sections_detects_generic_pdf_headings_and_rejects_false_positives():
    pdf_text = "\n".join(
        [
            "CHAPTER 950",
            "Traffic and Parking",
            "§ 950-16. Bicycle lanes ....................... 14",
            "ARTICLE IV - Traffic Control",
            "General rules apply across designated streets.",
            "Section 12 of the bylaw states that signage must remain visible.",
            "§ 950-16. Bicycle lanes.",
            "No person shall drive a motor vehicle in a designated bicycle lane.",
            "950-16 July 30, 2026",
            "B. Exceptions apply for emergency vehicles entering the lane.",
            "Section 12 - the owner must comply with posted curb signs.",
            "section a",
            "2020-2024 Summary figures appear in the annual annex.",
            "416-392-2489 Contact desk for inquiries.",
            "950-54. Towing of vehicles.",
            "An officer may order the towing and impounding of an illegally parked vehicle.",
            "950-54 January 15, 2025",
            "D. Impounded vehicles are released upon payment of towing fees.",
            "950-60. Offences.",
            "Every person who contravenes a provision is guilty of an offence.",
            "1.1 Methodology and Scope",
            "3.5 million trips were recorded during the observation window.",
            "APPENDIX A: Definitions",
            "Highway includes a common and public highway.",
        ]
    )
    page = Page("https://site.test/1184_950.pdf", "1184_950.pdf", pdf_text, "pdf")
    secs = ds.split_sections(page)
    headings = [s.heading for s in secs]
    assert headings == [
        "CHAPTER 950",
        "ARTICLE IV - Traffic Control",
        "§ 950-16. Bicycle lanes.",
        "950-54. Towing of vehicles.",
        "950-60. Offences.",
        "1.1 Methodology and Scope",
        "APPENDIX A: Definitions",
    ]
    hits = ds.rank_sections([page], "bicycle lane motor vehicle", k=1)
    assert len(hits) == 1
    assert hits[0].heading == "§ 950-16. Bicycle lanes."


def test_split_sections_does_not_apply_pdf_heading_heuristic_to_html():
    page = Page("https://site.test/doc", "Overview", "950-16. Bicycle lanes.\nBody text.", "html")
    secs = ds.split_sections(page)
    assert [s.heading for s in secs] == ["Overview"]


def test_split_sections_chunks_long_bodies():
    long_body = "\n\n".join(
        f"Paragraph {i} discusses heating obligations in detail." for i in range(80)
    )
    page = Page("u", "T", f"# Heating\n{long_body}", "html")
    secs = ds.split_sections(page)
    assert len(secs) > 1  # corpus is no longer a single doc
    assert all(s.heading == "Heating" for s in secs)  # heading preserved across chunks
    assert all(0 < len(s.text) <= ds.MAX_SECTION_CHARS for s in secs)


@pytest.mark.parametrize(
    "body",
    [
        # 10k+ single paragraph with sentences (mirrors Neighbourhood Profiles overflow)
        " ".join(
            f"Sentence number {i} describes a civic reporting obligation." for i in range(220)
        ),
        # Large Markdown table with single newlines and no blank lines
        "\n".join(f"| Row {i} | Value {i} | Description text here |" for i in range(120)),
        # Single punctuation-free run of words
        " ".join(f"word{i}" for i in range(450)),
        # Single unbroken token with no whitespace
        "x" * 3500,
    ],
)
def test_emit_sections_never_exceeds_max_section_chars(body):
    secs = ds._emit_sections("https://site.test/doc", "Rules", body)
    assert len(secs) >= 2
    assert all(0 < len(s.text) <= ds.MAX_SECTION_CHARS for s in secs)
    assert all(s.heading == "Rules" for s in secs)


# --- SSRF guard ---


def test_is_safe_url_rejects_non_http():
    assert ds.is_safe_url("ftp://example.com/x") is False
    assert ds.is_safe_url("file:///etc/passwd") is False
    assert ds.is_safe_url("notaurl") is False


def test_is_safe_url_rejects_metadata_localhost_and_private(monkeypatch):
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("169.254.169.254"))
    assert ds.is_safe_url("http://metadata.internal/latest/meta-data/") is False
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("127.0.0.1"))
    assert ds.is_safe_url("http://localhost/admin") is False
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("10.0.0.5"))
    assert ds.is_safe_url("http://internal.corp/secrets") is False


def test_is_safe_url_allows_public(monkeypatch):
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("93.184.216.34"))
    assert ds.is_safe_url("https://www.toronto.ca/standards") is True


def test_is_safe_url_unresolvable_is_rejected(monkeypatch):
    def boom(*a, **k):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(ds.socket, "getaddrinfo", boom)
    assert ds.is_safe_url("https://nonexistent.invalid/") is False


def test_is_safe_url_allowlist_does_not_bypass_private_address_guard(monkeypatch):
    monkeypatch.setenv("CKAN_DOC_ALLOWED_HOSTS", "www.toronto.ca, data.gov")
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("127.0.0.1"))
    assert ds.is_safe_url("https://www.toronto.ca/x") is False
    assert ds.is_safe_url("https://evil.example/x") is False


def test_is_safe_url_rejects_embedded_credentials(monkeypatch):
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("93.184.216.34"))
    assert ds.is_safe_url("https://user:password@example.com/x") is False


def test_pdf_to_text_rejects_oversized_input(monkeypatch):
    monkeypatch.setattr(ds, "MAX_DOWNLOAD_BYTES", 8)
    with pytest.raises(ds.DocumentLimitError, match="download limit"):
        ds.pdf_to_text(b"%PDF-too-large")


async def test_crawl_skips_unsafe_urls(monkeypatch):
    monkeypatch.setattr(ds.socket, "getaddrinfo", _resolves_to("127.0.0.1"))
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get(seed, body="<p>should not be fetched</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0)
    assert result.pages == []
    assert len(result.skipped) == 1
    assert result.skipped[0].stage == "ssrf"
    assert result.skipped[0].url == seed


async def test_crawl_revalidates_redirect_target(monkeypatch):
    def resolve_by_host(host, *args, **kwargs):
        ip = "127.0.0.1" if host == "internal.test" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(ds.socket, "getaddrinfo", resolve_by_host)
    seed = "https://site.test/a/"
    with aioresponses() as mocked:
        mocked.get(seed, status=302, headers={"Location": "http://internal.test/secret"})
        result = await ds.crawl([seed], obey_robots=False, delay=0)
    assert result.pages == []
    assert len(result.skipped) == 1
    assert result.skipped[0].stage == "ssrf"


# --- Crawler (mocked HTTP) ---


async def test_crawl_stays_in_scope_and_dedups():
    seed = "https://site.test/a/"
    seed_html = (
        '<a href="/a/b">b</a><a href="/a/b">dup</a>'
        '<a href="/other/x">out</a><a href="https://elsewhere.test/a/">ext</a>'
    )
    with aioresponses() as m:
        m.get(seed, body=seed_html, content_type="text/html")
        m.get("https://site.test/a/b", body="<p>child</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    urls = sorted(p.url for p in result.pages)
    assert urls == ["https://site.test/a/", "https://site.test/a/b"]
    assert result.skipped == []


async def test_crawl_respects_robots():
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get("https://site.test/robots.txt", status=200, body="User-agent: *\nDisallow: /a/secret")
        m.get(seed, body='<a href="/a/secret">s</a><a href="/a/ok">o</a>', content_type="text/html")
        m.get("https://site.test/a/ok", body="<p>ok</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=True, delay=0, max_depth=2)
    urls = {p.url for p in result.pages}
    assert "https://site.test/a/secret" not in urls
    assert "https://site.test/a/ok" in urls
    assert [(s.url, s.stage) for s in result.skipped] == [("https://site.test/a/secret", "robots")]


async def test_crawl_extracts_pdf():
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get(seed, body='<a href="/a/doc.pdf">doc</a>', content_type="text/html")
        m.get(
            "https://site.test/a/doc.pdf",
            body=_make_pdf("Bylaw text"),
            content_type="application/pdf",
        )
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    pdf_pages = [p for p in result.pages if p.content_type == "pdf"]
    assert len(pdf_pages) == 1
    assert "Bylaw" in pdf_pages[0].text


async def test_crawl_respects_max_pages():
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get(seed, body='<a href="/a/b">b</a><a href="/a/c">c</a>', content_type="text/html")
        m.get("https://site.test/a/b", body="<p>b</p>", content_type="text/html")
        m.get("https://site.test/a/c", body="<p>c</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_pages=1, max_depth=2)
    assert len(result.pages) == 1
    assert result.unvisited == 2


async def test_crawl_rejects_excessive_limits():
    with pytest.raises(ds.DocumentLimitError, match="max_pages"):
        await ds.crawl(["https://site.test/a/"], max_pages=ds.MAX_CRAWL_PAGES + 1)
    with pytest.raises(ds.DocumentLimitError, match="max_depth"):
        await ds.crawl(["https://site.test/a/"], max_depth=ds.MAX_CRAWL_DEPTH + 1)


async def test_crawl_scope_follows_seed_redirect():
    seed = "https://site.test/old/topic/"
    moved = "https://site.test/new/topic/"
    child = "https://site.test/new/topic/child/"
    html = '<h1>Topic</h1><a href="/new/topic/child/">c</a><a href="/new/other/">o</a>'
    with aioresponses() as m:
        m.get(seed, status=301, headers={"Location": moved})
        m.get(moved, body=html, content_type="text/html")
        m.get(child, body="<p>child</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    assert [p.url for p in result.pages] == [moved, child]


async def test_crawl_dedups_pages_by_final_url():
    a, b, final = "https://site.test/a/", "https://site.test/b/", "https://site.test/c/"
    with aioresponses() as m:
        m.get(a, status=302, headers={"Location": final})
        m.get(b, status=302, headers={"Location": final})
        m.get(final, body="<p>same</p>", content_type="text/html", repeat=True)
        result = await ds.crawl([a, b], obey_robots=False, delay=0)
    assert [p.url for p in result.pages] == [final]


async def test_crawl_drops_child_redirected_out_of_scope():
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get(seed, body='<a href="/a/moved">m</a>', content_type="text/html")
        m.get("https://site.test/a/moved", status=302, headers={"Location": "https://site.test/z/"})
        m.get("https://site.test/z/", body="<p>unrelated</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    assert [p.url for p in result.pages] == [seed]
    assert [(s.url, s.stage) for s in result.skipped] == [
        ("https://site.test/a/moved", "redirect_scope")
    ]


async def test_crawl_skips_unparseable_pdf_and_keeps_other_pages():
    seed = "https://site.test/a/"
    with aioresponses() as m:
        m.get(seed, body='<h1>A</h1><a href="/a/bad.pdf">x</a>', content_type="text/html")
        m.get(
            "https://site.test/a/bad.pdf",
            body=b"%PDF-not really",
            content_type="application/pdf",
        )
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    assert [p.url for p in result.pages] == [seed]
    assert [(s.url, s.stage) for s in result.skipped] == [
        ("https://site.test/a/bad.pdf", "extract")
    ]


@pytest.mark.parametrize(
    "url,content_type,kind",
    [
        ("https://x.test/a", "text/html; charset=utf-8", "html"),
        ("https://x.test/a", "application/xhtml+xml", "html"),
        ("https://x.test/a", "text/plain", "html"),
        ("https://x.test/a", "text/markdown", "html"),
        ("https://x.test/a", "", "html"),
        ("https://x.test/a", "application/pdf", "pdf"),
        ("https://x.test/a.PDF", "application/octet-stream", "pdf"),
    ],
)
def test_document_kind_accepts_documents(url, content_type, kind):
    assert ds._document_kind(url, content_type) == kind


@pytest.mark.parametrize(
    "content_type",
    [
        "image/jpeg",
        "application/zip",
        "text/csv",
        "application/json",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ],
)
def test_document_kind_rejects_other_types(content_type):
    with pytest.raises(ds.DocumentTypeError, match="unsupported content type"):
        ds._document_kind("https://x.test/file", content_type)


async def test_crawl_skips_non_document_content_types():
    seed = "https://site.test/a/"
    html = '<h1>A</h1><a href="/a/data.xlsx">x</a><a href="/a/photo.jpg">p</a>'
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    with aioresponses() as m:
        m.get(seed, body=html, content_type="text/html")
        m.get("https://site.test/a/data.xlsx", body=b"\x00\x01" * 100, content_type=xlsx)
        m.get("https://site.test/a/photo.jpg", body=b"\x00\x01" * 100, content_type="image/jpeg")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    assert [p.url for p in result.pages] == [seed]
    assert len(result.skipped) == 2
    assert all(s.stage == "fetch" for s in result.skipped)


async def test_crawl_reports_coverage_for_101_page_pdf_http_errors_robots_and_ssrf(monkeypatch):
    def resolve_by_host(host, *args, **kwargs):
        ip = "127.0.0.1" if host == "internal.local" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(ds.socket, "getaddrinfo", resolve_by_host)
    seed_ok = "https://site.test/a/"
    seed_private = "http://internal.local/secret"
    html = (
        "<h1>Index</h1>"
        '<a href="/a/huge.pdf">pdf</a>'
        '<a href="/a/forbidden">403</a>'
        '<a href="/a/missing">404</a>'
        '<a href="/a/blocked">robots</a>'
    )
    huge_pdf = _make_pdf_pages([f"Page {i}" for i in range(101)])
    with aioresponses() as m:
        m.get(
            "https://site.test/robots.txt", status=200, body="User-agent: *\nDisallow: /a/blocked"
        )
        m.get(seed_ok, body=html, content_type="text/html")
        m.get("https://site.test/a/huge.pdf", body=huge_pdf, content_type="application/pdf")
        m.get("https://site.test/a/forbidden", status=403)
        m.get("https://site.test/a/missing", status=404)
        result = await ds.crawl(
            [seed_ok, seed_private], obey_robots=True, delay=0, max_pages=10, max_depth=2
        )

    summary = result.coverage_summary()
    assert summary["fetched"] == 1
    assert summary["skipped"] == 5
    assert summary["unvisited"] == 0
    assert summary["by_stage"] == {"fetch": 2, "limit": 1, "robots": 1, "ssrf": 1}
    by_url = {item["url"]: item for item in summary["skipped_urls"]}
    assert by_url[seed_private]["stage"] == "ssrf"
    assert by_url["https://site.test/a/blocked"]["stage"] == "robots"
    assert by_url["https://site.test/a/huge.pdf"]["stage"] == "limit"
    assert "100-page" in by_url["https://site.test/a/huge.pdf"]["reason"]
    assert by_url["https://site.test/a/forbidden"]["stage"] == "fetch"
    assert "403" in by_url["https://site.test/a/forbidden"]["reason"]
    assert by_url["https://site.test/a/missing"]["stage"] == "fetch"
    assert "404" in by_url["https://site.test/a/missing"]["reason"]


def test_canonicalize_strips_tracking_params_and_preserves_functional_ones():
    assert (
        ds.canonicalize("https://Example.Test/str/?WT.rd_id=123&utm_source=portal#top")
        == "https://example.test/str/"
    )
    assert (
        ds.canonicalize(
            "https://example.test/doc?page=2&utm_medium=email&fbclid=abc&gclid=xyz&lang=en"
        )
        == "https://example.test/doc?page=2&lang=en"
    )
    assert ds.canonicalize("https://example.test/doc?wt.mc_id=9") == "https://example.test/doc"


async def test_crawl_dedups_tracking_param_urls_and_yields_five_unique_bm25_slots():
    base = "https://site.test/short-term-rentals/"
    tracked = f"{base}?WT.rd_id=short-term-rentals"
    html = (
        "<h1>Short-Term Rentals</h1>"
        f'<a href="{tracked}">mirror</a>'
        "<h2>Registration Rules</h2>"
        "<p>Operators must hold a valid registration number to revoke or renew.</p>"
        "<h2>Grounds to Revoke</h2>"
        "<p>Revocation of registrations occurs for false statements or bylaw offences.</p>"
        "<h2>Hearing Process</h2>"
        "<p>Notice of intent to revoke a registration grants a tribunal hearing.</p>"
        "<h2>Reapplication Wait</h2>"
        "<p>After revocation of a registration, waiting periods apply before reapplying.</p>"
        "<h2>Enforcement Audits</h2>"
        "<p>Inspectors verify registration compliance and grounds to revoke listings.</p>"
    )
    with aioresponses() as m:
        # Register only once (repeat=False): a second fetch would fail the test.
        m.get(base, body=html, content_type="text/html")
        result = await ds.crawl([base, tracked], obey_robots=False, delay=0, max_depth=2)

    assert len(result.pages) == 1
    assert result.pages[0].url == base
    assert result.skipped == []
    hits = ds.rank_sections(result.pages, "revocation of registrations grounds to revoke", k=5)
    assert len(hits) == 5
    assert len({ds._text_hash(h.text) for h in hits}) == 5


async def test_crawl_dedups_duplicate_failing_seeds_into_single_skip():
    base = "https://site.test/docs/missing"
    tracked = f"{base}?WT.rd_id=dup&utm_source=portal"
    with aioresponses() as m:
        m.get(base, status=404)
        result = await ds.crawl([base, tracked], obey_robots=False, delay=0)
    assert result.pages == []
    assert len(result.skipped) == 1
    assert result.skipped[0].url == base
    assert result.skipped[0].stage == "fetch"


async def test_crawl_dedups_identical_content_across_distinct_urls():
    a = "https://site.test/docs/a"
    b = "https://site.test/docs/b"
    with aioresponses() as m:
        m.get(a, body="<h1>Rules</h1><p>Operators   must register.</p>", content_type="text/html")
        m.get(b, body="<h1>Rules</h1><p>Operators must\nregister.</p>", content_type="text/html")
        result = await ds.crawl([a, b], obey_robots=False, delay=0)
    assert [p.url for p in result.pages] == [a]
    assert result.skipped == []


def test_rank_sections_dedups_identical_passages_by_normalized_hash():
    dup_body = "Revocation of registrations applies when grounds to revoke are established."
    pages = [
        Page(
            "https://site.test/p1",
            "STR",
            (
                f"# Section 1\n{dup_body}\n"
                "# Section 2\nRevocation notice must be served in writing.\n"
                "# Section 3\nGrounds to revoke include repeated noise complaints.\n"
                "# Section 4\nRegistrations may be suspended pending revocation review.\n"
                "# Section 5\nAppeal of revocation is heard by the licensing tribunal.\n"
            ),
            "html",
        ),
        Page(
            "https://site.test/p2",
            "STR Mirror",
            (
                "# Mirror 1\n"
                "Revocation   of registrations\n"
                "applies when grounds to revoke are established.\n"
            ),
            "html",
        ),
    ]
    hits = ds.rank_sections(pages, "revocation registrations grounds revoke", k=5)
    assert len(hits) == 5
    assert len({ds._text_hash(h.text) for h in hits}) == 5


def test_discover_doc_urls_finds_bare_urls_and_strips_punctuation():
    pkg = {"notes": "Details at https://x.test/a/info. See also (https://x.test/b)."}
    assert ds.discover_doc_urls(pkg) == ["https://x.test/a/info", "https://x.test/b"]


def _counting_crawl(calls, pages, skipped=None):
    async def fake(seed_urls, max_pages=10, max_depth=2, session=None):
        calls.append(max_pages)
        await asyncio.sleep(0.01)
        return ds.CrawlResult(pages=pages[:max_pages], skipped=list(skipped or []))

    return fake


async def test_gather_reuses_a_larger_cached_crawl(monkeypatch):
    calls = []
    pages = [Page(f"https://site.test/{i}", str(i), "t", "html") for i in range(10)]
    skipped = [ds.SkippedUrl("https://site.test/bad", "fetch", "HTTP 404")]
    monkeypatch.setattr(ds, "crawl", _counting_crawl(calls, pages, skipped=skipped))
    await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=10)
    smaller = await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=5)
    assert calls == [10]
    assert len(smaller.pages) == 5
    assert smaller.skipped == skipped
    assert smaller.unvisited == 5


async def test_gather_validates_bounds_even_when_cache_is_warm(monkeypatch):
    calls = []
    pages = [Page("https://site.test/a/0", "0", "t", "html")]
    monkeypatch.setattr(ds, "crawl", _counting_crawl(calls, pages))
    await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=5)

    for bad_pages in (0, -1, ds.MAX_CRAWL_PAGES + 1):
        with pytest.raises(ds.DocumentLimitError):
            await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=bad_pages)
    for bad_depth in (-1, ds.MAX_CRAWL_DEPTH + 1):
        with pytest.raises(ds.DocumentLimitError):
            await ds.gather_dataset_pages(["https://site.test/a/"], max_depth=bad_depth)


async def test_gather_runs_one_crawl_for_concurrent_requests(monkeypatch):
    calls = []
    monkeypatch.setattr(ds, "crawl", _counting_crawl(calls, []))
    await asyncio.gather(*(ds.gather_dataset_pages(["https://site.test/a/"]) for _ in range(3)))
    assert len(calls) == 1


async def test_gather_evicts_beyond_max_entries(monkeypatch):
    monkeypatch.setattr(ds, "MAX_CACHE_ENTRIES", 2)
    monkeypatch.setattr(ds, "crawl", _counting_crawl([], []))
    for name in ("a", "b", "c"):
        await ds.gather_dataset_pages([f"https://site.test/{name}/"])
    assert len(ds._CACHE) == 2
