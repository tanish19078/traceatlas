"""Pluggable global registry connector registry and orchestrator."""
from __future__ import annotations

from ..models import EXTERNAL, company_summary, envelope, valid_org
from .base import RegistryConnector
from .brreg import BrregConnector
from .companies_house import CompaniesHouseConnector
from .gleif import GleifConnector
from .sec_edgar import SecEdgarConnector
from .wikidata import WikidataConnector

__all__ = [
    'RegistryConnector',
    'BrregConnector',
    'GleifConnector',
    'SecEdgarConnector',
    'CompaniesHouseConnector',
    'WikidataConnector',
    'resolve_registries',
]


def _merge_registry_payload(result: dict, payload: dict, source_field_defaults: bool = True) -> None:
    if not payload:
        return
    if payload.get('legal_name') and not result['legal_identity'].get('name'):
        result['legal_identity']['name'] = payload['legal_name']
    for key in ('lei', 'cik', 'company_number', 'wikidata_qid'):
        if payload.get(key):
            result['legal_identity'][key] = payload[key]
    existing_claim_ids = {c['id'] for c in result['claims']}
    for claim in payload.get('claims', []):
        if claim['id'] not in existing_claim_ids:
            result['claims'].append(claim)
            existing_claim_ids.add(claim['id'])
            if source_field_defaults:
                result['availability'][claim['field']] = {'state': 'available'}
    existing_ev_ids = {e['id'] for e in result['evidence']}
    for ev in payload.get('evidence', []):
        if ev['id'] not in existing_ev_ids:
            result['evidence'].append(ev)
            existing_ev_ids.add(ev['id'])
    existing_cands = {(c.get('kind'), c.get('value')) for c in result.get('candidates', []) if isinstance(c, dict)}
    for cand in payload.get('candidates', []):
        pair = (cand.get('kind'), cand.get('value'))
        if pair not in existing_cands:
            result.setdefault('candidates', []).append(cand)
            existing_cands.add(pair)


def resolve_registries(query, timeout: float = 12.0, fixture_dir=None, bulk=None):
    """Resolve an `EntityQuery` against applicable official/structured registries.

    Returns `(result_envelope, snapshots_list)`.
    """
    brreg = BrregConnector()
    if fixture_dir is not None or bulk is not None or query.registry == 'brreg' or valid_org(query.entity_id):
        result, snapshots = brreg.lookup(query, timeout=timeout, fixture_dir=fixture_dir, bulk=bulk)
        # Ensure global query metadata is present without altering legacy keys.
        result.setdefault('entity_id', query.entity_id)
        result['query'] = query.to_dict()
        return result, snapshots

    result = envelope(
        query.entity_id,
        state='not_available',
        message=None,
        query=query.to_dict(),
    )
    result['source_mode'] = 'live'
    result['legal_identity'] = {'organisation_number': query.entity_id, 'entity_id': query.entity_id}
    if query.name:
        result['legal_identity']['name'] = query.name
    if query.domain:
        result['candidates'].append({
            'kind': 'website',
            'value': f'https://{query.domain}/',
            'status': 'unverified',
            'discovery_source': 'user_query',
        })
    for field in EXTERNAL:
        result['availability'].setdefault(field, {'state': 'not_available', 'reason': 'not_researched_yet'})

    connectors: list[RegistryConnector] = []
    if query.registry == 'sec_edgar' or query.ticker or query.country == 'US':
        connectors.append(SecEdgarConnector())
    if query.registry == 'companies_house' or query.country == 'GB':
        connectors.append(CompaniesHouseConnector())
    connectors.append(GleifConnector())
    connectors.append(WikidataConnector())
    if not any(isinstance(c, SecEdgarConnector) for c in connectors) and query.name and not query.country:
        # Allow public-company ticker/name lookup even without explicit US country.
        connectors.append(SecEdgarConnector())

    snapshots: list[tuple[bytes, str]] = []
    matched_any = False
    for connector in connectors:
        if not connector.can_handle(query):
            continue
        payload, snaps = connector.lookup(query, timeout=timeout)
        if payload:
            matched_any = True
            _merge_registry_payload(result, payload)
            snapshots.extend(snaps)

    if matched_any:
        result['state'] = 'available'
        result['errors'] = []
    result['summary'] = company_summary(result)
    return result, snapshots
