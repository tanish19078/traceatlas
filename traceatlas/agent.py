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
                            'value': {'type': 'string', 'description': 'REQUIRED non-empty string for prose/date/URL fields (company_description, products_services, headquarters, founded_at, industry, investors). Do NOT omit value on prose fields.'},
                            'structured_value': {
                                'type': 'object',
                                'description': (
                                    'Structured JSON object for leadership ({name, role}), '
                                    'funding ({round, amount, currency, date}), financials ({metric, amount, currency, period_end}), '
                                    'news ({headline, datePublished}), legal_cases ({reported_text, case_reference, published_at}), '
                                    'identifiers ({scheme, value}), or employee_estimate ({count, as_of}).'
                                ),
                                'properties': {
                                    'name': {'type': 'string'},
                                    'role': {'type': 'string'},
                                    'round': {'type': 'string'},
                                    'amount': {'type': 'number'},
                                    'currency': {'type': 'string'},
                                    'metric': {'type': 'string'},
                                    'period_end': {'type': 'string'},
                                    'date': {'type': 'string'},
                                    'headline': {'type': 'string'},
                                    'datePublished': {'type': 'string'},
                                    'scheme': {'type': 'string'},
                                    'value': {'type': 'string'},
                                    'count': {'type': 'number'},
                                    'as_of': {'type': 'string'},
                                    'reported_text': {'type': 'string'},
                                    'case_reference': {'type': 'string'},
                                    'published_at': {'type': 'string'},
                                },
                            },
                            'evidence_id': {'type': 'string'},
                            'evidence_quote': {'type': 'string'},
                            'reporting_period': {'type': ['string', 'null']},
                            'effective_date': {'type': ['string', 'null']},
                        },
                        'required': ['field', 'evidence_id', 'evidence_quote'],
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
2. Every claim MUST include `evidence_id` and `evidence_quote` copied as a SINGLE CONTIGUOUS VERBATIM substring (>= 12 chars) from `text_excerpt` or `read_snapshot_section`. NO ellipses (...), NO paraphrasing, NO combining two separate sentences.
3. Never invent, extrapolate, or guess numbers, dates, names, locations, or URLs. Missing facts stay missing.
4. For prose fields (`company_description`, `products_services`, `headquarters`, `founded_at`, `industry`), ALWAYS provide a non-empty `value` string (do NOT leave `value` empty or omit it).
5. For structured fields (`leadership`, `funding`, `financials`, `news`, `legal_cases`, `identifiers`, `employee_estimate`), pass `structured_value` as a JSON object:
   - `leadership`: {"name": "Full Name", "role": "Title"} (both name and role must appear in `evidence_quote`)
   - `funding`: {"round": "Series X", "amount": 100000000, "currency": "USD", "date": "2024"} — omit `round` unless the exact round label (e.g. Series A, Seed) appears verbatim in `evidence_quote`.
   - `news`: {"headline": "...", "datePublished": "YYYY-MM-DD" or "YYYY"} (include the year/date verbatim in `evidence_quote`)
   - `employee_estimate`: {"count": 12000, "as_of": "2024"}
6. If `fetch_page` returns `website_identity_auto_verified: true`, do NOT re-submit `website_identity` — focus on remaining missing fields.
7. Prefer primary sources: official company website (homepage, /about, /leadership, /newsroom, /press, /products), official registries, filings, and Wikimedia reference extracts.

High-recall workflow:
1. Always fetch BOTH the official website homepage (if known) AND the seeded Wikipedia `reference_page` (or call `search_web` if no Wikipedia page is seeded).
2. On Wikipedia articles, if `leadership`, `employee_estimate`, `funding`, `investors`, or `financials` are not in the first 6500 chars, call `read_snapshot_section(evidence_id, "CEO chief executive founder chairman")` and `read_snapshot_section(evidence_id, "employees revenue funding valuation investors")`.
3. For `news`: if missing, fetch one `/newsroom`, `/news`, `/press`, or `/blog` link from `internal_links` OR extract 1-2 dated recent milestones from the Wikipedia History / recent events section (ensure the year/date is verbatim inside `evidence_quote`).
4. Batch ALL verifiable missing priority fields (`website_identity`, `company_description`, `products_services`, `industry`, `headquarters`, `founded_at`, `leadership`, `employee_estimate`, `financials`, `funding`, `investors`, `news`, `social_pages`) into `submit_claims` calls.
5. If `submit_claims` rejects any claim, read the `reason` and `hint`, fix the quote or shape immediately, and resubmit (or drop if unsupported).
6. If the target company does not exist or cannot be reliably matched to any real entity, submit ZERO claims and call `finish` immediately explaining why.
"""

_NON_HTML_LINK_RE = re.compile(r'\.(?:xml|rss|atom|json|svg|png|jpe?g|gif|webp|css|js|ico|woff2?|zip)(?:$|[?#])|/cdn-cgi/', re.I)

_REJECTION_HINTS = {
    'empty_value': 'Provide a non-empty value string for prose fields (company_description, products_services, headquarters, founded_at, industry) or a populated structured_value object for structured fields.',
    'quote_not_found_in_snapshot': 'Copy one single contiguous verbatim substring directly from text_excerpt or read_snapshot_section (no ellipses, URLs, or paraphrasing).',
    'leadership_must_be_object': 'Pass structured_value={"name": "Full Name", "role": "Title"} with both name and role inside evidence_quote.',
    'leader_name_not_in_quote': 'Ensure every token of the leader name appears verbatim in evidence_quote.',
    'leader_role_not_in_quote': 'Include the exact title/role text from evidence_quote inside structured_value.role.',
    'funding_round_not_in_quote': 'Omit structured_value.round unless the exact round label (e.g. Series A, Seed) appears verbatim in evidence_quote.',
    'event_date_not_in_quote': 'Include the exact publication year or date verbatim inside evidence_quote (or omit datePublished if no date appears in the quote).',
    'website_url_not_grounded': 'Use the exact fetched official HTTPS URL (or a domain shown in evidence_quote).',
    'social_url_not_grounded': 'Use a social URL whose handle or full URL appears inside the fetched page.',
    'value_not_supported_by_quote': 'Keep prose value concise and use words directly present in evidence_quote.',
}


def _split_leadership_string(raw: str) -> dict | None:
    text = ' '.join(raw.split()).strip()
    if not text:
        return None
    # "Name (Role)"
    m = re.match(r'^(.+?)\s*\(([^()]{2,80})\)\s*$', text)
    if m:
        return {'name': m.group(1).strip(), 'role': m.group(2).strip()}
    # "Name, Role" or "Name - Role" or "Name — Role" or "Name: Role"
    for sep in (',', ' - ', ' — ', ' – ', ':'):
        if sep in text:
            left, right = text.split(sep, 1)
            if left.strip() and right.strip():
                return {'name': left.strip(), 'role': right.strip()}
    return {'name': text}


def _normalize_candidate(cand: dict) -> list[dict]:
    """Normalize tool-submitted claim shapes into canonical candidate dicts for verification."""
    if not isinstance(cand, dict):
        return []
    field = cand.get('field')
    scalar_fields = {
        'company_description', 'products_services', 'headquarters', 'founded_at',
        'industry', 'website_identity', 'legal_name', 'parent_company',
    }
    raw_struct = cand.get('structured_value')
    raw_val = cand.get('value')
    if field in scalar_fields and raw_val in (None, '') and isinstance(raw_struct, dict) and raw_struct:
        value = raw_struct.get('value') or raw_struct.get('text') or raw_struct.get('description') or raw_struct
    elif isinstance(raw_struct, dict) and raw_struct:
        value = {k: v for k, v in raw_struct.items() if v not in (None, '')} if field == 'funding' else raw_struct
    else:
        value = raw_val
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(('{', '[')):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    value = parsed
            except json.JSONDecodeError:
                pass

    base = {
        'field': field,
        'evidence_id': cand.get('evidence_id'),
        'evidence_quote': cand.get('evidence_quote'),
        'reporting_period': cand.get('reporting_period'),
        'effective_date': cand.get('effective_date'),
    }

    if field == 'leadership':
        items = value if isinstance(value, list) else [value]
        out = []
        for item in items:
            if isinstance(item, dict) and item.get('name'):
                out.append(dict(base, value=item))
            elif isinstance(item, str):
                parsed_leader = _split_leadership_string(item)
                out.append(dict(base, value=parsed_leader if parsed_leader else item))
            else:
                out.append(dict(base, value=item))
        return out or [dict(base, value=value)]

    if field == 'news' and isinstance(value, str) and value.strip():
        return [dict(base, value={'headline': value.strip(), 'datePublished': cand.get('effective_date')})]

    if field == 'investors' and isinstance(value, str) and ',' in value:
        parts = [p.strip() for p in value.split(',') if p.strip()]
        if parts:
            return [dict(base, value=parts)]

    if field == 'employee_estimate' and isinstance(value, str):
        cleaned = value.strip().replace(',', '').replace(' ', '')
        if re.fullmatch(r'\d{1,8}', cleaned):
            return [dict(base, value=int(cleaned))]

    return [dict(base, value=value)]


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
    raw_cands = [c for c in result.get('candidates', []) if isinstance(c, dict) and c.get('value')]
    # Keep high-signal sources visible so SEC filings never crowd out Wikipedia or official websites.
    selected: list[dict] = []
    seen_vals: set[str] = set()
    for kind, limit in (('website', 2), ('reference_page', 2), ('social_page', 2), ('sec_filing', 2)):
        count = 0
        for cand in raw_cands:
            if cand.get('kind') == kind and cand['value'] not in seen_vals:
                selected.append(cand)
                seen_vals.add(cand['value'])
                count += 1
                if count >= limit:
                    break
    candidates = [
        f"- {c.get('kind')}: {c.get('value')} ({c.get('discovery_source', 'seed')})"
        for c in selected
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
        'sample_rejections': [],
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

    def record_rejection(reason: str, field: str | None = None, quote: object = None):
        telemetry['claims_rejected'] += 1
        reasons = telemetry['rejection_reasons']
        reasons[reason] = reasons.get(reason, 0) + 1
        if len(telemetry['sample_rejections']) < 5:
            preview = str(quote)[:120] if isinstance(quote, str) else ''
            telemetry['sample_rejections'].append({'field': field, 'reason': reason, 'quote_preview': preview})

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
                    if abs_url in seen_links or _NON_HTML_LINK_RE.search(abs_url):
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
        # Harvest verified social profile links and auto-anchor official website_identity.
        website_auto_verified = False
        if is_official and suffix == '.html':
            page_doc = Document(body)
            for href in page_doc.links[:120]:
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
            if not any(c.get('field') == 'website_identity' for c in result.get('claims', [])) and len(text) >= 20:
                entity_name = result.get('legal_identity', {}).get('name') or query.name
                proof = verify_global_company_page(page_doc, entity_name, domain=target_domain, registry_id=query.registry_id)
                if proof is not None:
                    sp_start = max(0, proof[0] - 40)
                    sp_end = min(len(text), max(proof[1] + 80, sp_start + 60))
                else:
                    sp_start, sp_end = 0, min(len(text), 160)
                snippet = text[sp_start:sp_end].strip()
                if len(snippet) >= 12:
                    id_claim, id_err = verify_extracted_claim(
                        candidate={'field': 'website_identity', 'value': final_url, 'evidence_quote': snippet},
                        document_text=text,
                        source_url=final_url,
                        evidence_id=key,
                        entity_name=entity_name,
                        domain=target_domain,
                        entity_id=query.entity_id,
                        source_class=source_class,
                        model=llm_client.config.model,
                        html_body=body,
                    )
                    if id_claim is not None:
                        ensure_evidence_attached(key)
                        website_auto_verified = True
                        if id_claim['id'] not in existing_claim_ids:
                            existing_claim_ids.add(id_claim['id'])
                            result['claims'].append(id_claim)
                            result['availability']['website_identity'] = {'state': 'available'}
                            if result['state'] != 'available':
                                result['state'] = 'available'
                                result['errors'] = []
        out = {
            'evidence_id': key,
            'url': final_url,
            'title': title,
            'content_type': 'wikipedia_json' if is_wiki else 'pdf' if is_pdf else 'html',
            'is_official_site': is_official,
            'text_length': len(text),
            'text_excerpt': text[:6500],
            'internal_links': links_out,
        }
        if website_auto_verified:
            out['website_identity_auto_verified'] = True
        return out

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
        for idx, raw_cand in enumerate(candidates[:30]):
            expanded = _normalize_candidate(raw_cand) if isinstance(raw_cand, dict) else [raw_cand]
            for cand in expanded:
                telemetry['claims_submitted'] += 1
                ev_id = cand.get('evidence_id') if isinstance(cand, dict) else None
                meta = fetched.get(ev_id) if isinstance(ev_id, str) else None
                if not meta:
                    record_rejection('unknown_evidence_id', cand.get('field') if isinstance(cand, dict) else None, cand.get('evidence_quote') if isinstance(cand, dict) else None)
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
                    reason_key = reason or 'rejected'
                    record_rejection(reason_key, cand.get('field'), cand.get('evidence_quote'))
                    rej_entry = {'index': idx, 'field': cand.get('field'), 'reason': reason_key}
                    if reason_key in _REJECTION_HINTS:
                        rej_entry['hint'] = _REJECTION_HINTS[reason_key]
                    rejected.append(rej_entry)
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
