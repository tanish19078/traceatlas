"""Offline unit tests for the TraceAtlas evaluation runner and scorecard."""
import tempfile
import unittest
from pathlib import Path

from traceatlas.evals.runner import evaluate_results, format_summary_markdown, load_benchmark


class EvalsTests(unittest.TestCase):
    def test_benchmark_file_is_valid_jsonl(self):
        entries = load_benchmark(Path(__file__).resolve().parent.parent / 'benchmarks' / 'global_companies.jsonl')
        self.assertGreaterEqual(len(entries), 10)
        self.assertTrue(any(e.get('must_abstain') for e in entries))

    def test_scorecard_metrics_and_markdown(self):
        entries = [
            {
                'id': 'acme',
                'expected_domain': 'acme.com',
                'expected_country': 'US',
                'expected_identifiers': ['0000123456'],
                'expected_leadership_any': ['Jane Doe'],
                'expected_industry_keywords': ['software'],
                'must_abstain': False,
            },
            {
                'id': 'ghost',
                'must_abstain': True,
            },
        ]
        results = [
            {
                'entity_id': 'domain:acme.com',
                'organisation_number': 'domain:acme.com',
                'state': 'available',
                'claims': [
                    {'field': 'legal_name', 'value': 'Acme Inc.'},
                    {'field': 'website_identity', 'value': 'https://acme.com/'},
                    {'field': 'headquarters', 'value': 'San Francisco, United States'},
                    {'field': 'identifiers', 'value': {'scheme': 'SEC_CIK', 'value': '0000123456'}},
                    {'field': 'leadership', 'value': {'name': 'Jane Doe', 'role': 'CEO'}},
                    {'field': 'company_description', 'value': 'Enterprise software platform'},
                ],
                'evidence': [{'source_class': 'verified_company_website', 'source_url': 'https://acme.com/'}],
                'agent_research': {'claims_submitted': 5, 'claims_accepted': 4, 'claims_rejected': 1, 'rejection_reasons': {'quote_not_found_in_snapshot': 1}},
                'operations': {'requests': 4, 'runtime_ms': 2500, 'llm_tokens': 1200, 'third_party_cost_usd': 0.002},
            },
            {
                'entity_id': 'name:ghost',
                'organisation_number': 'name:ghost',
                'state': 'not_available',
                'claims': [],
                'evidence': [],
                'operations': {'requests': 2, 'runtime_ms': 1000, 'llm_tokens': 400, 'third_party_cost_usd': 0.001},
            },
        ]
        scorecard = evaluate_results(entries, results)
        self.assertEqual(scorecard['ground_truth_accuracy'], 1.0)
        self.assertEqual(scorecard['abstention_accuracy'], 1.0)
        self.assertEqual(scorecard['quote_acceptance_rate'], 0.8)
        md = format_summary_markdown(scorecard)
        self.assertIn('# TraceAtlas Evaluation Scorecard', md)
        self.assertIn('quote_not_found_in_snapshot', md)


if __name__ == '__main__':
    unittest.main()
