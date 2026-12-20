"""Tests for global entity query parsing, normalization, and batch readers."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from traceatlas.entity import (
    EntityQuery,
    clean_domain,
    normalize_company_name,
    parse_query,
    read_queries,
    strip_legal_suffix,
)


class EntityQueryTests(unittest.TestCase):
    def test_bare_norwegian_orgnr_preserves_legacy_id(self):
        q = parse_query('923609016')
        self.assertEqual(q.entity_id, '923609016')
        self.assertEqual(q.country, 'NO')
        self.assertEqual(q.registry, 'brreg')
        self.assertEqual(q.registry_id, '923609016')

    def test_prefixed_identifiers(self):
        self.assertEqual(parse_query('ticker:aapl').entity_id, 'ticker:AAPL')
        self.assertEqual(parse_query('ticker:aapl').registry, 'sec_edgar')
        self.assertEqual(parse_query('sec:320193').entity_id, 'us-sec:0000320193')
        self.assertEqual(parse_query('gb:445790').entity_id, 'gb:00445790')
        self.assertEqual(parse_query('gb:445790').registry, 'companies_house')
        lei = 'HWUPKR0MPOU8FGXBT394'
        self.assertEqual(parse_query(f'lei:{lei.lower()}').entity_id, f'lei:{lei}')
        self.assertEqual(parse_query(lei).registry, 'gleif')
        self.assertEqual(parse_query('wikidata:q312').registry_id, 'Q312')

    def test_domain_and_url_queries(self):
        self.assertEqual(parse_query('stripe.com').entity_id, 'domain:stripe.com')
        self.assertEqual(parse_query('https://www.openai.com/about').domain, 'openai.com')
        self.assertIsNone(clean_domain('http://localhost/admin'))
        self.assertIsNone(clean_domain('not a domain'))

    def test_company_name_and_dict_queries(self):
        q = parse_query('Anthropic PBC')
        self.assertEqual(q.entity_id, 'name:anthropic-pbc')
        self.assertEqual(q.name, 'Anthropic PBC')
        self.assertEqual(q.registry, 'auto')

        d = parse_query({'name': 'Wise plc', 'domain': 'https://wise.com', 'country': 'uk'})
        self.assertEqual(d.country, 'GB')
        self.assertEqual(d.domain, 'wise.com')
        self.assertEqual(d.entity_id, 'domain:wise.com')

        legacy_d = parse_query({'organisasjonsnummer': '923609016'})
        self.assertEqual(legacy_d.entity_id, '923609016')
        self.assertEqual(legacy_d.registry, 'brreg')

    def test_international_legal_suffix_stripping(self):
        self.assertEqual(strip_legal_suffix('Apple Inc.'), 'apple')
        self.assertEqual(strip_legal_suffix('NVIDIA Corporation'), 'nvidia')
        self.assertEqual(strip_legal_suffix('Equinor ASA'), 'equinor')
        self.assertEqual(strip_legal_suffix('Siemens AG'), 'siemens')
        self.assertEqual(strip_legal_suffix('Infosys Private Limited'), 'infosys')
        self.assertEqual(strip_legal_suffix('Mistral AI SAS'), 'mistral ai')
        self.assertEqual(strip_legal_suffix('Sony K.K.'), 'sony')
        self.assertEqual(strip_legal_suffix('Spotify Technology S.A.'), 'spotify technology')
        self.assertEqual(normalize_company_name('AT&T Inc.'), 'at and t inc')

    def test_read_queries_csv_jsonl_and_gzip(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            csv_path = root / 'companies.csv'
            csv_path.write_text('name,domain,country\nStripe,stripe.com,US\nWise,wise.com,GB\n', encoding='utf-8')
            rows = read_queries(csv_path)
            self.assertEqual([r.domain for r in rows], ['stripe.com', 'wise.com'])

            jsonl_path = root / 'companies.jsonl.gz'
            raw = '\n'.join([
                json.dumps({'ticker': 'AAPL', 'name': 'Apple Inc.'}),
                '923609016',
                'mistral.ai',
            ]).encode('utf-8')
            jsonl_path.write_bytes(gzip.compress(raw))
            qrows = read_queries(jsonl_path)
            self.assertEqual(len(qrows), 3)
            self.assertEqual(qrows[0].ticker, 'AAPL')
            self.assertEqual(qrows[1].entity_id, '923609016')
            self.assertEqual(qrows[2].domain, 'mistral.ai')

    def test_entity_query_roundtrip(self):
        q = EntityQuery(entity_id='domain:example.com', raw_input='example.com', domain='example.com', country='US')
        self.assertEqual(EntityQuery.from_dict(q.to_dict()), q)


if __name__ == '__main__':
    unittest.main()
