"""UK Companies House REST API connector (enabled when COMPANIES_HOUSE_API_KEY is set)."""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
from urllib.parse import quote, urlencode

from ..entity import normalize_company_name, strip_legal_suffix
from ..models import canonical, digest, now
from .base import RegistryConnector, fetch_json

BASE = 'https://api.company-information.service.gov.uk'
SOURCE_CLASS = 'uk_companies_house'
EXTRACTOR_VERSION = 'uk_ch_v1'
_UK_NUM_RE = re.compile(r'^(?:[A-Z]{2}\d{6}|\d{8})$', re.I)


def _auth_headers(api_key: str) -> dict[str, str]:
    token = base64.b64encode(f'{api_key}:'.encode('ascii')).decode('ascii')
    return {'Authorization': f'Basic {token}'}


def extract_profile(data: dict, entity_id: str, evidence_id: str, expected_number: str | None = None) -> list[dict]:
    """Deterministically extract audited claims from a Companies House profile JSON object."""
    if not isinstance(data, dict):
        return []
    number = data.get('company_number')
    name = data.get('company_name')
    if not isinstance(number, str) or not _UK_NUM_RE.match(number.strip()):
        return []
    number = number.strip().upper()
    if expected_number and number != expected_number.strip().upper():
        return []
    if not isinstance(name, str) or not name.strip():
        return []

    claims: list[dict] = []

    def add(field: str, value, pointer: str, subject: str | None = None, effective_date: str | None = None):
        if value in (None, '', [], {}):
            return
        subj = subject or f'{field}:uk_ch:{number}'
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

    add('legal_name', name.strip(), '/company_name')
    add('identifiers', {'scheme': 'UK_CH', 'value': number}, '/company_number', subject=f'identifiers:UK_CH:{number}')
    if data.get('type'):
        add('legal_form', data['type'], '/type')
    if data.get('company_status'):
        add('status', data['company_status'], '/company_status')
    if data.get('jurisdiction'):
        add('jurisdiction', data['jurisdiction'], '/jurisdiction')
    if data.get('date_of_creation'):
        add('founded_at', data['date_of_creation'], '/date_of_creation', effective_date=data['date_of_creation'])
        add('registered_at', data['date_of_creation'], '/date_of_creation', effective_date=data['date_of_creation'])
    addr = data.get('registered_office_address')
    if isinstance(addr, dict) and addr:
        add('registered_address', addr, '/registered_office_address')
        add('headquarters', addr, '/registered_office_address')
    sic = data.get('sic_codes')
    if isinstance(sic, list) and sic:
        add('industry', {'sic_codes': sic}, '/sic_codes')
    return claims


def extract_officers(data: dict, entity_id: str, evidence_id: str, expected_number: str) -> list[dict]:
    """Deterministically extract active officers/directors from Companies House /officers JSON."""
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    claims: list[dict] = []
    seen = set()
    for idx, item in enumerate(items[:50]):
        if not isinstance(item, dict) or item.get('resigned_on'):
            continue
        name = item.get('name')
        role = item.get('officer_role')
        if not isinstance(name, str) or not name.strip() or not isinstance(role, str) or not role.strip():
            continue
        value = {'name': name.strip(), 'role': role.strip(), 'appointed_on': item.get('appointed_on')}
        key = canonical(value)
        if key in seen:
            continue
        seen.add(key)
        subj = f'leadership:uk_ch:{expected_number}:{normalize_company_name(name)}:{normalize_company_name(role)}'
        claims.append({
            'id': digest((entity_id + ':' + subj + ':' + key).encode()),
            'field': 'leadership',
            'subject': subj,
            'value': value,
            'evidence_id': evidence_id,
            'json_pointer': f'/items/{idx}',
            'reporting_period': None,
            'effective_date': item.get('appointed_on'),
            'extraction_method': EXTRACTOR_VERSION,
        })
    return claims


class CompaniesHouseConnector(RegistryConnector):
    name = 'companies_house'
    source_class = SOURCE_CLASS

    def _api_key(self) -> str:
        return os.environ.get('COMPANIES_HOUSE_API_KEY', '').strip()

    def can_handle(self, query) -> bool:
        if not self._api_key():
            return False
        if query.registry == 'companies_house':
            return True
        return query.country == 'GB' and bool(query.name or query.registry_id)

    def lookup(self, query, timeout: float = 12.0, fetcher=fetch_json, api_key: str | None = None):
        key = (api_key if api_key is not None else self._api_key()).strip()
        if not key:
            return None, []
        headers = _auth_headers(key)
        number = None
        if query.registry == 'companies_house' and query.registry_id and _UK_NUM_RE.match(query.registry_id.strip()):
            number = query.registry_id.strip().upper()
        elif query.name:
            search_url = f'{BASE}/search/companies?{urlencode({"q": query.name, "items_per_page": 5})}'
            try:
                raw = fetcher(search_url, timeout, headers=headers)
                items = (json.loads(raw) or {}).get('items') or []
                target_core = strip_legal_suffix(query.name)
                for item in items:
                    title = item.get('title', '')
                    if strip_legal_suffix(title) == target_core or normalize_company_name(title) == normalize_company_name(query.name):
                        number = str(item.get('company_number', '')).strip().upper()
                        break
            except (urllib.error.HTTPError, OSError, ValueError, TypeError):
                return None, []
        if not number:
            return None, []

        profile_url = f'{BASE}/company/{quote(number, safe="")}'
        try:
            profile_body = fetcher(profile_url, timeout, headers=headers)
            profile_data = json.loads(profile_body)
        except (urllib.error.HTTPError, OSError, ValueError, TypeError):
            return None, []
        profile_hash = digest(profile_body)
        claims = extract_profile(profile_data, query.entity_id, profile_hash, expected_number=number)
        if not claims:
            return None, []
        evidence = [{
            'id': profile_hash,
            'source_url': profile_url,
            'retrieved_at': now(),
            'content_sha256': profile_hash,
            'snapshot_path': f'snapshots/{profile_hash}.json',
            'source_class': SOURCE_CLASS,
            'extractor_version': EXTRACTOR_VERSION,
            'entity_id': query.entity_id,
            'expected_number': number,
            'record_kind': 'profile',
            'synthetic': False,
        }]
        snapshots: list[tuple[bytes, str]] = [(profile_body, '.json')]

        officers_url = f'{profile_url}/officers?items_per_page=50'
        try:
            officers_body = fetcher(officers_url, timeout, headers=headers)
            officers_data = json.loads(officers_body)
            officers_hash = digest(officers_body)
            officer_claims = extract_officers(officers_data, query.entity_id, officers_hash, expected_number=number)
            if officer_claims:
                claims.extend(officer_claims)
                evidence.append({
                    'id': officers_hash,
                    'source_url': officers_url,
                    'retrieved_at': now(),
                    'content_sha256': officers_hash,
                    'snapshot_path': f'snapshots/{officers_hash}.json',
                    'source_class': SOURCE_CLASS,
                    'extractor_version': EXTRACTOR_VERSION,
                    'entity_id': query.entity_id,
                    'expected_number': number,
                    'record_kind': 'officers',
                    'synthetic': False,
                })
                snapshots.append((officers_body, '.json'))
        except (urllib.error.HTTPError, OSError, ValueError, TypeError):
            pass

        legal_name = next((c['value'] for c in claims if c['field'] == 'legal_name'), query.display_name)
        return {'legal_name': legal_name, 'company_number': number, 'claims': claims, 'evidence': evidence}, snapshots
