"""Wikidata public API connector for global company metadata and identifiers."""
from __future__ import annotations

import json
import re
import urllib.error
from urllib.parse import quote, urlencode

from ..entity import clean_domain, normalize_company_name, strip_legal_suffix
from ..models import canonical, digest, now
from .base import RegistryConnector, fetch_json

API_URL = 'https://www.wikidata.org/w/api.php'
ENTITY_BASE = 'https://www.wikidata.org/wiki/Special:EntityData/'
SOURCE_CLASS = 'wikidata_entity'
EXTRACTOR_VERSION = 'wikidata_v1'
_QID_RE = re.compile(r'^Q\d+$')

# Instance-of (P31) classes indicating a business/company/organization (or subclass thereof).
_COMPANY_QIDS = {
    'Q4830453',   # business
    'Q783794',    # company
    'Q43229',     # organization
    'Q6881511',   # enterprise
    'Q891723',    # public company
    'Q163740',    # nonprofit organization
    'Q167037',    # corporation
    'Q116180205', # AI company
    'Q1058914',   # software company
    'Q22687',     # bank
    'Q18388277',  # technology company
}

_IDENTIFIER_PROPS = {
    'P1278': 'LEI',
    'P5531': 'SEC_CIK',
    'P946': 'ISIN',
    'P249': 'TICKER',
    'P2391': 'OKPO',
    'P2622': 'UK_CH',
}


def _claim_values(claims_map: dict, prop: str) -> list[tuple[int, object]]:
    out = []
    entries = claims_map.get(prop)
    if not isinstance(entries, list):
        return out
    for idx, stmt in enumerate(entries):
        if not isinstance(stmt, dict):
            continue
        snak = stmt.get('mainsnak') or {}
        datavalue = snak.get('datavalue') or {}
        val = datavalue.get('value')
        if val is not None:
            out.append((idx, val))
    return out


def _is_company_entity(entity: dict) -> bool:
    claims_map = entity.get('claims') or {}
    for _, val in _claim_values(claims_map, 'P31'):
        if isinstance(val, dict) and val.get('id') in _COMPANY_QIDS:
            return True
    # Also accept if it has a LEI, CIK, official website + inception, or ticker.
    if any(claims_map.get(prop) for prop in ('P1278', 'P5531', 'P249', 'P946')):
        return True
    return False


def extract_wikidata(
    data: dict,
    entity_id: str,
    evidence_id: str,
    expected_qid: str | None = None,
) -> list[dict]:
    """Deterministically extract audited claims from a Wikidata Special:EntityData JSON snapshot."""
    entities = data.get('entities') if isinstance(data, dict) else None
    if not isinstance(entities, dict) or not entities:
        return []
    qid = expected_qid if (expected_qid and expected_qid in entities) else next(iter(entities.keys()))
    if not _QID_RE.match(qid):
        return []
    entity = entities.get(qid)
    if not isinstance(entity, dict) or not _is_company_entity(entity):
        return []

    claims: list[dict] = []
    claims_map = entity.get('claims') or {}

    def add(field: str, value, pointer: str, subject: str | None = None, effective_date: str | None = None):
        if value in (None, '', [], {}):
            return
        subj = subject or f'{field}:wikidata:{qid}'
        claims.append({
            'id': digest((entity_id + ':' + subj + ':' + canonical(value)).encode()),
            'field': field,
            'subject': subj,
            'value': value,
            'evidence_id': evidence_id,
            'json_pointer': pointer,
            'reporting_period': None,
            'effective_date': effective_date,
            'extraction_method': EXTRACTOR_VERSION,
        })

    label_en = ((entity.get('labels') or {}).get('en') or {}).get('value')
    if isinstance(label_en, str) and label_en.strip():
        add('legal_name', label_en.strip(), f'/entities/{qid}/labels/en/value')

    desc_en = ((entity.get('descriptions') or {}).get('en') or {}).get('value')
    if isinstance(desc_en, str) and len(desc_en.strip()) >= 10:
        add('company_description', desc_en.strip(), f'/entities/{qid}/descriptions/en/value')

    add('identifiers', {'scheme': 'WIKIDATA', 'value': qid}, f'/entities/{qid}/id', subject=f'identifiers:WIKIDATA:{qid}')

    for prop, scheme in _IDENTIFIER_PROPS.items():
        vals = _claim_values(claims_map, prop)
        if vals:
            idx, val = vals[0]
            if isinstance(val, str) and val.strip():
                add(
                    'identifiers',
                    {'scheme': scheme, 'value': val.strip()},
                    f'/entities/{qid}/claims/{prop}/{idx}/mainsnak/datavalue/value',
                    subject=f'identifiers:{scheme}:{val.strip()}',
                )

    inception = _claim_values(claims_map, 'P571')
    if inception:
        idx, val = inception[0]
        if isinstance(val, dict) and isinstance(val.get('time'), str):
            raw_time = val['time'].lstrip('+')
            date_part = raw_time.split('T', 1)[0].replace('-00', '')
            if re.match(r'^\d{4}(?:-\d{2}){0,2}$', date_part):
                add(
                    'founded_at',
                    date_part,
                    f'/entities/{qid}/claims/P571/{idx}/mainsnak/datavalue/value/time',
                    effective_date=date_part,
                )

    employees = _claim_values(claims_map, 'P1128')
    if employees:
        idx, val = employees[0]
        if isinstance(val, dict) and isinstance(val.get('amount'), str):
            try:
                count = int(float(val['amount'].lstrip('+')))
                if count >= 0:
                    add(
                        'employee_estimate',
                        count,
                        f'/entities/{qid}/claims/P1128/{idx}/mainsnak/datavalue/value/amount',
                    )
            except ValueError:
                pass
    return claims


def extract_wikipedia_text(body: bytes) -> str:
    """Extract normalized plain text from a Wikimedia Action API `prop=extracts` JSON snapshot."""
    data = json.loads(body)
    pages = ((data.get('query') or {}).get('pages') or {}) if isinstance(data, dict) else {}
    if not isinstance(pages, dict):
        return ''
    for page_id, page in pages.items():
        if str(page_id) == '-1' or not isinstance(page, dict):
            continue
        extract = page.get('extract')
        if isinstance(extract, str) and extract.strip():
            return ' '.join(extract.split())
    return ''


def _extract_candidates_from_wikidata(entity: dict) -> list[dict]:
    qid = entity.get('id', '')
    claims_map = entity.get('claims') or {}
    out = []
    for _, val in _claim_values(claims_map, 'P856'):
        if isinstance(val, str):
            domain = clean_domain(val)
            if domain:
                out.append({
                    'kind': 'website',
                    'value': f'https://{domain}/',
                    'status': 'unverified',
                    'discovery_source': f'wikidata:{qid}',
                })
    enwiki = ((entity.get('sitelinks') or {}).get('enwiki') or {}).get('title')
    if isinstance(enwiki, str) and enwiki.strip():
        slug = quote(enwiki.strip().replace(' ', '_'), safe='():,')
        out.append({
            'kind': 'reference_page',
            'value': f'https://en.wikipedia.org/wiki/{slug}',
            'status': 'discovered',
            'discovery_source': f'wikidata:{qid}',
        })
    social_props = {
        'P2002': 'https://x.com/{}',
        'P2003': 'https://www.instagram.com/{}',
        'P2013': 'https://www.facebook.com/{}',
        'P4264': 'https://www.linkedin.com/company/{}',
        'P2397': 'https://www.youtube.com/channel/{}',
    }
    for prop, template in social_props.items():
        vals = _claim_values(claims_map, prop)
        if vals and isinstance(vals[0][1], str) and vals[0][1].strip():
            out.append({
                'kind': 'social_page',
                'value': template.format(vals[0][1].strip()),
                'status': 'discovered',
                'discovery_source': f'wikidata:{qid}',
            })
    return out


class WikidataConnector(RegistryConnector):
    name = 'wikidata'
    source_class = SOURCE_CLASS

    def can_handle(self, query) -> bool:
        if query.registry == 'wikidata' and query.registry_id:
            return True
        return bool(query.name or query.domain)

    def lookup(self, query, timeout: float = 12.0, fetcher=fetch_json):
        qids: list[str] = []
        if query.registry == 'wikidata' and query.registry_id and _QID_RE.match(query.registry_id.upper()):
            qids = [query.registry_id.upper()]
        else:
            search_term = query.name or (query.domain.split('.', 1)[0] if query.domain else '')
            if not search_term:
                return None, []
            candidates_terms = [search_term]
            stripped = strip_legal_suffix(search_term)
            if stripped and stripped != normalize_company_name(search_term):
                candidates_terms.append(stripped)
            target_core = strip_legal_suffix(search_term)
            for term in candidates_terms:
                url = f'{API_URL}?{urlencode({"action": "wbsearchentities", "search": term, "language": "en", "format": "json", "limit": 5})}'
                try:
                    raw = fetcher(url, timeout)
                    items = (json.loads(raw) or {}).get('search') or []
                except (urllib.error.HTTPError, OSError, ValueError, TypeError):
                    continue
                for item in items:
                    if not isinstance(item, dict) or not _QID_RE.match(str(item.get('id', ''))):
                        continue
                    label = item.get('label', '')
                    desc = str(item.get('description', '')).casefold()
                    if strip_legal_suffix(label) == target_core or normalize_company_name(label) == normalize_company_name(search_term) or strip_legal_suffix(label) == stripped:
                        if item['id'] in qids:
                            continue
                        # Prefer business/company descriptions early.
                        if any(w in desc for w in ('company', 'corporation', 'bank', 'fintech', 'startup', 'enterprise', 'software', 'platform', 'business', 'airline', 'manufacturer', 'energy', 'oil')):
                            qids.insert(0, item['id'])
                        else:
                            qids.append(item['id'])
                if qids:
                    break
        if not qids:
            return None, []

        for qid in qids[:3]:
            entity_url = f'{ENTITY_BASE}{quote(qid, safe="")}.json'
            try:
                body = fetcher(entity_url, timeout, max_bytes=4_000_000)
                data = json.loads(body)
            except (urllib.error.HTTPError, OSError, ValueError, TypeError):
                continue
            entity = (data.get('entities') or {}).get(qid) if isinstance(data, dict) else None
            if not isinstance(entity, dict) or not _is_company_entity(entity):
                continue
            # If the query gave a domain, verify Wikidata website matches when present.
            if query.domain:
                sites = [clean_domain(v) for _, v in _claim_values(entity.get('claims') or {}, 'P856') if isinstance(v, str)]
                if sites and query.domain not in sites:
                    continue
            key = digest(body)
            claims = extract_wikidata(data, query.entity_id, key, expected_qid=qid)
            if not claims:
                continue
            candidates = _extract_candidates_from_wikidata(entity)
            legal_name = next((c['value'] for c in claims if c['field'] == 'legal_name'), query.display_name)
            evidence = {
                'id': key,
                'source_url': entity_url,
                'retrieved_at': now(),
                'content_sha256': key,
                'snapshot_path': f'snapshots/{key}.json',
                'source_class': SOURCE_CLASS,
                'extractor_version': EXTRACTOR_VERSION,
                'entity_id': query.entity_id,
                'expected_qid': qid,
                'synthetic': False,
            }
            return {
                'legal_name': legal_name,
                'wikidata_qid': qid,
                'claims': claims,
                'evidence': [evidence],
                'candidates': candidates,
            }, [(body, '.json')]
        return None, []
