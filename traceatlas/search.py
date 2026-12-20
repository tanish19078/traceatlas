"""Multi-backend web search candidate discovery; results are never company facts."""
from __future__ import annotations

import html as html_lib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .network import rate_limited, take_request

ENDPOINT = 'https://api.search.brave.com/res/v1/web/search'
DDG_ENDPOINT = 'https://html.duckduckgo.com/html/'
WIKIPEDIA_API_ENDPOINT = 'https://en.wikipedia.org/w/api.php'
TAVILY_ENDPOINT = 'https://api.tavily.com/search'
EXA_ENDPOINT = 'https://api.exa.ai/search'
MAX_RESPONSE_BYTES = 1_000_000
LIST_PRICE_USD_PER_QUERY = 0.005
USER_AGENT = 'TraceAtlas/0.7 (+https://github.com/tanish19078/traceatlas)'
SOCIAL_HOSTS = {'facebook.com', 'instagram.com', 'linkedin.com', 'x.com', 'twitter.com', 'youtube.com'}

_PROVIDER_COST_USD = {
    'duckduckgo': 0.0,
    'wikipedia': 0.0,
    'searxng': 0.0,
    'brave': 0.005,
    'tavily': 0.005,
    'exa': 0.005,
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class SearchResult:
    results: list[dict] = field(default_factory=list)
    provider: str = ''
    cost_usd: float = 0.0
    error: str | None = None


def resolve_search_provider(provider: str = 'auto') -> str:
    chosen = (provider or 'auto').strip().casefold()
    if chosen in ('none', 'off', 'disabled'):
        return 'none'
    if chosen != 'auto':
        return chosen
    if os.environ.get('TAVILY_API_KEY', '').strip():
        return 'tavily'
    if os.environ.get('EXA_API_KEY', '').strip():
        return 'exa'
    if os.environ.get('BRAVE_SEARCH_API_KEY', '').strip():
        return 'brave'
    if os.environ.get('SEARXNG_BASE_URL', '').strip():
        return 'searxng'
    return 'duckduckgo'


def _fetch(query, api_key, timeout, transport=None, on_request=None, on_success=None, country='NO'):
    params = {'q': query, 'count': 10, 'safesearch': 'moderate'}
    if country and country.upper() == 'NO':
        params['country'] = 'NO'
        params['search_lang'] = 'no'
    elif country and re.fullmatch(r'[A-Za-z]{2}', country):
        params['country'] = country.upper()
    url = ENDPOINT + '?' + urllib.parse.urlencode(params)
    take_request(url)
    if on_request:
        on_request()
    if transport is not None:
        status, headers, body = transport(url, api_key, timeout)
    else:
        request = urllib.request.Request(url, headers={
            'Accept': 'application/json',
            'User-Agent': USER_AGENT,
            'X-Subscription-Token': api_key,
        })
        try:
            response = urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                rate_limited(url, exc.headers.get('Retry-After') if exc.headers else None)
            raise
        with response:
            status = response.status
            headers = response.headers
            body = response.read(MAX_RESPONSE_BYTES + 1)
    if status == 429:
        rate_limited(url, headers.get('Retry-After') if headers else None)
        raise ValueError('search_rate_limited')
    if status != 200:
        raise ValueError('search_http_' + str(status))
    if on_success:
        on_success()
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError('search_response_size_limit')
    return json.loads(body)


def _decode_ddg_href(raw_href: str) -> str:
    href = html_lib.unescape(raw_href).strip()
    if href.startswith('//'):
        href = 'https:' + href
    parsed = urllib.parse.urlsplit(href)
    if 'duckduckgo.com' in (parsed.hostname or '') and parsed.path.startswith('/l/'):
        qs = urllib.parse.parse_qs(parsed.query)
        target = qs.get('uddg', [''])[0]
        if target:
            return target
    return href


def parse_duckduckgo_html(body: bytes, max_results: int = 8) -> list[dict]:
    """Extract normalized `{url, title, snippet}` entries from DuckDuckGo HTML results."""
    from .web import normalize_url

    text = body.decode('utf-8', errors='replace')
    results: list[dict] = []
    seen = set()
    # Match result links with class="result__a" and optional following snippet.
    link_re = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.I | re.S,
    )
    snippet_re = re.compile(
        r'<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>|<div[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
        re.I | re.S,
    )
    matches = list(link_re.finditer(text))
    for idx, match in enumerate(matches):
        raw_url = _decode_ddg_href(match.group(1))
        try:
            clean_url = normalize_url(raw_url)
        except ValueError:
            continue
        if clean_url in seen:
            continue
        seen.add(clean_url)
        title = ' '.join(re.sub(r'<[^>]+>', '', html_lib.unescape(match.group(2))).split())
        end_bound = matches[idx + 1].start() if idx + 1 < len(matches) else min(len(text), match.end() + 1500)
        chunk = text[match.end():end_bound]
        sm = snippet_re.search(chunk)
        snippet_raw = (sm.group(1) or sm.group(2) or '') if sm else ''
        snippet = ' '.join(re.sub(r'<[^>]+>', '', html_lib.unescape(snippet_raw)).split())
        results.append({'url': clean_url, 'title': title[:240], 'snippet': snippet[:400]})
        if len(results) >= max_results:
            break
    return results


def _http_call(url: str, headers: dict[str, str], timeout: float, data: bytes | None = None):
    take_request(url)
    req = urllib.request.Request(url, data=data, headers=headers, method='POST' if data is not None else 'GET')
    try:
        response = urllib.request.build_opener(NoRedirect).open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            rate_limited(url, exc.headers.get('Retry-After') if exc.headers else None)
        body = exc.read(65536) if exc.fp else b''
        return exc.code, exc.headers or {}, body
    with response:
        return response.status, response.headers or {}, response.read(MAX_RESPONSE_BYTES + 1)


def _search_wikipedia(query: str, max_results: int, timeout: float, transport=None) -> SearchResult:
    """Search English Wikipedia via the official free Wikimedia Action API."""
    params = {
        'action': 'query',
        'list': 'search',
        'srsearch': query,
        'format': 'json',
        'srlimit': min(15, max(1, max_results)),
    }
    url = WIKIPEDIA_API_ENDPOINT + '?' + urllib.parse.urlencode(params)
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    status, resp_headers, body = (
        transport('wikipedia', url, headers, None, timeout)
        if transport is not None
        else _http_call(url, headers, timeout)
    )
    if status == 429:
        rate_limited(url, resp_headers.get('Retry-After') if resp_headers else None)
        return SearchResult(provider='wikipedia', error='search_rate_limited')
    if status != 200:
        return SearchResult(provider='wikipedia', error=f'search_http_{status}')
    data = json.loads(body)
    items = ((data.get('query') or {}).get('search') or []) if isinstance(data, dict) else []
    out = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('title'), str):
            continue
        title = item['title'].strip()
        if not title:
            continue
        slug = urllib.parse.quote(title.replace(' ', '_'), safe='():,')
        snippet_raw = str(item.get('snippet', ''))
        snippet = ' '.join(re.sub(r'<[^>]+>', '', html_lib.unescape(snippet_raw)).split())
        out.append({
            'url': f'https://en.wikipedia.org/wiki/{slug}',
            'title': title[:240],
            'snippet': snippet[:400],
        })
        if len(out) >= max_results:
            break
    return SearchResult(results=out, provider='wikipedia', cost_usd=0.0)


def search_web(
    query: str,
    provider: str = 'auto',
    max_results: int = 8,
    country: str | None = None,
    timeout: float = 10.0,
    transport=None,
) -> SearchResult:
    """Run a unified global web search across DuckDuckGo, Wikipedia, SearXNG, Brave, Tavily, or Exa."""
    from .web import normalize_url

    requested_auto = (provider or 'auto').strip().casefold() == 'auto'
    chosen = resolve_search_provider(provider)
    if chosen == 'none':
        return SearchResult(provider='none', error='search_disabled')

    cost = _PROVIDER_COST_USD.get(chosen, 0.0)
    try:
        if chosen == 'wikipedia':
            return _search_wikipedia(query, max_results, timeout, transport)

        if chosen == 'duckduckgo':
            url = DDG_ENDPOINT + '?' + urllib.parse.urlencode({'q': query})
            headers = {'User-Agent': USER_AGENT, 'Accept': 'text/html'}
            if transport is not None:
                status, resp_headers, body = transport(chosen, url, headers, None, timeout)
            else:
                status, resp_headers, body = _http_call(url, headers, timeout)
            if status == 429:
                rate_limited(url, resp_headers.get('Retry-After') if resp_headers else None)
                if requested_auto:
                    fallback = _search_wikipedia(query, max_results, timeout, transport)
                    if not fallback.error:
                        return fallback
                return SearchResult(provider=chosen, error='search_rate_limited')
            if status == 202 or b'anomaly-modal' in body or b'bots use DuckDuckGo' in body:
                if requested_auto:
                    fallback = _search_wikipedia(query, max_results, timeout, transport)
                    if not fallback.error:
                        return fallback
                return SearchResult(provider=chosen, error='search_captcha_or_challenge')
            if status != 200:
                if requested_auto:
                    fallback = _search_wikipedia(query, max_results, timeout, transport)
                    if not fallback.error:
                        return fallback
                return SearchResult(provider=chosen, error=f'search_http_{status}')
            return SearchResult(results=parse_duckduckgo_html(body, max_results), provider=chosen, cost_usd=0.0)

        if chosen == 'searxng':
            base = os.environ.get('SEARXNG_BASE_URL', '').strip().rstrip('/')
            if not base:
                return SearchResult(provider=chosen, error='missing_searxng_url')
            url = f'{base}/search?' + urllib.parse.urlencode({'q': query, 'format': 'json'})
            headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
            status, _, body = transport(chosen, url, headers, None, timeout) if transport else _http_call(url, headers, timeout)
            if status != 200:
                return SearchResult(provider=chosen, error=f'search_http_{status}')
            data = json.loads(body)
            out = []
            for item in (data.get('results') or []):
                try:
                    clean_url = normalize_url(str(item.get('url', '')))
                except ValueError:
                    continue
                out.append({
                    'url': clean_url,
                    'title': str(item.get('title', ''))[:240],
                    'snippet': str(item.get('content', ''))[:400],
                })
                if len(out) >= max_results:
                    break
            return SearchResult(results=out, provider=chosen, cost_usd=0.0)

        if chosen == 'brave':
            api_key = os.environ.get('BRAVE_SEARCH_API_KEY', '').strip()
            if not api_key:
                return SearchResult(provider=chosen, error='missing_brave_api_key')
            params = {'q': query, 'count': min(20, max_results), 'safesearch': 'moderate'}
            if country and re.fullmatch(r'[A-Za-z]{2}', country):
                params['country'] = country.upper()
            url = ENDPOINT + '?' + urllib.parse.urlencode(params)
            headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json', 'X-Subscription-Token': api_key}
            status, resp_headers, body = transport(chosen, url, headers, None, timeout) if transport else _http_call(url, headers, timeout)
            if status == 429:
                rate_limited(url, resp_headers.get('Retry-After') if resp_headers else None)
                return SearchResult(provider=chosen, error='search_rate_limited')
            if status != 200:
                return SearchResult(provider=chosen, error=f'search_http_{status}')
            data = json.loads(body)
            out = []
            for item in ((data.get('web') or {}).get('results') or []):
                try:
                    clean_url = normalize_url(str(item.get('url', '')))
                except ValueError:
                    continue
                out.append({
                    'url': clean_url,
                    'title': str(item.get('title', ''))[:240],
                    'snippet': str(item.get('description', ''))[:400],
                })
                if len(out) >= max_results:
                    break
            return SearchResult(results=out, provider=chosen, cost_usd=cost)

        if chosen == 'tavily':
            api_key = os.environ.get('TAVILY_API_KEY', '').strip()
            if not api_key:
                return SearchResult(provider=chosen, error='missing_tavily_api_key')
            payload = json.dumps({'api_key': api_key, 'query': query, 'max_results': max_results}).encode('utf-8')
            headers = {'User-Agent': USER_AGENT, 'Content-Type': 'application/json', 'Accept': 'application/json'}
            status, _, body = transport(chosen, TAVILY_ENDPOINT, headers, payload, timeout) if transport else _http_call(TAVILY_ENDPOINT, headers, timeout, data=payload)
            if status != 200:
                return SearchResult(provider=chosen, error=f'search_http_{status}')
            data = json.loads(body)
            out = []
            for item in (data.get('results') or []):
                try:
                    clean_url = normalize_url(str(item.get('url', '')))
                except ValueError:
                    continue
                out.append({
                    'url': clean_url,
                    'title': str(item.get('title', ''))[:240],
                    'snippet': str(item.get('content', ''))[:400],
                })
                if len(out) >= max_results:
                    break
            return SearchResult(results=out, provider=chosen, cost_usd=cost)

        if chosen == 'exa':
            api_key = os.environ.get('EXA_API_KEY', '').strip()
            if not api_key:
                return SearchResult(provider=chosen, error='missing_exa_api_key')
            payload = json.dumps({'query': query, 'numResults': max_results, 'contents': {'text': {'maxCharacters': 400}}}).encode('utf-8')
            headers = {'User-Agent': USER_AGENT, 'Content-Type': 'application/json', 'Accept': 'application/json', 'x-api-key': api_key}
            status, _, body = transport(chosen, EXA_ENDPOINT, headers, payload, timeout) if transport else _http_call(EXA_ENDPOINT, headers, timeout, data=payload)
            if status != 200:
                return SearchResult(provider=chosen, error=f'search_http_{status}')
            data = json.loads(body)
            out = []
            for item in (data.get('results') or []):
                try:
                    clean_url = normalize_url(str(item.get('url', '')))
                except ValueError:
                    continue
                out.append({
                    'url': clean_url,
                    'title': str(item.get('title', ''))[:240],
                    'snippet': str(item.get('text', ''))[:400],
                })
                if len(out) >= max_results:
                    break
            return SearchResult(results=out, provider=chosen, cost_usd=cost)

        return SearchResult(provider=chosen, error=f'unknown_search_provider:{chosen}')
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        msg = str(exc)
        if msg in {'deadline_exhausted', 'global_request_budget_exhausted', 'input_request_budget_exhausted', 'host_rate_limited'}:
            return SearchResult(provider=chosen, error=msg)
        return SearchResult(provider=chosen, error=type(exc).__name__)


def discover_candidates(result, api_key, timeout=8, transport=None):
    """Search a company and town via Brave Search, returning URLs only for identity-gated fetching."""
    result['search_research'] = {
        'provider': 'brave', 'queries': 0, 'successful_queries': 0,
        'candidates': 0, 'errors': [],
    }
    address = next((claim.get('value') for claim in result.get('claims', [])
                    if claim.get('field') == 'registered_address'), {})
    town = ''
    if isinstance(address, dict):
        town = address.get('poststed') or address.get('kommune') or address.get('city') or ''
    country = (result.get('query') or {}).get('country') or ('NO' if result.get('source_mode') in ('live', None) and not result.get('query') else None)
    query = '"' + result['legal_identity']['name'].strip() + '"'
    if town:
        query += ' ' + str(town).strip()

    from .web import normalize_url
    from urllib.parse import urlsplit
    seen = {(item.get('kind'), item.get('value')) for item in result.get('candidates', [])
            if isinstance(item, dict)}
    seen_hosts = set()
    for candidate in result.get('candidates', []):
        if not isinstance(candidate, dict) or candidate.get('kind') != 'website' or not isinstance(candidate.get('value'), str):
            continue
        try:
            seen_hosts.add(urlsplit(normalize_url(candidate['value'])).hostname)
        except ValueError:
            continue

    queries = [query]
    social_found = any(kind == 'social_page' for kind, _ in seen)
    social_query_added = False
    while queries:
        current = queries.pop(0)

        def mark_request():
            result['search_research']['queries'] += 1

        def mark_success():
            result['search_research']['successful_queries'] += 1

        try:
            data = _fetch(current, api_key, timeout, transport, mark_request, mark_success, country=country or 'NO')
            web = data.get('web', {}) if isinstance(data, dict) else {}
            search_results = web.get('results', []) if isinstance(web, dict) else []
            if not isinstance(search_results, list):
                raise ValueError('invalid_search_response')
            for item in search_results:
                if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                    continue
                try:
                    url = normalize_url(item['url'])
                except ValueError:
                    continue
                host = urlsplit(url).hostname
                root_host = host[4:] if host.startswith('www.') else host
                kind = 'social_page' if root_host in SOCIAL_HOSTS else 'website'
                if kind == 'website' and host in seen_hosts:
                    continue
                key = (kind, url)
                if key in seen:
                    continue
                seen.add(key)
                if kind == 'website':
                    seen_hosts.add(host)
                else:
                    social_found = True
                result.setdefault('candidates', []).append({
                    'kind': kind, 'value': url, 'status': 'discovered',
                    'discovery_source': 'web_search',
                })
                result['search_research']['candidates'] += 1
        except urllib.error.HTTPError as exc:
            result['search_research']['errors'].append('search_http_' + str(exc.code))
        except (OSError, ValueError, TypeError) as exc:
            message = str(exc)
            known = re.fullmatch(r'search_(?:http_\d{3}|rate_limited|response_size_limit|invalid_search_response)', message)
            budget_error = message in {
                'deadline_exhausted', 'global_request_budget_exhausted',
                'input_request_budget_exhausted', 'host_rate_limited',
            }
            result['search_research']['errors'].append(message if known or budget_error else type(exc).__name__)
        if not queries and not social_found and result['search_research']['successful_queries'] and not social_query_added:
            social_query_added = True
            queries.append(query + ' Facebook Instagram LinkedIn')
    return result.get('candidates', [])
