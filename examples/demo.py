"""Create an explicitly synthetic, offline global TraceAtlas demonstration."""
import json
from pathlib import Path

from traceatlas.contract import export
from traceatlas.entity import parse_query
from traceatlas.models import (
    VERSION,
    atomic_write,
    canonical,
    company_summary,
    digest,
    envelope,
    now,
)
from traceatlas.registries.companies_house import BASE as CH_BASE, EXTRACTOR_VERSION as CH_VER, extract_profile
from traceatlas.registries.gleif import BASE as GLEIF_BASE, EXTRACTOR_VERSION as GLEIF_VER, extract_gleif
from traceatlas.registries.sec_edgar import SUBMISSIONS_BASE, SUBMISSIONS_VERSION, extract_submissions
from traceatlas.registry import research
from traceatlas.verifier import verify_extracted_claim
from traceatlas.view import render
from traceatlas.web import Document


def _write_snapshot(snaps_dir: Path, body: bytes, suffix: str) -> str:
    key = digest(body)
    atomic_write(snaps_dir / f'{key}{suffix}', body)
    return key


def main():
    root = Path('runs/demo')
    snaps = root / 'snapshots'
    fixtures = root / 'fixtures'
    snaps.mkdir(parents=True, exist_ok=True)
    fixtures.mkdir(parents=True, exist_ok=True)
    started_at = now()
    results = []

    # 1. Synthetic Norwegian company (Brreg fixture)
    brreg_num = '900000006'
    brreg_body = json.dumps({
        'organisasjonsnummer': brreg_num,
        'navn': 'SYNTHETIC - Northlight Materials AS',
        'organisasjonsform': {'kode': 'AS', 'beskrivelse': 'Synthetic example'},
        'forretningsadresse': {'adresse': ['Fictional Harbour Road 12'], 'poststed': 'BERGEN'},
        'naeringskode1': {'kode': '00.000', 'beskrivelse': 'Manufacture of concrete, plaster and cement'},
        'aktivitet': ['Manufacture of energy-efficient building materials.'],
        'harRegistrertAntallAnsatte': True,
        'antallAnsatte': 12,
        'hjemmeside': 'northlight-demo.example',
        'konkurs': False,
    }, ensure_ascii=False).encode('utf-8')
    (fixtures / f'{brreg_num}.json').write_bytes(brreg_body)
    r1, raw1 = research(brreg_num, fixture_dir=fixtures)
    _write_snapshot(snaps, raw1, '.json')
    r1['entity_id'] = brreg_num
    r1['query'] = parse_query(brreg_num).to_dict()
    r1['input_index'] = 0
    r1['run'] = {'run_id': 'demo', 'started_at': started_at, 'completed_at': now(), 'terminal_status': 'completed'}
    r1['operations'] = {'requests': 0, 'runtime_ms': 1.0, 'llm_tokens': 0, 'third_party_cost_usd': 0.0}
    results.append(r1)

    # 2. Synthetic US company (SEC EDGAR submissions + AI-verified website quote)
    q2 = parse_query({'name': 'SYNTHETIC - Solara Robotics Inc.', 'domain': 'solara-demo.example', 'country': 'US', 'registry': 'sec_edgar', 'registry_id': '0009990001'})
    r2 = envelope(q2.entity_id, state='available', query=q2.to_dict())
    r2['source_mode'] = 'fixture'
    r2['legal_identity'] = {'name': 'SYNTHETIC - Solara Robotics Inc.', 'entity_id': q2.entity_id, 'organisation_number': q2.entity_id}
    sec_body = json.dumps({
        'cik': '0009990001',
        'name': 'SYNTHETIC - Solara Robotics Inc.',
        'tickers': ['SLRB'],
        'sic': '3569',
        'sicDescription': 'General Industrial Machinery & Equipment',
        'stateOfIncorporation': 'DE',
        'addresses': {'business': {'street1': '100 Fictional Way', 'city': 'Austin', 'stateOrCountry': 'TX', 'zipCode': '78701'}},
    }).encode('utf-8')
    sec_key = _write_snapshot(snaps, sec_body, '.json')
    r2['evidence'].append({
        'id': sec_key, 'source_url': f'{SUBMISSIONS_BASE}CIK0009990001.json',
        'retrieved_at': now(), 'content_sha256': sec_key, 'snapshot_path': f'snapshots/{sec_key}.json',
        'source_class': 'sec_edgar', 'extractor_version': SUBMISSIONS_VERSION,
        'entity_id': q2.entity_id, 'expected_cik': '0009990001', 'synthetic': True,
    })
    r2['claims'].extend(extract_submissions(json.loads(sec_body), q2.entity_id, sec_key, expected_cik='0009990001'))
    web2_body = (
        b'<html><body><h1>SYNTHETIC - Solara Robotics Inc.</h1>'
        b'<p>Solara Robotics builds autonomous warehouse sorting robots and was founded in 2019 in Austin, Texas.</p>'
        b'<p>Maya Patel serves as Chief Executive Officer.</p></body></html>'
    )
    web2_key = _write_snapshot(snaps, web2_body, '.html')
    r2['evidence'].append({
        'id': web2_key, 'source_url': 'https://solara-demo.example/',
        'retrieved_at': now(), 'content_sha256': web2_key, 'snapshot_path': f'snapshots/{web2_key}.html',
        'source_class': 'verified_company_website', 'extractor_version': 'llm_verified_span_v1',
        'entity_id': q2.entity_id, 'legal_name': q2.name, 'target_domain': q2.domain, 'synthetic': True,
    })
    web2_text = Document(web2_body).text
    for cand in (
        {'field': 'founded_at', 'value': '2019', 'evidence_quote': 'founded in 2019 in Austin, Texas.'},
        {'field': 'leadership', 'value': {'name': 'Maya Patel', 'role': 'CEO'}, 'evidence_quote': 'Maya Patel serves as Chief Executive Officer.'},
        {'field': 'products_services', 'value': 'autonomous warehouse sorting robots', 'evidence_quote': 'builds autonomous warehouse sorting robots'},
    ):
        claim, err = verify_extracted_claim(cand, web2_text, 'https://solara-demo.example/', web2_key, q2.name, q2.domain, q2.entity_id, 'verified_company_website', 'demo-synthetic')
        assert err is None, err
        r2['claims'].append(claim)
    for c in r2['claims']:
        r2['availability'][c['field']] = {'state': 'available'}
    r2['summary'] = company_summary(r2)
    r2['input_index'] = 1
    r2['run'] = {'run_id': 'demo', 'started_at': started_at, 'completed_at': now(), 'terminal_status': 'completed'}
    r2['operations'] = {'requests': 0, 'runtime_ms': 1.0, 'llm_tokens': 0, 'third_party_cost_usd': 0.0}
    results.append(r2)

    # 3. Synthetic UK company (Companies House + GLEIF)
    q3 = parse_query({'name': 'SYNTHETIC - Thames Ledger Ltd.', 'country': 'GB', 'registry': 'companies_house', 'registry_id': '09990002'})
    r3 = envelope(q3.entity_id, state='available', query=q3.to_dict())
    r3['source_mode'] = 'fixture'
    r3['legal_identity'] = {'name': q3.name, 'entity_id': q3.entity_id, 'organisation_number': q3.entity_id}
    ch_body = json.dumps({
        'company_number': '09990002',
        'company_name': 'SYNTHETIC - Thames Ledger Ltd.',
        'type': 'ltd',
        'company_status': 'active',
        'jurisdiction': 'england-wales',
        'date_of_creation': '2021-05-12',
        'registered_office_address': {'locality': 'London', 'country': 'United Kingdom'},
        'sic_codes': ['62020'],
    }).encode('utf-8')
    ch_key = _write_snapshot(snaps, ch_body, '.json')
    r3['evidence'].append({
        'id': ch_key, 'source_url': f'{CH_BASE}/company/09990002',
        'retrieved_at': now(), 'content_sha256': ch_key, 'snapshot_path': f'snapshots/{ch_key}.json',
        'source_class': 'uk_companies_house', 'extractor_version': CH_VER,
        'entity_id': q3.entity_id, 'expected_number': '09990002', 'record_kind': 'profile', 'synthetic': True,
    })
    r3['claims'].extend(extract_profile(json.loads(ch_body), q3.entity_id, ch_key, expected_number='09990002'))
    lei = '549300SYNTHETIC00099'
    gleif_body = json.dumps({
        'data': {
            'id': lei,
            'attributes': {
                'entity': {
                    'legalName': {'name': 'SYNTHETIC - Thames Ledger Ltd.'},
                    'jurisdiction': 'GB',
                    'status': 'ACTIVE',
                }
            },
        }
    }).encode('utf-8')
    gleif_key = _write_snapshot(snaps, gleif_body, '.json')
    r3['evidence'].append({
        'id': gleif_key, 'source_url': f'{GLEIF_BASE}/{lei}',
        'retrieved_at': now(), 'content_sha256': gleif_key, 'snapshot_path': f'snapshots/{gleif_key}.json',
        'source_class': 'gleif_registry', 'extractor_version': GLEIF_VER,
        'entity_id': q3.entity_id, 'expected_lei': lei, 'synthetic': True,
    })
    r3['claims'].extend(extract_gleif(json.loads(gleif_body), q3.entity_id, gleif_key, expected_lei=lei))
    for c in r3['claims']:
        r3['availability'][c['field']] = {'state': 'available'}
    r3['summary'] = company_summary(r3)
    r3['input_index'] = 2
    r3['run'] = {'run_id': 'demo', 'started_at': started_at, 'completed_at': now(), 'terminal_status': 'completed'}
    r3['operations'] = {'requests': 0, 'runtime_ms': 1.0, 'llm_tokens': 0, 'third_party_cost_usd': 0.0}
    results.append(r3)

    # 4. Synthetic APAC company (Web-first AI-verified quote spans)
    q4 = parse_query({'name': 'SYNTHETIC - Kestrel Bio Pte. Ltd.', 'domain': 'kestrelbio-demo.example', 'country': 'SG'})
    r4 = envelope(q4.entity_id, state='available', query=q4.to_dict())
    r4['source_mode'] = 'fixture'
    r4['legal_identity'] = {'name': q4.name, 'entity_id': q4.entity_id, 'organisation_number': q4.entity_id}
    web4_body = (
        b'<html><body><h1>SYNTHETIC - Kestrel Bio Pte. Ltd.</h1>'
        b'<p>Kestrel Bio Pte. Ltd. develops rapid diagnostics kits in Singapore and was founded in 2020.</p>'
        b'<p>In 2025 the company raised $24 million in a Series A round led by Pacific Horizon Ventures.</p>'
        b'</body></html>'
    )
    web4_key = _write_snapshot(snaps, web4_body, '.html')
    r4['evidence'].append({
        'id': web4_key, 'source_url': 'https://kestrelbio-demo.example/',
        'retrieved_at': now(), 'content_sha256': web4_key, 'snapshot_path': f'snapshots/{web4_key}.html',
        'source_class': 'verified_company_website', 'extractor_version': 'llm_verified_span_v1',
        'entity_id': q4.entity_id, 'legal_name': q4.name, 'target_domain': q4.domain, 'synthetic': True,
    })
    web4_text = Document(web4_body).text
    for cand in (
        {'field': 'website_identity', 'value': 'https://kestrelbio-demo.example/', 'evidence_quote': 'Kestrel Bio Pte. Ltd. develops rapid diagnostics kits'},
        {'field': 'headquarters', 'value': 'Singapore', 'evidence_quote': 'rapid diagnostics kits in Singapore and was founded in 2020.'},
        {'field': 'founded_at', 'value': '2020', 'evidence_quote': 'was founded in 2020.'},
        {'field': 'funding', 'value': {'round': 'Series A', 'amount': 24_000_000, 'currency': 'USD', 'date': '2025'}, 'evidence_quote': 'In 2025 the company raised $24 million in a Series A round'},
        {'field': 'investors', 'value': ['Pacific Horizon Ventures'], 'evidence_quote': 'Series A round led by Pacific Horizon Ventures.'},
    ):
        claim, err = verify_extracted_claim(cand, web4_text, 'https://kestrelbio-demo.example/', web4_key, q4.name, q4.domain, q4.entity_id, 'verified_company_website', 'demo-synthetic')
        assert err is None, err
        r4['claims'].append(claim)
    for c in r4['claims']:
        r4['availability'][c['field']] = {'state': 'available'}
    r4['summary'] = company_summary(r4)
    r4['input_index'] = 3
    r4['run'] = {'run_id': 'demo', 'started_at': started_at, 'completed_at': now(), 'terminal_status': 'completed'}
    r4['operations'] = {'requests': 0, 'runtime_ms': 1.0, 'llm_tokens': 0, 'third_party_cost_usd': 0.0}
    results.append(r4)

    atomic_write(root / 'profiles.jsonl', ''.join(canonical(r) + '\n' for r in results))
    validation = export(results, root, [r['entity_id'] for r in results], 'demo', started_at, now())
    report = {
        'run_id': 'demo',
        'version': VERSION,
        'mode': 'fixture',
        'input_count': len(results),
        'output_count': len(results),
        'claim_count': sum(len(r['claims']) for r in results),
        'contract_validation': validation,
    }
    atomic_write(root / 'report.json', json.dumps(report, indent=2) + '\n')
    render(results, root / 'index.html')
    print(json.dumps(report, indent=2))
    print('Open runs/demo/index.html. All example facts are synthetic.')


if __name__ == '__main__':
    main()
