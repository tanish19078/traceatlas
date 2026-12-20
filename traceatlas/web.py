"""Opt-in public website research with exact-entity publication gates."""
from __future__ import annotations
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import zlib
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

USER_AGENT = 'TraceAtlas'
MAX_BYTES = 2_500_000
ORG_PATTERN = re.compile(
    r'\b(?:(?:organisasjonsnummer|organisasjonsnr|org\.?\s*(?:nr|nummer)\.?)\s*[:.]?\s*(?:NO\s*)?|NO\s+(?=\d{3}[ .]?\d{3}[ .]?\d{3}(?!\d)\s*MVA\b))(\d{3}[ .]?\d{3}[ .]?\d{3})(?!\d)',
    re.I,
)
PRIORITIES = (
    'nyheter', 'news', 'newsroom', 'blogg', 'blog', 'aktuelt', 'press',
    'about', 'om-oss', 'company', 'leadership', 'team', 'executives',
    'investors', 'products', 'platform', 'pricing',
    'karriere', 'careers', 'jobs', 'kontakt', 'contact', 'imprint', 'impressum',
)
NEWS_INDEXES = {'news', 'newsroom', 'nyheter', 'blog', 'blogg', 'aktuelt', 'press', 'pressemeldinger', 'artikler', 'innlegg', 'presse', 'nyhetsarkiv'}
JOB_INDEXES = {'jobs', 'careers', 'karriere', 'jobb', 'stillinger', 'ledige-stillinger'}
SOCIAL_HOSTS = {'facebook.com', 'instagram.com', 'linkedin.com', 'x.com', 'twitter.com', 'youtube.com'}
_HOSTS = {}
_HOSTS_LOCK = threading.Lock()


class AccessError(ValueError):
    pass


def normalize_url(value):
    if not isinstance(value, str) or not value.strip():
        raise AccessError('missing_url')
    value = value.strip()
    if '://' not in value:
        value = 'https://' + value
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise AccessError('https_public_urls_only')
    host = (parsed.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
    if not host or any(ord(c) < 33 for c in value) or '%' in host or '\\' in value:
        raise AccessError('invalid_url')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise AccessError('ip_literals_not_allowed')
    if '.' not in host or host.endswith(('.local', '.localhost', '.internal', '.invalid')):
        raise AccessError('non_public_hostname')
    if len(host) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in host.split('.')):
        raise AccessError('invalid_hostname')
    return urlunsplit(('https', host, parsed.path or '/', parsed.query, ''))


def _news_index(url):
    path = urlsplit(url).path.rstrip('/')
    return bool(path) and path.rsplit('/', 1)[-1].casefold() in NEWS_INDEXES


def _job_index(url):
    path = urlsplit(url).path.rstrip('/')
    return bool(path) and path.rsplit('/', 1)[-1].casefold() in JOB_INDEXES


def _link_priority(href):
    value = href.casefold()
    return min((PRIORITIES.index(word) for word in PRIORITIES if word in value), default=len(PRIORITIES))


def _story_link_priority(href):
    priority = _link_priority(href)
    return priority if priority < len(PRIORITIES) else -1


def _detail_link_allowed(href):
    parsed = urlsplit(href)
    tail = parsed.path.rstrip('/').rsplit('/', 1)[-1].casefold()
    if not tail or tail in {
        'about', 'om-oss', 'contact', 'kontakt', 'privacy', 'personvern',
        'terms', 'vilkar', 'search', 'sok',
    }:
        return False
    if re.search(r'\.(?:css|js|jpe?g|png|gif|svg|webp|ico|pdf|zip)$', tail):
        return False
    return not any(key in parse_qs(parsed.query) for key in ('q', 'query', 'search'))


def public_addresses(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise AccessError('non_public_address')
    return addresses


class PinnedHTTPS(http.client.HTTPSConnection):
    """Connect to the checked DNS answer while preserving TLS hostname checks."""
    def connect(self):
        addresses = public_addresses(self.host)
        last_error = None
        for family, kind, protocol, _, address in addresses:
            raw = socket.socket(family, kind, protocol)
            try:
                raw.settimeout(self.timeout)
                raw.connect(address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as exc:
                raw.close()
                last_error = exc
            except BaseException:
                raw.close()
                raise
        raise last_error


def _get_page_with_location(url, deadline):
    url = normalize_url(url)
    parsed = urlsplit(url)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AccessError('deadline_exhausted')
    context = ssl.create_default_context()
    context.set_alpn_protocols(['http/1.1'])
    conn = PinnedHTTPS(parsed.hostname, timeout=min(8, remaining), context=context)
    try:
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        conn.request('GET', path, headers={
            'User-Agent': USER_AGENT + '/0.7 (+https://github.com/tanish19078/traceatlas)',
            'Accept': 'text/html,text/plain',
            'Accept-Encoding': 'gzip, identity',
            'Connection': 'close',
        })
        response = conn.getresponse()
        if response.status == 429:
            from .network import rate_limited
            rate_limited(url, response.getheader('Retry-After'))
        content = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AccessError('deadline_exhausted')
            if conn.sock:
                conn.sock.settimeout(min(8, remaining))
            chunk = response.read1(min(65536, MAX_BYTES + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
            if len(content) > MAX_BYTES:
                raise AccessError('response_size_limit')
        raw_bytes = bytes(content)
        encoding = (response.getheader('Content-Encoding') or '').strip().casefold()
        if encoding == 'gzip' and raw_bytes:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                decoded = decompressor.decompress(raw_bytes, MAX_BYTES + 1)
                if len(decoded) > MAX_BYTES or decompressor.unconsumed_tail:
                    raise AccessError('response_size_limit')
                tail = decompressor.flush()
                if len(decoded) + len(tail) > MAX_BYTES:
                    raise AccessError('response_size_limit')
                raw_bytes = decoded + tail
            except zlib.error as exc:
                raise AccessError('html_unavailable') from exc
        return response.status, response.getheader('Content-Type', ''), raw_bytes, response.getheader('Location')
    finally:
        conn.close()


def get_page(url, deadline):
    return _get_page_with_location(url, deadline)[:3]


class Document(HTMLParser):
    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.parts, self.links, self.link_items, self.hidden = [], [], [], 0
        self.json_ld, self.ld_buffer = [], None
        self.publication_dates = []
        self.site_descriptions = []
        self.og_metadata = {}
        self.title = ''
        self.article_publication_dates = []
        self.headings, self.heading_parts, self.heading_tag = [], [], None
        self.article_headings = []
        self.article_texts, self.article_parts, self.article_depth = [], [], 0
        self._link_href, self._link_parts = None, []
        self.feed(body.decode('utf-8', errors='replace'))
        self.text = ' '.join(' '.join(self.parts).split())

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in ('title', 'h1') and not self.hidden:
            self.heading_tag, self.heading_parts = tag, []
        if tag == 'article' and not self.hidden:
            if self.article_depth == 0:
                self.article_parts = []
            self.article_depth += 1
        if tag == 'meta' and not self.hidden and (attributes.get('property') or attributes.get('name') or '').casefold() in ('article:published_time', 'datepublished'):
            self.publication_dates.append(attributes.get('content'))
        if tag == 'meta' and not self.hidden:
            key = (attributes.get('name') or attributes.get('property') or '').casefold()
            if key in ('description', 'og:description', 'twitter:description'):
                self.site_descriptions.append(attributes.get('content'))
            if key in ('og:title', 'og:description', 'og:site_name') and attributes.get('content'):
                self.og_metadata[key] = ' '.join(str(attributes['content']).split())
        if tag == 'time' and not self.hidden and self.article_depth and attributes.get('datetime'):
            self.article_publication_dates.append(attributes['datetime'])
        if tag == 'script' and not self.hidden and (attributes.get('type') or '').casefold() == 'application/ld+json' and len(self.json_ld) < 100:
            self.ld_buffer = []
        if tag in ('script', 'style', 'noscript', 'template'):
            self.hidden += 1
        if tag == 'a' and not self.hidden:
            href = dict(attrs).get('href')
            if href:
                self.links.append(href)
                self._link_href, self._link_parts = href, []

    def handle_endtag(self, tag):
        if tag == 'a' and self._link_href is not None:
            anchor = ' '.join(' '.join(self._link_parts).split())
            self.link_items.append((self._link_href, anchor))
            self._link_href, self._link_parts = None, []
        if tag == self.heading_tag:
            heading = ' '.join(' '.join(self.heading_parts).split())
            self.headings.append(heading)
            if tag == 'title' and not self.title:
                self.title = heading
            if tag == 'h1' and self.article_depth:
                self.article_headings.append(heading)
            self.heading_tag = None
        if tag == 'article' and self.article_depth:
            self.article_depth -= 1
            if self.article_depth == 0 and len(self.article_texts) < 20:
                self.article_texts.append(' '.join(' '.join(self.article_parts).split()))
        if tag == 'script' and self.ld_buffer is not None:
            try:
                self.json_ld.append(json.loads(''.join(self.ld_buffer), parse_constant=lambda value: (_ for _ in ()).throw(ValueError('nonfinite_json'))))
            except (ValueError, RecursionError):
                self.json_ld.append(None)
            self.ld_buffer = None
        if tag in ('script', 'style', 'noscript', 'template'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if self.ld_buffer is not None:
            self.ld_buffer.append(data)
        if not self.hidden:
            self.parts.append(data)
            if self.heading_tag:
                self.heading_parts.append(data)
            if self.article_depth:
                self.article_parts.append(data)
            if self._link_href is not None:
                self._link_parts.append(data)


def normalize_name(value):
    cleaned = value.casefold()
    cleaned = re.sub(r'\ba\s*/\s*s\s*a\b', 'asa', cleaned)
    cleaned = re.sub(r'\ba\s*/\s*s\b', 'as', cleaned)
    cleaned = re.sub(r'\ba\s*\.\s*s\.?(?=\W|$)', 'as', cleaned)
    return ' '.join(re.findall(r'\w+', cleaned))


def verify_identity(document, number, legal_name):
    matches = list(ORG_PATTERN.finditer(document.text))
    numbers = {re.sub(r'\D', '', match.group(1)) for match in matches}
    if numbers != {number}:
        return None
    for match in matches:
        neighborhood = document.text[max(0, match.start()-400):match.end()+400]
        # Exact legal-name token sequence is required in the same local context.
        name = normalize_name(legal_name)
        if not name or not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', normalize_name(neighborhood)):
            continue
        return [match.start(), match.end()]
    return None


def _schema_owners(document):
    from .jobs import schema_nodes
    nodes = [node for block in document.json_ld for _, node in schema_nodes(block)]
    by_id = {node['@id']: node for node in nodes if isinstance(node.get('@id'), str)}
    owners = []
    for node in nodes:
        types = node.get('@type', [])
        types = types if isinstance(types, list) else [types]
        type_names = [kind.rsplit('/', 1)[-1].split(':')[-1] for kind in types if isinstance(kind, str)]
        if any(kind in ('Organization', 'Corporation', 'LocalBusiness') for kind in type_names) or 'taxID' in node or 'vatID' in node:
            owners.append(node)
        if 'WebSite' in type_names and 'publisher' in node:
            publisher = node['publisher']
            if isinstance(publisher, dict) and set(publisher) == {'@id'}:
                publisher = by_id.get(publisher['@id'])
            owners.append(publisher)
    return owners


def _has_ownership_conflict(document, number, legal_name):
    page_numbers = {re.sub(r'\D', '', match.group(1)) for match in ORG_PATTERN.finditer(document.text)}
    if page_numbers and page_numbers != {number}:
        return True
    owners = _schema_owners(document)
    name = normalize_name(legal_name)
    if owners:
        for owner in owners:
            if not isinstance(owner, dict) or not isinstance(owner.get('legalName', owner.get('name')), str) or normalize_name(owner.get('legalName', owner.get('name'))) != name:
                return True
            tax_id = owner.get('taxID', owner.get('vatID'))
            if tax_id is not None and (not isinstance(tax_id, str) or re.sub(r'\D', '', tax_id) != number):
                return True
        return False
    headings = [normalize_name(value) for value in document.headings if value.strip()]
    if any(re.search(r'\b(?:group|holding|konsern|konsernet)\b', heading) for heading in headings):
        return True
    if re.search(r'\b(?:group website|our subsidiaries|group companies|våre selskaper|konsernets nettside)\b', document.text, re.I):
        return True
    return False


def verify_site_owner(document, number, legal_name, require_owner=False):
    """A subsidiary in a group's footer does not establish site ownership."""
    page_numbers = {re.sub(r'\D', '', match.group(1)) for match in ORG_PATTERN.finditer(document.text)}
    if page_numbers and page_numbers != {number}:
        return None
    proof = verify_identity(document, number, legal_name)
    if proof is None:
        expected = normalize_name(legal_name)
        for heading in document.headings:
            if normalize_name(heading) == expected:
                start = document.text.find(heading)
                if start >= 0:
                    proof = [start, start + len(heading)]
                    break
    if proof is None:
        tokens = normalize_name(legal_name).split()
        if tokens:
            token_patterns = [r'(?:a\s*[/.]?\s*s\.?)' if token == 'as' else re.escape(token) for token in tokens]
            exact_name = r'[\W_]+'.join(token_patterns)
            match = re.search(r'(?<!\w)' + exact_name + r'(?!\w)', document.text, re.I)
            if match:
                proof = [match.start(), match.end()]
    if proof is None:
        matches = list(ORG_PATTERN.finditer(document.text))
        numbers = {re.sub(r'\D', '', match.group(1)) for match in matches}
        if numbers == {number}:
            proof = [matches[0].start(), matches[0].end()]
    if proof is None:
        return None
    owners = _schema_owners(document)
    name = normalize_name(legal_name)
    owner_verified = False
    if owners:
        for owner in owners:
            if not isinstance(owner, dict) or not isinstance(owner.get('legalName', owner.get('name')), str) or normalize_name(owner.get('legalName', owner.get('name'))) != name:
                return None
            tax_id = owner.get('taxID', owner.get('vatID'))
            if tax_id is not None and (not isinstance(tax_id, str) or re.sub(r'\D', '', tax_id) != number):
                return None
        owner_verified = True
    else:
        headings = [normalize_name(value) for value in document.headings if value.strip()]
        if any(re.search(r'\b(?:group|holding|konsern|konsernet)\b', heading) for heading in headings):
            return None
        if re.search(r'\b(?:group website|our subsidiaries|group companies|våre selskaper|konsernets nettside)\b', document.text, re.I):
            return None
    if require_owner and page_numbers != {number} and not owner_verified:
        return None
    return proof


def extract_website_description(document, number, legal_name, source_url, evidence_id):
    if verify_site_owner(document, number, legal_name) is None:
        return []
    values = {' '.join(value.split()) for value in document.site_descriptions
              if isinstance(value, str) and value.strip()}
    if len(values) != 1:
        return []
    value = next(iter(values))
    if not 40 <= len(value) <= 320 or normalize_name(value) == normalize_name(legal_name):
        return []
    subject = 'company_description:' + source_url
    return [{'id': hashlib.sha256((number + subject + value).encode()).hexdigest(),
             'field': 'company_description', 'subject': subject, 'value': value,
             'evidence_id': evidence_id, 'reporting_period': None, 'effective_date': None,
             'extraction_method': 'company_meta_description_v1'}]


def verify_social_identity(document, number, legal_name):
    """Accept a public social profile only with an exact legal-name or org-number match."""
    text = document.text
    number_matches = list(ORG_PATTERN.finditer(text))
    numbers = {re.sub(r'\D', '', match.group(1)) for match in number_matches}
    if numbers:
        if numbers != {number}:
            return None
        return [number_matches[0].start(), number_matches[0].end()]
    expected = normalize_name(legal_name)
    if not expected:
        return None
    for heading in document.headings:
        normalized_heading = normalize_name(heading)
        if normalized_heading == expected or re.search(r'(?<!\w)' + re.escape(expected) + r'(?!\w)', normalized_heading):
            position = text.find(heading)
            if position >= 0:
                return [position, position + len(heading)]
    return None


class SiteSession:
    def __init__(self, origin, deadline, request_limit=6, transport=get_page):
        self.origin, self.deadline, self.limit, self.transport = origin, deadline, request_limit, transport
        self.requests, self.last_request = 0, 0.0
        self._last_location = None
        host = urlsplit(origin).hostname
        with _HOSTS_LOCK:
            self.gate = _HOSTS.setdefault(host, [threading.Lock(), 0.0, 1.0])
        self.parser = RobotFileParser()
        self.delay = 1.0
        status, _, body = self._get(urljoin(origin, '/robots.txt'))
        if status == 404:
            self.parser.parse(['User-agent: *', 'Disallow:'])
        elif status == 200:
            self.parser.parse(body.decode('utf-8', errors='replace').splitlines())
        elif status in (301, 302, 303, 307, 308) and self._last_location:
            target = urljoin(origin, self._last_location)
            target_parts = urlsplit(target)
            origin_parts = urlsplit(origin)
            if target_parts.hostname and target_parts.hostname != origin_parts.hostname:
                error = AccessError('redirect_requires_new_candidate')
                if target_parts.path.rstrip('/').casefold().endswith('/robots.txt'):
                    error.redirect_url = urlunsplit(('https', target_parts.hostname, '/', '', ''))
                else:
                    error.redirect_url = target
                error.requests = self.requests
                raise error
            error = AccessError('robots_unavailable')
            error.requests = self.requests
            raise error
        else:
            error = AccessError('robots_unavailable')
            error.requests = self.requests
            raise error
        self.delay = max(1.0, float(self.parser.crawl_delay(USER_AGENT) or 0))
        rate = self.parser.request_rate(USER_AGENT)
        if rate and rate.requests > 0:
            self.delay = max(self.delay, rate.seconds / rate.requests)

    def _get(self, url):
        if self.requests >= self.limit:
            raise AccessError('request_budget_exhausted')
        # Serialize all requests to one host across batch workers. The strictest
        # observed robots delay remains in effect for the process lifetime.
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not self.gate[0].acquire(timeout=remaining):
            raise AccessError('deadline_exhausted')
        try:
            self.gate[2] = max(self.gate[2], self.delay)
            wait = max(0, self.gate[2] - (time.monotonic() - self.gate[1]))
            if time.monotonic() + wait >= self.deadline:
                raise AccessError('deadline_exhausted')
            if wait:
                time.sleep(wait)
            from .network import take_request
            take_request(url, self.deadline)
            self.requests += 1
            self.last_request = self.gate[1] = time.monotonic()
            try:
                if self.transport is get_page:
                    status, mime, body, location = _get_page_with_location(url, self.deadline)
                    self._last_location = location
                    response = (status, mime, body)
                else:
                    self._last_location = None
                    response = self.transport(url, self.deadline)
                if response[0] == 429 and self.transport is not get_page:
                    from .network import rate_limited
                    rate_limited(url)
                return response
            except Exception as exc:
                exc.requests = self.requests
                raise
        finally:
            self.gate[0].release()

    def page(self, url):
        url = normalize_url(url)
        if urlsplit(url).netloc != urlsplit(self.origin).netloc:
            raise AccessError('cross_domain_url')
        if not self.parser.can_fetch(USER_AGENT, url):
            raise AccessError('robots_disallowed')
        status, mime, body = self._get(url)
        if status in (301,302,303,307,308):
            error = AccessError('redirect_requires_new_candidate')
            if self._last_location:
                error.redirect_url = urljoin(url, self._last_location)
            raise error
        if status in (401,403,429):
            raise AccessError('source_blocked')
        if status != 200 or 'text/html' not in mime.casefold():
            raise AccessError('html_unavailable')
        return body


def verify_global_company_page(document, entity_name, domain=None, registry_id=None):
    """Verify relevance of an international web page by normalized name, domain, or registry ID."""
    from .entity import normalize_company_name, strip_legal_suffix

    text = document.text
    if registry_id and len(str(registry_id)) >= 6:
        digits = re.sub(r'\D', '', str(registry_id))
        if digits and digits in re.sub(r'\D', '', text):
            pos = text.find(str(registry_id))
            if pos >= 0:
                return [pos, pos + len(str(registry_id))]
    if entity_name:
        expected_full = normalize_company_name(entity_name)
        expected_core = strip_legal_suffix(entity_name)
        for heading in document.headings + [document.og_metadata.get('og:site_name', '')]:
            if not heading:
                continue
            norm_h = normalize_company_name(heading)
            if expected_core and re.search(r'(?<!\w)' + re.escape(expected_core) + r'(?!\w)', norm_h):
                pos = text.find(heading)
                return [pos, pos + len(heading)] if pos >= 0 else [0, min(len(text), 80)]
        doc_norm = normalize_company_name(text)
        for cand in (expected_full, expected_core):
            if cand and len(cand) >= 2 and re.search(r'(?<!\w)' + re.escape(cand) + r'(?!\w)', doc_norm):
                m = re.search(re.escape(cand.split()[0]), text, re.I)
                if m:
                    return [m.start(), min(len(text), m.start() + len(cand))]
                return [0, min(len(text), 80)]
    if domain and text:
        return [0, min(len(text), 80)]
    return None


def _website_guesses(result):
    import unicodedata
    from .entity import strip_legal_suffix

    legal_name = result['legal_identity']['name']
    query = result.get('query') or {}
    country = (query.get('country') or '').upper()
    if not country:
        # Preserve legacy Norwegian domain guesses when no global query country is specified.
        from .models import valid_org
        if not query or valid_org(result.get('organisation_number', '')):
            country = 'NO'
    def slug(value):
        normalized = unicodedata.normalize('NFKD', str(value).casefold().replace('æ', 'ae').replace('ø', 'o').replace('å', 'a'))
        return ''.join(c for c in normalized if c.isascii() and c.isalnum())
    if country == 'NO':
        words = normalize_name(legal_name).split()
        words = [word for word in words if word not in {'as', 'asa', 'da', 'sa', 'nuf', 'ba'}]
        address = next((claim['value'] for claim in result['claims'] if claim['field'] == 'registered_address'), {})
        town = address.get('poststed') or address.get('kommune') if isinstance(address, dict) else ''
        name = slug(' '.join(words))
        place = slug(town) if town else ''
        hosts = ['www.' + name + '.no', name + '.no']
        if place:
            hosts.append(name + '-' + place + '.no')
        return list(dict.fromkeys(host for host in hosts if 3 <= len(host) <= 253))[:3]
    core = slug(strip_legal_suffix(legal_name) or legal_name)
    tld_map = {'GB': 'co.uk', 'DE': 'de', 'FR': 'fr', 'SE': 'se', 'NL': 'nl', 'IN': 'in', 'NO': 'no'}
    hosts = ['www.' + core + '.com', core + '.com']
    local_tld = tld_map.get(country)
    if local_tld:
        hosts.append(core + '.' + local_tld)
    else:
        hosts.append(core + '.io')
    return list(dict.fromkeys(host for host in hosts if 3 <= len(host) <= 253))[:3]


IDENTITY_SUBPAGES = ('kontakt', 'contact', 'om-oss', 'about', 'company', 'imprint', 'impressum', 'personvern', 'privacy')


def _identity_subpage_links(base_url, links):
    base_netloc = urlsplit(base_url).netloc
    scored = []
    seen = {normalize_url(base_url)}
    for href in links[:50]:
        if not href or href.startswith(('mailto:', 'tel:', '#')):
            continue
        try:
            candidate_url = normalize_url(urljoin(base_url, href))
        except ValueError:
            continue
        if candidate_url in seen or urlsplit(candidate_url).netloc != base_netloc:
            continue
        path = urlsplit(candidate_url).path.casefold()
        rank = next((idx for idx, word in enumerate(IDENTITY_SUBPAGES) if word in path), None)
        if rank is None:
            continue
        seen.add(candidate_url)
        scored.append((rank, candidate_url))
    scored.sort(key=lambda item: item[0])
    return [url for _, url in scored[:2]]


_TRACKING_PARAMS = {'fbclid', 'gclid', 'ref', 'igsh', 'igshid', 'si'}


def normalize_social_url(value):
    url = normalize_url(value)
    parsed = urlsplit(url)
    path = parsed.path.rstrip('/') or '/'
    query_items = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.casefold().startswith('utm_') and k.casefold() not in _TRACKING_PARAMS
    ]
    return urlunsplit(('https', parsed.hostname, path, urlencode(query_items), ''))


def _is_social_profile_url(url):
    path = urlsplit(url).path.rstrip('/').casefold()
    return not any(part in path for part in ('/sharer', '/share', '/intent/', '/watch', '/shorts/'))


def _enrich_social(result, links, base_url, allowed_domains, deadline, session_factory, discover, evidence_ids, social_link_sources=None):
    blobs = []
    requests = failed_requests = 0
    policy = 'opt_in_verified_site_or_search_result_and_robots' if discover else 'reviewed_domain_allowlist_and_robots'
    seen = set()
    social_link_sources = social_link_sources or {}
    candidates = [item for item in result.get('candidates', []) if item.get('kind') == 'social_page']
    links.extend(item['value'] for item in candidates if isinstance(item.get('value'), str))
    emitted_subjects = {claim.get('subject') for claim in result.get('claims', [])}
    verified_count = 0
    attempted = 0
    for href in links:
        if verified_count >= 3 or attempted >= 3:
            break
        candidate_session = None
        counted_requests = False
        social_url = None
        try:
            social_url = normalize_social_url(urljoin(base_url or '', href))
            social_host = urlsplit(social_url).hostname
            root_host = social_host[4:] if social_host.startswith('www.') else social_host
            if root_host not in SOCIAL_HOSTS or not _is_social_profile_url(social_url) or (social_host not in allowed_domains and not discover) or social_url in seen:
                continue
            seen.add(social_url)
            attempted += 1
            candidate_session = session_factory(social_url, deadline)
            social_body = candidate_session.page(social_url)
            requests += candidate_session.requests
            counted_requests = True
            social_doc = Document(social_body)
            proof = verify_social_identity(social_doc, result['organisation_number'], result['legal_identity']['name'])
            candidate = next((item for item in candidates if item.get('value') == social_url), None)
            if not proof:
                if candidate:
                    candidate['status'] = 'rejected'
                continue
            key = hashlib.sha256(social_body).hexdigest()
            if key in evidence_ids:
                continue
            evidence_ids.add(key)
            verified_count += 1
            if candidate:
                candidate['status'] = 'verified'
            else:
                result.setdefault('candidates', []).append({
                    'kind': 'social_page', 'value': social_url, 'status': 'verified',
                    'discovery_source': 'company_website_link',
                })
            retrieved_at = datetime.now(timezone.utc).isoformat()
            result['evidence'].append({
                'id': key, 'source_url': social_url, 'retrieved_at': retrieved_at,
                'content_sha256': key, 'snapshot_path': 'snapshots/' + key + '.html',
                'source_class': 'verified_social_page', 'extractor_version': 'social_identity_v1',
                'identity_span': proof, 'legal_name': result['legal_identity']['name'],
                'organisation_number': result['organisation_number'], 'synthetic': False,
                'access_policy': policy,
            })
            subject = 'social_pages:' + social_url
            if subject not in emitted_subjects:
                emitted_subjects.add(subject)
                result['claims'].append({
                    'id': hashlib.sha256((result['organisation_number'] + 'social_pages' + social_url).encode()).hexdigest(),
                    'field': 'social_pages', 'subject': subject, 'value': social_url,
                    'evidence_id': key, 'text_span': list(proof), 'reporting_period': None,
                    'effective_date': None, 'extraction_method': 'social_identity_v1',
                })
            result['availability']['social_pages'] = {'state': 'available'}
            blobs.append((social_body, '.html'))
        except (AccessError, OSError, ValueError, http.client.HTTPException) as exc:
            if candidate_session is None:
                failed_requests += getattr(exc, 'requests', 0)
            elif not counted_requests:
                requests += candidate_session.requests
            if (social_url and social_url in social_link_sources
                    and isinstance(exc, AccessError)
                    and str(exc) in {'source_blocked', 'robots_disallowed', 'robots_unavailable', 'redirect_requires_new_candidate'}):
                source_evidence_id = social_link_sources[social_url]
                subject = 'social_pages:' + social_url
                if subject not in emitted_subjects:
                    emitted_subjects.add(subject)
                    verified_count += 1
                    candidate = next((item for item in candidates if item.get('value') == social_url), None)
                    if candidate:
                        candidate['status'] = 'verified'
                    else:
                        result.setdefault('candidates', []).append({
                            'kind': 'social_page', 'value': social_url, 'status': 'verified',
                            'discovery_source': 'company_website_link',
                        })
                    result['claims'].append({
                        'id': hashlib.sha256((result['organisation_number'] + 'social_pages' + social_url).encode()).hexdigest(),
                        'field': 'social_pages', 'subject': subject, 'value': social_url,
                        'evidence_id': source_evidence_id, 'reporting_period': None,
                        'effective_date': None, 'extraction_method': 'verified_website_social_link_v1',
                    })
                    result['availability']['social_pages'] = {'state': 'available'}
                continue
            candidate = next((item for item in candidates if item.get('value') == href), None)
            if candidate:
                candidate['status'] = 'rejected'
    if verified_count == 0 and (base_url or candidates):
        result['availability']['social_pages'] = {
            'state': 'not_available',
            'reason': ('no_exact_social_identity_on_checked_candidates' if attempted
                       else 'no_social_profile_link_on_verified_site'),
        }
    return blobs, requests + failed_requests


def _apex_host(host):
    return host[4:] if host and host.startswith('www.') else host


def enrich(result, allowed_domains, deadline, session_factory=SiteSession, discover=False):
    """Verify company sites and linked or search-discovered social profiles."""
    blobs = []
    result['website_research'] = {'requests': 0, 'pages_verified': 0, 'errors': []}
    number = result['organisation_number']
    legal_name = result['legal_identity']['name']
    website_policy = 'opt_in_website_research_and_robots' if discover else 'reviewed_domain_allowlist_and_robots'
    session = None
    sessions = []
    social_requests = 0
    failed_session_requests = 0
    try:
        candidates = [candidate for candidate in result['candidates'] if candidate['kind'] == 'website']
        social_links = []
        added_guesses = False
        if not candidates and discover:
            candidates = [
                {'kind': 'website', 'value': host, 'status': 'discovered',
                 'discovery_source': 'name_town_guess'}
                for host in _website_guesses(result)
            ]
            result['candidates'].extend(candidates)
            added_guesses = True
        social_candidates = [item for item in result.get('candidates', []) if item.get('kind') == 'social_page']
        if not candidates and not social_candidates:
            return blobs
        verified = None
        seen_candidate_urls = set()
        redirects_followed = 0
        attempts = 0
        index = 0
        while index < len(candidates) and attempts < 6:
            candidate = candidates[index]
            index += 1
            candidate_session = None
            try:
                candidate_url = normalize_url(candidate['value'])
                if candidate_url in seen_candidate_urls:
                    continue
                seen_candidate_urls.add(candidate_url)
                candidate_host = urlsplit(candidate_url).hostname
                if candidate_host not in allowed_domains and not discover:
                    result['website_research']['errors'].append('domain_not_in_reviewed_allowlist')
                    continue
                attempts += 1
                candidate_session = session_factory(candidate_url, deadline)
                sessions.append(candidate_session)
                candidate_body = candidate_session.page(candidate_url)
                candidate_doc = Document(candidate_body)
                strict_owner = candidate.get('discovery_source') in {
                    'name_town_guess', 'web_search', 'redirect'
                }
                candidate_proof = verify_site_owner(
                    candidate_doc, number, legal_name, require_owner=strict_owner)
                if candidate_proof:
                    candidate['status'] = 'verified'
                    verified = (candidate_url, candidate_body, candidate_doc,
                                candidate_proof, candidate_session, strict_owner, [])
                    break
                if not _has_ownership_conflict(candidate_doc, number, legal_name):
                    for sub_url in _identity_subpage_links(candidate_url, candidate_doc.links):
                        sub_body = candidate_session.page(sub_url)
                        sub_doc = Document(sub_body)
                        sub_proof = verify_site_owner(sub_doc, number, legal_name, require_owner=strict_owner)
                        if sub_proof:
                            candidate['status'] = 'verified'
                            verified = (sub_url, sub_body, sub_doc, sub_proof,
                                        candidate_session, strict_owner, candidate_doc.links)
                            break
                    if verified:
                        break
                candidate['status'] = 'rejected'
            except (AccessError, OSError, ValueError, http.client.HTTPException) as exc:
                if candidate_session is None:
                    failed_session_requests += getattr(exc, 'requests', 0)
                if (discover and isinstance(exc, AccessError)
                        and str(exc) == 'redirect_requires_new_candidate'
                        and getattr(exc, 'redirect_url', None)
                        and redirects_followed < 2):
                    try:
                        redirect_target = normalize_url(exc.redirect_url)
                        if redirect_target not in seen_candidate_urls:
                            redirects_followed += 1
                            same_apex = _apex_host(urlsplit(redirect_target).hostname) == _apex_host(candidate_host)
                            redirect_source = candidate.get('discovery_source') if same_apex else 'redirect'
                            redirect_candidate = {
                                'kind': 'website', 'value': redirect_target,
                                'status': 'discovered',
                                **({'discovery_source': redirect_source} if redirect_source else {}),
                            }
                            candidates.insert(index, redirect_candidate)
                            result['candidates'].append(redirect_candidate)
                            continue
                    except ValueError:
                        pass
                result['website_research']['errors'].append(str(exc) if isinstance(exc, AccessError) else type(exc).__name__)
            if index == len(candidates) and not verified and discover and not added_guesses:
                added_guesses = True
                for host in _website_guesses(result):
                    guess = {'kind': 'website', 'value': host, 'status': 'discovered', 'discovery_source': 'name_town_guess'}
                    candidates.append(guess)
                    result['candidates'].append(guess)
        if not verified:
            result['availability']['website_identity'] = {'state': 'ambiguous' if sessions else 'not_available', 'reason': 'exact_entity_proof_not_found' if sessions else 'website_candidate_unavailable'}
        evidence_ids = {item['id'] for item in result['evidence']}
        social_link_sources = {}
        if verified:
            url, body, document, proof, session, strict_owner, extra_links = verified
            host = urlsplit(url).hostname
            pages = [(url, body, document, proof)]
            seen = {url}
            seed_links = list(dict.fromkeys(extra_links[:30] + document.links[:30]))
            root_links = [href for href in seed_links if _link_priority(href) < len(PRIORITIES)]
            news_indexes, job_indexes, other_links = [], [], []
            news_details, job_details = [], []
            if _news_index(url):
                news_details.extend((url, href) for href in document.links[:30]
                                    if href and not href.startswith(('mailto:', 'tel:', '#')))
            elif _job_index(url):
                job_details.extend((url, href) for href in document.links[:30]
                                   if href and not href.startswith(('mailto:', 'tel:', '#')))
            else:
                for href in sorted(root_links, key=_link_priority):
                    candidate_url = urljoin(url, href)
                    if _news_index(candidate_url):
                        news_indexes.append((url, href))
                    elif _job_index(candidate_url):
                        job_indexes.append((url, href))
                    else:
                        other_links.append((url, href))

            followup_attempts = 0

            def crawl(base_url, href):
                nonlocal followup_attempts
                if followup_attempts >= 4:
                    return None
                try:
                    page_url = normalize_url(urljoin(base_url, href))
                    if page_url in seen or urlsplit(page_url).netloc != host:
                        return None
                    seen.add(page_url)
                    followup_attempts += 1
                    page_body = session.page(page_url)
                    page_doc = Document(page_body)
                    page_proof = verify_site_owner(page_doc, number, legal_name)
                    if page_proof:
                        pages.append((page_url, page_body, page_doc, page_proof))
                        return page_url, page_doc
                except (AccessError, OSError, ValueError, http.client.HTTPException) as exc:
                    result['website_research']['errors'].append(str(exc) if isinstance(exc, AccessError) else type(exc).__name__)
                return None

            # Give news and careers one index attempt each before either family
            # can consume the remaining site budget with detail pages.
            for base_url, href in news_indexes[:1] + job_indexes[:1]:
                crawled = crawl(base_url, href)
                if not crawled:
                    continue
                page_url, page_doc = crawled
                links = [link for link in page_doc.links[:30]
                         if link and not link.startswith(('mailto:', 'tel:', '#'))
                         and _detail_link_allowed(link)]
                links.sort(key=_story_link_priority)
                target = news_details if _news_index(page_url) else job_details
                target.extend((page_url, link) for link in links)

            detail_links = []
            for index in range(max(len(news_details), len(job_details))):
                if index < len(news_details):
                    detail_links.append(news_details[index])
                if index < len(job_details):
                    detail_links.append(job_details[index])
            remaining_indexes = news_indexes[1:] + job_indexes[1:]
            for base_url, href in detail_links + other_links + remaining_indexes:
                if followup_attempts >= 4 or len(pages) >= 5:
                    break
                crawl(base_url, href)
            for page_url, page_body, page_doc, page_proof in pages:
                social_links.extend(page_doc.links)
                key = hashlib.sha256(page_body).hexdigest()
                for href in page_doc.links:
                    try:
                        linked_url = normalize_social_url(urljoin(page_url, href))
                        linked_host = urlsplit(linked_url).hostname
                        root_linked_host = linked_host[4:] if linked_host.startswith('www.') else linked_host
                        if root_linked_host in SOCIAL_HOSTS and _is_social_profile_url(linked_url):
                            social_link_sources.setdefault(linked_url, key)
                    except ValueError:
                        continue
                if key in evidence_ids:
                    continue
                evidence_ids.add(key)
                retrieved_at = datetime.now(timezone.utc).isoformat()
                evidence = {'id': key, 'source_url': page_url, 'retrieved_at': retrieved_at,
                            'content_sha256': key, 'snapshot_path': 'snapshots/' + key + '.html',
                            'source_class': 'verified_company_website', 'extractor_version': 'visible_text_v2',
                            'identity_span': page_proof, 'legal_name': legal_name, 'organisation_number': number, 'synthetic': False,
                            'access_policy': website_policy}
                if page_url == url and strict_owner:
                    evidence['identity_policy'] = 'exact_owner_or_number'
                result['evidence'].append(evidence)
                if page_url == url:
                    descriptions = extract_website_description(page_doc, number, legal_name, page_url, key)
                    result['claims'].extend(descriptions)
                    result['availability']['company_description'] = {
                        'state': 'available' if descriptions else 'not_available',
                        **({} if descriptions else {'reason': 'no_unambiguous_homepage_description'}),
                    }
                from .jobs import extract_jobs
                jobs = extract_jobs(page_doc, number, legal_name, page_url, key, retrieved_at)
                result['claims'].extend(jobs)
                from .news import extract_news
                news = extract_news(page_doc, number, legal_name, page_url, key, retrieved_at)
                result['claims'].extend(news)
                if news:
                    result['availability']['news'] = {'state': 'available'}
                if jobs:
                    result['availability']['jobs'] = {'state': 'available'}
                blobs.append((page_body, '.html'))
                start, end = max(0, page_proof[0]-150), min(len(page_doc.text), page_proof[1]+150)
                value = page_doc.text[start:end]
                field = 'website_identity' if page_url == url else 'company_page'
                result['claims'].append({'id': hashlib.sha256((number+field+page_url+value).encode()).hexdigest(),
                    'field': field, 'subject': field + ':' + page_url, 'value': value, 'evidence_id': key,
                    'text_span': [start, end], 'reporting_period': None, 'effective_date': None,
                    'extraction_method': 'visible_text_v2'})
                result['availability'][field] = {'state': 'available'}
                result['website_research']['pages_verified'] += 1
            for field in ('jobs', 'news'):
                if result['availability'].get(field, {}).get('state') != 'available':
                    result['availability'][field] = {
                        'state': 'not_available',
                        'reason': 'no_supported_' + field + '_on_checked_pages',
                    }
        social_blobs, social_requests = _enrich_social(
            result, social_links, url if verified else None, allowed_domains,
            deadline, session_factory, discover, evidence_ids, social_link_sources)
        blobs.extend(social_blobs)
        from .models import company_summary
        result['summary'] = company_summary(result)
    except (AccessError, OSError, ValueError, http.client.HTTPException) as exc:
        reason = str(exc) if isinstance(exc, AccessError) else type(exc).__name__
        blocked = {'robots_disallowed', 'robots_unavailable', 'source_blocked', 'cross_domain_url', 'non_public_address', 'redirect_requires_new_candidate'}
        state = 'blocked' if reason in blocked else 'not_available' if reason == 'html_unavailable' else 'failed'
        result['availability']['website_identity'] = {'state': state, 'reason': reason}
        result['website_research']['errors'].append(type(exc).__name__)
        result['website_research']['requests'] = getattr(exc, 'requests', 0)
    finally:
        result['website_research']['requests'] = sum(item.requests for item in sessions) + social_requests + failed_session_requests
    return blobs
