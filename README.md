# CKAN MCP Server

[![CI](https://github.com/ruchir321/ckan-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/ruchir321/ckan-mcp-server/actions/workflows/ci.yml)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue)
![FastMCP 3.4+](https://img.shields.io/badge/FastMCP-3.4%2B-0b7285)
![201 offline tests](https://img.shields.io/badge/tests-201%20offline%20passing-2f9e44)
[![License: MPL-2.0](https://img.shields.io/badge/license-MPL--2.0-orange)](LICENSE)

Read-only Model Context Protocol (MCP) server for CKAN open-data portals, pairing a lean 8-tool core with a separate Toronto Open Data Agent Skill ([`skills/toronto-open-data/SKILL.md`](skills/toronto-open-data/SKILL.md)).
Awarded **Honorable Mention (Innovation)** at the Toronto Open Data Awards and demonstrated live to the City of Toronto Open Data Team.
Read the architecture and engineering case study at [ruchir321.github.io/projects/ckan-mcp-server](https://ruchir321.github.io/projects/ckan-mcp-server/).

```mermaid
flowchart LR
    Client["MCP Client + SKILL.md<br/>(Claude, Cursor, ChatGPT)"] --> Tools["8 Default Read-Only Tools<br/>(FastMCP 3.4+ / stdio or HTTP)"]
    Tools --> CKAN["CKAN Action API<br/>(package_search, package_show, datastore_search)"]
    Tools --> Crawler["SSRF-Safe Crawler + BM25 / Optional Local Hybrid<br/>(HTML/PDF extraction, coverage manifest, cited passages)"]
```

## 60-second quick start

Prerequisites: Python 3.13+ and [`uv`](https://docs.astral.sh/uv/).

1. Clone and install locked dependencies:

```bash
uv sync --extra dev --frozen
```

To opt into local dense retrieval and cross-encoder reranking (`[hybrid]` extra):

```bash
uv sync --extra dev --extra hybrid --frozen
```

2. Add the server to Claude Desktop, Cursor, or any MCP client JSON config (no CKAN API key is needed for public Toronto Open Data):

```json
{
  "mcpServers": {
    "ckan-mcp-server": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/absolute/path/to/ckan-mcp-server",
        "ckan-mcp-server"
      ],
      "env": {
        "CKAN_URL": "https://ckan0.cf.opendata.inter.prod-toronto.ca"
      }
    }
  }
}
```

3. Verify the offline test suite (201 offline tests passing, 1 opt-in `hybrid_models` eval skipped by default, zero network calls):

```bash
uv run --frozen pytest
```

Using ChatGPT Developer Mode with an OpenAI Secure MCP Tunnel or a Linux systemd user service? Follow [docs/chatgpt-tunnel.md](docs/chatgpt-tunnel.md).

## Worked 4-step example (RentSafeTO + bylaw grounding)

The trace below shows a real session against the City of Toronto CKAN portal (`https://ckan0.cf.opendata.inter.prod-toronto.ca`), moving from dataset discovery to exact DataStore filtering and a verbatim bylaw citation.

### 1. Discover the dataset

```text
ckan_package_search(q="apartment building evaluation", rows=3)
```

Returns trimmed package summaries (notes capped at 300 characters) including `apartment-building-evaluation` (*Apartment Building Evaluation*) and its authoritative `information_url` on `toronto.ca`.

### 2. Inspect schema and DataStore resource ID

```text
ckan_dataset_schema(id="apartment-building-evaluation")
```

Returns active DataStore resource `244f7a02-da5c-425b-b55f-fbdd133dd732` with exact field names and types (`SITE ADDRESS`, `PROPERTY TYPE`, `WARDNAME`, `CURRENT BUILDING EVAL SCORE`, `YEAR BUILT`, `YEAR EVALUATED`).

### 3. Query records with exact `filters` (and why `q` alone misses matches)

On this Toronto resource, running full-text search `q="PRIVATE Spadina-Fort York"` returns **0 matches**, because `q` queries the portal's full-text index across tokenized text. Using exact `filters` with schema column names and projecting selected `fields` returns all 52 matching records:

```text
ckan_datastore_search(
  resource_id="244f7a02-da5c-425b-b55f-fbdd133dd732",
  filters={"PROPERTY TYPE": "PRIVATE", "WARDNAME": "Spadina-Fort York"},
  fields=["_id", "SITE ADDRESS", "WARDNAME", "PROPERTY TYPE", "CURRENT BUILDING EVAL SCORE"],
  limit=3
)
```

Observed response excerpt (`total: 52`, 3 projected rows):

```json
{
  "total": 52,
  "records": [
    { "_id": 377, "SITE ADDRESS": "450 FRONT ST W", "WARDNAME": "Spadina-Fort York", "PROPERTY TYPE": "PRIVATE", "CURRENT BUILDING EVAL SCORE": "100" },
    { "_id": 264, "SITE ADDRESS": "1100 KING ST W", "WARDNAME": "Spadina-Fort York", "PROPERTY TYPE": "PRIVATE", "CURRENT BUILDING EVAL SCORE": "100" },
    { "_id": 2747, "SITE ADDRESS": "15 SOLIDARITY WAY", "WARDNAME": "Spadina-Fort York", "PROPERTY TYPE": "PRIVATE", "CURRENT BUILDING EVAL SCORE": "100" }
  ]
}
```

### 4. Ground bylaw and audit rules in cited source documents

```text
ckan_search_dataset_docs(
  dataset_id="apartment-building-evaluation",
  query="building audit 50 percent evaluation score",
  k=3
)
```

The crawler follows the dataset's `information_url` across in-scope public `toronto.ca` pages, indexes sections with the built-in pure-Python Okapi BM25 scorer, and returns verbatim citable passages such as:

> **Upcoming Building Audit Dates**
> "The City of Toronto will notify the building owner of any upcoming building audits. This information must be posted on the tenant notification board at least 30 days prior to the audit date."
> Source: `https://www.toronto.ca/community-people/housing-shelter/rental-housing-rights-information/housing-property-standards/apartment-building-standards/rentsafeto-for-building-owners/rentsafeto-building-owners-requirements/`

## Portal-agnostic core and Agent Skills

The MCP server is portal-agnostic: point `CKAN_URL` at any CKAN instance and all tools work out of the box. Portal-specific domain knowledge (which datasets matter, how to chain searches by ward or entity, and the grounding discipline for citing source documents) lives separately in an Agent Skill.

The reference Skill ships at [`skills/toronto-open-data/SKILL.md`](skills/toronto-open-data/SKILL.md) for the City of Toronto Open Data portal. Install it in your MCP client's skills directory or bundle it through ChatGPT Plugin Creator (see [docs/chatgpt-tunnel.md](docs/chatgpt-tunnel.md)). You can author similar Skills for other CKAN portals while reusing this server unchanged.

## Configuration

Set environment variables in the process environment (the server never auto-loads `.env` files):

- `CKAN_URL`: Base URL of the target CKAN portal (for example `https://ckan0.cf.opendata.inter.prod-toronto.ca` or `https://demo.ckan.org`).
- `CKAN_API_KEY`: (Optional) CKAN API key for reading protected datasets; unneeded for public Toronto Open Data.
- `CKAN_DOC_ALLOWED_HOSTS`: (Optional) Comma-separated allowlist of hostnames the document tools may fetch. By default, public `http(s)` hosts are allowed and private, loopback, and link-local IP ranges are blocked (SSRF protection).
- `CKAN_EXPOSE_ALL_TOOLS`: (Optional) Set to `1` to register the additional lower-frequency list and health endpoints alongside the 8 default tools.
- `CKAN_RETRIEVAL_MODE`: (Optional) Document search mode for `ckan_search_dataset_docs`: `lexical` (default, zero-ML BM25), `hybrid` (BM25 + local dense RRF using `BAAI/bge-small-en-v1.5`), or `hybrid-rerank` (adds local cross-encoder reranking of the top 15 RRF candidates using `cross-encoder/ms-marco-MiniLM-L6-v2`). Requires the `[hybrid]` extra. In `hybrid-rerank` mode, reranker-only failures fall back to `hybrid` RRF results; dense failures or missing `[hybrid]` packages fall back to `lexical`.
- `CKAN_DENSE_MODEL` / `CKAN_RERANK_MODEL` / `CKAN_MIN_DENSE_COSINE`: (Optional) Override the default local dense encoder, cross-encoder model identifier, or minimum dense cosine similarity threshold (default `0.60`, calibrated for `BAAI/bge-small-en-v1.5`; adjust if switching dense encoders, e.g., `0.25` for `lightonai/DenseOn`) used in `hybrid` and `hybrid-rerank` modes. Model specs accept `repo_id@revision` pinning (local filesystem paths are preserved unchanged). Set `HF_HUB_OFFLINE=1` (accepts `1`, `true`, `yes`, `on`) to load only locally cached models without Hugging Face Hub network calls.

Example:

```bash
export CKAN_URL="https://demo.ckan.org"
```

## Available tools

By default, the server registers **8 read-only tools** to keep per-turn tool schema context compact. Set `CKAN_EXPOSE_ALL_TOOLS=1` to enable the additional catalogue endpoints.

### Default tools

**Packages and schemas**

- `ckan_package_show`: Inspect one package (trimmed summary by default; pass `full=True` for raw CKAN metadata).
- `ckan_package_search`: Search packages (trimmed by default with `notes` shortened to 300 characters; pass `full=True` for raw CKAN output).
- `ckan_dataset_schema`: List dataset resources and DataStore column definitions (`id`, `type`, descriptions).

**Data analysis**

- `ckan_resource_preview`: Preview DataStore rows (column metadata reduced to `id` and `type`); returns resource metadata when DataStore is inactive (no CSV download fallback).
- `ckan_datastore_search`: Query DataStore records with text queries (`q`), exact column `filters`, `fields` projection, `sort`, and pagination (no arbitrary SQL). Returns 20 rows when `limit` is omitted.

DataStore `q` uses the portal's full-text index. A value visible in a preview can return zero text-search matches when the index does not cover that field or combination. Use `filters={"FIELD_NAME": "value"}` for exact matches (multiple fields combine with AND; a list matches any listed value in one field), match schema value types, and pass `limit=0` for a count without rows. Omit `q` when only exact filters are needed. Filtering preserves CKAN's returned rows and counts without aggregation or deduplication. See the [CKAN DataStore search reference](https://docs.ckan.org/en/2.11/maintaining/datastore.html#ckanext.datastore.logic.action.datastore_search).

**Grounded documentation**

Read authoritative documents linked from dataset metadata (`information_url`, URLs in `notes`, and documentation PDF resources such as READMEs, data dictionaries, methodologies, and bylaws) so answers to legal or bylaw questions quote verified sources:

- `ckan_fetch_dataset_docs`: Crawl linked HTML and PDF documents (in-scope subpages; `max_pages` defaults to `10` and accepts `1..25`) and return Markdown with source URLs plus a structured `coverage` manifest (`fetched`, `skipped`, `unvisited`, `by_stage`, `skipped_urls`, and optional `skipped_urls_truncated`). Serialized JSON output caps at 60,000 characters total including metadata and coverage (30,000 characters per page). Crawling canonicalizes URLs (stripping tracking parameters such as `utm_*`, `wt.*`, `fbclid`, and `gclid`, normalizing default ports and root paths), deduplicates pages by SHA-256 content hash, follows redirects with final-URL scoping, and skips non-document content types or unreadable files.
- `ckan_search_dataset_docs`: Rank and return up to `k` matching passages (default `5`, clamped `1..10`) with source URL, heading, and crawl `coverage` manifest. Serialized JSON output caps at 30,000 characters (echoed query capped at 1,000 characters), sections are chunked to a 1,200-character ceiling with generic PDF heading detection, and lexical BM25 applies NFKC normalization, morphological stemming, and capped weighted generic synonyms. Optional `hybrid` and `hybrid-rerank` modes fuse local dense embeddings via RRF and rerank the top 15 candidates (`hybrid-rerank` falls back to `hybrid` on reranker failure and `lexical` on dense failure).
- `ckan_read_web_document`: Fetch a single public URL (HTML or PDF) as clean Markdown (subject to the SSRF guard and optional `CKAN_DOC_ALLOWED_HOSTS`), with `max_chars` (default and max 30,000, clamped `1..30000`) and a truncation notice reporting `total_chars` and a `ckan_search_dataset_docs` hint when truncated.

### Additional tools (`CKAN_EXPOSE_ALL_TOOLS=1`)

- `ckan_package_list`: List all packages.
- `ckan_organization_list` / `ckan_organization_show`: List or show organizations.
- `ckan_group_list`: List all groups.
- `ckan_tag_list`: List all tags.
- `ckan_resource_show`: Show resource details.
- `ckan_site_read`: Site information.
- `ckan_status_show`: Status and version information.

All tools advertise MCP annotations `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`, and `openWorldHint=true`. These describe tool behavior and do not enforce authentication or portal permissions.

## Resources

- `ckan://config`: Current server configuration (`base_url`, `api_key_configured`, and `retrieval_mode`).

## Running the server in other environments

### Direct CLI

```bash
CKAN_URL=https://ckan0.cf.opendata.inter.prod-toronto.ca uv run --frozen ckan-mcp-server
```

### Docker

```bash
docker build -t ckan-mcp-server .
docker run --rm -i -e CKAN_URL="https://demo.ckan.org" ckan-mcp-server
```

### Docker Compose

```bash
# Interactive stdio instance (when no other instance is running)
CKAN_URL=https://demo.ckan.org docker compose --profile stdio run --rm ckan-mcp-server-stdio
```

### ChatGPT Developer Mode and private tunnel

For ChatGPT Developer Mode, OpenAI Secure MCP Tunnel handoff (`scripts/start_private_tunnel.py`), Plugin Creator bundling, and the Linux systemd user service (`deploy/ckan-mcp-tunnel.service.in`), see [docs/chatgpt-tunnel.md](docs/chatgpt-tunnel.md).

## Development and transport validation

```bash
uv sync --extra dev --frozen
make check
```

`make check` runs `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pytest -q`. The default offline suite (201 passing tests, plus 1 opt-in `hybrid_models` eval skipped by default) runs offline and exercises MCP tool discovery, tool calls, SSRF/crawler boundaries, coverage manifests, output budgets, PDF heading extraction, lexical BM25 + synonym ranking, optional hybrid retrieval fallbacks, and Streamable HTTP initialization through an in-process ASGI client without opening a listening socket. Passing offline tests does not check live portal availability.

To run the opt-in real local dense and cross-encoder model evaluation:

```bash
make sync-hybrid
CKAN_RUN_HYBRID_EVAL=1 uv run pytest -m hybrid_models
```

The default transport is `stdio`. Setting `MCP_TRANSPORT=http` enables Streamable HTTP at `/mcp` (`MCP_HOST` defaults to `127.0.0.1` and `MCP_PORT` defaults to `8000`). `MCP_TRANSPORT=sse` remains available for legacy clients. Check running services and choose an unused port before starting HTTP. The Compose HTTP profile binds port 8000 to loopback only and carries no application authentication; review access controls before exposing it beyond loopback.

## Proposed read features

See the [gallery capability-gap research snapshot](docs/research/toronto-gallery-capability-gaps.md) for nine evidence-backed proposals, priorities, tradeoffs, and proposed acceptance tests (proposals only, separate from registered tools):

- **Bounded file previews:** sample CSV or GeoJSON when DataStore is unavailable, with explicit byte/row limits, format restrictions, and provenance.
- **Dataset quality summaries:** report freshness, licensing, field completeness, and retired-dataset warnings while distinguishing metadata claims from measured data.

Arbitrary SQL, bulk exports, and write tools remain out of scope.

## License

Mozilla Public License Version 2.0 ([LICENSE](LICENSE)).

## Authors

- **Current Maintainer:** Ruchir Attri (ruchir.attri99@gmail.com)
- **Original Author:** (C) 2025, Ondics GmbH, https://ondics.de
