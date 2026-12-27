"""Document retrieval, extraction, crawling, and ranking for CKAN links.

CKAN datasets reference authoritative prose and legal sources in their metadata
(`information_url`, links inside `notes`, and documentation PDF resources). This
module discovers those links, crawls each linked page and its in-scope subpages
(HTML + PDF), and exposes extracted text for grounded, citable retrieval.

Staged retrieval, per-dataset on demand. Tier 0 fetches pages for in-context
reading; Tier 1 runs section-aware lexical BM25 retrieval by default, with
optional local dense RRF and cross-encoder reranking via `retrieval.py` when
the `[hybrid]` extra is installed. An in-process TTL cache avoids re-crawling
within a session.
"""

import asyncio
import hashlib
import io
import ipaddress
import logging
import math
import os
import re
import socket
import ssl
import time
import unicodedata
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, unquote_plus, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import aiohttp
import certifi
import markdownify
from bs4 import BeautifulSoup
from pypdf import PdfReader

from . import retrieval

logger = logging.getLogger("mcp-ckan-server.scraper")

USER_AGENT = "MCP-CKAN-Server"
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_PAGES = 10
DEFAULT_MAX_DEPTH = 2
MAX_CRAWL_PAGES = 25
MAX_CRAWL_DEPTH = 4
DEFAULT_DELAY = 0.3  # politeness delay between requests (seconds)
CACHE_TTL = 1800  # seconds
MAX_REDIRECTS = 5
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_ROBOTS_BYTES = 256 * 1024
MAX_PDF_PAGES = 100
MAX_PDF_TEXT_CHARS = 2_000_000

MAX_CACHE_ENTRIES = 32

# key (seeds, max_depth) -> (timestamp, max_pages crawled with, CrawlResult)
_CACHE: dict = {}
_CACHE_LOCKS: dict = {}

MAX_SKIP_REASON_CHARS = 200


class DocumentSecurityError(ValueError):
    """Raised when an outbound document request violates the SSRF policy."""


class DocumentLimitError(ValueError):
    """Raised when a document exceeds a configured resource bound."""


class DocumentTypeError(ValueError):
    """Raised when a response is not a document type this module can read."""


_TEXT_TYPES = {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}


def _document_kind(url: str, content_type: str) -> str:
    """Return "pdf" or "html" for an accepted response, else raise DocumentTypeError."""
    media = content_type.split(";", 1)[0].strip().lower()
    if "pdf" in media or urlparse(url).path.lower().endswith(".pdf"):
        return "pdf"
    if not media or media in _TEXT_TYPES:
        return "html"
    raise DocumentTypeError(f"unsupported content type: {media}")


@dataclass
class Page:
    url: str
    title: str
    text: str
    content_type: str  # "html" | "pdf"


@dataclass
class SkippedUrl:
    url: str
    stage: str  # "ssrf" | "robots" | "fetch" | "limit" | "extract" | "redirect_scope"
    reason: str


@dataclass
class CrawlResult:
    pages: list[Page]
    skipped: list[SkippedUrl] = field(default_factory=list)
    unvisited: int = 0

    def coverage_summary(self) -> dict[str, Any]:
        counts = Counter(item.stage for item in self.skipped)
        return {
            "fetched": len(self.pages),
            "skipped": len(self.skipped),
            "unvisited": self.unvisited,
            "by_stage": dict(sorted(counts.items())),
            "skipped_urls": [
                {"url": item.url, "stage": item.stage, "reason": item.reason}
                for item in self.skipped
            ],
        }


def _short_reason(exc_or_msg: Exception | str) -> str:
    text = str(exc_or_msg).strip() or type(exc_or_msg).__name__
    text = " ".join(text.split())
    if len(text) > MAX_SKIP_REASON_CHARS:
        return text[: MAX_SKIP_REASON_CHARS - 3] + "..."
    return text


@dataclass
class Section:
    url: str
    heading: str
    text: str


# --- Extraction helpers ---


def html_to_markdown(html: str) -> str:
    """Convert an HTML document to clean Markdown, dropping boilerplate."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.extract()
    return markdownify.markdownify(str(soup), heading_style="ATX").strip()


def pdf_to_text(data: bytes) -> str:
    """Extract bounded text from a bounded-size PDF byte string."""
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise DocumentLimitError(f"PDF exceeds the {MAX_DOWNLOAD_BYTES}-byte download limit")
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise DocumentLimitError(f"PDF exceeds the {MAX_PDF_PAGES}-page limit")
    parts = []
    chars = 0
    failed_pages = 0
    last_exc: Exception | None = None
    for page in reader.pages:
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # pragma: no cover - per-page extraction is best-effort
            failed_pages += 1
            last_exc = exc
            continue
        chars += len(text)
        if chars > MAX_PDF_TEXT_CHARS:
            raise DocumentLimitError(
                f"PDF extracted text exceeds the {MAX_PDF_TEXT_CHARS}-character limit"
            )
        parts.append(text)
    if failed_pages and failed_pages == len(reader.pages) and last_exc is not None:
        raise last_exc
    return "\n\n".join(p.strip() for p in parts if p.strip())


def extract_links(html: str, base_url: str) -> list[str]:
    """Return absolute hrefs found in an HTML document."""
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("mailto:", "javascript:", "tel:", "#")):
            continue
        try:
            joined = urljoin(base_url, href)
            urlparse(joined)
        except ValueError:
            continue
        links.append(joined)
    return links


_MD_LINK_INLINE = re.compile(r"\[([^\]]+)\]\((?:https?://)?[^)\s]+\)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$", flags=re.MULTILINE)

# Generic heading patterns for extracted PDF text (portal-agnostic):
# 1) Structural divisions: ARTICLE IV, CHAPTER 12, PART 2 - General, SCHEDULE A, Section 5. Rules
# 2) Statutory/code sections: § 12-4. Bicycle lanes, 545-1. Definitions
# 3) Numbered technical headings: 1.1 Purpose, 2.3.1 Data Methodology
_PDF_TOC_LEADER_RE = re.compile(
    r"(?:(?:\.\s*){4,}|(?:\u2026\s*){2,}|(?:\u00b7\s*){4,})"
    r"(?:[A-Za-z]-)?(?:\d+(?:-\d+)?|[ivxlcdm]+)\s*$",
    flags=re.IGNORECASE,
)
_PDF_DATE_ONLY_RE = re.compile(
    r"^(?:"
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\.?\s+(?:\d{1,2},?\s+)?\d{4}"
    r"|\d{1,2}\s+"
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\.?,?\s+\d{4}"
    r"|\d{4}-\d{2}-\d{2}"
    r")\.?$",
    flags=re.IGNORECASE,
)
_PDF_PAGE_HEADER_RE = re.compile(r"^Page\s+\d+(?:\s+of\s+\d+)?\.?$", flags=re.IGNORECASE)
_PDF_ROMAN_NUMERAL_RE = re.compile(
    r"^M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
_PDF_QUANTITY_UNIT_WORDS = frozenset(
    {
        "percent",
        "percentage",
        "million",
        "billion",
        "trillion",
        "thousand",
        "km",
        "kilometres",
        "kilometers",
        "metres",
        "meters",
        "cm",
        "mm",
        "miles",
        "feet",
        "inches",
        "hectares",
        "acres",
        "tonnes",
        "tons",
        "kg",
        "grams",
        "litres",
        "liters",
        "dollars",
        "cents",
        "hours",
        "minutes",
        "seconds",
        "days",
        "weeks",
        "months",
        "years",
        "mb",
        "gb",
        "tb",
    }
)
_PDF_DIVISION_HEADING_RE = re.compile(
    r"^(?:ARTICLE|CHAPTER|PART|DIVISION|SCHEDULE|APPENDIX|ANNEX|SECTION|SUBSECTION)\s+"
    r"(?P<id>[IVXLCDM]+|\d+(?:[.-]\d+)*[A-Z]?|[A-Z])"
    r"(?P<rest>\s*$|(?:\s*[:.\-\u2013\u2014]\s*|\s+)[^\n]*)$",
    flags=re.IGNORECASE,
)
_PDF_CODE_SECTION_RE = re.compile(
    r"^(?P<sym>\u00a7+\s*)?(?P<first>\d{1,4})-(?P<second>\d{1,4})(?:\.\d+)?[A-Za-z]?"
    r"(?P<dot>\.?)\s+(?P<title>[A-Z\"'(\u201c][^\n]*)$"
)
_PDF_NUMBERED_HEADING_RE = re.compile(
    r"^(?P<num>\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)(?P<dot>\.?)\s+(?P<title>[A-Z][^\n]*)$"
)
_MAX_PDF_HEADING_CHARS = 120
_MAX_PDF_HEADING_WORDS = 16


def _match_pdf_heading(line: str) -> str | None:
    """Detect a generic section or article heading line in extracted PDF text."""
    stripped = " ".join(line.split())
    if not stripped or len(stripped) > _MAX_PDF_HEADING_CHARS:
        return None
    if len(stripped.split()) > _MAX_PDF_HEADING_WORDS:
        return None
    if _PDF_TOC_LEADER_RE.search(stripped):
        return None

    m_div = _PDF_DIVISION_HEADING_RE.match(stripped)
    if m_div:
        # Heading keywords must start uppercase (rejects prose like "section a").
        if not stripped[0].isupper():
            return None
        div_id = m_div.group("id")
        if div_id.isalpha():
            if not div_id.isupper():
                return None
            if len(div_id) > 1 and not _PDF_ROMAN_NUMERAL_RE.match(div_id):
                return None
        elif div_id[-1].isalpha() and not div_id[-1].isupper():
            return None
        rest = m_div.group("rest").lstrip(" \t:.-–—")
        if rest:
            # Reject lowercase prose continuations (e.g. "Section 12 - the owner must...").
            first_alpha = next((ch for ch in rest if ch.isalpha()), None)
            if first_alpha is not None and first_alpha.islower():
                return None
        return stripped

    m_code = _PDF_CODE_SECTION_RE.match(stripped)
    if m_code:
        has_sym = bool(m_code.group("sym"))
        first_str, second_str = m_code.group("first"), m_code.group("second")
        first, second = int(first_str), int(second_str)
        has_dot = bool(m_code.group("dot"))
        title = m_code.group("title").strip()
        # Reject running page-header dates/page numbers even when preceded by §.
        if _PDF_DATE_ONLY_RE.match(title) or _PDF_PAGE_HEADER_RE.match(title):
            return None
        if not has_sym:
            # Reject year ranges ("2020-2024 Summary", "2024-25 Fiscal Report") without §.
            if 1900 <= first <= 2100 and (
                1900 <= second <= 2100 or (len(second_str) == 2 and 0 <= second <= 99)
            ):
                return None
            first_word = title.split(None, 1)[0].rstrip(".,;:").lower()
            if not has_dot and first_word in _PDF_QUANTITY_UNIT_WORDS:
                return None
        return stripped

    m_num = _PDF_NUMBERED_HEADING_RE.match(stripped)
    if m_num:
        num, has_dot, title = m_num.group("num"), bool(m_num.group("dot")), m_num.group("title")
        first_word = title.split(None, 1)[0].rstrip(".,;:").lower()
        if not has_dot and num.count(".") == 1 and first_word in _PDF_QUANTITY_UNIT_WORDS:
            return None
        return stripped

    return None


def _clean_heading(text: str) -> str:
    """Flatten inline markdown links in a heading to their visible text.

    markdownify sometimes renders a heading as ``[Standards](https://...)``;
    keeping the raw form makes citations noisy, so reduce it to ``Standards``.
    """
    return _MD_LINK_INLINE.sub(r"\1", text).strip()


def _first_heading(markdown: str) -> str | None:
    m = _HEADING_RE.search(markdown)
    return _clean_heading(m.group(1)) if m else None


def _title_from_url(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    return path.rsplit("/", 1)[-1] or url


# --- URL discovery & scoping ---

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_RESOURCE_DOC_KEYWORDS_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"readme|read[\s_-]?me|dictionar(?:y|ies)|methodolog(?:y|ies)|glossar(?:y|ies)|"
    r"guides?|manuals?|document(?:ation|s)?|docs?|codebooks?|spec(?:ification)?s?|"
    r"schemas?|references?|by[\s_-]?laws?|ordinances?|regulations?|polic(?:y|ies)|"
    r"standards?|metadata|notes|instructions?|overviews?|definitions?|legends?|"
    r"handbooks?|faqs?"
    r")(?![A-Za-z0-9])",
    flags=re.IGNORECASE,
)

_NON_PDF_EXTENSIONS = frozenset(
    {
        ".csv",
        ".tsv",
        ".xls",
        ".xlsx",
        ".xlsm",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".7z",
        ".rar",
        ".json",
        ".geojson",
        ".xml",
        ".gml",
        ".kml",
        ".kmz",
        ".shp",
        ".gpkg",
        ".parquet",
        ".html",
        ".htm",
        ".txt",
        ".md",
        ".doc",
        ".docx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".rtf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".tif",
        ".tiff",
        ".mp3",
        ".mp4",
        ".wav",
    }
)
_NON_PDF_FORMATS = frozenset(ext.lstrip(".") for ext in _NON_PDF_EXTENSIONS)
_PDF_MEDIA_TYPES = frozenset({"application/pdf", "application/x-pdf"})
_GENERIC_BINARY_MEDIA_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})


def _is_doc_pdf_resource(resource: dict) -> bool:
    """Return True when a CKAN resource looks like a documentation PDF (README/dictionary/etc.)."""
    raw_url = resource.get("url")
    if not isinstance(raw_url, str):
        return False
    url = raw_url.strip()
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False

    raw_fmt = resource.get("format")
    fmt = raw_fmt.split(";", 1)[0].strip().lower() if isinstance(raw_fmt, str) else ""
    fmt_clean = fmt.lstrip(".")
    raw_mime = resource.get("mimetype")
    mime = raw_mime.split(";", 1)[0].strip().lower() if isinstance(raw_mime, str) else ""

    filename = unquote(parsed.path).rsplit("/", 1)[-1]
    filename_lower = filename.lower()
    ext = f".{filename_lower.rsplit('.', 1)[1]}" if "." in filename_lower else ""

    if ext in _NON_PDF_EXTENSIONS:
        return False
    if mime and mime not in _PDF_MEDIA_TYPES and mime not in _GENERIC_BINARY_MEDIA_TYPES:
        return False
    if fmt_clean in _NON_PDF_FORMATS:
        return False

    is_pdf = (
        fmt_clean == "pdf"
        or fmt in _PDF_MEDIA_TYPES
        or mime in _PDF_MEDIA_TYPES
        or filename_lower.endswith(".pdf")
    )
    if not is_pdf:
        return False

    haystack = " ".join(
        part
        for part in (resource.get("name"), resource.get("description"), filename)
        if isinstance(part, str) and part.strip()
    )
    return bool(_RESOURCE_DOC_KEYWORDS_RE.search(haystack))


def discover_doc_urls(package: dict, include_resource_docs: bool = True) -> list[str]:
    """Pull candidate document URLs from a CKAN package.

    Collects `information_url`, links inside `notes`, and (when
    `include_resource_docs=True`) PDF resources whose name, description, or
    filename indicates documentation (README, data dictionary, methodology, etc.).
    """
    urls: list[str] = []
    info_url = package.get("information_url")
    if info_url:
        urls.append(info_url)
    notes = package.get("notes") or ""
    urls.extend(u.rstrip(".,;:") for u in _URL_RE.findall(notes))

    if include_resource_docs:
        for resource in package.get("resources") or []:
            if isinstance(resource, dict) and _is_doc_pdf_resource(resource):
                urls.append(resource["url"].strip())

    seen, ordered = set(), []
    for u in urls:
        c = canonicalize(u)
        if c not in seen:
            seen.add(c)
            ordered.append(u)
    return ordered


_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "_ga",
        "_gl",
    }
)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_tracking_param(name: str) -> bool:
    low = name.lower()
    return low.startswith(("wt.", "utm_")) or low in _TRACKING_PARAMS


def _normalize_netloc(parsed: Any) -> str:
    """Lowercase hostname and strip default or empty ports while keeping IPv6/userinfo intact."""
    if not parsed.netloc:
        return ""
    userinfo, sep, hostport = parsed.netloc.rpartition("@")
    try:
        port = parsed.port
    except ValueError:
        return f"{userinfo}{sep}{hostport.lower()}" if sep else hostport.lower()

    host = (parsed.hostname or "").lower()
    if not host:
        return parsed.netloc.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = _DEFAULT_PORTS.get(parsed.scheme)
    normalized = f"{host}:{port}" if port is not None and port != default_port else host
    return f"{userinfo}{sep}{normalized}" if sep else normalized


def _strip_tracking_query(query: str) -> str:
    """Drop tracking query parameters without re-encoding preserved query segments."""
    kept: list[str] = []
    for part in query.split("&"):
        if not part:
            continue
        raw_key = part.split("=", 1)[0]
        if not _is_tracking_param(unquote_plus(raw_key)):
            kept.append(part)
    return "&".join(kept)


def canonicalize(url: str) -> str:
    """Normalize a URL for dedup: host, default ports, root slash, fragment, tracking params."""
    try:
        p = urlparse(url)
    except ValueError:
        return url
    netloc = _normalize_netloc(p)
    path = p.path or ("/" if p.scheme in ("http", "https") and netloc else "")
    query = _strip_tracking_query(p.query) if p.query else ""
    return urlunparse(p._replace(netloc=netloc, path=path, query=query, fragment=""))


def _text_hash(text: str) -> str:
    """Return a SHA-256 hex digest of whitespace- and case-normalized text for deduplication."""
    normalized = " ".join(text.split()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _scope_prefix(seed: str) -> tuple[str, str]:
    """Return (host, path-prefix-directory) used to keep the crawl on-topic."""
    try:
        p = urlparse(seed)
    except ValueError:
        return "", ""
    host = _normalize_netloc(p)
    path = p.path if p.path.endswith("/") else p.path.rsplit("/", 1)[0] + "/"
    return host, path


def _in_any_scope(url: str, prefixes: list[tuple[str, str]]) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = _normalize_netloc(p)
    path = p.path or ("/" if p.scheme in ("http", "https") and host else "")
    return any(host == h and path.startswith(prefix) for h, prefix in prefixes)


# --- SSRF guard ---


def _doc_allowed_hosts() -> set:
    """Optional explicit host allowlist from CKAN_DOC_ALLOWED_HOSTS (comma-separated)."""
    raw = os.getenv("CKAN_DOC_ALLOWED_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def is_safe_url(url: str) -> bool:
    """Guard outbound document fetches against SSRF.

    Rejects non-http(s) URLs and any host that resolves to a non-public address
    (private, loopback, link-local, or reserved — e.g. the cloud metadata endpoint
    169.254.169.254). If CKAN_DOC_ALLOWED_HOSTS is set, ONLY those hosts pass
    (explicit allowlist for locked-down deployments).
    """
    try:
        p = urlparse(url)
        port = p.port
    except ValueError:
        return False
    if (
        p.scheme not in ("http", "https")
        or not p.hostname
        or p.username is not None
        or p.password is not None
        or port == 0
    ):
        return False
    host = p.hostname.lower()

    allow = _doc_allowed_hosts()
    if allow and host not in allow:
        return False

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global or ip.is_reserved:
            return False
    return True


class PublicAddressResolver(aiohttp.abc.AbstractResolver):
    """Resolve only globally routable addresses at connection time."""

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_UNSPEC,
    ) -> list[dict]:
        loop = asyncio.get_running_loop()
        infos = await loop.run_in_executor(
            None,
            lambda: socket.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
                family=family,
            ),
        )
        resolved = []
        for address_family, _socktype, protocol, _, sockaddr in infos:
            address = ipaddress.ip_address(sockaddr[0])
            if not address.is_global or address.is_reserved:
                raise DocumentSecurityError(f"refused non-public address for document host {host}")
            resolved.append(
                {
                    "hostname": host,
                    "host": str(address),
                    "port": port,
                    "family": address_family,
                    "proto": protocol,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        if not resolved:
            raise DocumentSecurityError(f"document host {host} did not resolve")
        return resolved

    async def close(self) -> None:
        return None


def create_safe_session() -> aiohttp.ClientSession:
    """Create a session whose connector revalidates DNS at connection time."""
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            ssl=ssl_context,
            resolver=PublicAddressResolver(),
        ),
        timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
    )


async def _read_limited(response: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    declared = response.content_length
    if declared is not None and declared > max_bytes:
        raise DocumentLimitError(f"response exceeds the {max_bytes}-byte limit")
    chunks = []
    size = 0
    async for chunk in response.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > max_bytes:
            raise DocumentLimitError(f"response exceeds the {max_bytes}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def _request_with_redirects(
    session: aiohttp.ClientSession,
    url: str,
    max_bytes: int | None = None,
) -> tuple[str, str, bytes]:
    """GET a public URL, revalidating every redirect target before following it."""
    byte_limit = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    current = canonicalize(url)
    for redirect_count in range(MAX_REDIRECTS + 1):
        if not await asyncio.to_thread(is_safe_url, current):
            raise DocumentSecurityError("URL does not resolve to an allowed public http(s) address")
        async with session.get(
            current,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
        ) as response:
            if response.status in {301, 302, 303, 307, 308}:
                location = (response.headers.get("Location") or "").strip()
                if not location:
                    raise aiohttp.ClientResponseError(
                        response.request_info,
                        response.history,
                        status=response.status,
                        message="redirect missing Location header",
                    )
                if redirect_count == MAX_REDIRECTS:
                    raise DocumentLimitError("document redirect limit exceeded")
                current = canonicalize(urljoin(current, location))
                continue
            response.raise_for_status()
            _document_kind(current, response.headers.get("Content-Type", ""))
            body = await _read_limited(response, byte_limit)
            return current, response.headers.get("Content-Type", "").lower(), body
    raise DocumentLimitError("document redirect limit exceeded")


# --- Crawler ---


async def _allowed(session: aiohttp.ClientSession, url: str, cache: dict) -> bool:
    """robots.txt check (per-host, cached). Missing/unreadable robots => allow."""
    p = urlparse(url)
    host = (p.scheme, p.netloc)
    rp = cache.get(host)
    if rp is None:
        rp = RobotFileParser()
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        try:
            if not await asyncio.to_thread(is_safe_url, robots_url):
                raise DocumentSecurityError("unsafe robots URL")
            async with session.get(
                robots_url,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=False,
            ) as response:
                if response.status == 200:
                    body = await _read_limited(response, MAX_ROBOTS_BYTES)
                    rp.parse(
                        body.decode(response.charset or "utf-8", errors="replace").splitlines()
                    )
                else:
                    rp.parse([])
        except Exception:
            rp.parse([])
        cache[host] = rp
    return rp.can_fetch(USER_AGENT, url)


async def fetch_document(session: aiohttp.ClientSession, url: str) -> tuple[str, str, str | bytes]:
    """Fetch a URL, returning (final_url, "html", text) or (final_url, "pdf", bytes)."""
    final_url, content_type, body = await _request_with_redirects(session, url)
    if _document_kind(final_url, content_type) == "pdf":
        return final_url, "pdf", body
    return final_url, "html", body.decode("utf-8", errors="replace")


def _validate_crawl_bounds(max_pages: int, max_depth: int) -> None:
    if (
        isinstance(max_pages, bool)
        or not isinstance(max_pages, int)
        or not 1 <= max_pages <= MAX_CRAWL_PAGES
    ):
        raise DocumentLimitError(f"max_pages must be between 1 and {MAX_CRAWL_PAGES}")
    if (
        isinstance(max_depth, bool)
        or not isinstance(max_depth, int)
        or not 0 <= max_depth <= MAX_CRAWL_DEPTH
    ):
        raise DocumentLimitError(f"max_depth must be between 0 and {MAX_CRAWL_DEPTH}")


async def crawl(
    seed_urls: list[str],
    max_pages: int = DEFAULT_MAX_PAGES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    session: aiohttp.ClientSession | None = None,
    obey_robots: bool = True,
    delay: float = DEFAULT_DELAY,
) -> CrawlResult:
    """Breadth-first crawl scoped to each seed's host + path prefix."""
    _validate_crawl_bounds(max_pages, max_depth)
    prefixes: list[tuple[str, str]] = []
    queue: deque = deque()
    seen: set[str] = set()
    for raw_seed in seed_urls:
        c = canonicalize(raw_seed)
        prefix = _scope_prefix(c)
        if prefix[0] and prefix not in prefixes:
            prefixes.append(prefix)
        if c not in seen:
            seen.add(c)
            queue.append((c, 0))
    own_session = session is None
    if own_session:
        session = create_safe_session()

    pages: list[Page] = []
    skipped: list[SkippedUrl] = []
    robots_cache: dict = {}
    fetched: set[str] = set()
    seen_hashes: set[str] = set()

    try:
        while queue and len(pages) < max_pages:
            url, depth = queue.popleft()
            if url in fetched:
                continue
            if not await asyncio.to_thread(is_safe_url, url):
                logger.warning("SSRF guard: skipping non-public URL %s", url)
                skipped.append(
                    SkippedUrl(
                        url=url,
                        stage="ssrf",
                        reason="URL does not resolve to an allowed public http(s) address",
                    )
                )
                continue
            if obey_robots and not await _allowed(session, url, robots_cache):
                logger.info("robots.txt disallows %s", url)
                fetched.add(url)
                skipped.append(
                    SkippedUrl(url=url, stage="robots", reason="disallowed by robots.txt")
                )
                continue
            try:
                final_url, ctype, body = await fetch_document(session, url)
            except DocumentSecurityError as e:
                logger.warning("SSRF guard blocked %s: %s", url, e)
                skipped.append(SkippedUrl(url=url, stage="ssrf", reason=_short_reason(e)))
                continue
            except DocumentLimitError as e:
                logger.warning("Limit exceeded for %s: %s", url, e)
                skipped.append(SkippedUrl(url=url, stage="limit", reason=_short_reason(e)))
                continue
            except aiohttp.ClientResponseError as e:
                reason = f"HTTP {e.status}: {e.message}" if e.message else f"HTTP {e.status}"
                logger.warning("Failed to fetch %s: %s", url, reason)
                skipped.append(SkippedUrl(url=url, stage="fetch", reason=_short_reason(reason)))
                continue
            except Exception as e:
                logger.warning("Failed to fetch %s: %s", url, e)
                skipped.append(SkippedUrl(url=url, stage="fetch", reason=_short_reason(e)))
                continue

            final_url = canonicalize(final_url)
            if final_url != url:
                if depth > 0 and not _in_any_scope(final_url, prefixes):
                    logger.info("Dropping %s: redirected out of scope to %s", url, final_url)
                    skipped.append(
                        SkippedUrl(
                            url=url,
                            stage="redirect_scope",
                            reason=_short_reason(f"redirected out of scope to {final_url}"),
                        )
                    )
                    continue
                if final_url in fetched:
                    continue
                if obey_robots and not await _allowed(session, final_url, robots_cache):
                    logger.info("robots.txt disallows %s", final_url)
                    fetched.add(final_url)
                    seen.add(final_url)
                    skipped.append(
                        SkippedUrl(url=final_url, stage="robots", reason="disallowed by robots.txt")
                    )
                    continue
                if depth == 0:
                    prefix = _scope_prefix(final_url)
                    if prefix not in prefixes:
                        prefixes.append(prefix)
            if final_url in fetched:
                continue
            fetched.add(final_url)
            seen.add(final_url)

            try:
                if ctype == "pdf":
                    pdf_text = await asyncio.to_thread(pdf_to_text, body)
                    if not pdf_text.strip():
                        logger.warning("PDF %s contains no extractable text", final_url)
                        skipped.append(
                            SkippedUrl(
                                url=final_url,
                                stage="extract",
                                reason="PDF contains no extractable text (empty or image-only)",
                            )
                        )
                        continue
                    page = Page(final_url, _title_from_url(final_url), pdf_text, "pdf")
                else:
                    md = await asyncio.to_thread(html_to_markdown, body)
                    title = _first_heading(md) or _title_from_url(final_url)
                    page = Page(final_url, title, md, "html")
            except DocumentLimitError as e:
                logger.warning("Limit exceeded extracting %s: %s", final_url, e)
                skipped.append(SkippedUrl(url=final_url, stage="limit", reason=_short_reason(e)))
                continue
            except Exception as e:
                logger.warning("Failed to extract %s: %s", final_url, e)
                skipped.append(SkippedUrl(url=final_url, stage="extract", reason=_short_reason(e)))
                continue
            if page.text.strip():
                digest = _text_hash(page.text)
                if digest in seen_hashes:
                    logger.info("Skipping duplicate content at %s", final_url)
                    continue
                seen_hashes.add(digest)
            pages.append(page)
            if page.content_type == "html" and depth < max_depth:
                for link in extract_links(body, final_url):
                    c = canonicalize(link)
                    if c not in seen and _in_any_scope(c, prefixes):
                        seen.add(c)
                        queue.append((c, depth + 1))

            if delay:
                await asyncio.sleep(delay)
    finally:
        if own_session:
            await session.close()

    unvisited = sum(1 for queued_url, _ in queue if queued_url not in fetched)
    return CrawlResult(pages=pages, skipped=skipped, unvisited=unvisited)


async def gather_dataset_pages(
    seed_urls: list[str],
    max_pages: int = DEFAULT_MAX_PAGES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    session: aiohttp.ClientSession | None = None,
) -> CrawlResult:
    """crawl() with an in-process TTL cache keyed by seeds and depth.

    A cached crawl serves any request for the same or fewer pages, and only one
    crawl per key runs at a time."""
    _validate_crawl_bounds(max_pages, max_depth)
    key = (tuple(sorted({canonicalize(u) for u in seed_urls})), max_depth)
    lock = _CACHE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _CACHE.get(key)
        now = time.time()
        if cached and now - cached[0] < CACHE_TTL:
            _, crawled_with, cached_result = cached
            if crawled_with >= max_pages or len(cached_result.pages) < crawled_with:
                extra_unvisited = max(0, len(cached_result.pages) - max_pages)
                return CrawlResult(
                    pages=cached_result.pages[:max_pages],
                    skipped=list(cached_result.skipped),
                    unvisited=cached_result.unvisited + extra_unvisited,
                )
        result = await crawl(seed_urls, max_pages=max_pages, max_depth=max_depth, session=session)
        now = time.time()
        _CACHE[key] = (now, max_pages, result)
        for k in [k for k, v in _CACHE.items() if now - v[0] >= CACHE_TTL]:
            del _CACHE[k]
        while len(_CACHE) > MAX_CACHE_ENTRIES:
            del _CACHE[min(_CACHE, key=lambda k: _CACHE[k][0])]
        return CrawlResult(
            pages=list(result.pages),
            skipped=list(result.skipped),
            unvisited=result.unvisited,
        )


# --- Tier 1 retrieval ---

_TOKEN_RE = re.compile(r"\w+(?:-\w+)*")
_UNICODE_HYPHENS = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-"})
# Cap on a section's length before it is chunked on paragraph boundaries. Keeping
# sections small grows the retrieval corpus, which (a) restores meaningful BM25 IDF
# on tiny per-dataset docs and (b) yields tighter, more quotable citations.
MAX_SECTION_CHARS = 1200

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "get",
        "have",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "its",
        "may",
        "much",
        "my",
        "of",
        "on",
        "or",
        "should",
        "that",
        "the",
        "their",
        "they",
        "this",
        "to",
        "was",
        "we",
        "what",
        "when",
        "where",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    }
)

_SPELLING_EQUIV = {
    "offence": "offense",
    "offences": "offenses",
    "licence": "license",
    "licences": "licenses",
    "licencing": "licensing",
    "licenced": "licensed",
    "neighbourhood": "neighborhood",
    "neighbourhoods": "neighborhoods",
    "colour": "color",
    "colours": "colors",
    "organisation": "organization",
    "organisations": "organizations",
    "centre": "center",
    "centres": "centers",
    "metre": "meter",
    "metres": "meters",
    "kilometre": "kilometer",
    "kilometres": "kilometers",
    "programme": "program",
    "programmes": "programs",
    "cancelled": "canceled",
    "cancelling": "canceling",
    "storey": "story",
    "storeys": "stories",
    "by-law": "bylaw",
    "by-laws": "bylaws",
    "non-compliance": "noncompliance",
}

# Portal-agnostic English synonym groups for open-data, regulatory, and census queries.
# Query expansion applies a lower weight than direct/stemmed query terms so exact
# terminology always ranks above synonym-only matches.
_GENERIC_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("cancel", "revoke", "suspend", "terminate", "withdraw"),
    ("permit", "registration", "license", "certificate", "authorization"),
    ("landlord", "owner", "operator", "property manager"),
    ("tenant", "renter", "occupant", "resident"),
    ("host", "operator", "provider", "owner"),
    ("inspection", "evaluation", "audit", "assessment", "review"),
    ("fail", "bad", "poor", "low", "below", "threshold", "deficient", "noncompliance"),
    ("tax", "levy", "rate", "remit", "remittance", "fee", "charge"),
    ("owe", "remit", "pay", "collect", "due"),
    ("fine", "penalty", "offense", "violation", "ticket", "sanction", "prosecution"),
    ("rule", "bylaw", "regulation", "requirement", "standard", "provision", "ordinance"),
    ("racialized", "visible minority", "minority", "ethnicity", "ethnic"),
    ("bike", "bicycle", "cycling", "cyclist"),
    ("car", "vehicle", "motorist", "automobile"),
    ("tow", "towing", "impound", "removal"),
    ("heat", "heating", "temperature", "warm"),
    ("bug", "pest", "cockroach", "rodent", "vermin", "infestation"),
    ("food", "restaurant", "dining", "premises", "establishment"),
    ("appeal", "hearing", "tribunal", "dispute", "contest", "fight"),
    ("privacy", "confidential", "suppress", "suppression", "hidden", "redact"),
    ("affordable", "affordability", "shelter cost", "housing need", "low income"),
    ("missing", "gap", "outage", "broken", "breaks", "unavailable", "flag"),
    ("counter", "sensor", "detector", "monitor"),
    ("noise", "sound", "decibel", "disturbance"),
    ("garbage", "waste", "trash", "recycling"),
)

_SYNONYM_WEIGHT = 0.35
_DOUBLE_CONSONANTS = frozenset("bdgklmnprt")


def _normalize_text(text: str) -> str:
    """Apply NFKC normalization (folding NFD accents and PDF ligatures), normalize
    Unicode hyphens to ASCII `-`, and lowercase."""
    return unicodedata.normalize("NFKC", text).translate(_UNICODE_HYPHENS).lower()


def _stem_token(word: str) -> str:
    """Lightweight, deterministic English morphological normalizer (zero dependencies)."""
    w = _normalize_text(word)
    w = _SPELLING_EQUIV.get(w, w)
    if len(w) <= 3 or w.isdigit():
        return w

    # Regular plural / 3rd-person singular normalization.
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("ied"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("sses"):
        w = w[:-2]
    elif len(w) > 4 and w.endswith(("ches", "shes", "xes", "zes")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]

    # Targeted derivational/inflectional endings that shift stem consonants
    # (revoke/revocation, register/registered/registration, apply/application,
    # notify/notification). Restrict -ication -> -y to -fication/-pplication so
    # -icate verbs (communicate/communication, indicate/indication) align via -ation.
    if len(w) > 8 and w.endswith("vocation"):
        return w[:-8] + "vok"
    if len(w) >= 11 and w.endswith("istration"):
        return w[:-9] + "ist"
    if len(w) > 7 and w.endswith("istered"):
        return w[:-7] + "ist"
    if len(w) > 8 and w.endswith("istering"):
        return w[:-8] + "ist"
    if len(w) >= 10 and w.endswith(("fication", "pplication")):
        return w[:-7] + "y"

    # Common derivational and inflectional suffixes (longest first).
    for suffix in (
        "ization",
        "isation",
        "ability",
        "ibility",
        "ational",
        "fulness",
        "ousness",
        "iveness",
        "ation",
        "ition",
        "ative",
        "alism",
        "ality",
        "ement",
        "ating",
        "ated",
        "ator",
        "ance",
        "ence",
        "ment",
        "ness",
        "able",
        "ible",
        "less",
        "ally",
        "ing",
        "ion",
        "ate",
        "ize",
        "ise",
        "ful",
        "ous",
        "ive",
        "ity",
        "ed",
        "er",
        "or",
        "ly",
    ):
        if suffix == "ly" and w.endswith("ply"):
            continue
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            w = w[: -len(suffix)]
            break

    # Collapse doubled trailing consonant after suffix removal (e.g. cancelled -> cancel).
    if len(w) >= 4 and w[-1] == w[-2] and w[-1] in _DOUBLE_CONSONANTS:
        w = w[:-1]

    # Strip silent trailing 'e' only on longer stems to avoid 4-letter collisions (rate/rat).
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def _tokenize(text: str) -> list[str]:
    """Tokenize and morphologically normalize text for BM25 indexing and querying."""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(_normalize_text(text)):
        if raw in _SPELLING_EQUIV:
            tokens.append(_stem_token(_SPELLING_EQUIV[raw]))
            continue
        if "-" in raw:
            parts = raw.split("-")
            # Keep compound code/identifier (e.g. "12-4", "950-16a", "m5v-2t6") and its parts.
            if any(ch.isdigit() for ch in raw):
                tokens.append(raw)
            else:
                joined = "".join(parts)
                if joined in _SPELLING_EQUIV:
                    tokens.append(_stem_token(joined))
            for part in parts:
                if part:
                    tokens.append(_stem_token(part))
        else:
            tokens.append(_stem_token(raw))
    return tokens


def _build_synonym_index() -> dict[str, tuple[str, ...]]:
    index: dict[str, set[str]] = {}
    for group in _GENERIC_SYNONYM_GROUPS:
        group_tokens: set[str] = set()
        single_stems: set[str] = set()
        for entry in group:
            stems = _tokenize(entry)
            group_tokens.update(stems)
            if len(stems) == 1:
                single_stems.add(stems[0])
        for stem in single_stems:
            index.setdefault(stem, set()).update(group_tokens - {stem} - _STOPWORDS)
    return {stem: tuple(sorted(syns)) for stem, syns in index.items() if syns}


_SYNONYM_INDEX = _build_synonym_index()


def _expand_query(query: str) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Return deduplicated direct query stems and per-term synonym groups.

    Filters English stopwords when content terms are present (preventing unrelated
    natural-language queries from matching boilerplate) and groups synonyms per
    source query term so synonym matches are capped rather than summing past 1.0x.
    """
    raw_tokens = _TOKEN_RE.findall(_normalize_text(query))
    if not raw_tokens:
        return (), ()

    direct_all: list[str] = []
    direct_content: list[str] = []
    for raw in raw_tokens:
        stems = _tokenize(raw)
        direct_all.extend(stems)
        if raw in _STOPWORDS:
            continue
        for stem in stems:
            if stem not in _STOPWORDS:
                direct_content.append(stem)

    if not direct_all:
        return (), ()
    if not direct_content:
        return tuple(dict.fromkeys(direct_all)), ()

    direct_terms = tuple(dict.fromkeys(direct_content))
    seen_syns = set(direct_terms)
    syn_groups: list[tuple[str, ...]] = []
    for stem in direct_terms:
        syns = tuple(syn for syn in _SYNONYM_INDEX.get(stem, ()) if syn not in seen_syns)
        if syns:
            seen_syns.update(syns)
            syn_groups.append(syns)
    return direct_terms, tuple(syn_groups)


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _pack_units(units: list[str], sep: str, limit: int) -> list[str]:
    """Greedily pack non-empty units with `sep` so each output is <= `limit` chars.

    Any single unit already exceeding `limit` is yielded as-is for a finer splitter.
    """
    out: list[str] = []
    buf: list[str] = []
    size = 0
    sep_len = len(sep)
    for unit in units:
        if not unit:
            continue
        if len(unit) > limit:
            if buf:
                out.append(sep.join(buf))
                buf, size = [], 0
            out.append(unit)
            continue
        added = (sep_len if buf else 0) + len(unit)
        if buf and size + added > limit:
            out.append(sep.join(buf))
            buf, size = [unit], len(unit)
        else:
            buf.append(unit)
            size += added
    if buf:
        out.append(sep.join(buf))
    return out


def _split_oversized_text(text: str, limit: int) -> list[str]:
    """Split a paragraph exceeding `limit` on line, sentence, word, then char boundaries."""
    if len(text) <= limit:
        return [text]

    # 1. Line boundaries (tables, bullet lists without blank lines).
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    pieces = _pack_units(lines, "\n", limit) if len(lines) > 1 else [text]

    # 2. Sentence boundaries.
    after_sentences: list[str] = []
    for piece in pieces:
        if len(piece) <= limit:
            after_sentences.append(piece)
        else:
            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(piece) if s.strip()]
            after_sentences.extend(
                _pack_units(sentences, " ", limit) if len(sentences) > 1 else [piece]
            )

    # 3. Word boundaries, then hard character slice for unbroken tokens.
    final: list[str] = []
    for piece in after_sentences:
        if len(piece) <= limit:
            final.append(piece)
            continue
        words = piece.split()
        packed = _pack_units(words, " ", limit) if len(words) > 1 else [piece]
        for wpiece in packed:
            if len(wpiece) <= limit:
                final.append(wpiece)
            else:
                for start in range(0, len(wpiece), limit):
                    final.append(wpiece[start : start + limit])
    return final


def _emit_sections(url: str, heading: str, body: str) -> list[Section]:
    """Turn a heading's body into one or more Sections, each <= MAX_SECTION_CHARS.

    Short bodies stay whole; long bodies pack on blank-line paragraph boundaries,
    falling back to line, sentence, word, and character splits for oversized paragraphs.
    """
    body = body.strip()
    if not body:
        return []
    if len(body) <= MAX_SECTION_CHARS:
        return [Section(url, heading, body)]

    units: list[str] = []
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        if len(para) <= MAX_SECTION_CHARS:
            units.append(para)
        else:
            units.extend(_split_oversized_text(para, MAX_SECTION_CHARS))

    return [Section(url, heading, text) for text in _pack_units(units, "\n\n", MAX_SECTION_CHARS)]


def split_sections(page: Page) -> list[Section]:
    """Split a page's text into heading-anchored sections for citation.

    Long bodies under one heading are further chunked on paragraph boundaries
    (see `_emit_sections`) so the retrieval corpus stays granular."""
    sections: list[Section] = []
    heading = page.title or _title_from_url(page.url)
    buf: list[str] = []

    def flush():
        body = "\n".join(buf).strip()
        sections.extend(_emit_sections(page.url, heading, body))

    for line in page.text.splitlines():
        if page.content_type == "pdf":
            pdf_heading = _match_pdf_heading(line)
            if pdf_heading:
                flush()
                heading = pdf_heading
                buf = []
                continue
        else:
            m = _HEADING_RE.match(line)
            if m:
                flush()
                heading = _clean_heading(m.group(1))
                buf = []
                continue
        buf.append(line)
    flush()
    return sections


def _bm25_scores(
    corpus: list[list[str]],
    query: Sequence[str] | dict[str, float],
    *,
    synonym_groups: Sequence[Sequence[str]] = (),
    k1: float = 1.5,
    b: float = 0.75,
    epsilon: float = 0.25,
) -> list[float]:
    """BM25 Okapi scores with non-negative IDF floor and capped per-term synonym credit."""
    n_docs = len(corpus)
    if n_docs == 0:
        return []
    avgdl = sum(len(d) for d in corpus) / n_docs
    freqs = [Counter(d) for d in corpus]
    df = Counter(t for f in freqs for t in f)
    if avgdl <= 0 or not df:
        return [0.0] * n_docs
    idf = {t: math.log(n_docs - n + 0.5) - math.log(n + 0.5) for t, n in df.items()}
    floor = max(0.0, epsilon * (sum(idf.values()) / len(idf)))
    idf = {t: (floor if v < 0 else v) for t, v in idf.items()}
    weighted_terms = list(query.items()) if isinstance(query, dict) else [(t, 1.0) for t in query]
    scores = []
    for d, f in zip(corpus, freqs, strict=True):
        norm = k1 * (1 - b + b * len(d) / avgdl)
        doc_score = sum(
            w * idf.get(t, 0.0) * f[t] * (k1 + 1) / (f[t] + norm) for t, w in weighted_terms if f[t]
        )
        for group in synonym_groups:
            doc_score += max(
                (
                    _SYNONYM_WEIGHT * idf.get(t, 0.0) * f[t] * (k1 + 1) / (f[t] + norm)
                    for t in group
                    if f[t]
                ),
                default=0.0,
            )
        scores.append(doc_score)
    return scores


def _overlap_scores(
    corpus: list[list[str]],
    direct_terms: Sequence[str],
    synonym_groups: Sequence[Sequence[str]] = (),
) -> list[float]:
    """Fallback saturated overlap score for tiny corpora where BM25 IDF collapses."""
    scores: list[float] = []
    for doc in corpus:
        counts = Counter(doc)
        doc_score = sum(counts[t] / (counts[t] + 1.0) for t in direct_terms if counts[t])
        for group in synonym_groups:
            doc_score += max(
                (_SYNONYM_WEIGHT * counts[t] / (counts[t] + 1.0) for t in group if counts[t]),
                default=0.0,
            )
        scores.append(doc_score)
    return scores


def rank_sections(
    pages: list[Page],
    query: str,
    k: int = 5,
    *,
    mode: str | None = None,
    dense_backend: retrieval.DenseBackend | None = None,
    rerank_backend: retrieval.RerankBackend | None = None,
) -> list[Section]:
    """Return the top-k sections most relevant to `query`.

    Defaults to zero-dependency BM25 (`lexical`). When `CKAN_RETRIEVAL_MODE`
    (or `mode`) is `hybrid` or `hybrid-rerank`, fuses BM25 with local dense
    embeddings via RRF (top 15 candidates) and optionally cross-encoder reranks
    those candidates, falling back cleanly to lexical BM25 when unavailable.
    """
    q_direct, q_syn_groups = _expand_query(query)
    if k <= 0 or not q_direct:
        return []
    q_direct_set = set(q_direct)
    by_body: dict[str, tuple[float, Section]] = {}
    for pg in pages:
        for sec in split_sections(pg):
            digest = _text_hash(sec.text)
            heading_tokens = set(_tokenize(sec.heading))
            heading_hits = float(len(heading_tokens & q_direct_set)) + sum(
                _SYNONYM_WEIGHT for group in q_syn_groups if any(t in heading_tokens for t in group)
            )
            prev = by_body.get(digest)
            if prev is None or heading_hits > prev[0]:
                by_body[digest] = (heading_hits, sec)
    sections = [sec for _, sec in by_body.values()]
    if not sections:
        return []

    # Punctuation-only documents have no BM25 vocabulary and would divide by zero.
    tokenized = [(s, _tokenize(f"{s.heading} {s.text}")) for s in sections]
    tokenized = [(s, tokens) for s, tokens in tokenized if tokens]
    if not tokenized:
        return []
    sections, corpus = zip(*tokenized, strict=True)
    scores = _bm25_scores(list(corpus), q_direct, synonym_groups=q_syn_groups)

    # BM25's IDF goes to zero on tiny corpora (a term present in most/all docs),
    # which would wrongly drop everything for a single short page. Fall back to a
    # weighted query-term overlap count so small per-dataset corpora still retrieve.
    if not scores or max(scores) <= 0:
        scores = _overlap_scores(list(corpus), q_direct, q_syn_groups)

    section_list = list(sections)
    resolved_mode = retrieval.get_retrieval_mode(mode)
    if resolved_mode == retrieval.RETRIEVAL_MODE_LEXICAL:
        ranked = sorted(zip(scores, section_list, strict=True), key=lambda t: t[0], reverse=True)
        return [s for score, s in ranked[:k] if score > 0]

    texts = [f"{s.heading}\n{s.text}" if s.heading else s.text for s in section_list]
    indices = retrieval.select_indices(
        texts,
        scores,
        query,
        k,
        mode=resolved_mode,
        dense_backend=dense_backend,
        rerank_backend=rerank_backend,
    )
    return [section_list[i] for i in indices]
