"""Bounded hybrid AI evidence-research agent with deterministic claim verification."""
from __future__ import annotations

import http.client
import json
import re
import time
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from .entity import clean_domain
from .llm import LLMClient, LLMError
from .models import company_summary, digest, now
from .network import BudgetError
from .pdf import PdfExtractionUnavailable, extract_pdf_text, fetch_pdf, page_for_span
from .registries.base import fetch_json
from .registries.wikidata import extract_wikipedia_text
from .search import search_web as run_search_web
from .verifier import ALLOWED_FIELDS, verify_extracted_claim
from .web import (
    AccessError,
    Document,
    SiteSession,
    _link_priority,
    normalize_social_url,
    normalize_url,
    verify_global_company_page,
)

AGENT_TOOLS = [
    {
        'name': 'search_web',
        'description': (
            'Search the public web for official company pages, filings, news, leadership, '
            'funding, or products. Results are leads only; always fetch a page before citing it.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': 'Focused search query string.'},
                'purpose': {'type': 'string', 'description': 'What missing fact(s) this search targets.'},
            },
            'required': ['query'],
        },
    },
    {
        'name': 'fetch_page',
        'description': (
            'Fetch and archive an HTTPS web page (HTML) or PDF document. Returns an evidence_id, '
            'whether it is the official site, normalized text excerpt, and key internal links.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'url': {'type': 'string', 'description': 'Public HTTPS URL to fetch and snapshot.'},
            },
            'required': ['url'],
        },
    },
    {
        'name': 'read_snapshot_section',
        'description': (
            'Search inside an already-fetched snapshot by keywords to inspect relevant exact text '
            'windows without making another network request.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'evidence_id': {'type': 'string', 'description': 'Snapshot evidence_id returned by fetch_page.'},
                'query_terms': {'type': 'string', 'description': 'Keywords or phrases to locate.'},
            },
            'required': ['evidence_id', 'query_terms'],
        },
    },
    {
        'name': 'submit_claims',
        'description': (
            'Submit structured company claims extracted from fetched snapshots. Every claim MUST '
            'include the snapshot evidence_id and an exact verbatim evidence_quote copied from '
            'the snapshot text (>= 12 chars). Claims failing deterministic verification are rejected '
            'with a specific reason so you can fix or abstain.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'claims': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'field': {'type': 'string', 'enum': sorted(ALLOWED_FIELDS)},
                            'value': {},
                            'evidence_id': {'type': 'string'},
                            'evidence_quote': {'type': 'string'},
                            'reporting_period': {'type': ['string', 'null']},
                            'effective_date': {'type': ['string', 'null']},
                        },
                        'required': ['field', 'value', 'evidence_id', 'evidence_quote'],
                    },
                },
            },
            'required': ['claims'],
        },
    },
    {
        'name': 'finish',
        'description': 'Complete research when high-value fields are verified or unavailable.',
        'parameters': {
            'type': 'object',
            'properties': {
                'notes': {'type': 'string', 'description': 'Brief summary of verified coverage and remaining gaps.'},
            },
            'required': ['notes'],
        },
    },
]

PRIORITY_FIELDS = (
    'website_identity',
    'company_description',
    'products_services',
    'headquarters',
    'founded_at',
    'leadership',
    'employee_estimate',
    'financials',
    'funding',
    'investors',
    'news',
    'social_pages',
)

SYSTEM_PROMPT = """You are TraceAtlas, an evidence-verified global company intelligence agent.

Core rules (strictly enforced by a deterministic offline auditor):
1. Every claim you submit MUST come from a snapshot fetched in this session via `fetch_page`.
2. Every claim MUST include `evidence_id` and `evidence_quote` copied VERBATIM (exact substring, >= 12 chars) from the fetched text. Never paraphrase or alter characters inside `evidence_quote`.
3. Never invent, extrapolate, or guess numbers, dates, names, locations, or URLs. Missing facts stay missing.
4. For `leadership`, use {"name": "Full Name", "role": "Title"} where both name and role appear in the quote.
5. For `funding`, use {"round": "Series X", "amount": 100000000, "currency": "USD", "date": "2024"} with exact figures present in the quote.
6. For `employee_estimate`, use an integer or {"count": N, "as_of": "..."} with the number present in the quote.
7. Prefer primary sources: official website (homepage, /about, /company, /leadership, /newsroom, /press, /products), official registries, filings, and Wikimedia reference extracts.

High-recall workflow:
1. If a company domain or official website candidate is listed, fetch the official homepage FIRST and extract `website_identity`, `company_description`, `products_services`, `industry`, and follow 1-2 high-value internal links (e.g. `/about`, `/company`, `/leadership`, `/newsroom`, `/press`).
2. Fetch any seeded Wikipedia reference page (or call `search_web` to locate one or authoritative press). On long articles, use `read_snapshot_section` targeting: `CEO`, `founder`, `headquarters`, `employees`, `revenue`, `funding`, `investors`, `products`, `lawsuit`.
3. Batch ALL verifiable missing priority fields (`website_identity`, `company_description`, `products_services`, `industry`, `headquarters`, `founded_at`, `leadership`, `employee_estimate`, `financials`, `funding`, `investors`, `news`, `social_pages`) into `submit_claims` calls with exact verbatim quotes.
4. If `submit_claims` rejects any claim, read the exact rejection reason and immediately resubmit a corrected verbatim quote/value (or drop it if unsupported).
5. If the target company does not exist or cannot be reliably matched to any real entity, submit ZERO claims and call `finish` immediately explaining why.
"""


def _is_same_company_domain(url: str, domain: str | None) -> bool:
    if not domain:
        return False
    host = clean_domain(url)
    target = clean_domain(domain)
    if not host or not target:
        return False
    return host == target or host.endswith('.' + target)


def _find_windows(text: str, query_terms: str, window: int = 380, max_windows: int = 3) -> list[str]:
    terms = [t for t in re.findall(r'\w+', query_terms.casefold()) if len(t) >= 2]
    if not terms:
        return [text[:1200]] if text else []
    lowered = text.casefold()
    hits: list[int] = []
    for term in terms:
        pos = lowered.find(term)
        while pos >= 0 and len(hits) < 20:
            hits.append(pos)
            pos = lowered.find(term, pos + len(term) + 50)
    hits.sort()
    spans: list[tuple[int, int]] = []
    for pos in hits:
        s = max(0, pos - window // 2)
        e = min(len(text), pos + window)
        if spans and s <= spans[-1][1] + 40:
            spans[-1] = (spans[-1][0], max(spans[-1][1], e))
        else:
            spans.append((s, e))
        if len(spans) >= max_windows:
            break
    if not spans:
        return [text[:1200]] if text else []
    return [text[s:e] for s, e in spans]


def _missing_fields_summary(result: dict) -> list[str]:
    present = {claim['field'] for claim in result.get('claims', [])}
    return [f for f in PRIORITY_FIELDS if f not in present]


def _seed_prompt(query, result: dict) -> str:
    identity = result.get('legal_identity', {})
    existing_fields = sorted({c['field'] for c in result.get('claims', [])})
    missing = _missing_fields_summary(result)
    candidates = [
        f"- {c.get('kind')}: {c.get('value')} ({c.get('discovery_source', 'seed')})"
        for c in result.get('candidates', [])[:8]
        if isinstance(c, dict) and c.get('value')
    ]
    lines = [
        f'Target company query: {query.raw_input}',
        f'Entity ID: {query.entity_id}',
        f'Known name: {identity.get("name") or query.name or "unknown"}',
        f'Known domain: {query.domain or "unknown"}',
        f'Known country: {query.country or "unknown"}',
        f'Known ticker: {query.ticker or "none"}',
        f'Already verified fields from registries/seed: {", ".join(existing_fields) or "none"}',
        f'Priority missing fields to research: {", ".join(missing) or "none"}',
    ]
    if candidates:
        lines.append('Seed candidate URLs (unverified until fetched):')
        lines.extend(candidates)
    lines.append('Start researching using tools, submit verified claims with exact verbatim quotes, and call `finish` when done.')
    return '\n'.join(lines)


def research_company(
    query,
    result: dict,
    llm_client: LLMClient,
    deadline: float,
    search_provider: str = 'auto',
    max_steps: int = 10,
    max_pages: int = 10,
    session_factory=SiteSession,
    search_fn=run_search_web,
    pdf_fetcher=fetch_pdf,
    json_fetcher=fetch_json,
) -> list[tuple[bytes, str]]:
    """Run the bounded LLM research loop and return newly archived snapshot blobs."""
    blobs: list[tuple[bytes, str]] = []
    telemetry = {
        'provider': llm_client.config.provider,
        'model': llm_client.config.model,
        'steps': 0,
        'pages_fetched': 0,
        'search_queries': 0,
        'search_cost_usd': 0.0,
        'claims_submitted': 0,
        'claims_accepted': 0,
        'claims_rejected': 0,
        'rejection_reasons': {},
        'prompt_tokens': 0,
        'completion_tokens': 0,
        'llm_cost_usd': 0.0,
        'cost_usd': 0.0,
        'errors': [],
        'finish_notes': None,
    }
    result['agent_research'] = telemetry

    # Cache fetched snapshots by evidence_id for section inspection and claim verification.
    fetched: dict[str, dict] = {}
    fetched_urls: set[str] = set()
    sessions: dict[str, object] = {}
    existing_claim_ids = {c['id'] for c in result.get('claims', [])}
    existing_evidence_ids = {e['id'] for e in result.get('evidence', [])}

    # Resolve best known domain for official-site attribution.
    target_domain = query.domain
    if not target_domain:
        for cand in result.get('candidates', []):
            if cand.get('kind') == 'website' and cand.get('status') in ('verified', 'unverified'):
                target_domain = clean_domain(cand.get('value'))
                if target_domain:
                    break

    def record_rejection(reason: str):
        telemetry['claims_rejected'] += 1
        reasons = telemetry['rejection_reasons']
        reasons[reason] = reasons.get(reason, 0) + 1

    def ensure_evidence_attached(ev_id: str):
        meta = fetched[ev_id]
        if ev_id in existing_evidence_ids:
            return
        existing_evidence_ids.add(ev_id)
        result['evidence'].append(meta['evidence'])
        blobs.append((meta['body'], meta['suffix']))

    def handle_search(args: dict) -> dict:
        q = str(args.get('query', '')).strip()
        if not q:
            return {'error': 'empty_query'}
        if search_provider in ('none', 'off', 'disabled'):
            return {'error': 'search_disabled'}
        remaining = max(0.5, deadline - time.monotonic())
        if remaining <= 0.5:
            return {'error': 'deadline_exhausted'}
        res = search_fn(q, provider=search_provider, max_results=8, country=query.country, timeout=min(12.0, remaining))
        telemetry['search_queries'] += 1
        telemetry['search_cost_usd'] = round(telemetry['search_cost_usd'] + res.cost_usd, 6)
        if res.error:
            telemetry['errors'].append(res.error)
            return {'error': res.error, 'provider': res.provider, 'results': []}
        for item in res.results:
            url = item.get('url')
            if url and not any(c.get('value') == url for c in result.get('candidates', [])):
                result.setdefault('candidates', []).append({
                    'kind': 'website',
                    'value': url,
                    'status': 'discovered',
                    'discovery_source': f'agent_search:{res.provider}',
                })
        return {
            'provider': res.provider,
            'results': res.results[:8],
            'note': 'Snippets are leads only. Call fetch_page before citing any fact.',
        }

    def handle_fetch(args: dict) -> dict:
        nonlocal target_domain
        raw_url = str(args.get('url', '')).strip()
        if telemetry['pages_fetched'] >= max_pages:
            return {'error': 'page_fetch_limit_reached'}
        try:
            url = normalize_url(raw_url)
        except ValueError as exc:
            return {'error': str(exc)}
        if url in fetched_urls:
            existing = next((v for v in fetched.values() if v['url'] == url), None)
            if existing:
                return {
                    'evidence_id': existing['id'],
                    'url': existing['url'],
                    'already_fetched': True,
                    'text_excerpt': existing['text'][:3500],
                }
        fetched_urls.add(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return {'error': 'deadline_exhausted'}
        parsed_url = urlsplit(url)
        is_wiki = parsed_url.hostname == 'en.wikipedia.org' and parsed_url.path.startswith('/wiki/')
        is_pdf = parsed_url.path.casefold().endswith('.pdf')
        meta_description = None
        og_description = None
        try:
            if is_wiki:
                page_title = unquote(parsed_url.path.split('/wiki/', 1)[1]).replace('_', ' ').strip()
                wiki_api_url = (
                    'https://en.wikipedia.org/w/api.php?'
                    + urlencode({
                        'action': 'query',
                        'prop': 'extracts',
                        'explaintext': '1',
                        'redirects': '1',
                        'titles': page_title,
                        'format': 'json',
                    })
                )
                body = json_fetcher(wiki_api_url, min(15.0, max(1.0, remaining)), max_bytes=2_000_000)
                text = extract_wikipedia_text(body)
                if not text:
                    raise AccessError('wikipedia_extract_empty')
                final_url = wiki_api_url
                pages = []
                suffix = '.json'
                source_class = 'wikipedia_article'
                title = page_title
                links_out = []
                is_official = False
            elif is_pdf:
                body, final_url = pdf_fetcher(url, deadline)
                text, pages = extract_pdf_text(body)
                suffix = '.pdf'
                source_class = 'verified_pdf_document'
                title = urlsplit(final_url).path.rsplit('/', 1)[-1]
                links_out = []
                is_official = _is_same_company_domain(final_url, target_domain)
            else:
                # Follow up to 3 safe HTTPS redirects with DNS/robots re-validation.
                current_url = url
                body = b''
                final_url = url
                for _ in range(4):
                    host = urlsplit(current_url).hostname
                    try:
                        if host not in sessions:
                            sessions[host] = session_factory('https://' + host + '/', deadline)
                        sess = sessions[host]
                        body = sess.page(current_url)
                        final_url = current_url
                        break
                    except AccessError as exc:
                        if str(exc) == 'redirect_requires_new_candidate' and getattr(exc, 'redirect_url', None):
                            current_url = normalize_url(urljoin(current_url, exc.redirect_url))
                            continue
                        raise
                else:
                    raise AccessError('too_many_redirects')
                doc = Document(body)
                text = doc.text
                meta_description = next((d for d in doc.site_descriptions if isinstance(d, str) and d.strip()), None)
                og_description = doc.og_metadata.get('og:description')
                pages = []
                suffix = '.html'
                entity_name = result.get('legal_identity', {}).get('name') or query.name
                is_official = _is_same_company_domain(final_url, target_domain)
                if not is_official and not target_domain and entity_name:
                    proof = verify_global_company_page(doc, entity_name, domain=query.domain, registry_id=query.registry_id)
                    if proof is not None:
                        cand_dom = clean_domain(final_url)
                        if cand_dom and query.domain and cand_dom == query.domain:
                            is_official = True
                source_class = 'verified_company_website' if is_official else 'verified_web_document'
                title = doc.headings[0] if doc.headings else ''
                links_out = []
                seen_links = set()
                for href in doc.links[:100]:
                    if not href or href.startswith(('mailto:', 'tel:', '#')):
                        continue
                    try:
                        abs_url = normalize_url(urljoin(final_url, href))
                    except ValueError:
                        continue
                    if abs_url in seen_links:
                        continue
                    seen_links.add(abs_url)
                    if abs_url.startswith('https://') and urlsplit(abs_url).hostname == urlsplit(final_url).hostname:
                        links_out.append(abs_url)
                links_out.sort(key=_link_priority)
                links_out = links_out[:16]
        except (PdfExtractionUnavailable, AccessError, BudgetError, OSError, ValueError, http.client.HTTPException) as exc:
            err_msg = str(exc) if isinstance(exc, (PdfExtractionUnavailable, AccessError, BudgetError)) else type(exc).__name__
            telemetry['errors'].append(f'fetch:{err_msg}')
            return {'error': err_msg, 'url': url}

        telemetry['pages_fetched'] += 1
        key = digest(body)
        if key not in fetched:
            ev = {
                'id': key,
                'source_url': final_url,
                'retrieved_at': now(),
                'content_sha256': key,
                'snapshot_path': f'snapshots/{key}{suffix}',
                'source_class': source_class,
                'extractor_version': 'llm_verified_span_v1',
                'entity_id': query.entity_id,
                'legal_name': result.get('legal_identity', {}).get('name') or query.name,
                'target_domain': target_domain,
                'synthetic': False,
            }
            fetched[key] = {
                'id': key,
                'url': final_url,
                'body': body,
                'suffix': suffix,
                'text': text,
                'pages': pages,
                'evidence': ev,
                'is_official': is_official,
            }
        # Harvest verified social profile links from official site pages.
        if is_official and suffix == '.html':
            for href in Document(body).links[:120]:
                try:
                    social = normalize_social_url(urljoin(final_url, href))
                except ValueError:
                    continue
                if any(h in (urlsplit(social).hostname or '') for h in ('linkedin.com', 'x.com', 'twitter.com', 'github.com', 'youtube.com', 'instagram.com', 'facebook.com')):
                    if not any(c.get('value') == social for c in result.get('candidates', [])):
                        result.setdefault('candidates', []).append({
                            'kind': 'social_page',
                            'value': social,
                            'status': 'discovered',
                            'discovery_source': 'official_site_link',
                        })
        out_payload = {
            'evidence_id': key,
            'url': final_url,
            'title': title,
            'content_type': 'wikipedia_json' if is_wiki else 'pdf' if is_pdf else 'html',
            'is_official_site': is_official,
            'text_length': len(text),
            'text_excerpt': text[:6500],
            'internal_links': links_out,
        }
        if meta_description:
            out_payload['meta_description'] = meta_description[:400]
        if og_description and og_description != meta_description:
            out_payload['og_description'] = og_description[:400]
        return out_payload

    def handle_read_section(args: dict) -> dict:
        ev_id = str(args.get('evidence_id', '')).strip()
        terms = str(args.get('query_terms', '')).strip()
        meta = fetched.get(ev_id)
        if not meta:
            return {'error': 'unknown_evidence_id'}
        windows = _find_windows(meta['text'], terms)
        return {'evidence_id': ev_id, 'url': meta['url'], 'sections': windows}

    def handle_submit_claims(args: dict) -> dict:
        nonlocal target_domain
        candidates = args.get('claims')
        if not isinstance(candidates, list):
            return {'error': 'claims_must_be_list'}
        accepted = []
        rejected = []
        entity_name = result.get('legal_identity', {}).get('name') or query.name
        for idx, cand in enumerate(candidates[:30]):
            telemetry['claims_submitted'] += 1
            ev_id = cand.get('evidence_id') if isinstance(cand, dict) else None
            meta = fetched.get(ev_id) if isinstance(ev_id, str) else None
            if not meta:
                record_rejection('unknown_evidence_id')
                rejected.append({'index': idx, 'field': cand.get('field') if isinstance(cand, dict) else None, 'reason': 'unknown_evidence_id'})
                continue
            page_no = None
            if meta['pages'] and isinstance(cand.get('evidence_quote'), str):
                from .verifier import anchor_quote

                sp = anchor_quote(cand['evidence_quote'], meta['text'])
                if sp:
                    page_no = page_for_span(meta['pages'], sp[0])
            claim, reason = verify_extracted_claim(
                candidate=cand,
                document_text=meta['text'],
                source_url=meta['url'],
                evidence_id=meta['id'],
                entity_name=entity_name,
                domain=target_domain,
                entity_id=query.entity_id,
                source_class=meta['evidence']['source_class'],
                model=llm_client.config.model,
                page_number=page_no,
                html_body=meta['body'] if meta['suffix'] == '.html' else None,
            )
            if claim is None:
                record_rejection(reason or 'rejected')
                rejected.append({'index': idx, 'field': cand.get('field'), 'reason': reason})
                continue
            ensure_evidence_attached(meta['id'])
            if claim['id'] not in existing_claim_ids:
                existing_claim_ids.add(claim['id'])
                result['claims'].append(claim)
                result['availability'][claim['field']] = {'state': 'available'}
                if claim['field'] == 'legal_name' and not result['legal_identity'].get('name'):
                    result['legal_identity']['name'] = claim['value']
                    entity_name = claim['value']
                if claim['field'] == 'website_identity' and not target_domain:
                    target_domain = clean_domain(str(claim['value'])) or clean_domain(meta['url'])
                if result['state'] != 'available':
                    result['state'] = 'available'
                    result['errors'] = []
            telemetry['claims_accepted'] += 1
            accepted.append({'index': idx, 'field': claim['field'], 'subject': claim['subject']})
        return {'accepted': accepted, 'rejected': rejected}

    messages: list[dict] = [
        {'role': 'system', 'content': SYSTEM_PROMPT},
        {'role': 'user', 'content': _seed_prompt(query, result)},
    ]

    for _step in range(max_steps):
        if time.monotonic() >= deadline - 1.0:
            telemetry['errors'].append('deadline_exhausted')
            break
        telemetry['steps'] += 1
        try:
            response = llm_client.chat(
                messages=messages,
                tools=AGENT_TOOLS,
                temperature=0.0,
                max_tokens=2048,
                timeout=min(45.0, max(5.0, deadline - time.monotonic())),
            )
        except LLMError as exc:
            telemetry['errors'].append(str(exc))
            break
        telemetry['prompt_tokens'] += response.prompt_tokens
        telemetry['completion_tokens'] += response.completion_tokens
        telemetry['llm_cost_usd'] = round(telemetry['llm_cost_usd'] + response.cost_usd, 6)
        telemetry['cost_usd'] = round(telemetry['llm_cost_usd'] + telemetry['search_cost_usd'], 6)

        messages.append({
            'role': 'assistant',
            'content': response.text or '',
            'tool_calls': [
                {'id': tc.id, 'name': tc.name, 'arguments': tc.arguments}
                for tc in response.tool_calls
            ],
        })

        if not response.tool_calls:
            telemetry['finish_notes'] = response.text[:500] if response.text else None
            break

        finished = False
        for tc in response.tool_calls:
            if tc.name == 'search_web':
                tool_out = handle_search(tc.arguments)
            elif tc.name == 'fetch_page':
                tool_out = handle_fetch(tc.arguments)
            elif tc.name == 'read_snapshot_section':
                tool_out = handle_read_section(tc.arguments)
            elif tc.name == 'submit_claims':
                tool_out = handle_submit_claims(tc.arguments)
            elif tc.name == 'finish':
                telemetry['finish_notes'] = str(tc.arguments.get('notes', ''))[:500]
                tool_out = {'status': 'finished'}
                finished = True
            else:
                tool_out = {'error': f'unknown_tool:{tc.name}'}
            messages.append({
                'role': 'tool',
                'tool_call_id': tc.id,
                'name': tc.name,
                'content': json.dumps(tool_out, ensure_ascii=False),
            })
        if finished:
            break

    telemetry['cost_usd'] = round(telemetry['llm_cost_usd'] + telemetry['search_cost_usd'], 6)
    result['summary'] = company_summary(result)
    return blobs
