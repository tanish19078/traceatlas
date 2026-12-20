"""Safe PDF fetching and deterministic page-indexed text extraction."""
from __future__ import annotations

import io
import ssl
import time
from urllib.parse import urljoin, urlsplit

from .web import AccessError, PinnedHTTPS, USER_AGENT, normalize_url

MAX_PDF_BYTES = 10_000_000


class PdfExtractionUnavailable(RuntimeError):
    """Raised when optional PDF extraction dependencies are not installed."""


def _fetch_pdf_once(url: str, deadline: float):
    url = normalize_url(url)
    parsed = urlsplit(url)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AccessError('deadline_exhausted')
    from .network import rate_limited, take_request

    take_request(url, deadline)
    context = ssl.create_default_context()
    context.set_alpn_protocols(['http/1.1'])
    conn = PinnedHTTPS(parsed.hostname, timeout=min(15, remaining), context=context)
    try:
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        conn.request(
            'GET',
            path,
            headers={
                'User-Agent': USER_AGENT + '/0.7 (+https://github.com/tanish19078/traceatlas)',
                'Accept': 'application/pdf,application/octet-stream;q=0.5',
                'Connection': 'close',
            },
        )
        response = conn.getresponse()
        if response.status == 429:
            rate_limited(url, response.getheader('Retry-After'))
        content = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AccessError('deadline_exhausted')
            if conn.sock:
                conn.sock.settimeout(min(15, remaining))
            chunk = response.read1(min(65536, MAX_PDF_BYTES + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
            if len(content) > MAX_PDF_BYTES:
                raise AccessError('response_size_limit')
        return (
            response.status,
            response.getheader('Content-Type', ''),
            bytes(content),
            response.getheader('Location'),
        )
    finally:
        conn.close()


def fetch_pdf(url: str, deadline: float, transport=None, max_redirects: int = 3) -> tuple[bytes, str]:
    """Fetch a public HTTPS PDF (up to 10 MB), re-validating every redirect hop."""
    current = normalize_url(url)
    seen = set()
    for _ in range(max_redirects + 1):
        if current in seen:
            raise AccessError('redirect_loop')
        seen.add(current)
        if transport is not None:
            status, mime, body, location = transport(current, deadline)
        else:
            status, mime, body, location = _fetch_pdf_once(current, deadline)
        if status in (301, 302, 303, 307, 308):
            if not location:
                raise AccessError('redirect_missing_location')
            current = normalize_url(urljoin(current, location))
            continue
        if status in (401, 403, 429):
            raise AccessError('source_blocked')
        if status != 200:
            raise AccessError('pdf_unavailable')
        if not body.startswith(b'%PDF-'):
            raise AccessError('not_a_pdf')
        if mime and 'pdf' not in mime.casefold() and 'octet-stream' not in mime.casefold():
            raise AccessError('not_a_pdf')
        return body, current
    raise AccessError('too_many_redirects')


def extract_pdf_text(body: bytes) -> tuple[str, list[dict]]:
    """Extract normalized full text and per-page character spans from PDF bytes.

    Requires the optional `pypdf` package (`pip install 'traceatlas[pdf]'`).
    """
    if not isinstance(body, (bytes, bytearray)) or not bytes(body).startswith(b'%PDF-'):
        raise ValueError('invalid_pdf_bytes')
    if len(body) > MAX_PDF_BYTES:
        raise ValueError('pdf_size_limit')
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise PdfExtractionUnavailable(
            "pypdf is required for PDF extraction. Install with: pip install 'traceatlas[pdf]'"
        ) from exc

    reader = PdfReader(io.BytesIO(bytes(body)))
    chunks: list[str] = []
    pages: list[dict] = []
    cursor = 0
    for index, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ''
        normalized = ' '.join(raw.split())
        if not normalized:
            pages.append({'page': index, 'start': cursor, 'end': cursor})
            continue
        if chunks:
            chunks.append(' ')
            cursor += 1
        start = cursor
        chunks.append(normalized)
        cursor += len(normalized)
        pages.append({'page': index, 'start': start, 'end': cursor})
    return ''.join(chunks), pages


def page_for_span(pages: list[dict], start: int) -> int | None:
    """Return the 1-based page number containing character offset `start`."""
    for entry in pages:
        if entry['start'] <= start < entry['end']:
            return entry['page']
    return None
