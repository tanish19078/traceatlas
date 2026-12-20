"""Audit TraceAtlas exports against immutable source snapshots."""
import argparse
import hashlib
import json
from pathlib import Path
from datetime import datetime
from .models import BASE, STATES, FIELDS, canonical, digest, valid_org


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_result(result, root, historical=False):
    root = Path(root)
    checked = 0
    require(isinstance(result, dict), 'result must be an object')
    require(result['state'] in STATES, 'invalid availability state')
    entity_id = result.get('entity_id', result['organisation_number'])
    require(isinstance(result['organisation_number'], str), 'invalid organisation number type')
    require(isinstance(entity_id, str) and bool(entity_id), 'invalid entity id type')
    require(isinstance(result['claims'], list) and isinstance(result['evidence'], list), 'invalid evidence containers')
    evidence = {item['id']: item for item in result['evidence']}
    require(len(evidence) == len(result['evidence']), 'duplicate evidence ids')
    ids = [claim['id'] for claim in result['claims']]
    require(len(ids) == len(set(ids)), 'duplicate claim ids')
    if not historical and result['state'] != 'available':
        require(not result['claims'], 'non-available result has current claims')
    if not historical and result['state'] == 'available':
        require(result['claims'], 'available result without claims')
        uses_brreg = any(
            evidence[claim['evidence_id']]['source_class'] == 'official_registry'
            for claim in result['claims']
            if claim['evidence_id'] in evidence
        )
        if uses_brreg:
            require(result['legal_identity']['organisation_number'] == result['organisation_number'], 'identity mismatch')
            require(valid_org(result['organisation_number']), 'invalid available organisation number')
            require(any(claim['field'] == 'legal_name' and evidence[claim['evidence_id']]['source_class'] == 'official_registry' for claim in result['claims']), 'official identity anchor missing')
        else:
            primary_classes = (
                'official_registry', 'gleif_registry', 'sec_edgar',
                'uk_companies_house', 'wikidata_entity', 'wikipedia_article',
                'verified_company_website', 'verified_web_document', 'verified_pdf_document',
            )
            require(
                any(
                    claim['field'] in ('legal_name', 'website_identity')
                    and evidence[claim['evidence_id']]['source_class'] in primary_classes
                    for claim in result['claims']
                ),
                'primary identity anchor missing',
            )
    known_classes = (
        'official_registry', 'official_accounts', 'official_registry_roles',
        'official_registry_locations', 'verified_company_website', 'verified_social_page',
        'legal_news_report', 'legal_filing_report',
        'gleif_registry', 'sec_edgar', 'sec_edgar_facts',
        'uk_companies_house', 'wikidata_entity', 'wikipedia_article',
        'verified_web_document', 'verified_pdf_document',
    )
    json_classes = (
        'official_registry', 'official_accounts', 'official_registry_roles',
        'official_registry_locations', 'gleif_registry', 'sec_edgar',
        'sec_edgar_facts', 'uk_companies_house', 'wikidata_entity', 'wikipedia_article',
    )
    for claim in result['claims']:
        item = evidence[claim['evidence_id']]
        key = item['content_sha256']
        require(isinstance(key, str) and len(key) == 64 and all(c in '0123456789abcdef' for c in key), 'invalid snapshot hash')
        require(item['id'] == key, 'evidence id/hash mismatch')
        source_class = item['source_class']
        require(source_class in known_classes, 'unknown source class')
        suffix = '.json' if source_class in json_classes else '.pdf' if source_class == 'verified_pdf_document' else '.html'
        require(item['snapshot_path'] == 'snapshots/' + key + suffix, 'wrong snapshot path')
        path = root / 'snapshots' / (key + suffix)
        require(not path.is_symlink(), 'snapshot symlink rejected')
        max_size = 35_000_000 if source_class == 'sec_edgar_facts' else 12_000_000 if source_class in ('sec_edgar', 'wikidata_entity') else 10_000_000 if suffix == '.pdf' else 2_000_000 if suffix == '.json' else 1_000_000
        require(path.stat().st_size <= max_size, 'snapshot size limit')
        body = path.read_bytes()
        require(hashlib.sha256(body).hexdigest() == key, 'snapshot hash mismatch')
        stamp = datetime.fromisoformat(item['retrieved_at'])
        require(stamp.tzinfo is not None, 'retrieval timezone missing')
        if source_class == 'official_registry':
            from .bulk import decode_snapshot, BULK_URL, FORMAT
            raw = json.loads(body)
            data = decode_snapshot(raw)
            require(data['organisasjonsnummer'] == result['organisation_number'], 'wrong company')
            if not historical:
                require(data['navn'] == result['legal_identity']['name'], 'wrong legal name')
            if raw.get('_format') == FORMAT:
                require(item.get('registry_mode') == 'frozen_bulk' and item.get('bulk_file_sha256') == raw['file_sha256'], 'bulk provenance mismatch')
                require(item['source_url'] == BULK_URL, 'wrong bulk source URL')
            else:
                require(item['source_url'] == BASE + result['organisation_number'], 'wrong source URL')
            fields = dict(FIELDS, registered_employees='antallAnsatte')
            require(claim['field'] in fields, 'unknown registry field')
            pointer = claim['json_pointer']
            require(pointer == '/' + fields[claim['field']], 'wrong field pointer')
            if claim['field'] == 'registered_employees':
                require(data.get('harRegistrertAntallAnsatte') is True, 'employee count not confirmed')
            value = data[fields[claim['field']]]
            require(claim['extraction_method'] == 'registry_json_pointer', 'wrong registry extraction method')
            require(claim['id'] == digest((result['organisation_number'] + ':' + claim['field'] + ':' + canonical(value)).encode()), 'wrong registry claim id')
            if claim['field'] == 'registered_employees':
                require(type(value) is int and value >= 0, 'invalid employee count')
        elif source_class == 'official_accounts':
            from .accounts import BASE as ACCOUNTS_BASE, extract, extract_v1
            require(item['source_url'] == ACCOUNTS_BASE + result['organisation_number'], 'wrong accounts source URL')
            require(item.get('organisation_number') == result['organisation_number'], 'wrong accounts identity')
            version = item.get('extractor_version')
            require(version in ('official_accounts_v1', 'official_accounts_v2'), 'unknown accounts extractor')
            supported = (extract_v1 if version == 'official_accounts_v1' else extract)(
                json.loads(body), result['organisation_number'], key)
            require(claim in supported, 'unsupported annual accounts claim')
            value = claim['value']
        elif source_class in ('official_registry_roles', 'official_registry_locations'):
            from .registry_extra import (BASE as REGISTRY_BASE, extract_locations,
                                         extract_locations_v1, extract_roles,
                                         extract_roles_v1)
            expected_url = REGISTRY_BASE + ('enheter/' + result['organisation_number'] + '/roller' if source_class == 'official_registry_roles' else 'underenheter?overordnetEnhet=' + result['organisation_number'] + '&size=100')
            require(item['source_url'] == expected_url, 'wrong registry detail source URL')
            require(item.get('organisation_number') == result['organisation_number'], 'wrong registry detail identity')
            if source_class == 'official_registry_roles':
                version = item.get('extractor_version')
                require(version in ('brreg_roles_v1', 'brreg_roles_v2'), 'unknown roles extractor')
                supported = (extract_roles_v1 if version == 'brreg_roles_v1' else extract_roles)(
                    json.loads(body), result['organisation_number'], key)
            else:
                version = item.get('extractor_version')
                require(version in ('brreg_subunits_v1', 'brreg_subunits_v2'), 'unknown locations extractor')
                supported = (extract_locations_v1 if version == 'brreg_subunits_v1' else extract_locations)(
                    json.loads(body), result['organisation_number'], key)
            require(claim in supported, 'unsupported registry detail claim')
            value = claim['value']
        elif source_class == 'gleif_registry':
            from .registries.gleif import BASE as GLEIF_BASE, EXTRACTOR_VERSION as GLEIF_VER, extract_gleif
            require(item['source_url'].startswith(GLEIF_BASE + '/'), 'wrong gleif source URL')
            require(item.get('extractor_version') == GLEIF_VER, 'unknown gleif extractor')
            supported = extract_gleif(json.loads(body), entity_id, key, expected_name=item.get('expected_name'), expected_lei=item.get('expected_lei'))
            require(claim in supported, 'unsupported gleif claim')
            value = claim['value']
        elif source_class == 'sec_edgar':
            from .registries.sec_edgar import SUBMISSIONS_BASE, SUBMISSIONS_VERSION, extract_submissions
            require(item['source_url'].startswith(SUBMISSIONS_BASE), 'wrong sec edgar source URL')
            require(item.get('extractor_version') == SUBMISSIONS_VERSION, 'unknown sec edgar extractor')
            supported = extract_submissions(json.loads(body), entity_id, key, expected_cik=item.get('expected_cik'))
            require(claim in supported, 'unsupported sec edgar claim')
            value = claim['value']
        elif source_class == 'sec_edgar_facts':
            from .registries.sec_edgar import FACTS_BASE, FACTS_VERSION, extract_companyfacts
            require(item['source_url'].startswith(FACTS_BASE), 'wrong sec edgar facts URL')
            require(item.get('extractor_version') == FACTS_VERSION, 'unknown sec edgar facts extractor')
            supported = extract_companyfacts(json.loads(body), entity_id, key, expected_cik=item.get('expected_cik'))
            require(claim in supported, 'unsupported sec edgar facts claim')
            value = claim['value']
        elif source_class == 'uk_companies_house':
            from .registries.companies_house import BASE as CH_BASE, EXTRACTOR_VERSION as CH_VER, extract_officers, extract_profile
            require(item['source_url'].startswith(CH_BASE + '/company/'), 'wrong companies house URL')
            require(item.get('extractor_version') == CH_VER, 'unknown companies house extractor')
            if item.get('record_kind') == 'officers':
                supported = extract_officers(json.loads(body), entity_id, key, expected_number=item['expected_number'])
            else:
                supported = extract_profile(json.loads(body), entity_id, key, expected_number=item.get('expected_number'))
            require(claim in supported, 'unsupported companies house claim')
            value = claim['value']
        elif source_class == 'wikidata_entity':
            from .registries.wikidata import ENTITY_BASE, EXTRACTOR_VERSION as WD_VER, extract_wikidata
            require(item['source_url'].startswith(ENTITY_BASE), 'wrong wikidata source URL')
            require(item.get('extractor_version') == WD_VER, 'unknown wikidata extractor')
            supported = extract_wikidata(json.loads(body), entity_id, key, expected_qid=item.get('expected_qid'))
            require(claim in supported, 'unsupported wikidata claim')
            value = claim['value']
        elif claim.get('extraction_method') == 'llm_verified_span_v1':
            from .verifier import audit_verified_span_claim
            from .web import normalize_url
            require(source_class in ('verified_company_website', 'verified_web_document', 'verified_pdf_document', 'wikipedia_article'), 'invalid source class for verified span')
            if source_class == 'wikipedia_article':
                require(item['source_url'].startswith('https://en.wikipedia.org/w/api.php?'), 'wrong wikipedia api URL')
            else:
                require(normalize_url(item['source_url']) == item['source_url'], 'unsafe document URL')
            ok, reason = audit_verified_span_claim(claim, item, body, result)
            require(ok, reason or 'verified_span_audit_failed')
            value = claim['value']
        elif source_class == 'verified_social_page':
            from .web import Document, normalize_url, verify_social_identity
            require(normalize_url(item['source_url']) == item['source_url'], 'unsafe social URL')
            require(item.get('extractor_version') == 'social_identity_v1', 'unknown social extractor')
            require(item.get('organisation_number') == result['organisation_number'], 'wrong social identity')
            proof = verify_social_identity(Document(body), result['organisation_number'], result['legal_identity']['name'])
            require(proof is not None and proof == item['identity_span'], 'social page identity proof missing')
            require(claim['field'] == 'social_pages' and claim['subject'] == 'social_pages:' + item['source_url'], 'wrong social claim')
            require(claim['value'] == item['source_url'] and claim['text_span'] == list(proof), 'unsupported social profile')
            require(claim['extraction_method'] == 'social_identity_v1', 'unknown social claim extractor')
            value = claim['value']
        else:
            from .web import Document, normalize_url, verify_identity, verify_site_owner
            require(normalize_url(item['source_url']) == item['source_url'], 'unsafe website URL')
            document = Document(body)
            legal_name = item.get('legal_name', result['legal_identity'].get('name', '')) if historical else result['legal_identity']['name']
            gate = verify_site_owner if item['source_class'] == 'verified_company_website' and item['extractor_version'] == 'visible_text_v2' else verify_identity
            proof = gate(
                document, result['organisation_number'], legal_name,
                require_owner=item.get('identity_policy') == 'exact_owner_or_number',
            ) if gate is verify_site_owner else gate(document, result['organisation_number'], legal_name)
            require(proof is not None and proof == item['identity_span'], 'website entity proof missing')
            if source_class in ('legal_news_report', 'legal_filing_report'):
                from .legal import extract_report
                kind = 'news' if source_class == 'legal_news_report' else 'filing'
                supported = extract_report(document, result['organisation_number'], legal_name, item['source_url'], key, item['retrieved_at'], kind, legacy=claim['extraction_method'] == 'legal_report_v1')
                require(claim == supported and item['extractor_version'] == claim['extraction_method'] and claim['extraction_method'] in ('legal_report_v1', 'legal_report_v2'), 'unsupported legal source report')
                value = claim['value']
            elif claim['extraction_method'] == 'company_meta_description_v1':
                from .web import extract_website_description
                supported = extract_website_description(document, result['organisation_number'], legal_name, item['source_url'], key)
                require(claim in supported, 'unsupported company website description')
                value = claim['value']
            elif claim['extraction_method'] in ('json_ld_news_v1', 'visible_html_news_v1'):
                from .news import extract_news
                supported = extract_news(document, result['organisation_number'], legal_name, item['source_url'], key, item['retrieved_at'])
                require(claim in supported, 'unsupported structured news article')
                value = claim['value']
            elif claim['extraction_method'] in ('json_ld_job_v1', 'json_ld_job_v2'):
                from .jobs import extract_jobs
                supported = extract_jobs(document, result['organisation_number'], legal_name, item['source_url'], key, item['retrieved_at'], legacy=claim['extraction_method'] == 'json_ld_job_v1')
                require(claim in supported, 'unsupported structured job posting')
                value = claim['value']
            elif claim['extraction_method'] == 'verified_website_social_link_v1':
                from .web import normalize_social_url
                require(item['source_class'] == 'verified_company_website', 'social link requires verified company website')
                require(claim['field'] == 'social_pages' and claim['subject'] == 'social_pages:' + str(claim['value']), 'wrong website social claim')
                from urllib.parse import urljoin
                linked = set()
                for href in document.links:
                    try:
                        linked.add(normalize_social_url(urljoin(item['source_url'], href)))
                    except ValueError:
                        continue
                require(isinstance(claim['value'], str) and normalize_social_url(claim['value']) == claim['value'] and claim['value'] in linked, 'social link not found on verified site')
                require(claim['id'] == digest((result['organisation_number'] + 'social_pages' + claim['value']).encode()), 'wrong website social claim id')
                value = claim['value']
            else:
                require(claim['field'] in ('website_identity', 'company_page'), 'unknown website field')
                require(claim['subject'] == claim['field'] + ':' + item['source_url'], 'wrong website subject')
                require(item['extractor_version'] == claim['extraction_method'] and claim['extraction_method'] in ('visible_text_v1', 'visible_text_v2'), 'unknown website extractor')
                span = claim['text_span']
                require(isinstance(span, list) and len(span) == 2 and all(type(x) is int for x in span), 'invalid text span')
                start, end = span
                require(0 <= start < end <= len(document.text), 'text span out of bounds')
                require(start <= proof[0] and end >= proof[1], 'identity passage omits proof')
                value = document.text[start:end]
                require(claim['id'] == digest((result['organisation_number'] + claim['field'] + item['source_url'] + value).encode()), 'wrong website claim id')
        require(type(value) is type(claim['value']) and value == claim['value'], 'unsupported claim value')
        checked += 1
    if not historical:
        changes = result.get('refresh', {}).get('changes', [])
        require(isinstance(changes, list), 'invalid refresh changes')
        current = {claim.get('subject', claim['field']): claim for claim in result['claims']}
        historical_claims = []
        for change in changes:
            require(isinstance(change, dict), 'invalid refresh change')
            before, after = change.get('before'), change.get('after')
            kind = change.get('kind')
            require(kind in ('added', 'changed', 'no_longer_reported'), 'invalid refresh change kind')
            require((kind == 'added' and before is None and after is not None)
                    or (kind == 'changed' and before is not None and after is not None)
                    or (kind == 'no_longer_reported' and before is not None and after is None),
                    'refresh change sides do not match kind')
            claim = after or before
            subject = claim.get('subject', claim['field'])
            require(change.get('subject') == subject and change.get('field') == claim['field'],
                    'refresh change identity mismatch')
            if after is not None:
                require(current.get(subject) == after, 'refresh after claim is not current')
            if before is not None:
                historical_claims.append(before)
        history = result.get('evidence_history', [])
        require(isinstance(history, list), 'invalid refresh evidence history')
        require(bool(history) == bool(historical_claims), 'refresh history evidence missing or unexpected')
        if historical_claims:
            archived = {'organisation_number': result['organisation_number'], 'state': 'available',
                        'legal_identity': result['legal_identity'], 'claims': historical_claims,
                        'evidence': history}
            checked += validate_result(archived, root, historical=True)
    if not historical and 'last_known' in result:
        previous = result['last_known']
        require(isinstance(previous, dict), 'invalid historical evidence')
        archived = {'organisation_number': result['organisation_number'], 'state': 'available',
                    'legal_identity': previous.get('legal_identity', result['legal_identity']),
                    'claims': previous['claims'], 'evidence': previous['evidence']}
        checked += validate_result(archived, root, historical=True)
    return checked


def verify(root, expected_count=None, expected_numbers=None):
    root = Path(root)
    errors, checked, rows = [], 0, []
    try:
        lines = (root / 'profiles.jsonl').read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError) as exc:
        return {'claims_checked': 0, 'results_checked': 0, 'errors': [
            {'row': None, 'error': type(exc).__name__}], 'passed': False}
    require_count = expected_count
    if expected_numbers is not None:
        if expected_count is not None and expected_count != len(expected_numbers):
            errors.append({'row': None, 'error': 'conflicting expected input counts'})
        require_count = len(expected_numbers)
    report_path = root / 'report.json'
    if require_count is None and report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
            require_count = report['input_count']
            require(type(require_count) is int and require_count >= 0, 'invalid input count')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append({'row': None, 'error': str(exc)})
    if not lines:
        errors.append({'row': None, 'error': 'empty export'})
    if require_count is not None and len(lines) != require_count:
        errors.append({'row': None, 'error': 'input/output count mismatch'})
    for index, line in enumerate(lines, 1):
        try:
            result = json.loads(line)
            checked += validate_result(result, root)
            if 'input_index' in result:
                require(type(result['input_index']) is int and result['input_index'] == index - 1, 'wrong input order or duplicate index')
            if expected_numbers is not None:
                row_id = result.get('entity_id', result['organisation_number'])
                require(index <= len(expected_numbers) and (row_id == expected_numbers[index - 1] or result['organisation_number'] == expected_numbers[index - 1]), 'input/output identity mismatch')
            rows.append(result)
        except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError, RecursionError) as exc:
            errors.append({'row': index, 'error': str(exc)})
    return {'claims_checked': checked, 'results_checked': len(rows), 'errors': errors,
            'passed': not errors,
            'scope': 'Stored claim support and export completeness; not external recall or source truth.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory')
    parser.add_argument('--expected-count', type=int)
    parser.add_argument('--input', help='Independent original input file; verify exact identities and order')
    args = parser.parse_args()
    if args.expected_count is not None and args.expected_count < 0:
        parser.error('expected-count must be nonnegative')
    from .entity import read_queries
    try:
        numbers = [q.entity_id for q in read_queries(args.input)] if args.input else None
    except (OSError, UnicodeError, ValueError):
        parser.error('input file must be readable UTF-8 text')
    result = verify(args.directory, args.expected_count, numbers)
    print(json.dumps(result, indent=2))
    return 0 if result['passed'] else 1

if __name__ == '__main__':
    raise SystemExit(main())
