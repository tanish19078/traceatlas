"""Tests for GLEIF, SEC EDGAR, UK Companies House, and Wikidata registry connectors."""
import json
import unittest

from traceatlas.entity import parse_query
from traceatlas.models import digest
from traceatlas.registries.companies_house import CompaniesHouseConnector, extract_officers, extract_profile
from traceatlas.registries.gleif import GleifConnector, extract_gleif
from traceatlas.registries.sec_edgar import SecEdgarConnector, extract_companyfacts, extract_submissions
from traceatlas.registries.wikidata import WikidataConnector, extract_wikidata


class GlobalRegistryTests(unittest.TestCase):
    def test_gleif_lookup_and_pure_extractor(self):
        lei = 'HWUPKR0MPOU8FGXBT394'
        record_payload = {
            'data': {
                'id': lei,
                'attributes': {
                    'entity': {
                        'legalName': {'name': 'Apple Inc.'},
                        'legalAddress': {'city': 'Cupertino', 'region': 'US-CA', 'country': 'US'},
                        'headquartersAddress': {'city': 'Cupertino', 'country': 'US'},
                        'jurisdiction': 'US-CA',
                        'legalForm': {'id': '8888'},
                        'status': 'ACTIVE',
                        'creationDate': '1977-01-03T00:00:00Z',
                        'registeredAs': 'C0806592',
                        'registeredAt': {'id': 'RA000602'},
                    }
                },
            }
        }
        search_payload = {'data': [record_payload['data']]}

        def fake_fetch(url, _timeout, **_kw):
            if f'/{lei}' in url:
                return json.dumps(record_payload).encode()
            return json.dumps(search_payload).encode()

        q = parse_query({'name': 'Apple Inc.', 'country': 'US'})
        out, snaps = GleifConnector().lookup(q, fetcher=fake_fetch)
        self.assertEqual(out['lei'], lei)
        self.assertEqual(len(snaps), 1)
        ev_id = digest(snaps[0][0])
        replayed = extract_gleif(record_payload, q.entity_id, ev_id, expected_name='Apple Inc.', expected_lei=lei)
        self.assertEqual(out['claims'], replayed)
        self.assertTrue(any(c['field'] == 'identifiers' and c['value']['value'] == lei for c in replayed))

    def test_sec_edgar_submissions_and_xbrl_facts(self):
        cik = '0000320193'
        tickers = {'0': {'cik_str': 320193, 'ticker': 'AAPL', 'title': 'Apple Inc.'}}
        submissions = {
            'cik': cik,
            'name': 'Apple Inc.',
            'tickers': ['AAPL'],
            'ein': '942404110',
            'sic': '3571',
            'sicDescription': 'Electronic Computers',
            'stateOfIncorporation': 'CA',
            'addresses': {'business': {'street1': 'One Apple Park Way', 'city': 'Cupertino', 'stateOrCountry': 'CA', 'zipCode': '95014'}},
            'website': 'https://www.apple.com',
            'filings': {'recent': {'form': ['10-K'], 'accessionNumber': ['0000320193-24-000123'], 'primaryDocument': ['aapl-20240928.htm'], 'filingDate': ['2024-11-01']}},
        }
        facts = {
            'cik': 320193,
            'facts': {
                'us-gaap': {
                    'Revenues': {
                        'units': {
                            'USD': [
                                {'form': '10-K', 'fp': 'FY', 'start': '2023-10-01', 'end': '2024-09-28', 'filed': '2024-11-01', 'val': 391035000000},
                                {'form': '10-K', 'fp': 'FY', 'start': '2022-09-25', 'end': '2023-09-30', 'filed': '2023-11-03', 'val': 383285000000},
                            ]
                        }
                    },
                    'NetIncomeLoss': {
                        'units': {
                            'USD': [
                                {'form': '10-K', 'fp': 'FY', 'start': '2023-10-01', 'end': '2024-09-28', 'filed': '2024-11-01', 'val': 93736000000},
                            ]
                        }
                    },
                }
            },
        }

        def fake_fetch(url, _timeout, **_kw):
            if 'company_tickers.json' in url:
                return json.dumps(tickers).encode()
            if '/submissions/' in url:
                return json.dumps(submissions).encode()
            if '/companyfacts/' in url:
                return json.dumps(facts).encode()
            raise AssertionError(f'unexpected url {url}')

        q = parse_query('ticker:AAPL')
        out, snaps = SecEdgarConnector().lookup(q, fetcher=fake_fetch)
        self.assertEqual(out['cik'], cik)
        self.assertEqual(len(snaps), 2)
        sub_claims = extract_submissions(submissions, q.entity_id, digest(snaps[0][0]), expected_cik=cik)
        fact_claims = extract_companyfacts(facts, q.entity_id, digest(snaps[1][0]), expected_cik=cik)
        self.assertTrue(any(c['field'] == 'industry' for c in sub_claims))
        self.assertTrue(any(c['value']['metric'] == 'revenue' and c['value']['amount'] == 391035000000 for c in fact_claims))
        self.assertTrue(any(c['kind'] == 'website' for c in out['candidates']))

    def test_companies_house_profile_and_officers(self):
        profile = {
            'company_number': '07209813',
            'company_name': 'WISE PLC',
            'type': 'plc',
            'company_status': 'active',
            'jurisdiction': 'england-wales',
            'date_of_creation': '2010-03-31',
            'registered_office_address': {'locality': 'London', 'country': 'England'},
            'sic_codes': ['64999'],
        }
        officers = {
            'items': [
                {'name': 'KAARMANN, Kristo', 'officer_role': 'director', 'appointed_on': '2010-03-31'},
                {'name': 'OLD, Former', 'officer_role': 'director', 'resigned_on': '2020-01-01'},
            ]
        }

        def fake_fetch(url, _timeout, **_kw):
            if '/search/' in url:
                return json.dumps({'items': [{'title': 'WISE PLC', 'company_number': '07209813'}]}).encode()
            if url.endswith('/officers?items_per_page=50'):
                return json.dumps(officers).encode()
            return json.dumps(profile).encode()

        q = parse_query({'name': 'Wise plc', 'country': 'GB'})
        out, snaps = CompaniesHouseConnector().lookup(q, fetcher=fake_fetch, api_key='test-ch-key')
        self.assertEqual(out['company_number'], '07209813')
        self.assertEqual(len(snaps), 2)
        p_claims = extract_profile(profile, q.entity_id, digest(snaps[0][0]), '07209813')
        o_claims = extract_officers(officers, q.entity_id, digest(snaps[1][0]), '07209813')
        self.assertEqual(len(o_claims), 1)
        self.assertTrue(any(c['field'] == 'founded_at' and c['value'] == '2010-03-31' for c in p_claims))

    def test_wikidata_connector_filters_non_companies_and_replays(self):
        entity_payload = {
            'entities': {
                'Q312': {
                    'id': 'Q312',
                    'labels': {'en': {'value': 'Apple'}},
                    'descriptions': {'en': {'value': 'American multinational technology company'}},
                    'claims': {
                        'P31': [{'mainsnak': {'datavalue': {'value': {'id': 'Q891723'}}}}],
                        'P856': [{'mainsnak': {'datavalue': {'value': 'https://www.apple.com/'}}}],
                        'P571': [{'mainsnak': {'datavalue': {'value': {'time': '+1976-04-01T00:00:00Z'}}}}],
                        'P1128': [{'mainsnak': {'datavalue': {'value': {'amount': '+164000'}}}}],
                        'P1278': [{'mainsnak': {'datavalue': {'value': 'HWUPKR0MPOU8FGXBT394'}}}],
                    },
                }
            }
        }

        def fake_fetch(url, _timeout, **_kw):
            if 'wbsearchentities' in url:
                return json.dumps({'search': [{'id': 'Q89', 'label': 'Apple', 'description': 'edible fruit'}, {'id': 'Q312', 'label': 'Apple', 'description': 'technology company'}]}).encode()
            return json.dumps(entity_payload).encode()

        q = parse_query({'name': 'Apple', 'domain': 'apple.com'})
        out, snaps = WikidataConnector().lookup(q, fetcher=fake_fetch)
        self.assertEqual(out['wikidata_qid'], 'Q312')
        replayed = extract_wikidata(entity_payload, q.entity_id, digest(snaps[0][0]), expected_qid='Q312')
        self.assertEqual(out['claims'], replayed)
        self.assertTrue(any(c['field'] == 'founded_at' and c['value'] == '1976-04-01' for c in replayed))
        self.assertTrue(any(c['kind'] == 'website' and c['value'] == 'https://apple.com/' for c in out['candidates']))

    def test_wikidata_suffix_stripped_fallback_and_wikipedia_sitelink(self):
        entity_payload = {
            'entities': {
                'Q99999': {
                    'id': 'Q99999',
                    'labels': {'en': {'value': 'Wise'}},
                    'descriptions': {'en': {'value': 'British financial technology company'}},
                    'sitelinks': {'enwiki': {'title': 'Wise (company)'}},
                    'claims': {
                        'P31': [{'mainsnak': {'datavalue': {'value': {'id': 'Q4830453'}}}}],
                        'P856': [{'mainsnak': {'datavalue': {'value': 'https://wise.com/'}}}],
                    },
                }
            }
        }
        seen_urls = []

        def fake_fetch(url, _timeout, **_kw):
            seen_urls.append(url)
            if 'wbsearchentities' in url:
                if 'Wise+plc' in url:
                    return json.dumps({'search': []}).encode()
                return json.dumps({'search': [{'id': 'Q99999', 'label': 'Wise', 'description': 'fintech company'}]}).encode()
            return json.dumps(entity_payload).encode()

        q = parse_query({'name': 'Wise plc', 'domain': 'wise.com', 'country': 'GB'})
        out, _ = WikidataConnector().lookup(q, fetcher=fake_fetch)
        self.assertEqual(out['wikidata_qid'], 'Q99999')
        self.assertTrue(any('search=wise' in u for u in seen_urls))
        self.assertTrue(any(c['kind'] == 'reference_page' and c['value'] == 'https://en.wikipedia.org/wiki/Wise_(company)' for c in out['candidates']))


if __name__ == '__main__':
    unittest.main()
