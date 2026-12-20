"""Norwegian Brønnøysundregistrene connector wrapping existing verified modules."""
from __future__ import annotations

from .. import accounts, registry, registry_extra
from ..models import valid_org
from .base import RegistryConnector


class BrregConnector(RegistryConnector):
    name = 'brreg'
    source_class = 'official_registry'

    def can_handle(self, query) -> bool:
        if query.registry == 'brreg':
            return True
        if query.country == 'NO' and query.registry_id and valid_org(query.registry_id):
            return True
        return valid_org(query.entity_id)

    def lookup(self, query, timeout: float = 12.0, fixture_dir=None, bulk=None):
        number = query.registry_id or query.entity_id
        args = (number, fixture_dir, timeout)
        result, body = registry.research(*args, bulk=bulk) if bulk is not None else registry.research(*args)
        snapshots: list[tuple[bytes, str]] = [(body, '.json')] if body is not None else []
        if bulk is None and not fixture_dir and result['state'] == 'available':
            account_body = accounts.enrich(result, timeout)
            if account_body is not None:
                snapshots.append((account_body, '.json'))
            snapshots.extend(registry_extra.enrich(result, timeout))
        result['entity_id'] = query.entity_id
        result['query'] = query.to_dict()
        return result, snapshots
