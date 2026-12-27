"""Offline tests for ckan_read_web_document (HTTP mocked with aioresponses)."""

from aioresponses import aioresponses

from ckan_mcp_server import server

SAMPLE_HTML = """
<html>
  <head><title>Doc</title><style>.x{}</style></head>
  <body>
    <nav>menu noise</nav>
    <h1>Apartment Building Standards</h1>
    <p>Tenants must have heat.</p>
    <script>console.log('noise')</script>
    <footer>footer noise</footer>
  </body>
</html>
"""

URL = "https://example.test/doc"


async def test_converts_html_to_markdown_and_strips_boilerplate():
    with aioresponses() as m:
        m.get(URL, status=200, body=SAMPLE_HTML, content_type="text/html")
        result = await server.ckan_read_web_document(url=URL)
    assert "# Apartment Building Standards" in result
    assert "Tenants must have heat." in result
    # nav/script/style/footer content should be removed.
    assert "menu noise" not in result
    assert "console.log" not in result
    assert "footer noise" not in result


async def test_truncates_to_max_chars():
    with aioresponses() as m:
        m.get(URL, status=200, body=SAMPLE_HTML, content_type="text/html")
        result = await server.ckan_read_web_document(url=URL, max_chars=10)
    assert result.endswith("...[Content truncated due to length]...")
    assert "total_chars" in result
    assert "ckan_search_dataset_docs" in result


async def test_truncates_large_document_within_max_document_chars():
    big_html = f"<html><body><h1>Bylaw</h1><p>{'a' * 50_000}</p></body></html>"
    with aioresponses() as m:
        m.get(URL, status=200, body=big_html, content_type="text/html")
        result = await server.ckan_read_web_document(url=URL)
    assert len(result) <= server.MAX_DOCUMENT_CHARS
    assert "total_chars" in result
    assert "ckan_search_dataset_docs" in result
    assert result.endswith("...[Content truncated due to length]...")


async def test_truncates_at_notice_length_boundary_without_cliff():
    big_html = f"<html><body><p>{'a' * 50_000}</p></body></html>"
    # Notice with returned=0 and total=50000 is 159 chars; every limit >= 159 must stay <= limit.
    for limit in (159, 160, 161, 162, 168, 169, 170):
        with aioresponses() as m:
            m.get(URL, status=200, body=big_html, content_type="text/html")
            result = await server.ckan_read_web_document(url=URL, max_chars=limit)
        assert len(result) <= limit, f"limit={limit} produced {len(result)} chars"
        assert "total_chars" in result
        assert result.endswith("...[Content truncated due to length]...")


async def test_failed_fetch_returns_error_string():
    with aioresponses() as m:
        m.get(URL, status=404)
        result = await server.ckan_read_web_document(url=URL)
    assert result.startswith("Failed to fetch or parse the document")
