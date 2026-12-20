"""US SEC EDGAR public submissions and XBRL companyfacts connector."""
from __future__ import annotations

import json
import re
import threading
import urllib.error

from ..entity import clean_domain, normalize_company_name, strip_legal_suffix
from ..models import canonical, digest, now
from .base import RegistryConnector, fetch_json, pointer_token

TICKERS_URL = 'https://www.sec.gov/files/company_tickers.json'
SUBMISSIONS_BASE = 'https://data.sec.gov/submissions/'
FACTS_BASE = 'https://data.sec.gov/api/xbrl/companyfacts/'
SOURCE_CLASS = 'sec_edgar'
FACTS_SOURCE_CLASS = 'sec_edgar_facts'
SUBMISSIONS_VERSION = 'sec_edgar_submissions_v1'
FACTS_VERSION = 'sec_edgar_facts_v1'
SEC_HEADERS = {'User-Agent': 'TraceAtlas/0.7 (tanish19078@users.noreply.github.com; https://github.com/tanish19078/traceatlas)'}

# Priority-ordered US-GAAP concepts per standardized financial metric.
GAAP_CONCEPTS: dict[str, tuple[str, ...]] = {
    'revenue': (
        'RevenueFromContractWithCustomerExcludingAssessedTax',
        'Revenues',
        'SalesRevenueNet',
        'SalesRevenueGoodsNet',
    ),
    'operating_result': ('OperatingIncomeLoss',),
    'annual_result': ('NetIncomeLoss',),
    'total_assets': ('Assets',),
    'total_equity': (
        'StockholdersEquity',
        'StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest',
    ),
    'total_liabilities': ('Liabilities',),
    'cash_and_equivalents': ('CashAndCashEquivalentsAtCarryingValue',),
}

_TICKERS_LOCK = threading.Lock()
_TICKERS_CACHE: dict[str, list[dict]] | None = None


def _normalize_cik(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    digits = re.sub(r'\D', '', value)
    if not digits or len(digits) > 10:
        return None
    return digits.zfill(10)


def _load_tickers(timeout: float = 12.0, fetcher=fetch_json) -> dict[str, list[dict]]:
    global _TICKERS_CACHE
    if fetcher is fetch_json:
        with _TICKERS_LOCK:
            if _TICKERS_CACHE is not None:
                return _TICKERS_CACHE
    body = fetcher(TICKERS_URL, timeout, headers=SEC_HEADERS, max_bytes=5_000_000)
    raw = json.loads(body)
    by_ticker: dict[str, dict] = {}
    entries: list[dict] = []
    if isinstance(raw, dict):
        for item in raw.values():
            if not isinstance(item, dict):
                continue
            cik = _normalize_cik(str(item.get('cik_str', '')))
            ticker = str(item.get('ticker', '')).strip().upper()
            title = str(item.get('title', '')).strip()
            if not cik or not title:
                continue
            rec = {'cik': cik, 'ticker': ticker, 'title': title}
            entries.append(rec)
            if ticker:
                by_ticker[ticker] = rec
    index = {'by_ticker': by_ticker, 'entries': entries}
    if fetcher is fetch_json:
        with _TICKERS_LOCK:
            _TICKERS_CACHE = index
    return index


def resolve_cik(query, timeout: float = 12.0, fetcher=fetch_json) -> str | None:
    """Resolve a query to a 10-digit SEC CIK via explicit CIK, ticker, or exact legal name."""
    if query.registry == 'sec_edgar' and query.registry_id:
        cik = _normalize_cik(query.registry_id)
        if cik:
            return cik
    if not (query.ticker or query.name):
        return None
    try:
        index = _load_tickers(timeout, fetcher)
    except (urllib.error.HTTPError, OSError, ValueError, TypeError):
        return None
    if query.ticker:
        match = index['by_ticker'].get(query.ticker.upper())
        if match:
            return match['cik']
    if query.name:
        target_norm = normalize_company_name(query.name)
        target_core = strip_legal_suffix(query.name)
        for entry in index['entries']:
            if normalize_company_name(entry['title']) == target_norm:
                return entry['cik']
        for entry in index['entries']:
            if target_core and strip_legal_suffix(entry['title']) == target_core:
                return entry['cik']
    return None


def extract_submissions(data: dict, entity_id: str, evidence_id: str, expected_cik: str | None = None) -> list[dict]:
    """Deterministically extract identity, identifiers, SIC industry, and address from SEC submissions."""
    if not isinstance(data, dict):
        return []
    cik = _normalize_cik(str(data.get('cik', '')))
    if not cik:
        return []
    if expected_cik and cik != _normalize_cik(expected_cik):
        return []
    name = data.get('name')
    if not isinstance(name, str) or not name.strip():
        return []

    claims: list[dict] = []

    def add(field: str, value, pointer: str, subject: str | None = None):
        if value in (None, '', [], {}):
            return
        subj = subject or f'{field}:sec:{cik}'
        claims.append({
            'id': digest((entity_id + ':' + subj + ':' + canonical(value)).encode()),
            'field': field,
            'subject': subj,
            'value': value,
            'evidence_id': evidence_id,
            'json_pointer': pointer,
            'reporting_period': None,
            'effective_date': None,
            'extraction_method': SUBMISSIONS_VERSION,
        })

    add('legal_name', name.strip(), '/name')
    add('identifiers', {'scheme': 'SEC_CIK', 'value': cik}, '/cik', subject=f'identifiers:SEC_CIK:{cik}')

    tickers = data.get('tickers')
    if isinstance(tickers, list) and tickers:
        cleaned_tickers = [t for t in tickers if isinstance(t, str) and t.strip()]
        if cleaned_tickers:
            add('identifiers', {'scheme': 'TICKER', 'value': cleaned_tickers[0]}, '/tickers/0', subject=f'identifiers:TICKER:{cleaned_tickers[0]}')

    ein = data.get('ein')
    if isinstance(ein, str) and ein.strip() and ein.strip() != '000000000':
        add('identifiers', {'scheme': 'US_EIN', 'value': ein.strip()}, '/ein', subject=f'identifiers:US_EIN:{ein.strip()}')

    sic = data.get('sic')
    sic_desc = data.get('sicDescription')
    if sic or sic_desc:
        add('industry', {'code': str(sic) if sic else None, 'description': sic_desc}, '/sicDescription' if sic_desc else '/sic')

    state_inc = data.get('stateOfIncorporation')
    if isinstance(state_inc, str) and state_inc.strip():
        add('jurisdiction', f'US-{state_inc.strip()}', '/stateOfIncorporation')

    addresses = data.get('addresses') or {}
    if isinstance(addresses, dict):
        business = addresses.get('business')
        if isinstance(business, dict) and any(business.get(k) for k in ('street1', 'city', 'stateOrCountry')):
            addr_val = {
                k: business[k]
                for k in ('street1', 'street2', 'city', 'stateOrCountry', 'zipCode')
                if business.get(k) not in (None, '')
            }
            add('headquarters', addr_val, '/addresses/business')
            add('registered_address', addr_val, '/addresses/business')
    return claims


def _recent_filings_candidates(data: dict, cik: str) -> list[dict]:
    filings = (data.get('filings') or {}).get('recent') or {}
    forms = filings.get('form') or []
    accessions = filings.get('accessionNumber') or []
    docs = filings.get('primaryDocument') or []
    dates = filings.get('filingDate') or []
    out = []
    cik_int = str(int(cik))
    for form, acc, doc, dt in zip(forms, accessions, docs, dates):
        if form not in ('10-K', '10-Q', '20-F', '8-K'):
            continue
        if not (isinstance(acc, str) and isinstance(doc, str) and acc and doc):
            continue
        acc_clean = acc.replace('-', '')
        url = f'https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}/{doc}'
        out.append({
            'kind': 'sec_filing',
            'form': form,
            'filing_date': dt,
            'value': url,
            'status': 'discovered',
            'discovery_source': 'sec_edgar',
        })
        if len(out) >= 6:
            break
    return out


def extract_companyfacts(data: dict, entity_id: str, evidence_id: str, expected_cik: str | None = None, max_years: int = 3) -> list[dict]:
    """Deterministically extract annual FY 10-K/20-F financials from SEC XBRL companyfacts."""
    if not isinstance(data, dict):
        return []
    cik = _normalize_cik(str(data.get('cik', '')))
    if not cik:
        return []
    if expected_cik and cik != _normalize_cik(expected_cik):
        return []
    us_gaap = (data.get('facts') or {}).get('us-gaap')
    if not isinstance(us_gaap, dict):
        return []

    claims: list[dict] = []
    for metric, concepts in GAAP_CONCEPTS.items():
        by_period: dict[str, dict] = {}
        for concept in concepts:
            node = us_gaap.get(concept)
            if not isinstance(node, dict):
                continue
            units = node.get('units')
            if not isinstance(units, dict):
                continue
            usd_entries = units.get('USD')
            if not isinstance(usd_entries, list):
                continue
            for idx, entry in enumerate(usd_entries):
                if not isinstance(entry, dict):
                    continue
                if entry.get('form') not in ('10-K', '10-K/A', '20-F') or entry.get('fp') != 'FY':
                    continue
                val = entry.get('val')
                end = entry.get('end')
                if not isinstance(val, (int, float)) or isinstance(val, bool) or not isinstance(end, str):
                    continue
                # Keep the latest filed observation per fiscal period end (prefer earlier concept in priority).
                existing = by_period.get(end)
                filed = str(entry.get('filed') or '')
                if existing is None or (existing['concept'] == concept and filed >= existing['filed']):
                    by_period[end] = {
                        'concept': concept,
                        'amount': val,
                        'period_start': entry.get('start'),
                        'period_end': end,
                        'filed': filed,
                        'form': entry.get('form'),
                        'pointer': f'/facts/us-gaap/{pointer_token(concept)}/units/USD/{idx}',
                    }
            if by_period:
                break

        for end in sorted(by_period.keys(), reverse=True)[:max_years]:
            row = by_period[end]
            value = {
                'metric': metric,
                'amount': row['amount'],
                'currency': 'USD',
                'period_start': row['period_start'],
                'period_end': row['period_end'],
                'report_type': f'SEC_{row["form"]}',
                'concept': row['concept'],
                'cik': cik,
            }
            subject = f'financials:SEC:{end}:{metric}'
            claims.append({
                'id': digest((entity_id + ':' + subject + ':' + canonical(value)).encode()),
                'field': 'financials',
                'subject': subject,
                'value': value,
                'evidence_id': evidence_id,
                'json_pointer': row['pointer'],
                'reporting_period': f'{row["period_start"]}/{end}' if row['period_start'] else end,
                'effective_date': end,
                'extraction_method': FACTS_VERSION,
            })
    return claims


class SecEdgarConnector(RegistryConnector):
    name = 'sec_edgar'
    source_class = SOURCE_CLASS

    def can_handle(self, query) -> bool:
        if query.registry == 'sec_edgar' or query.ticker:
            return True
        return query.country == 'US' and bool(query.name)

    def lookup(self, query, timeout: float = 12.0, fetcher=fetch_json):
        cik = resolve_cik(query, timeout, fetcher)
        if not cik:
            return None, []
        sub_url = f'{SUBMISSIONS_BASE}CIK{cik}.json'
        try:
            sub_body = fetcher(sub_url, timeout, headers=SEC_HEADERS, max_bytes=3_000_000)
            sub_data = json.loads(sub_body)
        except (urllib.error.HTTPError, OSError, ValueError, TypeError):
            return None, []
        sub_key = digest(sub_body)
        claims = extract_submissions(sub_data, query.entity_id, sub_key, expected_cik=cik)
        if not claims:
            return None, []

        retrieved_at = now()
        evidence = [{
            'id': sub_key,
            'source_url': sub_url,
            'retrieved_at': retrieved_at,
            'content_sha256': sub_key,
            'snapshot_path': f'snapshots/{sub_key}.json',
            'source_class': SOURCE_CLASS,
            'extractor_version': SUBMISSIONS_VERSION,
            'entity_id': query.entity_id,
            'expected_cik': cik,
            'synthetic': False,
        }]
        snapshots: list[tuple[bytes, str]] = [(sub_body, '.json')]
        candidates = _recent_filings_candidates(sub_data, cik)

        website = sub_data.get('website') or sub_data.get('investorWebsite')
        domain = clean_domain(website) if isinstance(website, str) else None
        if domain:
            candidates.insert(0, {
                'kind': 'website',
                'value': f'https://{domain}/',
                'status': 'unverified',
                'discovery_source': 'sec_edgar',
            })

        # Fetch XBRL companyfacts for structured multi-year financials.
        facts_url = f'{FACTS_BASE}CIK{cik}.json'
        try:
            facts_body = fetcher(facts_url, timeout, headers=SEC_HEADERS, max_bytes=35_000_000)
            facts_data = json.loads(facts_body)
            facts_key = digest(facts_body)
            fact_claims = extract_companyfacts(facts_data, query.entity_id, facts_key, expected_cik=cik)
            if fact_claims:
                claims.extend(fact_claims)
                evidence.append({
                    'id': facts_key,
                    'source_url': facts_url,
                    'retrieved_at': now(),
                    'content_sha256': facts_key,
                    'snapshot_path': f'snapshots/{facts_key}.json',
                    'source_class': FACTS_SOURCE_CLASS,
                    'extractor_version': FACTS_VERSION,
                    'entity_id': query.entity_id,
                    'expected_cik': cik,
                    'synthetic': False,
                })
                snapshots.append((facts_body, '.json'))
        except (urllib.error.HTTPError, OSError, ValueError, TypeError):
            pass

        legal_name = next((c['value'] for c in claims if c['field'] == 'legal_name'), query.display_name)
        return {
            'legal_name': legal_name,
            'cik': cik,
            'claims': claims,
            'evidence': evidence,
            'candidates': candidates,
        }, snapshots
