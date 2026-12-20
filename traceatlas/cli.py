"""Command-line research interface for TraceAtlas."""
import argparse
import csv
import json
import math
import os
import sys
import uuid

from .core import run_batch
from .entity import parse_query, read_queries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', help='Text, JSONL, or CSV file of company names, domains, tickers, or registry IDs')
    parser.add_argument('--company', '--query', dest='companies', action='append', default=[], help='Company name, domain, ticker, or registry ID to research directly (repeatable)')
    parser.add_argument('--domain', help='Optional website domain qualifier when researching a single --company')
    parser.add_argument('--country', help='Optional ISO alpha-2 country qualifier when researching a single --company')
    parser.add_argument('--ticker', help='Optional ticker qualifier when researching a single --company')
    parser.add_argument('--output', default='runs/latest')
    parser.add_argument('--supervised', action='store_true', help='Stop a stalled worker before the time budget and finalize missing results')
    parser.add_argument('--internal-worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--run-id', help='Identifier written to the contract export and run report')
    parser.add_argument('--bulk', help='Offline frozen registry CSV or JSONL snapshot; gzip detected automatically')
    parser.add_argument('--fixtures', help='Offline JSON response folder; clearly labelled synthetic')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--budget-seconds', type=float, default=2700)
    parser.add_argument('--max-requests', type=int, help='Lower the shared request cap')
    parser.add_argument('--max-requests-per-entity', type=int, help='Per-entity request cap (default 40 in hybrid/auto, 20 in deterministic)')
    parser.add_argument('--timeout', type=float, default=12)
    parser.add_argument('--mode', default='deterministic', choices=('deterministic', 'hybrid', 'auto'), help='Research mode (default deterministic for legacy batch compatibility; use hybrid or auto for AI agent research)')
    parser.add_argument('--llm-provider', default='auto', help='LLM provider: auto, openai, anthropic, gemini, openrouter, ollama, openai_compatible, none')
    parser.add_argument('--llm-model', help='Explicit LLM model identifier')
    parser.add_argument('--search-provider', default='auto', help='Search backend: auto, duckduckgo, searxng, brave, tavily, exa, none')
    parser.add_argument('--max-steps', type=int, default=10, help='Maximum tool-calling steps per company in hybrid/auto mode')
    parser.add_argument('--allow-domain', action='append', default=[], help='Reviewed public website hostname; enables opt-in website research (repeatable)')
    parser.add_argument('--discover-websites', action='store_true', help='Probe derived candidate domains when no registry website is listed; obey robots.txt')
    parser.add_argument('--search-websites', action='store_true', help='Use Brave Search API to discover website and social candidates; requires BRAVE_SEARCH_API_KEY')
    parser.add_argument('--legal-sources', help='Reviewed JSON map of company numbers to news/filing URLs; also requires --allow-domain')
    parser.add_argument('--resume', action='store_true', help='Reuse evidence-checked terminal results from the same batch; retry failed/blocked inputs')
    args = parser.parse_args(argv)

    if not args.input and not args.companies:
        parser.error('provide --input or at least one --company / --query')
    if not 1 <= args.workers <= 8 or any(not math.isfinite(value) or value <= 0 for value in (args.budget_seconds, args.timeout)):
        parser.error('workers must be 1..8; budget and timeout must be positive')
    from .web import normalize_url
    from urllib.parse import urlsplit

    domains = []
    for domain in args.allow_domain:
        try:
            if any(c in domain for c in '/:@?#'):
                raise ValueError('hostname only')
            domains.append(urlsplit(normalize_url(domain)).hostname)
        except ValueError:
            parser.error('allow-domain must be a public HTTPS hostname')
    if args.fixtures and args.bulk:
        parser.error('bulk and fixtures are mutually exclusive')
    if args.fixtures and (domains or args.legal_sources):
        parser.error('fixture mode never makes website requests')
    if args.fixtures and args.search_websites:
        parser.error('fixture mode never makes web search requests')
    if args.search_websites and not os.environ.get('BRAVE_SEARCH_API_KEY', '').strip():
        parser.error('--search-websites requires BRAVE_SEARCH_API_KEY')

    queries = []
    if args.input:
        try:
            queries.extend(read_queries(args.input))
        except (OSError, UnicodeError, ValueError):
            parser.error('input file must be readable UTF-8 text')
    for raw_company in args.companies:
        if len(args.companies) == 1 and (args.domain or args.country or args.ticker):
            payload = {'name': raw_company}
            if args.domain:
                payload['domain'] = args.domain
            if args.country:
                payload['country'] = args.country
            if args.ticker:
                payload['ticker'] = args.ticker
            queries.append(parse_query(payload))
        else:
            queries.append(parse_query(raw_company))

    if not queries:
        parser.error('input file must contain at least one company query')

    try:
        from .legal import load_sources

        legal_sources = load_sources(args.legal_sources) if args.legal_sources else None
        if legal_sources and not domains:
            parser.error('legal sources require reviewed --allow-domain hosts')
        if args.supervised and not args.internal_worker:
            from .supervisor import supervise

            run_id = args.run_id or 'traceatlas-' + uuid.uuid4().hex[:12]
            command = [sys.executable, '-m', 'traceatlas', *(sys.argv[1:] if argv is None else argv), '--internal-worker', '--run-id', run_id]
            return supervise(command, [q.entity_id for q in queries], args.output, args.budget_seconds, run_id, 'fixture' if args.fixtures else 'bulk' if args.bulk else 'live')
        report = run_batch(
            queries,
            args.output,
            args.fixtures,
            args.workers,
            args.budget_seconds,
            args.timeout,
            domains,
            args.resume,
            legal_sources,
            args.bulk,
            args.max_requests,
            args.run_id,
            args.discover_websites,
            args.search_websites,
            mode=args.mode,
            llm_provider=args.llm_provider,
            llm_model=args.llm_model,
            search_provider=args.search_provider,
            max_steps=args.max_steps,
            max_requests_per_entity=args.max_requests_per_entity,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    return 0 if report['states']['failed'] == 0 else 2
