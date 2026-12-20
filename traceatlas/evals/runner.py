"""Quantitative benchmark runner and scorecard generator for TraceAtlas."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ..audit import validate_result, verify
from ..entity import clean_domain, normalize_company_name, parse_query
from ..models import atomic_write, canonical

CORE_FIELDS = (
    'legal_name',
    'website_identity',
    'company_description',
    'products_services',
    'headquarters',
    'founded_at',
    'leadership',
    'employee_estimate',
    'financials',
    'news',
)


def load_benchmark(path: str | Path) -> list[dict]:
    entries = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        entries.append(json.loads(line))
    return entries


def _claim_text_blob(result: dict, fields: tuple[str, ...] | None = None) -> str:
    parts = []
    for claim in result.get('claims', []):
        if fields and claim.get('field') not in fields:
            continue
        parts.append(canonical(claim.get('value')))
    return ' '.join(parts).casefold()


def _check_domain(result: dict, expected_domain: str) -> bool:
    exp = clean_domain(expected_domain)
    if not exp:
        return False
    for claim in result.get('claims', []):
        if claim.get('field') == 'website_identity':
            dom = clean_domain(str(claim.get('value', '')))
            if dom and (dom == exp or dom.endswith('.' + exp)):
                return True
    for ev in result.get('evidence', []):
        if ev.get('source_class') == 'verified_company_website':
            dom = clean_domain(str(ev.get('source_url', '')))
            if dom and (dom == exp or dom.endswith('.' + exp)):
                return True
    return False


def _check_country(result: dict, expected_country: str) -> bool:
    code = expected_country.strip().upper()
    blob = _claim_text_blob(result, ('jurisdiction', 'headquarters', 'registered_address'))
    if code.casefold() in blob:
        return True
    aliases = {
        'US': ('united states', 'usa', 'u.s.', 'california', 'cupertino', 'san francisco', 'delaware', 'de', 'ca', 'ny', 'new york', 'wa'),
        'GB': ('united kingdom', 'uk', 'london', 'england', 'britain'),
        'NO': ('norway', 'norge', 'stavanger', 'oslo', 'bergen'),
        'SE': ('sweden', 'stockholm'),
        'FR': ('france', 'paris'),
        'NL': ('netherlands', 'amsterdam'),
        'IN': ('india', 'bengaluru', 'bangalore', 'mumbai'),
    }
    return any(alias in blob for alias in aliases.get(code, ()))


def _check_identifiers(result: dict, expected_ids: list[str]) -> tuple[int, int]:
    if not expected_ids:
        return 0, 0
    blob = _claim_text_blob(result, ('identifiers', 'legal_name')).replace('-', '').replace(' ', '')
    org_no = str(result.get('organisation_number', '')).casefold()
    hits = 0
    for ident in expected_ids:
        needle = str(ident).casefold().replace('-', '').replace(' ', '')
        if needle in blob or needle == org_no:
            hits += 1
    return hits, len(expected_ids)


def _check_leadership(result: dict, expected_any: list[str]) -> bool:
    if not expected_any:
        return True
    blob = normalize_company_name(_claim_text_blob(result, ('leadership', 'company_description', 'news')))
    return any(normalize_company_name(name) in blob for name in expected_any)


def _check_industry(result: dict, keywords: list[str]) -> bool:
    if not keywords:
        return True
    blob = _claim_text_blob(result, ('industry', 'business_activity', 'company_description', 'products_services', 'website_identity'))
    return any(kw.casefold() in blob for kw in keywords)


def evaluate_results(entries: list[dict], results: list[dict], run_dir: str | Path | None = None) -> dict:
    """Compute audit, coverage, ground-truth, abstention, and efficiency metrics."""
    audit_report = verify(run_dir) if run_dir is not None else None
    per_company = []
    field_hits = {field: 0 for field in CORE_FIELDS}
    non_abstain_count = 0
    gt_passed = 0
    gt_total = 0
    abstain_total = 0
    abstain_passed = 0
    submitted_total = 0
    accepted_total = 0
    rejected_total = 0
    rejection_reasons: dict[str, int] = {}
    runtimes_ms = []
    requests_list = []
    tokens_list = []
    total_cost = 0.0
    row_audit_passed = 0

    for entry, result in zip(entries, results):
        row_ok = True
        row_audit_err = None
        if run_dir is not None:
            try:
                validate_result(result, Path(run_dir))
            except Exception as exc:
                row_ok = False
                row_audit_err = str(exc)
        if row_ok:
            row_audit_passed += 1

        present_fields = {c.get('field') for c in result.get('claims', [])}
        # Treat registered_employees / registered_address as coverage fallbacks.
        if 'registered_employees' in present_fields:
            present_fields.add('employee_estimate')
        if 'registered_address' in present_fields:
            present_fields.add('headquarters')
        must_abstain = bool(entry.get('must_abstain'))
        checks: dict[str, bool | str] = {}

        if must_abstain:
            abstain_total += 1
            abstained = len(result.get('claims', [])) == 0
            checks['abstained'] = abstained
            if abstained:
                abstain_passed += 1
        else:
            non_abstain_count += 1
            for field in CORE_FIELDS:
                if field in present_fields:
                    field_hits[field] += 1
            if entry.get('expected_domain'):
                ok = _check_domain(result, entry['expected_domain'])
                checks['domain'] = ok
                gt_total += 1
                gt_passed += int(ok)
            if entry.get('expected_country'):
                ok = _check_country(result, entry['expected_country'])
                checks['country'] = ok
                gt_total += 1
                gt_passed += int(ok)
            if entry.get('expected_identifiers'):
                h, t = _check_identifiers(result, entry['expected_identifiers'])
                checks['identifiers'] = f'{h}/{t}'
                gt_total += t
                gt_passed += h
            if entry.get('expected_leadership_any'):
                ok = _check_leadership(result, entry['expected_leadership_any'])
                checks['leadership'] = ok
                gt_total += 1
                gt_passed += int(ok)
            if entry.get('expected_industry_keywords'):
                ok = _check_industry(result, entry['expected_industry_keywords'])
                checks['industry'] = ok
                gt_total += 1
                gt_passed += int(ok)

        agent_tel = result.get('agent_research') or {}
        submitted_total += int(agent_tel.get('claims_submitted', 0))
        accepted_total += int(agent_tel.get('claims_accepted', 0))
        rejected_total += int(agent_tel.get('claims_rejected', 0))
        for reason, count in (agent_tel.get('rejection_reasons') or {}).items():
            rejection_reasons[reason] = rejection_reasons.get(reason, 0) + count

        ops = result.get('operations') or {}
        runtimes_ms.append(float(ops.get('runtime_ms', 0)))
        requests_list.append(int(ops.get('requests', 0)))
        tokens_list.append(int(ops.get('llm_tokens', 0)))
        total_cost += float(ops.get('third_party_cost_usd', 0))

        covered = [f for f in CORE_FIELDS if f in present_fields]
        per_company.append({
            'id': entry.get('id', result.get('entity_id')),
            'entity_id': result.get('entity_id', result.get('organisation_number')),
            'state': result.get('state'),
            'claims_count': len(result.get('claims', [])),
            'covered_core_fields': covered,
            'missing_core_fields': [f for f in CORE_FIELDS if f not in present_fields] if not must_abstain else [],
            'checks': checks,
            'audit_passed': row_ok,
            'audit_error': row_audit_err,
            'runtime_s': round(float(ops.get('runtime_ms', 0)) / 1000.0, 2),
            'requests': int(ops.get('requests', 0)),
            'tokens': int(ops.get('llm_tokens', 0)),
            'cost_usd': round(float(ops.get('third_party_cost_usd', 0)), 6),
            'agent_errors': agent_tel.get('errors', []),
            'agent_rejections': agent_tel.get('rejection_reasons', {}),
        })

    n = len(entries) or 1
    per_field_coverage = {
        field: round(field_hits[field] / non_abstain_count, 4) if non_abstain_count else 0.0
        for field in CORE_FIELDS
    }
    avg_coverage = round(sum(per_field_coverage.values()) / len(CORE_FIELDS), 4) if non_abstain_count else 0.0
    top_rejections = dict(sorted(rejection_reasons.items(), key=lambda kv: kv[1], reverse=True)[:10])

    return {
        'companies_evaluated': len(entries),
        'audit_passed': audit_report['passed'] if audit_report is not None else (row_audit_passed == len(entries)),
        'audit_pass_rate': round(row_audit_passed / n, 4),
        'audit_errors': audit_report['errors'] if audit_report is not None else [],
        'field_coverage_avg': avg_coverage,
        'per_field_coverage': per_field_coverage,
        'ground_truth_passed': gt_passed,
        'ground_truth_total': gt_total,
        'ground_truth_accuracy': round(gt_passed / gt_total, 4) if gt_total else None,
        'abstention_passed': abstain_passed,
        'abstention_total': abstain_total,
        'abstention_accuracy': round(abstain_passed / abstain_total, 4) if abstain_total else None,
        'claims_submitted': submitted_total,
        'claims_accepted': accepted_total,
        'claims_rejected': rejected_total,
        'quote_acceptance_rate': round(accepted_total / submitted_total, 4) if submitted_total else None,
        'top_rejection_reasons': top_rejections,
        'avg_runtime_s': round(sum(runtimes_ms) / n / 1000.0, 2),
        'avg_requests': round(sum(requests_list) / n, 2),
        'avg_tokens': round(sum(tokens_list) / n, 1),
        'total_cost_usd': round(total_cost, 6),
        'companies': per_company,
    }


def format_summary_markdown(scorecard: dict) -> str:
    lines = [
        '# TraceAtlas Evaluation Scorecard',
        '',
        '| Metric | Value |',
        '| --- | --- |',
        f"| Companies evaluated | {scorecard['companies_evaluated']} |",
        f"| Audit passed | {scorecard['audit_passed']} ({scorecard['audit_pass_rate']:.1%}) |",
        f"| Avg core field coverage | {scorecard['field_coverage_avg']:.1%} |",
        f"| Ground-truth accuracy | {scorecard['ground_truth_passed']}/{scorecard['ground_truth_total']} ({(scorecard['ground_truth_accuracy'] or 0):.1%}) |",
        f"| Abstention accuracy | {scorecard['abstention_passed']}/{scorecard['abstention_total']} |",
        f"| Quote acceptance rate | {scorecard['claims_accepted']}/{scorecard['claims_submitted']} |",
        f"| Avg runtime / company | {scorecard['avg_runtime_s']}s |",
        f"| Avg requests / company | {scorecard['avg_requests']} |",
        f"| Avg LLM tokens / company | {scorecard['avg_tokens']} |",
        f"| Total estimated cost | ${scorecard['total_cost_usd']:.6f} |",
        '',
        '## Per-Company Results',
        '',
        '| Company | State | Claims | Missing Core Fields | Checks | Audit | Cost |',
        '| --- | --- | ---: | --- | --- | --- | ---: |',
    ]
    for row in scorecard['companies']:
        checks_str = ', '.join(f'{k}={v}' for k, v in row['checks'].items()) or '-'
        missing = ', '.join(row['missing_core_fields'][:5]) or 'none'
        lines.append(
            f"| {row['id']} | {row['state']} | {row['claims_count']} | {missing} | {checks_str} | {'PASS' if row['audit_passed'] else 'FAIL'} | ${row['cost_usd']:.5f} |"
        )
    if scorecard['top_rejection_reasons']:
        lines.extend(['', '## Top Verifier Rejection Reasons', ''])
        for reason, count in scorecard['top_rejection_reasons'].items():
            lines.append(f'- `{reason}`: {count}')
    return '\n'.join(lines) + '\n'


def run_benchmark(
    benchmark_path: str | Path,
    output_dir: str | Path,
    limit: int | None = None,
    subset: list[str] | None = None,
    mode: str = 'hybrid',
    llm_provider: str = 'auto',
    llm_model: str | None = None,
    search_provider: str = 'auto',
    max_steps: int = 10,
    workers: int = 2,
    budget_seconds: float = 600.0,
    timeout: float = 15.0,
    fixture_dir: str | Path | None = None,
) -> dict:
    from ..core import run_batch

    entries = load_benchmark(benchmark_path)
    if subset:
        wanted = {s.strip() for s in subset if s.strip()}
        entries = [e for e in entries if e.get('id') in wanted]
    if limit is not None:
        entries = entries[:limit]
    if not entries:
        raise ValueError('no_benchmark_entries_selected')

    queries = [parse_query(e['query']) for e in entries]
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    run_batch(
        queries,
        out,
        fixture_dir=fixture_dir,
        workers=workers,
        budget=budget_seconds,
        timeout=timeout,
        mode=mode,
        llm_provider=llm_provider,
        llm_model=llm_model,
        search_provider=search_provider,
        max_steps=max_steps,
    )
    results = [
        json.loads(line)
        for line in (out / 'profiles.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    scorecard = evaluate_results(entries, results, run_dir=out)
    atomic_write(out / 'eval_report.json', json.dumps(scorecard, indent=2) + '\n')
    atomic_write(out / 'eval_summary.md', format_summary_markdown(scorecard))
    return scorecard


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--benchmark', default='benchmarks/global_companies.jsonl')
    parser.add_argument('--output', default='runs/eval-latest')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--subset', help='Comma-separated benchmark entry IDs')
    parser.add_argument('--mode', default='hybrid', choices=('auto', 'hybrid', 'deterministic'))
    parser.add_argument('--llm-provider', default='auto')
    parser.add_argument('--llm-model')
    parser.add_argument('--search-provider', default='auto')
    parser.add_argument('--max-steps', type=int, default=10)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--budget-seconds', type=float, default=600.0)
    parser.add_argument('--timeout', type=float, default=15.0)
    parser.add_argument('--offline-fixtures', help='Optional fixture directory for offline eval testing')
    args = parser.parse_args(argv)

    subset = args.subset.split(',') if args.subset else None
    scorecard = run_benchmark(
        benchmark_path=args.benchmark,
        output_dir=args.output,
        limit=args.limit,
        subset=subset,
        mode=args.mode,
        llm_provider=args.llm_provider,
        llm_model=args.llm_model,
        search_provider=args.search_provider,
        max_steps=args.max_steps,
        workers=args.workers,
        budget_seconds=args.budget_seconds,
        timeout=args.timeout,
        fixture_dir=args.offline_fixtures,
    )
    print(json.dumps(scorecard, indent=2))
    return 0 if scorecard['audit_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
