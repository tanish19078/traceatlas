"""Batch orchestration for global deterministic and hybrid AI company intelligence."""
from __future__ import annotations

import concurrent.futures
import gzip
import json
import math
import os
import time
import uuid
from pathlib import Path

from .entity import EntityQuery, parse_query
from .models import BASE, STATES, VERSION, atomic_write, canonical, digest, envelope, now, valid_org
from .registry import NoRedirect, research
from .store import Store
from .view import render


def read_inputs(path):
    """Read organisation numbers or query strings from text/JSONL (gzip auto-detected)."""
    numbers = []
    body = Path(path).read_bytes()
    if body.startswith(b'\x1f\x8b'):
        body = gzip.decompress(body)
    for line in body.decode('utf-8-sig').splitlines():
        if not line.strip():
            continue
        raw = line.strip()
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                value = value.get('organisation_number', value.get('organisasjonsnummer', value.get('entity_id', '')))
            raw = str(value) if value is not None else ''
        except json.JSONDecodeError:
            pass
        numbers.append(raw)
    return numbers


def _coerce_queries(inputs) -> list[EntityQuery]:
    items = list(inputs)
    if not items:
        raise ValueError('inputs must be a nonempty sequence of queries or strings')
    queries = []
    for item in items:
        if isinstance(item, EntityQuery):
            queries.append(item)
        elif isinstance(item, str):
            queries.append(parse_query(item))
        elif isinstance(item, dict):
            queries.append(parse_query(item))
        else:
            raise ValueError('inputs must contain strings, dicts, or EntityQuery instances')
    return queries


def run_batch(
    numbers,
    output,
    fixture_dir=None,
    workers=4,
    budget=300,
    timeout=12,
    allowed_domains=None,
    resume=False,
    legal_sources=None,
    bulk_path=None,
    max_requests=None,
    run_id=None,
    discover_websites=False,
    search_websites=False,
    mode='deterministic',
    llm_provider='auto',
    llm_model=None,
    search_provider='auto',
    max_steps=10,
    max_requests_per_entity=None,
):
    queries = _coerce_queries(numbers)
    entity_ids = [q.entity_id for q in queries]
    if type(workers) is not int or not 1 <= workers <= 8 or not math.isfinite(budget) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('invalid batch configuration')
    if bulk_path and fixture_dir:
        raise ValueError('bulk and fixtures are mutually exclusive')
    if legal_sources and fixture_dir:
        raise ValueError('fixture mode never requests legal sources')
    if search_websites and fixture_dir:
        raise ValueError('fixture mode never requests web search')
    if search_websites and not os.environ.get('BRAVE_SEARCH_API_KEY', '').strip():
        raise ValueError('BRAVE_SEARCH_API_KEY is required for web search')
    if mode not in ('deterministic', 'hybrid', 'auto'):
        raise ValueError('mode must be deterministic, hybrid, or auto')
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 128):
        raise ValueError('run_id must be a nonempty string up to 128 characters')

    run_id = run_id or 'traceatlas-' + uuid.uuid4().hex[:12]
    per_entity = max_requests_per_entity if max_requests_per_entity is not None else (40 if mode in ('hybrid', 'auto') else 20)
    if type(per_entity) is not int or per_entity < 0:
        raise ValueError('max_requests_per_entity must be a nonnegative integer')
    ceiling = per_entity * len(queries)
    if max_requests is not None and (type(max_requests) is not int or not 0 <= max_requests <= max(ceiling, 20 * len(queries))):
        raise ValueError('max_requests must be between 0 and the per-entity ceiling')

    started = time.monotonic()
    root = Path(output)
    root.mkdir(parents=True, exist_ok=True)
    from .bulk import BulkRegistry

    bulk = BulkRegistry(bulk_path, entity_ids) if bulk_path else None
    from .checkpoint import output_lock

    with output_lock(root):
        return _run_batch(
            queries,
            entity_ids,
            root,
            fixture_dir,
            workers,
            budget,
            timeout,
            allowed_domains,
            resume,
            started,
            legal_sources,
            bulk,
            ceiling if max_requests is None else max_requests,
            run_id,
            discover_websites,
            search_websites,
            mode=mode,
            llm_provider=llm_provider,
            llm_model=llm_model,
            search_provider=search_provider,
            max_steps=max_steps,
            per_entity_limit=per_entity,
        )


def _run_batch(
    queries,
    entity_ids,
    root,
    fixture_dir,
    workers,
    budget,
    timeout,
    allowed_domains,
    resume,
    started,
    legal_sources,
    bulk,
    max_requests,
    run_id,
    discover_websites=False,
    search_websites=False,
    mode='deterministic',
    llm_provider='auto',
    llm_model=None,
    search_provider='auto',
    max_steps=10,
    per_entity_limit=20,
):
    from .checkpoint import prepare

    # Only include extra_config when running non-default global/agent modes so legacy manifests match cleanly.
    extra_config = None
    if mode != 'deterministic':
        extra_config = {
            'research_mode': mode,
            'llm_provider': llm_provider,
            'llm_model': llm_model,
            'search_provider': search_provider,
        }
    recovered = prepare(
        root,
        entity_ids,
        fixture_dir,
        allowed_domains,
        resume,
        legal_sources,
        bulk.sha256 if bulk is not None else None,
        discover_websites,
        search_websites,
        extra_config=extra_config,
    )

    llm_client = None
    if mode in ('hybrid', 'auto') and not fixture_dir and bulk is None:
        from .llm import LLMClient, resolve_llm_config

        cfg = resolve_llm_config(llm_provider, llm_model)
        if cfg is not None:
            llm_client = LLMClient(cfg)

    from .network import RequestBudget, request_scope

    request_budget = RequestBudget(max_requests, started + budget, per_input_limit=per_entity_limit)
    run_started_at = now()
    store = Store(root)

    def task(query: EntityQuery):
        number = query.entity_id
        remaining = budget - (time.monotonic() - started)
        if remaining <= 0:
            return envelope(number, 'failed', 'time_budget_exhausted', query=query.to_dict()), None

        is_legacy_brreg = (
            fixture_dir is not None
            or bulk is not None
            or query.registry == 'brreg'
            or valid_org(number)
        )
        snapshots = []
        if is_legacy_brreg:
            arguments = (number, fixture_dir, min(timeout, max(0.1, remaining)))
            result, body = research(*arguments, bulk=bulk) if bulk is not None else research(*arguments)
            result.setdefault('entity_id', number)
            result['query'] = query.to_dict()
            if body is not None:
                snapshots.append((body, '.json'))
            if bulk is None and not fixture_dir and result['state'] == 'available':
                from .accounts import enrich

                account_body = enrich(result, min(timeout, max(0.1, remaining)))
                if account_body is not None:
                    snapshots.append((account_body, '.json'))
                from .registry_extra import enrich as enrich_registry_details

                snapshots.extend(enrich_registry_details(result, min(timeout, max(0.1, remaining))))
                if mode in ('hybrid', 'auto') and result.get('legal_identity', {}).get('name'):
                    from .registries import GleifConnector, WikidataConnector, _merge_registry_payload
                    from .entity import EntityQuery

                    enrich_q = EntityQuery(
                        entity_id=number,
                        raw_input=number,
                        name=result['legal_identity']['name'],
                        country='NO',
                        registry='auto',
                    )
                    for extra_conn in (GleifConnector(), WikidataConnector()):
                        extra_payload, extra_snaps = extra_conn.lookup(enrich_q, timeout=min(timeout, max(0.1, remaining)))
                        if extra_payload:
                            _merge_registry_payload(result, extra_payload)
                            snapshots.extend(extra_snaps)
        else:
            from .registries import resolve_registries

            result, reg_snaps = resolve_registries(query, timeout=min(timeout, max(0.1, remaining)))
            snapshots.extend(reg_snaps)

        if search_websites and not fixture_dir and result['state'] == 'available':
            from .search import discover_candidates

            search_remaining = budget - (time.monotonic() - started)
            discovery = discover_candidates(result, os.environ['BRAVE_SEARCH_API_KEY'], min(timeout, max(0.1, search_remaining)))
            result['candidates'] = discovery

        # Deterministic website crawl when explicitly requested or when a registry supplied a website.
        if (allowed_domains or discover_websites or search_websites) and not fixture_dir and result['state'] == 'available' and is_legacy_brreg:
            from .web import enrich

            deadline = min(started + budget, time.monotonic() + max(timeout, 30))
            if discover_websites or search_websites:
                pages = enrich(result, allowed_domains or [], deadline, discover=True)
            else:
                pages = enrich(result, allowed_domains or [], deadline)
            snapshots.extend(pages)

        if legal_sources and result['state'] == 'available':
            from .legal import enrich_legal

            pages = enrich_legal(result, legal_sources.get(number, []), allowed_domains or [], min(started + budget, time.monotonic() + timeout))
            snapshots.extend(pages)

        # Hybrid AI evidence agent loop.
        run_agent = llm_client is not None and not fixture_dir and bulk is None and (
            mode == 'hybrid' or (mode == 'auto' and (not is_legacy_brreg or result['state'] == 'available'))
        )
        if run_agent:
            from .agent import research_company

            agent_deadline = min(started + budget, time.monotonic() + max(timeout * 4, 60))
            agent_blobs = research_company(
                query,
                result,
                llm_client,
                agent_deadline,
                search_provider=search_provider,
                max_steps=max_steps,
            )
            snapshots.extend(agent_blobs)

        from .models import company_summary

        result['summary'] = company_summary(result)
        return result, snapshots or None

    def measured_task(query: EntityQuery, index: int):
        began = time.monotonic()
        began_at = now()
        with request_scope(request_budget, index):
            try:
                result, body = task(query)
            except Exception as exc:
                result, body = envelope(query.entity_id, 'failed', 'worker_' + type(exc).__name__, query=query.to_dict()), None
        result.setdefault('entity_id', query.entity_id)
        result['run'] = {
            'run_id': run_id,
            'started_at': began_at,
            'completed_at': now(),
            'terminal_status': 'failed' if result['state'] == 'failed' else 'completed',
        }
        from .search import LIST_PRICE_USD_PER_QUERY

        search_cost = result.get('search_research', {}).get('queries', 0) * LIST_PRICE_USD_PER_QUERY
        agent_tel = result.get('agent_research') or {}
        agent_cost = float(agent_tel.get('cost_usd', 0.0))
        llm_tokens = int(agent_tel.get('prompt_tokens', 0)) + int(agent_tel.get('completion_tokens', 0))
        result['operations'] = {
            'requests': request_budget.by_input.get(index, 0),
            'runtime_ms': round((time.monotonic() - began) * 1000, 3),
            'llm_tokens': llm_tokens,
            'third_party_cost_usd': round(search_cost + agent_cost, 6),
        }
        return result, body

    results = [recovered.get(index) for index in range(len(queries))]
    try:
        atomic_write(root / 'completion.jsonl', ''.join(canonical(recovered[index]) + '\n' for index in sorted(recovered)))
        with (root / 'completion.jsonl').open('a', encoding='utf-8') as journal:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                pending = {pool.submit(measured_task, query, index): index for index, query in enumerate(queries) if index not in recovered}
                for future in concurrent.futures.as_completed(pending):
                    index = pending[future]
                    try:
                        result, body = future.result()
                    except Exception as exc:
                        result, body = envelope(entity_ids[index], 'failed', 'worker_' + type(exc).__name__, query=queries[index].to_dict()), None
                    try:
                        result = store.save(result, body)
                    except Exception as exc:
                        result = envelope(entity_ids[index], 'failed', 'storage_' + type(exc).__name__, query=queries[index].to_dict())
                    if 'run' not in result:
                        result['run'] = {'run_id': run_id, 'started_at': run_started_at, 'completed_at': now(), 'terminal_status': 'failed'}
                        result['operations'] = {'requests': request_budget.by_input.get(index, 0), 'runtime_ms': 0, 'llm_tokens': 0, 'third_party_cost_usd': 0}
                    result['input_index'] = index
                    result['source_mode'] = 'fixture' if fixture_dir else 'bulk' if bulk is not None else 'live'
                    results[index] = result
                    journal.write(canonical(result) + '\n')
                    journal.flush()
                    os.fsync(journal.fileno())
        atomic_write(root / 'profiles.jsonl', ''.join(canonical(r) + '\n' for r in results))
        counts = {state: sum(r['state'] == state for r in results) for state in sorted(STATES)}
        completed_at = now()
        from .contract import export

        validation = export(results, root, entity_ids, run_id, run_started_at, completed_at, recovered)
        timings = sorted(r['operations']['runtime_ms'] for i, r in enumerate(results) if i not in recovered)
        models_used = [f'{llm_client.config.provider}/{llm_client.config.model}'] if llm_client is not None else []
        report = {
            'run_id': run_id,
            'started_at': run_started_at,
            'completed_at': completed_at,
            'contract_validation': validation,
            'p50_ms': timings[math.ceil(len(timings) * 0.5) - 1] if timings else None,
            'p95_ms': timings[math.ceil(len(timings) * 0.95) - 1] if timings else None,
            'version': VERSION,
            'mode': 'fixture' if fixture_dir else 'bulk' if bulk is not None else 'live',
            'research_mode': mode,
            'input_count': len(queries),
            'output_count': len(results),
            'resumed_count': len(recovered),
            'requests': request_budget.used,
            'request_limit': max_requests,
            'bulk_file_sha256': bulk.sha256 if bulk is not None else None,
            'states': counts,
            'duration_seconds': round(time.monotonic() - started, 3),
            'claim_count': sum(len(r['claims']) for r in results),
            'website_requests': sum(r.get('website_research', {}).get('requests', 0) for i, r in enumerate(results) if i not in recovered),
            'legal_requests': sum(r.get('legal_research', {}).get('requests', 0) for i, r in enumerate(results) if i not in recovered),
            'legal_reports': sum(r.get('legal_research', {}).get('reports_found', 0) for r in results),
            'website_pages_verified': sum(r.get('website_research', {}).get('pages_verified', 0) for r in results),
            'search_queries': sum(
                r.get('search_research', {}).get('queries', 0) + r.get('agent_research', {}).get('search_queries', 0)
                for i, r in enumerate(results) if i not in recovered
            ),
            'llm_tokens': sum(r.get('operations', {}).get('llm_tokens', 0) for i, r in enumerate(results) if i not in recovered),
            'external_api_cost_usd': round(sum(
                r.get('operations', {}).get('third_party_cost_usd', 0)
                for i, r in enumerate(results) if i not in recovered), 6),
            'models': models_used,
            'external_api_cost_basis': 'Estimated from provider listed rates (search and LLM); credits and account-specific pricing are not reflected.',
            'limitations': [
                'All published claims are verified against archived snapshots; external coverage depends on reachable public sources and configured providers.',
                'Search snippets are candidate discovery only. Claims require verified registry JSON pointers or exact verbatim quote spans.',
                'Direct API calls use a soft deadline; the supervised CLI can stop stalled research workers.',
            ],
        }
        atomic_write(root / 'report.json', json.dumps(report, indent=2) + '\n')
        render(results, root / 'index.html')
        return report
    finally:
        store.close()
