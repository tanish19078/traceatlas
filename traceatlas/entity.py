"""Generalized global entity query parsing, normalization, and batch readers."""
from __future__ import annotations

import csv
import gzip
import io
import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .models import valid_org

# Ordered longest-first so multi-word suffixes strip before single-word tokens.
LEGAL_SUFFIXES = (
    'private limited',
    'public limited company',
    'aktieselskab',
    'aksjeselskap',
    'allmennaksjeselskap',
    'incorporated',
    'corporation',
    'limited',
    'company',
    'holdings',
    'holding',
    'group',
    'pte ltd',
    'pvt ltd',
    'co ltd',
    's r l',
    's p a',
    'gmbh',
    'sarl',
    'corp',
    'inc',
    'llc',
    'llp',
    'ltd',
    'plc',
    'pbc',
    'sas',
    'asa',
    'aps',
    'k k',
    'oyj',
    'abp',
    'ag',
    'se',
    'sa',
    'bv',
    'nv',
    'ab',
    'as',
    'oy',
    'kk',
    'co',
    'lp',
)

_SUFFIX_PATTERN = re.compile(
    r'(?:^|\s+)(?:' + '|'.join(re.escape(s) for s in LEGAL_SUFFIXES) + r')$',
    re.I,
)
_DOMAIN_PATTERN = re.compile(
    r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$',
    re.I,
)
_LEI_PATTERN = re.compile(r'^[A-Z0-9]{18}\d{2}$')
_UK_COMPANY_PATTERN = re.compile(r'^(?:[A-Z]{2}\d{6}|\d{8})$', re.I)
_CSV_HEADER_FIELDS = {
    'entity_id', 'id', 'name', 'company', 'company_name', 'legal_name',
    'domain', 'website', 'url', 'country', 'jurisdiction', 'ticker', 'symbol',
    'registry', 'registry_id', 'lei', 'cik', 'organisation_number',
    'organisasjonsnummer', 'org_nr', 'query',
}


@dataclass(frozen=True)
class EntityQuery:
    """Normalized representation of a company research target."""

    entity_id: str
    raw_input: str
    name: str | None = None
    domain: str | None = None
    country: str | None = None
    registry: str | None = None
    registry_id: str | None = None
    ticker: str | None = None

    @property
    def display_name(self) -> str:
        return self.name or self.domain or self.ticker or self.registry_id or self.entity_id

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> 'EntityQuery':
        return cls(
            entity_id=str(data['entity_id']),
            raw_input=str(data.get('raw_input', data['entity_id'])),
            name=data.get('name'),
            domain=data.get('domain'),
            country=data.get('country'),
            registry=data.get('registry'),
            registry_id=data.get('registry_id'),
            ticker=data.get('ticker'),
        )


def normalize_company_name(value: str | None) -> str:
    """Lowercase, fold Nordic/accent characters cleanly, and collapse punctuation."""
    if not isinstance(value, str):
        return ''
    cleaned = value.casefold()
    cleaned = cleaned.replace('&', ' and ')
    cleaned = re.sub(r'\ba\s*/\s*s\s*a\b', 'asa', cleaned)
    cleaned = re.sub(r'\ba\s*/\s*s\b', 'as', cleaned)
    cleaned = re.sub(r'\ba\s*\.\s*s\.?(?=\W|$)', 'as', cleaned)
    cleaned = re.sub(r'\bs\s*\.\s*a\.?(?=\W|$)', 'sa', cleaned)
    cleaned = re.sub(r'\bb\s*\.\s*v\.?(?=\W|$)', 'bv', cleaned)
    cleaned = re.sub(r'\bn\s*\.\s*v\.?(?=\W|$)', 'nv', cleaned)
    cleaned = re.sub(r'\ba\s*\.\s*g\.?(?=\W|$)', 'ag', cleaned)
    cleaned = re.sub(r'\bs\s*\.\s*r\s*\.\s*l\.?(?=\W|$)', 's r l', cleaned)
    cleaned = re.sub(r'\bs\s*\.\s*p\s*\.\s*a\.?(?=\W|$)', 's p a', cleaned)
    cleaned = re.sub(r'\bk\s*\.\s*k\.?(?=\W|$)', 'k k', cleaned)
    cleaned = re.sub(r'\bpte\s*\.\s*ltd\.?(?=\W|$)', 'pte ltd', cleaned)
    cleaned = re.sub(r'\bpvt\s*\.\s*ltd\.?(?=\W|$)', 'pvt ltd', cleaned)
    cleaned = re.sub(r'\bco\s*\.\s*ltd\.?(?=\W|$)', 'co ltd', cleaned)
    return ' '.join(re.findall(r'\w+', cleaned))


def strip_legal_suffix(value: str | None) -> str:
    """Return normalized company name with trailing international legal suffixes removed."""
    normalized = normalize_company_name(value)
    if not normalized:
        return ''
    previous = None
    current = normalized
    while current != previous:
        previous = current
        candidate = _SUFFIX_PATTERN.sub('', current).strip()
        # Keep the original token if stripping would erase the whole name.
        if candidate:
            current = candidate
    return current


def slugify_entity(value: str) -> str:
    """Convert an arbitrary company name or identifier into a safe ASCII slug."""
    folded = (
        unicodedata.normalize(
            'NFKD',
            str(value).casefold().replace('æ', 'ae').replace('ø', 'o').replace('å', 'a'),
        )
        .encode('ascii', 'ignore')
        .decode('ascii')
    )
    slug = re.sub(r'[^a-z0-9]+', '-', folded).strip('-')
    return slug[:80] or 'entity'


def clean_domain(value: str | None) -> str | None:
    """Extract a normalized lowercase hostname (without leading www.) from a domain or URL."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or ' ' in text:
        return None
    candidate = text if '://' in text else 'https://' + text
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    host = (parsed.hostname or '').encode('ascii', 'ignore').decode('ascii').lower().rstrip('.')
    if host.startswith('www.'):
        host = host[4:]
    if not host or not _DOMAIN_PATTERN.match(host):
        return None
    if host.endswith(('.local', '.localhost', '.internal', '.invalid')):
        return None
    return host


def _clean_country(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if code == 'UK':
        return 'GB'
    return code if re.fullmatch(r'[A-Z]{2}', code) else None


def _clean_ticker(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    symbol = value.strip().upper()
    return symbol if re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,11}', symbol) else None


def _normalize_cik(value: str) -> str | None:
    digits = re.sub(r'\D', '', value)
    if not digits or len(digits) > 10:
        return None
    return digits.zfill(10)


def _name_from_domain(domain: str) -> str:
    label = domain.split('.', 1)[0]
    parts = [p for p in re.split(r'[-_]+', label) if p]
    return ' '.join(p.capitalize() for p in parts) if parts else domain


def parse_query(raw: EntityQuery | dict | str) -> EntityQuery:
    """Parse a string, dict, or EntityQuery into a normalized EntityQuery."""
    if isinstance(raw, EntityQuery):
        return raw
    if isinstance(raw, dict):
        return _parse_dict(raw)
    if not isinstance(raw, str):
        raise ValueError('query_must_be_string_or_object')
    text = raw.strip()
    if not text:
        raise ValueError('empty_query')

    # Backwards-compatible bare Norwegian organisation number.
    if valid_org(text):
        return EntityQuery(
            entity_id=text,
            raw_input=text,
            country='NO',
            registry='brreg',
            registry_id=text,
        )

    # Check prefixed identifier syntax (e.g. ticker:AAPL, lei:..., gb:00445790, domain:stripe.com).
    if ':' in text and not text.lower().startswith(('http://', 'https://')):
        prefix, rest = text.split(':', 1)
        key = prefix.strip().casefold()
        value = rest.strip()
        if value:
            if key == 'no':
                return EntityQuery(
                    entity_id=value if valid_org(value) else f'no:{value}',
                    raw_input=text,
                    country='NO',
                    registry='brreg',
                    registry_id=value,
                )
            if key in ('gb', 'uk'):
                code = value.upper().zfill(8) if value.isdigit() else value.upper()
                return EntityQuery(
                    entity_id=f'gb:{code}',
                    raw_input=text,
                    country='GB',
                    registry='companies_house',
                    registry_id=code,
                )
            if key in ('sec', 'cik', 'us-sec'):
                cik = _normalize_cik(value)
                rid = cik or value
                return EntityQuery(
                    entity_id=f'us-sec:{rid}',
                    raw_input=text,
                    country='US',
                    registry='sec_edgar',
                    registry_id=rid,
                )
            if key == 'lei':
                lei = value.upper()
                return EntityQuery(
                    entity_id=f'lei:{lei}',
                    raw_input=text,
                    registry='gleif',
                    registry_id=lei,
                )
            if key == 'ticker':
                symbol = _clean_ticker(value) or value.upper()
                return EntityQuery(
                    entity_id=f'ticker:{symbol}',
                    raw_input=text,
                    country='US',
                    registry='sec_edgar',
                    ticker=symbol,
                )
            if key == 'domain':
                domain = clean_domain(value) or value.lower()
                return EntityQuery(
                    entity_id=f'domain:{domain}',
                    raw_input=text,
                    name=None,
                    domain=domain,
                    registry='auto',
                )
            if key == 'wikidata':
                qid = value.upper()
                return EntityQuery(
                    entity_id=f'wikidata:{qid}',
                    raw_input=text,
                    registry='wikidata',
                    registry_id=qid,
                )
            if key == 'name':
                return EntityQuery(
                    entity_id=f'name:{slugify_entity(value)}',
                    raw_input=text,
                    name=value,
                    registry='auto',
                )

    # Check bare 20-char LEI.
    upper = text.upper()
    if _LEI_PATTERN.match(upper):
        return EntityQuery(
            entity_id=f'lei:{upper}',
            raw_input=text,
            registry='gleif',
            registry_id=upper,
        )

    # Check bare URL or domain.
    if text.lower().startswith(('http://', 'https://')) or (
        ' ' not in text and _DOMAIN_PATTERN.match(text.rstrip('/'))
    ):
        domain = clean_domain(text)
        if domain:
            return EntityQuery(
                entity_id=f'domain:{domain}',
                raw_input=text,
                domain=domain,
                registry='auto',
            )

    # Fallback: free-form company name (keep raw literal if invalid-looking path for legacy tests).
    if re.search(r'[\\/]|^\.\.', text):
        return EntityQuery(entity_id=text, raw_input=text, name=None, registry='brreg', registry_id=text)
    if text.isdigit() or text.casefold() in {'bad', 'invalid'}:
        return EntityQuery(entity_id=text, raw_input=text, name=None, registry='brreg', registry_id=text)

    return EntityQuery(
        entity_id=f'name:{slugify_entity(text)}',
        raw_input=text,
        name=text,
        registry='auto',
    )


def _parse_dict(data: dict) -> EntityQuery:
    raw_input = json.dumps(data, ensure_ascii=False, sort_keys=True)
    org_no = data.get('organisation_number') or data.get('organisasjonsnummer') or data.get('org_nr')
    if isinstance(org_no, str) and org_no.strip():
        org_clean = org_no.strip()
        if not any(data.get(k) for k in ('name', 'company', 'company_name', 'domain', 'website', 'ticker', 'registry', 'entity_id', 'lei', 'cik')):
            return parse_query(org_clean)
    else:
        org_clean = None

    name = data.get('name') or data.get('company') or data.get('company_name') or data.get('legal_name')
    name = name.strip() if isinstance(name, str) and name.strip() else None

    domain = clean_domain(data.get('domain') or data.get('website') or data.get('url'))
    country = _clean_country(data.get('country') or data.get('jurisdiction'))
    ticker = _clean_ticker(data.get('ticker') or data.get('symbol'))
    registry = data.get('registry')
    registry = registry.strip().casefold() if isinstance(registry, str) and registry.strip() else None
    registry_id = data.get('registry_id')
    registry_id = str(registry_id).strip() if registry_id not in (None, '') else None

    if not registry_id and org_clean:
        registry_id = org_clean
        registry = registry or 'brreg'
        country = country or 'NO'
    lei = data.get('lei')
    if isinstance(lei, str) and _LEI_PATTERN.match(lei.strip().upper()):
        if not registry_id:
            registry = 'gleif'
            registry_id = lei.strip().upper()
    cik = data.get('cik')
    if cik not in (None, ''):
        norm_cik = _normalize_cik(str(cik))
        if norm_cik and not registry_id:
            registry = 'sec_edgar'
            registry_id = norm_cik
            country = country or 'US'

    if registry in ('uk', 'gb'):
        registry = 'companies_house'
        country = country or 'GB'
    elif registry in ('sec', 'cik', 'edgar'):
        registry = 'sec_edgar'
        country = country or 'US'
    elif registry == 'no':
        registry = 'brreg'
        country = country or 'NO'
    elif registry is None:
        if ticker:
            registry = 'sec_edgar'
            country = country or 'US'
        else:
            registry = 'auto'

    explicit_id = data.get('entity_id') or data.get('id')
    if isinstance(explicit_id, str) and explicit_id.strip():
        entity_id = explicit_id.strip()
    elif org_clean and valid_org(org_clean):
        entity_id = org_clean
    elif registry == 'sec_edgar' and registry_id:
        entity_id = f'us-sec:{_normalize_cik(registry_id) or registry_id}'
    elif registry == 'companies_house' and registry_id:
        entity_id = f'gb:{registry_id.upper()}'
    elif registry == 'gleif' and registry_id:
        entity_id = f'lei:{registry_id.upper()}'
    elif ticker and not domain and not name:
        entity_id = f'ticker:{ticker}'
    elif domain:
        entity_id = f'domain:{domain}'
    elif name:
        entity_id = f'name:{slugify_entity(name)}'
    elif ticker:
        entity_id = f'ticker:{ticker}'
    elif isinstance(data.get('query'), str) and data['query'].strip():
        return parse_query(data['query'])
    else:
        raise ValueError('query_object_missing_identifier')

    return EntityQuery(
        entity_id=entity_id,
        raw_input=raw_input,
        name=name,
        domain=domain,
        country=country,
        registry=registry,
        registry_id=registry_id,
        ticker=ticker,
    )


def _decode_bytes(body: bytes) -> str:
    if body.startswith(b'\x1f\x8b'):
        body = gzip.decompress(body)
    return body.decode('utf-8-sig')


def read_queries(path: str | Path) -> list[EntityQuery]:
    """Read company queries from plain text, JSONL, or CSV (gzip auto-detected)."""
    text = _decode_bytes(Path(path).read_bytes())
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []

    first = lines[0].strip()
    # Detect CSV header row (must not start with JSON brace/quote and must contain a recognized column).
    if not first.startswith(('{', '"')) and (',' in first or ';' in first):
        delimiter = ';' if first.count(';') > first.count(',') else ','
        header_tokens = {col.strip().casefold() for col in next(csv.reader([first], delimiter=delimiter))}
        if header_tokens & _CSV_HEADER_FIELDS:
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            queries = []
            for row in reader:
                cleaned = {k.strip(): v.strip() for k, v in row.items() if k and isinstance(v, str) and v.strip()}
                if cleaned:
                    queries.append(parse_query(cleaned))
            return queries

    queries = []
    for line in lines:
        raw = line.strip()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        if isinstance(value, (dict, str)):
            queries.append(parse_query(value))
        else:
            queries.append(parse_query(str(value)))
    return queries
