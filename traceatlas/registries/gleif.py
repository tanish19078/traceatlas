"""Global Legal Entity Identifier Foundation (GLEIF) public API connector."""
from __future__ import annotations

import json
import re
import urllib.error
from urllib.parse import quote, urlencode

from ..entity import normalize_company_name, strip_legal_suffix
from ..models import canonical, digest, now
from .base import RegistryConnector, fetch_json

BASE = 'https://api.gleif.org/api/v1/lei-records'
SOURCE_CLASS = 'gleif_registry'
EXTRACTOR_VERSION = 'gleif_v1'
_LEI_RE = re.compile(r'^[A-Z0-9]{18}\d{2}$')


def _format_address(addr: object) -> dict | None:
    if not isinstance(addr, dict):
        return None
    cleaned = {
        k: addr[k]
        for k in ('addressLines', 'city', 'region', 'country', 'postalCode')
        if addr.get(k) not in (None, '', [])
    }
    return cleaned or None


def extract_gleif(
    data: dict,
    entity_id: str,
    evidence_id: str,
    expected_name: str | None = None,
    expected_lei: str | None = None,
) -> list[dict]:
    """Deterministically extract audited claims from a single GLEIF LEI record JSON object."""
    record = data.get('data') if isinstance(data, dict) else None
    if not isinstance(record, dict):
        return []
    lei = record.get('id')
    if not isinstance(lei, str) or not _LEI_RE.match(lei):
        return []
    if expected_lei and lei != expected_lei.upper():
        return []
    attrs = record.get('attributes')
    entity = attrs.get('entity') if isinstance(attrs, dict) else None
    if not isinstance(entity, dict):
        return []
    legal_name_obj = entity.get('legalName')
    legal_name = legal_name_obj.get('name') if isinstance(legal_name_obj, dict) else None
    if not isinstance(legal_name, str) or not legal_name.strip():
        return []

    if expected_name:
        target_core = strip_legal_suffix(expected_name)
        found_core = strip_legal_suffix(legal_name)
        other_names = [
            item.get('name')
            for item in (entity.get('otherNames') or [])
            if isinstance(item, dict) and isinstance(item.get('name'), str)
        ]
        all_cores = [found_core] + [strip_legal_suffix(n) for n in other_names]
        if target_core and not any(
            c == target_core
            or normalize_company_name(legal_name) == normalize_company_name(expected_name)
            for c in all_cores
        ):
            return []

    claims: list[dict] = []

    def add(field: str, value, pointer: str, subject: str | None = None, effective_date: str | None = None):
        if value in (None, '', [], {}):
            return
        subj = subject or f'{field}:gleif:{lei}'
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

    add('legal_name', legal_name.strip(), '/data/attributes/entity/legalName/name')

    legal_addr = _format_address(entity.get('legalAddress'))
    if legal_addr:
        add('registered_address', legal_addr, '/data/attributes/entity/legalAddress')
    hq_addr = _format_address(entity.get('headquartersAddress'))
    if hq_addr:
        add('headquarters', hq_addr, '/data/attributes/entity/headquartersAddress')

    jurisdiction = entity.get('jurisdiction')
    if isinstance(jurisdiction, str) and jurisdiction.strip():
        add('jurisdiction', jurisdiction.strip(), '/data/attributes/entity/jurisdiction')

    legal_form = entity.get('legalForm')
    if isinstance(legal_form, dict) and legal_form.get('id'):
        add('legal_form', {'code': legal_form['id'], 'other': legal_form.get('other')}, '/data/attributes/entity/legalForm')

    status = entity.get('status')
    if isinstance(status, str) and status.strip():
        add('status', status.strip(), '/data/attributes/entity/status')

    created = entity.get('creationDate')
    if isinstance(created, str) and created.strip():
        add('registered_at', created.strip(), '/data/attributes/entity/creationDate', effective_date=created[:10])

    # Identifiers: LEI + local registration authority ID (if reported).
    add('identifiers', {'scheme': 'LEI', 'value': lei}, '/data/id', subject=f'identifiers:LEI:{lei}')
    registered_as = entity.get('registeredAs')
    if isinstance(registered_as, str) and registered_as.strip():
        reg_auth = (entity.get('registeredAt') or {}).get('id') if isinstance(entity.get('registeredAt'), dict) else None
        ident_val = {'scheme': reg_auth or 'LOCAL_REGISTRY', 'value': registered_as.strip()}
        add(
            'identifiers',
            ident_val,
            '/data/attributes/entity/registeredAs',
            subject=f'identifiers:{ident_val["scheme"]}:{ident_val["value"]}',
        )
    return claims


def _pick_best_match(records: list[dict], target_name: str, country: str | None) -> dict | None:
    target_norm = normalize_company_name(target_name)
    target_core = strip_legal_suffix(target_name)
    best_score = 0
    best = None
    for item in records:
        if not isinstance(item, dict):
            continue
        attrs = item.get('attributes') or {}
        entity = attrs.get('entity') or {}
        name_val = (entity.get('legalName') or {}).get('name') or ''
        if not isinstance(name_val, str) or not name_val.strip():
            continue
        found_norm = normalize_company_name(name_val)
        found_core = strip_legal_suffix(name_val)
        score = 0
        if found_norm == target_norm:
            score = 100
        elif found_core == target_core:
            score = 80
        else:
            continue
        if entity.get('status') == 'ACTIVE':
            score += 10
        jurisdiction = (entity.get('jurisdiction') or '').upper()
        hq_country = ((entity.get('headquartersAddress') or {}).get('country') or '').upper()
        if country and (jurisdiction.startswith(country) or hq_country == country):
            score += 15
        if score > best_score:
            best_score = score
            best = item
    return best


class GleifConnector(RegistryConnector):
    name = 'gleif'
    source_class = SOURCE_CLASS

    def can_handle(self, query) -> bool:
        if query.registry == 'gleif' and query.registry_id:
            return True
        return bool(query.name)

    def lookup(self, query, timeout: float = 12.0, fetcher=fetch_json):
        lei = None
        if query.registry == 'gleif' and query.registry_id and _LEI_RE.match(query.registry_id.upper()):
            lei = query.registry_id.upper()
        elif query.name:
            params = {'filter[entity.legalName]': query.name, 'page[size]': 10}
            if query.country:
                params['filter[entity.legalAddress.country]'] = query.country
            search_url = f'{BASE}?{urlencode(params)}'
            try:
                raw_search = fetcher(search_url, timeout)
                payload = json.loads(raw_search)
                records = payload.get('data') if isinstance(payload, dict) else []
                chosen = _pick_best_match(records if isinstance(records, list) else [], query.name, query.country)
                if chosen and isinstance(chosen.get('id'), str):
                    lei = chosen['id']
            except (urllib.error.HTTPError, OSError, ValueError, TypeError):
                return None, []
        if not lei:
            return None, []

        record_url = f'{BASE}/{quote(lei, safe="")}'
        try:
            body = fetcher(record_url, timeout)
            data = json.loads(body)
        except (urllib.error.HTTPError, OSError, ValueError, TypeError):
            return None, []
        key = digest(body)
        claims = extract_gleif(
            data,
            query.entity_id,
            key,
            expected_name=query.name if query.registry != 'gleif' else None,
            expected_lei=lei,
        )
        if not claims:
            return None, []
        legal_name = next((c['value'] for c in claims if c['field'] == 'legal_name'), query.display_name)
        evidence = {
            'id': key,
            'source_url': record_url,
            'retrieved_at': now(),
            'content_sha256': key,
            'snapshot_path': f'snapshots/{key}.json',
            'source_class': SOURCE_CLASS,
            'extractor_version': EXTRACTOR_VERSION,
            'entity_id': query.entity_id,
            'expected_name': query.name if query.registry != 'gleif' else None,
            'expected_lei': lei,
            'synthetic': False,
        }
        return {'legal_name': legal_name, 'lei': lei, 'claims': claims, 'evidence': [evidence]}, [(body, '.json')]
