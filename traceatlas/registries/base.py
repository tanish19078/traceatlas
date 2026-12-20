"""Base abstractions and shared safe HTTPS JSON fetcher for registry connectors."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
import zlib
from abc import ABC, abstractmethod

from ..network import rate_limited, take_request

USER_AGENT = 'TraceAtlas/0.7 (company intelligence; https://github.com/tanish19078/traceatlas)'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def pointer_token(value: object) -> str:
    return str(value).replace('~', '~0').replace('/', '~1')


def fetch_json(
    url: str,
    timeout: float = 12.0,
    headers: dict[str, str] | None = None,
    max_bytes: int = 2_000_000,
) -> bytes:
    """Fetch JSON over HTTPS with no redirects, rate limiting, and size caps."""
    if not url.startswith('https://'):
        raise ValueError('https_required')
    req_headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'application/json',
        'Accept-Encoding': 'gzip, identity',
    }
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, headers=req_headers)
    take_request(url)
    try:
        response = urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            rate_limited(url, exc.headers.get('Retry-After') if exc.headers else None)
        raise
    with response:
        body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError('registry_response_size_limit')
        encoding = (response.headers.get('Content-Encoding') or '').strip().casefold()
        if encoding == 'gzip' and body:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decoded = decompressor.decompress(body, max_bytes + 1)
            if len(decoded) > max_bytes or decompressor.unconsumed_tail:
                raise ValueError('registry_response_size_limit')
            tail = decompressor.flush()
            if len(decoded) + len(tail) > max_bytes:
                raise ValueError('registry_response_size_limit')
            body = decoded + tail
        return body


class RegistryConnector(ABC):
    """Interface for pluggable official and structured entity registries."""

    name: str
    source_class: str

    @abstractmethod
    def can_handle(self, query) -> bool:
        """Return True when this connector is applicable to `query`."""

    @abstractmethod
    def lookup(self, query, timeout: float = 12.0) -> tuple[dict | None, list[tuple[bytes, str]]]:
        """Return (partial_result_or_none, list_of_(raw_bytes, suffix)_snapshots)."""
