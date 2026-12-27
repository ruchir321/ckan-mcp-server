"""Offline tests for document_scraper (crawler / extraction / ranking)."""

import asyncio
import io
import socket

import pytest
from aioresponses import aioresponses
from pypdf import PdfReader, PdfWriter
from pypdf.errors import EmptyFileError, FileNotDecryptedError, PdfStreamError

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


def test_discover_doc_urls_pdf_resource_edge_cases():
    pkg = {
        "resources": [
            # Accepted: .pdf with query string, percent-encoded filename, colon/bracket punctuation,
            # plural doc keywords, dotted/MIME formats, mimetype-only download URL, versioned URL.
            {
                "name": "Trips",
                "format": "",
                "url": "https://x.test/files/Data%20Dictionary.pdf?download=1&v=2",
            },
            {
                "name": "Bylaw",
                "format": "PDF",
                "url": "https://x.test/files/Bylaw%20950.pdf",
            },
            {
                "name": "Methodology: 2024 Survey",
                "format": ".PDF",
                "url": "https://x.test/download/42",
            },
            {
                "name": "Traffic Regulations",
                "format": "application/pdf",
                "url": "https://x.test/download/43",
            },
            {
                "name": "[README] Sensor Notes",
                "format": "",
                "mimetype": "application/pdf; charset=binary",
                "url": "https://x.test/download/44",
            },
            {
                "name": "Feed Specifications",
                "format": "PDF",
                "url": "https://x.test/files/feed_v1.2",
            },
            # Rejected: non-PDF extension/format/MIME conflicts, non-doc PDFs, substrings, bad URLs.
            {
                "name": "Readme Archive",
                "format": "PDF",
                "url": "https://x.test/files/readme_bundle.zip",
            },
            {
                "name": "Readme Table",
                "format": "PDF",
                "mimetype": "text/csv",
                "url": "https://x.test/download/45",
            },
            {
                "name": "Readme Export",
                "format": "CSV",
                "url": "https://x.test/files/readme.pdf",
            },
            {
                "name": "Undocumented Scans",
                "format": "PDF",
                "url": "https://x.test/scans/undocumented.pdf",
            },
            {
                "name": "Annual Financial Report 2024",
                "format": "PDF",
                "url": "https://x.test/reports/financial_2024.pdf",
            },
            {
                "name": "Broken Readme",
                "format": "PDF",
                "url": "https://[::bad/readme.pdf",
            },
            {
                "name": "Bad Types",
                "format": 123,
                "url": 456,
            },
        ]
    }
    assert ds.discover_doc_urls(pkg) == [
        "https://x.test/files/Data%20Dictionary.pdf?download=1&v=2",
        "https://x.test/files/Bylaw%20950.pdf",
        "https://x.test/download/42",
        "https://x.test/download/43",
        "https://x.test/download/44",
        "https://x.test/files/feed_v1.2",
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


def test_stem_token_handles_ication_guards_case_and_canadian_spelling():
    # -fication / -pplication still map to -y verbs.
    assert ds._stem_token("notification") == ds._stem_token("notify")
    assert ds._stem_token("certification") == ds._stem_token("certify")
    assert ds._stem_token("specification") == ds._stem_token("specify")
    assert ds._stem_token("verification") == ds._stem_token("verify")
    assert ds._stem_token("modification") == ds._stem_token("modify")
    assert ds._stem_token("application") == ds._stem_token("apply")

    # -icate verbs must align with -ication nouns rather than corrupting to -y.
    assert ds._stem_token("communication") == ds._stem_token("communicate")
    assert ds._stem_token("indication") == ds._stem_token("indicate")
    assert ds._stem_token("authentication") == ds._stem_token("authenticate")
    assert ds._stem_token("adjudication") == ds._stem_token("adjudicate")
    assert ds._stem_token("publication") == ds._stem_token("public")

    # Short / suffix-only tokens must not collapse to empty or single-letter stems.
    assert ds._stem_token("ication") != "y"
    assert ds._stem_token("istration") != "ist"
    assert ds._stem_token("") == ""
    assert ds._stem_token("a") == "a"
    assert ds._stem_token("950") == "950"

    # Case-insensitive stemming and Canadian/hyphenated spelling alignment.
    assert ds._stem_token("Revocation") == ds._stem_token("revoke")
    assert ds._stem_token("kilometres") == ds._stem_token("kilometers")
    assert ds._tokenize("non-compliance") == ds._tokenize("noncompliance")


def test_tokenize_normalizes_unicode_ligatures_hyphens_and_codes():
    # NFD decomposed accents and NFC composed accents produce identical tokens.
    assert ds._tokenize("cafe\u0301") == ds._tokenize("café")
    assert ds._tokenize("re\u0301sume\u0301") == ds._tokenize("résumé")
    assert len(ds._tokenize("re\u0301sume\u0301")) == 1

    # PDF compatibility ligatures normalize to ASCII letters.
    assert ds._tokenize("of\ufb01cial \ufb01ne \ufb02oor") == ds._tokenize("official fine floor")

    # Unicode hyphens normalize to ASCII hyphen so codes and compounds match.
    assert ds._tokenize("950\u201116") == ds._tokenize("950-16")
    assert ds._tokenize("by\u2011law") == ds._tokenize("bylaw")

    # Alphanumeric hyphenated codes keep both the full code and its parts.
    assert "950-16a" in ds._tokenize("950-16A")
    assert "m5v-2t6" in ds._tokenize("M5V-2T6")
    assert "f-16a" in ds._tokenize("F-16A")
    assert "str-0000-xxxxxx" in ds._tokenize("STR-0000-XXXXXX")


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


def test_synonym_expansion_prevents_self_matches_duplicates_and_score_inflation():
    # No self-matches or stopwords inside the synonym index.
    for stem, syns in ds._SYNONYM_INDEX.items():
        assert stem not in syns
        assert not (set(syns) & ds._STOPWORDS)

    # Deduplicated direct terms, no synonym duplicating a direct term, and single
    # assignment for synonyms shared across query terms (e.g. "remit").
    direct, syn_groups = ds._expand_query("cancel cancel revoke")
    assert direct == ("cancel", "revok")
    flat_syns = [s for g in syn_groups for s in g]
    assert "cancel" not in flat_syns and "revok" not in flat_syns
    assert len(flat_syns) == len(set(flat_syns))

    _, tax_owe_groups = ds._expand_query("tax owe")
    tax_owe_flat = [s for g in tax_owe_groups for s in g]
    assert tax_owe_flat.count("remit") == 1

    # Multiple synonyms of one query term must not inflate past an exact match.
    pages = [
        Page(
            "u",
            "Rules",
            (
                "# Exact Rule\nThis section explains the municipal rule.\n"
                "# Synonym Soup\n"
                "Bylaw regulation requirement standard provision ordinance apply here.\n"
                "# Filler 1\nParking permits and transit passes.\n"
                "# Filler 2\nWater billing and sewer lines.\n"
                "# Filler 3\nLibrary cards and community centers.\n"
            ),
            "html",
        )
    ]
    hits = ds.rank_sections(pages, "rule", k=5)
    assert [h.heading for h in hits[:2]] == ["Exact Rule", "Synonym Soup"]

    # Tiny-corpus overlap fallback also preserves exact-match priority over synonym soup.
    tiny = [
        Page(
            "u",
            "Rules",
            (
                "# Exact Rule\nMunicipal rule applies.\n"
                "# Synonym Soup\n"
                "Bylaw bylaw regulation requirement standard provision ordinance apply.\n"
            ),
            "html",
        )
    ]
    tiny_hits = ds.rank_sections(tiny, "rule", k=2)
    assert [h.heading for h in tiny_hits] == ["Exact Rule", "Synonym Soup"]

    # Unrelated natural-language query with stopwords does not return false positives.
    assert ds.rank_sections(pages, "how do I bake a chocolate cake in the oven", k=5) == []

    # All-stopword query (e.g. month "May") falls back to direct token matching.
    may_page = [Page("u", "Census", "# Reference\nAdministered in May.", "html")]
    assert len(ds.rank_sections(may_page, "May", k=3)) == 1


def test_bm25_scores_never_uses_negative_idf_floor_on_shared_vocabulary_corpus():
    # Common terms a..e appear in >50% of docs; negative IDF floor previously made
    # doc 0 (matching all 6 query terms) score negative and drop behind doc 1.
    corpus = [
        ["a", "b", "c", "d", "e", "y"],
        ["y"],
        ["a", "b", "c", "d", "e", "z"],
        ["a", "b", "c", "d", "e", "w"],
        ["a", "b", "c", "d", "e", "v"],
    ]
    scores = ds._bm25_scores(corpus, ["a", "b", "c", "d", "e", "y"])
    assert all(s >= 0.0 for s in scores)
    assert scores[0] > 0.0
    assert scores[1] > 0.0
    assert ds._bm25_scores([], ["a"]) == []
    assert ds._bm25_scores([[]], ["a"]) == [0.0]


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


def test_split_sections_pdf_heading_edge_cases():
    pdf_text = "\n".join(
        [
            "SECTION 12A - Exemptions",
            "Division civil Services handles municipal intake.",
            "DIVISION CIVIL SERVICES",
            "SECTION ID NUMBER",
            "Part ii - Lowercase Roman",
            "ARTICLE iv",
            "1.1 Purpose ................... iv",
            "CHAPTER 12 ................... iii",
            "SECTION 12 ................... 12-4",
            "SECTION 12 ................... A-4",
            "§ 950-16. Bicycle lanes \u2026\u2026\u2026 14",
            "950-16 July 30, 2026.",
            "§ 12-4 July 30, 2026",
            "950-16 Page 12 of 40",
            "2020-21 Annual Budget",
            "2024-25 Fiscal Report",
            "1-2 Days Processing Time",
            "3.5 Million Trips",
            "99.9 Percent Uptime",
            "12.5 Kilometres of Track",
            "# 104 Main Street",
            "Exemptions apply to emergency maintenance vehicles.",
            "1.1. Percent of Revenue",
            "Municipal fees account for a small share of operating revenue.",
            "2.3.1 Data Methodology",
            "Counts are aggregated into fifteen-minute intervals.",
        ]
    )
    page = Page("https://site.test/doc.pdf", "doc.pdf", pdf_text, "pdf")
    secs = ds.split_sections(page)
    assert [s.heading for s in secs] == [
        "SECTION 12A - Exemptions",
        "1.1. Percent of Revenue",
        "2.3.1 Data Methodology",
    ]
    assert "# 104 Main Street" in secs[0].text
    assert "Division civil Services" in secs[0].text


async def test_pdf_extraction_and_crawl_handle_corrupt_empty_scanned_and_encrypted_pdfs(
    monkeypatch,
):
    # Empty and truncated/corrupted PDFs fail cleanly.
    with pytest.raises(EmptyFileError):
        ds.pdf_to_text(b"")
    with pytest.raises(PdfStreamError):
        ds.pdf_to_text(b"%PDF-1.4\n1 0 obj<<>>")

    # Zero-page and blank (scanned/image-only) valid PDFs yield empty text and no sections.
    zero_buf = io.BytesIO()
    PdfWriter().write(zero_buf)
    zero_pdf = zero_buf.getvalue()
    assert ds.pdf_to_text(zero_pdf) == ""

    blank_writer = PdfWriter()
    blank_writer.add_blank_page(width=200, height=200)
    blank_buf = io.BytesIO()
    blank_writer.write(blank_buf)
    blank_pdf = blank_buf.getvalue()
    assert ds.pdf_to_text(blank_pdf) == ""
    assert ds.split_sections(Page("https://site.test/scan.pdf", "scan.pdf", "", "pdf")) == []

    # User-password-encrypted PDF raises FileNotDecryptedError; owner-only restriction decrypts.
    user_enc_writer = PdfWriter()
    user_enc_writer.append(PdfReader(io.BytesIO(_make_pdf("Secret Bylaw"))))
    user_enc_writer.encrypt(user_password="secret", owner_password="owner", algorithm="AES-256")
    user_enc_buf = io.BytesIO()
    user_enc_writer.write(user_enc_buf)
    user_enc_pdf = user_enc_buf.getvalue()
    with pytest.raises(FileNotDecryptedError):
        ds.pdf_to_text(user_enc_pdf)

    owner_enc_writer = PdfWriter()
    owner_enc_writer.append(PdfReader(io.BytesIO(_make_pdf("CHAPTER 12\nPublic bylaw rules."))))
    owner_enc_writer.encrypt(user_password="", owner_password="owner", algorithm="AES-256")
    owner_enc_buf = io.BytesIO()
    owner_enc_writer.write(owner_enc_buf)
    owner_enc_pdf = owner_enc_buf.getvalue()
    owner_text = ds.pdf_to_text(owner_enc_pdf)
    assert "CHAPTER 12" in owner_text

    # Crawl surfaces empty, corrupt, scanned/image-only, and password-protected PDFs in coverage.
    urls = {
        "empty": "https://site.test/a/empty.pdf",
        "corrupt": "https://site.test/a/corrupt.pdf",
        "scanned": "https://site.test/a/scanned.pdf",
        "locked": "https://site.test/a/locked.pdf",
        "owner_only": "https://site.test/a/owner_only.pdf",
    }
    with aioresponses() as m:
        m.get(urls["empty"], body=b"", content_type="application/pdf")
        m.get(urls["corrupt"], body=b"%PDF-1.4\n1 0 obj<<>>", content_type="application/pdf")
        m.get(urls["scanned"], body=blank_pdf, content_type="application/pdf")
        m.get(urls["locked"], body=user_enc_pdf, content_type="application/pdf")
        m.get(urls["owner_only"], body=owner_enc_pdf, content_type="application/pdf")
        result = await ds.crawl(list(urls.values()), obey_robots=False, delay=0)

    assert [p.url for p in result.pages] == [urls["owner_only"]]
    by_url = {s.url: s for s in result.skipped}
    assert set(by_url) == {urls["empty"], urls["corrupt"], urls["scanned"], urls["locked"]}
    assert all(s.stage == "extract" for s in by_url.values())
    assert "no extractable text" in by_url[urls["scanned"]].reason

    # If every page's extract_text() raises, pdf_to_text propagates the failure instead of "".
    class _BrokenPage:
        def extract_text(self):
            raise RuntimeError("corrupt content stream")

    class _BrokenReader:
        pages = [_BrokenPage(), _BrokenPage()]

        def __init__(self, _stream):
            pass

    monkeypatch.setattr(ds, "PdfReader", _BrokenReader)
    with pytest.raises(RuntimeError, match="corrupt content stream"):
        ds.pdf_to_text(b"%PDF-1.4 fake")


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
        # Multi-byte Unicode CJK and astral emoji runs without spaces
        "中" * 2500,
        "😀" * 2500,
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


def test_canonicalize_normalizes_ports_root_path_and_preserves_query_encoding():
    # Default ports, empty port, IPv6 host, scheme case, and root empty path.
    assert ds.canonicalize("HTTPS://Example.Test:443/Path/Doc") == "https://example.test/Path/Doc"
    assert ds.canonicalize("HTTP://Example.Test:80/Path/Doc") == "http://example.test/Path/Doc"
    assert ds.canonicalize("https://example.test:/Path/Doc") == "https://example.test/Path/Doc"
    assert ds.canonicalize("https://[2001:DB8::1]:443/doc") == "https://[2001:db8::1]/doc"
    assert ds.canonicalize("https://[2001:DB8::1]:8443/doc") == "https://[2001:db8::1]:8443/doc"
    assert ds.canonicalize("https://example.test:80/doc") == "https://example.test:80/doc"
    assert ds.canonicalize("http://example.test:443/doc") == "http://example.test:443/doc"
    assert ds.canonicalize("https://example.test:0/doc") == "https://example.test:0/doc"
    assert ds.canonicalize("https://example.test") == "https://example.test/"
    assert ds.canonicalize("https://example.test?utm_source=1#top") == "https://example.test/"
    # Non-root trailing slashes remain distinct.
    assert ds.canonicalize("https://example.test/docs") == "https://example.test/docs"
    assert ds.canonicalize("https://example.test/docs/") == "https://example.test/docs/"

    # Preserve bare flags, percent-encoding, signed values, duplicates, and malformed escapes.
    assert (
        ds.canonicalize("https://example.test/doc?download&utm_source=1")
        == "https://example.test/doc?download"
    )
    assert (
        ds.canonicalize("https://example.test/doc?name=hello%20world&sig=a%2fb%2b1%3d&utm_medium=x")
        == "https://example.test/doc?name=hello%20world&sig=a%2fb%2b1%3d"
    )
    assert (
        ds.canonicalize("https://example.test/doc?a=%ZZ&b=1=2&&tag=1&tag=2&empty=&")
        == "https://example.test/doc?a=%ZZ&b=1=2&tag=1&tag=2&empty="
    )

    # Strips percent-encoded and common ad/analytics tracking params, keeping functional lookalikes.
    assert (
        ds.canonicalize(
            "https://example.test/doc?utm%5Fsource=1&msclkid=2&mc_cid=3&mc_eid=4"
            "&dclid=5&gbraid=6&wbraid=7&_ga=8&_gl=9&wt=5&wt_kg=10&utm=17&ref=main&source=portal"
        )
        == "https://example.test/doc?wt=5&wt_kg=10&utm=17&ref=main&source=portal"
    )

    # Malformed URLs never crash canonicalize().
    assert ds.canonicalize("https://[::bad/doc") == "https://[::bad/doc"
    assert ds.canonicalize("https://Example.Test:badport/doc") == "https://example.test:badport/doc"


async def test_crawl_handles_malformed_seed_default_port_and_root_slash_dedup():
    with aioresponses() as m:
        m.get(
            "https://site.test/",
            body='<h1>Root</h1><a href="/">self</a><a href="https://site.test:443/sub">sub</a>',
            content_type="text/html",
        )
        m.get("https://site.test/sub", body="<p>Subpage body</p>", content_type="text/html")
        result = await ds.crawl(
            [
                "https://site.test",
                "https://site.test:443/?msclkid=abc",
                "https://[::bad/doc",
            ],
            obey_robots=False,
            delay=0,
            max_depth=2,
        )

    assert [p.url for p in result.pages] == ["https://site.test/", "https://site.test/sub"]
    assert [(s.url, s.stage) for s in result.skipped] == [("https://[::bad/doc", "ssrf")]
    assert result.unvisited == 0


async def test_crawl_skips_queued_seed_already_fetched_via_redirect_and_tracks_unvisited():
    seed_a = "https://site.test/docs/old"
    seed_b = "https://site.test/docs/new"
    with aioresponses() as m:
        m.get(seed_a, status=302, headers={"Location": seed_b})
        # repeat=False: a second fetch of seed_b from the queue would fail the test.
        m.get(seed_b, body="<h1>Moved</h1><p>Content</p>", content_type="text/html")
        result = await ds.crawl([seed_a, seed_b], obey_robots=False, delay=0, max_pages=1)

    assert [p.url for p in result.pages] == [seed_b]
    assert result.skipped == []
    assert result.unvisited == 0


async def test_crawl_dedups_case_variant_preserves_empty_pages_and_accounts_max_pages():
    a = "https://site.test/docs/a"
    b = "https://site.test/docs/b"
    c = "https://site.test/docs/c"
    missing = "https://site.test/docs/missing"
    empty1 = "https://site.test/docs/empty1"
    empty2 = "https://site.test/docs/empty2"
    with aioresponses() as m:
        m.get(a, body="<h1>RULES</h1><p>Operators must register.</p>", content_type="text/html")
        m.get(b, body="<h1>Rules</h1><p>operators   MUST\nregister.</p>", content_type="text/html")
        m.get(missing, status=500)
        m.get(c, body="<h1>Fees</h1><p>Annual fee is $50.</p>", content_type="text/html")
        result = await ds.crawl([a, b, missing, c], obey_robots=False, delay=0, max_pages=2)

    assert [p.url for p in result.pages] == [a, c]
    assert [(s.url, s.stage) for s in result.skipped] == [(missing, "fetch")]
    assert result.unvisited == 0
    assert result.coverage_summary()["fetched"] == 2

    # Separate whitespace-only pages are not collapsed against each other as duplicate prose.
    with aioresponses() as m:
        m.get(empty1, body="<nav>only nav</nav>", content_type="text/html")
        m.get(empty2, body="<footer>only footer</footer>", content_type="text/html")
        empty_res = await ds.crawl([empty1, empty2], obey_robots=False, delay=0)
    assert [p.url for p in empty_res.pages] == [empty1, empty2]


def test_rank_sections_preserves_distinct_heading_with_shared_body_and_dedups_case_variants():
    pages = [
        Page(
            "https://site.test/bylaw",
            "Bylaw",
            (
                "# Section 1. General Rules\nSee Schedule A.\n"
                "# Section 2. Bicycle Lanes\nSee Schedule A.\n"
                "# Section 3. Noise\nQuiet hours start at 11 pm.\n"
                "# Section 4. Noise Mirror\nQUIET HOURS   START AT 11 PM.\n"
            ),
            "html",
        )
    ]
    bike_hits = ds.rank_sections(pages, "bicycle lanes", k=3)
    assert [h.heading for h in bike_hits] == ["Section 2. Bicycle Lanes"]

    noise_hits = ds.rank_sections(pages, "quiet hours", k=3)
    assert len(noise_hits) == 1


async def test_gather_cache_key_dedups_default_port_root_slash_and_tracking_seeds(monkeypatch):
    calls = []
    pages = [Page("https://site.test/", "Home", "content", "html")]
    monkeypatch.setattr(ds, "crawl", _counting_crawl(calls, pages))
    await ds.gather_dataset_pages(["https://site.test:443", "https://site.test/?msclkid=1"])
    await ds.gather_dataset_pages(["https://site.test/"])
    assert calls == [10]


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


async def test_crawl_redirect_missing_location_reports_fetch_once():
    url = "https://site.test/a/noloc"
    with aioresponses() as m:
        m.get(url, status=302)
        result = await ds.crawl([url], obey_robots=False, delay=0)
    assert result.pages == []
    assert len(result.skipped) == 1
    assert result.skipped[0].url == url
    assert result.skipped[0].stage == "fetch"
    assert "302" in result.skipped[0].reason
    assert "Location" in result.skipped[0].reason


async def test_crawl_redirect_limit_reports_limit_stage():
    with aioresponses() as m:
        for i in range(ds.MAX_REDIRECTS + 1):
            m.get(
                f"https://site.test/a/r{i}",
                status=302,
                headers={"Location": f"https://site.test/a/r{i + 1}"},
            )
        result = await ds.crawl(["https://site.test/a/r0"], obey_robots=False, delay=0)
    assert result.pages == []
    assert len(result.skipped) == 1
    assert result.skipped[0].url == "https://site.test/a/r0"
    assert result.skipped[0].stage == "limit"
    assert "redirect limit" in result.skipped[0].reason


async def test_crawl_redirect_to_queued_url_skips_refetch_and_unvisited_overcount():
    old_url = "https://site.test/a/old"
    new_url = "https://site.test/a/new"
    # Stopping at max_pages=1 after old -> new must not count queued new_url as unvisited.
    with aioresponses() as m:
        m.get(old_url, status=301, headers={"Location": new_url})
        m.get(new_url, body="<h1>New</h1><p>content</p>", content_type="text/html")
        stopped = await ds.crawl([old_url, new_url], obey_robots=False, delay=0, max_pages=1)
    assert [p.url for p in stopped.pages] == [new_url]
    assert stopped.skipped == []
    assert stopped.unvisited == 0

    # Continuing past page 1 must not re-fetch new_url (only one GET mock is registered).
    with aioresponses() as m:
        m.get(old_url, status=301, headers={"Location": new_url})
        m.get(new_url, body="<h1>New</h1><p>content</p>", content_type="text/html")
        full = await ds.crawl([old_url, new_url], obey_robots=False, delay=0, max_pages=5)
    assert [p.url for p in full.pages] == [new_url]
    assert full.skipped == []
    assert full.unvisited == 0


async def test_crawl_robots_disallowed_seed_redirect_does_not_expand_scope_or_duplicate_skips():
    seed_a = "https://site.test/old/start"
    disallowed = "https://other.test/private/index"
    seed_b = "https://site.test/old/other"
    other_child = "https://other.test/private/allowed"
    with aioresponses() as m:
        m.get("https://site.test/robots.txt", status=404)
        m.get(
            "https://other.test/robots.txt",
            status=200,
            body="User-agent: *\nDisallow: /private/index",
        )
        m.get(seed_a, status=301, headers={"Location": disallowed})
        m.get(disallowed, body="<p>blocked</p>", content_type="text/html")
        m.get(
            seed_b,
            body=f'<h1>Other</h1><a href="{other_child}">c</a>',
            content_type="text/html",
        )
        m.get(other_child, body="<p>should stay out of scope</p>", content_type="text/html")
        result = await ds.crawl(
            [seed_a, seed_b], obey_robots=True, delay=0, max_pages=10, max_depth=2
        )
    assert [p.url for p in result.pages] == [seed_b]
    assert [(s.url, s.stage) for s in result.skipped] == [(disallowed, "robots")]
    assert result.unvisited == 0

    # If the disallowed redirect target is also queued, it is recorded once and not unvisited.
    with aioresponses() as m:
        m.get("https://site.test/robots.txt", status=404)
        m.get(
            "https://other.test/robots.txt",
            status=200,
            body="User-agent: *\nDisallow: /private/index",
        )
        m.get(seed_a, status=301, headers={"Location": disallowed})
        m.get(disallowed, body="<p>blocked</p>", content_type="text/html")
        m.get(seed_b, body="<h1>Ok</h1>", content_type="text/html")
        deduped = await ds.crawl(
            [seed_a, seed_b, disallowed], obey_robots=True, delay=0, max_pages=1, max_depth=0
        )
    assert [p.url for p in deduped.pages] == [seed_b]
    assert [(s.url, s.stage) for s in deduped.skipped] == [(disallowed, "robots")]
    assert deduped.unvisited == 0


async def test_crawl_ignores_malformed_href_without_aborting():
    seed = "https://site.test/a/"
    child = "https://site.test/a/good"
    html = '<h1>Index</h1><a href="http://[invalid">broken</a><a href="/a/good">good</a>'
    with aioresponses() as m:
        m.get(seed, body=html, content_type="text/html")
        m.get(child, body="<p>ok</p>", content_type="text/html")
        result = await ds.crawl([seed], obey_robots=False, delay=0, max_depth=2)
    assert [p.url for p in result.pages] == [seed, child]
    assert result.skipped == []


async def test_crawl_and_gather_reject_bool_and_float_bounds(monkeypatch):
    pages = [Page("https://site.test/a/0", "0", "t", "html")]
    monkeypatch.setattr(ds, "crawl", _counting_crawl([], pages))
    await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=5)

    for bad_pages in (True, False, 2.5):
        with pytest.raises(ds.DocumentLimitError, match="max_pages"):
            await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=bad_pages)
    for bad_depth in (True, False, 1.5):
        with pytest.raises(ds.DocumentLimitError, match="max_depth"):
            await ds.gather_dataset_pages(["https://site.test/a/"], max_depth=bad_depth)

    monkeypatch.undo()
    for bad_pages in (True, False, 2.5):
        with pytest.raises(ds.DocumentLimitError, match="max_pages"):
            await ds.crawl(["https://site.test/a/"], max_pages=bad_pages)
    for bad_depth in (True, False, 1.5):
        with pytest.raises(ds.DocumentLimitError, match="max_depth"):
            await ds.crawl(["https://site.test/a/"], max_depth=bad_depth)


async def test_gather_cache_miss_returns_defensive_copy(monkeypatch):
    pages = [Page("https://site.test/a/0", "0", "t", "html")]
    skipped = [ds.SkippedUrl("https://site.test/a/404", "fetch", "HTTP 404")]
    monkeypatch.setattr(ds, "crawl", _counting_crawl([], pages, skipped=skipped))
    first = await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=5)
    first.pages.clear()
    first.skipped.clear()
    second = await ds.gather_dataset_pages(["https://site.test/a/"], max_pages=5)
    assert len(second.pages) == 1
    assert second.skipped == skipped


def test_in_any_scope_accepts_root_url_without_trailing_slash():
    prefixes = [ds._scope_prefix("https://site.test")]
    assert ds._in_any_scope("https://site.test", prefixes)
    assert ds._in_any_scope("https://site.test?page=2", prefixes)
    assert not ds._in_any_scope("https://site.test", [("site.test", "/sub/")])


async def test_crawl_max_depth_zero_and_download_limit_coverage(monkeypatch):
    monkeypatch.setattr(ds, "MAX_DOWNLOAD_BYTES", 50)
    seed_a = "https://site.test/a/"
    seed_b = "https://site.test/b/"
    seed_big = "https://site.test/big/"
    with aioresponses() as m:
        m.get(seed_a, body='<a href="/a/child">c</a>', content_type="text/html")
        m.get(seed_big, body="x" * 100, content_type="text/html")
        m.get(seed_b, body="<p>b</p>", content_type="text/html")
        result = await ds.crawl(
            [seed_a, seed_big, seed_b], obey_robots=False, delay=0, max_pages=1, max_depth=0
        )
    assert [p.url for p in result.pages] == [seed_a]
    assert result.unvisited == 2

    with aioresponses() as m:
        m.get(seed_big, body="x" * 100, content_type="text/html")
        big_res = await ds.crawl([seed_big], obey_robots=False, delay=0, max_depth=0)
    assert big_res.pages == []
    assert [(s.url, s.stage) for s in big_res.skipped] == [(seed_big, "limit")]


def test_short_reason_truncates_and_falls_back_to_exception_type():
    assert ds._short_reason(TimeoutError()) == "TimeoutError"
    long_reason = ds._short_reason("x " * 150)
    assert len(long_reason) == ds.MAX_SKIP_REASON_CHARS
    assert long_reason.endswith("...")
