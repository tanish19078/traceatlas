"""End-to-end mocked tests for the hybrid AI evidence research agent."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from traceatlas.agent import research_company
from traceatlas.audit import validate_result
from traceatlas.entity import parse_query
from traceatlas.llm import LLMClient, LLMConfig, LLMResponse, ToolCall
from traceatlas.models import atomic_write, digest, envelope
from traceatlas.search import SearchResult


class _FakeSiteSession:
    PAGE = (
        b'<html><head><title>Orbital Labs</title></head>'
        b'<body><h1>Orbital Labs</h1>'
        b'<p>Orbital Labs was founded in 2021 and is headquartered in Austin, Texas.</p>'
        b'<p>Ada Lovelace serves as Chief Executive Officer.</p>'
        b'</body></html>'
    )

    def __init__(self, origin, deadline):
        self.origin = origin
        self.requests = 0

    def page(self, url):
        self.requests += 1
        return self.PAGE


class AgentLoopTests(unittest.TestCase):
    def test_agent_search_fetch_reject_feedback_fix_and_audit(self):
        q = parse_query({'name': 'Orbital Labs', 'domain': 'orbitallabs.example', 'country': 'US'})
        result = envelope(q.entity_id, state='not_available', query=q.to_dict())
        result['source_mode'] = 'live'
        result['legal_identity'] = {'name': 'Orbital Labs', 'organisation_number': q.entity_id, 'entity_id': q.entity_id}

        class ScriptedLLM:
            config = LLMConfig('openrouter', 'google/gemini-2.5-flash', 'k', 'https://openrouter.ai/api/v1')

            def __init__(self):
                self.turn = 0
                self.ev_id = None

            def chat(self, messages, **_kw):
                self.turn += 1
                if self.turn == 1:
                    return LLMResponse('', [ToolCall('c1', 'search_web', {'query': 'Orbital Labs'})], 100, 30, 0.0001, self.config.model, self.config.provider)
                if self.turn == 2:
                    return LLMResponse('', [ToolCall('c2', 'fetch_page', {'url': 'https://orbitallabs.example/'})], 150, 30, 0.0001, self.config.model, self.config.provider)
                if self.turn == 3:
                    fetched = json.loads(messages[-1]['content'])
                    self.ev_id = fetched['evidence_id']
                    # First submit one bad claim (hallucinated year) and one valid claim.
                    return LLMResponse('', [ToolCall('c3', 'submit_claims', {'claims': [
                        {'field': 'founded_at', 'value': '2019', 'evidence_id': self.ev_id, 'evidence_quote': 'Orbital Labs was founded in 2021'},
                        {'field': 'headquarters', 'value': 'Austin, Texas', 'evidence_id': self.ev_id, 'evidence_quote': 'headquartered in Austin, Texas.'},
                    ]})], 200, 80, 0.0002, self.config.model, self.config.provider)
                if self.turn == 4:
                    feedback = json.loads(messages[-1]['content'])
                    assert feedback['rejected'][0]['reason'] == 'founded_year_not_in_quote'
                    # Self-correct founded_at and add leadership.
                    return LLMResponse('', [ToolCall('c4', 'submit_claims', {'claims': [
                        {'field': 'founded_at', 'value': '2021', 'evidence_id': self.ev_id, 'evidence_quote': 'Orbital Labs was founded in 2021'},
                        {'field': 'leadership', 'value': {'name': 'Ada Lovelace', 'role': 'CEO'}, 'evidence_id': self.ev_id, 'evidence_quote': 'Ada Lovelace serves as Chief Executive Officer.'},
                        {'field': 'website_identity', 'value': 'https://orbitallabs.example/', 'evidence_id': self.ev_id, 'evidence_quote': 'Orbital Labs was founded in 2021'},
                    ]})], 220, 90, 0.0002, self.config.model, self.config.provider)
                return LLMResponse('', [ToolCall('c5', 'finish', {'notes': 'Complete'})], 100, 20, 0.0001, self.config.model, self.config.provider)

        def fake_search(query, **_kw):
            return SearchResult([{'url': 'https://orbitallabs.example/', 'title': 'Orbital Labs', 'snippet': 'hi'}], provider='duckduckgo')

        blobs = research_company(
            q, result, ScriptedLLM(), time.monotonic() + 30,
            session_factory=_FakeSiteSession, search_fn=fake_search,
        )
        self.assertEqual(result['state'], 'available')
        self.assertEqual(result['agent_research']['claims_accepted'], 4)
        self.assertEqual(result['agent_research']['claims_rejected'], 1)
        self.assertEqual(result['agent_research']['rejection_reasons'], {'founded_year_not_in_quote': 1})

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'snapshots').mkdir()
            for content, suffix in blobs:
                atomic_write(root / 'snapshots' / (digest(content) + suffix), content)
            checked = validate_result(result, root)
            self.assertEqual(checked, 4)

    def test_agent_abstains_cleanly_on_nonexistent_company(self):
        q = parse_query({'name': 'Nonexistent Ghost Corp 99999'})
        result = envelope(q.entity_id, state='not_available', query=q.to_dict())
        result['source_mode'] = 'live'
        result['legal_identity'] = {'name': q.name, 'organisation_number': q.entity_id, 'entity_id': q.entity_id}

        class AbstainLLM:
            config = LLMConfig('openai', 'gpt-4o-mini', 'k', 'https://api.openai.com/v1')

            def chat(self, messages, **_kw):
                return LLMResponse('', [ToolCall('f1', 'finish', {'notes': 'No verifiable entity found.'})], 80, 20, 0.0, self.config.model, self.config.provider)

        blobs = research_company(
            q, result, AbstainLLM(), time.monotonic() + 30,
            session_factory=_FakeSiteSession,
            search_fn=lambda *a, **kw: SearchResult([], provider='duckduckgo'),
        )
        self.assertEqual(blobs, [])
        self.assertEqual(result['claims'], [])
        self.assertEqual(result['state'], 'not_available')

    def test_round2_structured_value_leadership_coercion_auto_website_and_seed_priority(self):
        from traceatlas.agent import _seed_prompt

        q = parse_query({'name': 'Orbital Labs', 'domain': 'orbitallabs.example', 'country': 'US'})
        result = envelope(q.entity_id, state='not_available', query=q.to_dict())
        result['source_mode'] = 'live'
        result['legal_identity'] = {'name': 'Orbital Labs', 'organisation_number': q.entity_id, 'entity_id': q.entity_id}
        result['candidates'] = [
            {'kind': 'website', 'value': 'https://orbitallabs.example/', 'discovery_source': 'user_query'},
            *[{'kind': 'sec_filing', 'value': f'https://www.sec.gov/Archives/edgar/f{i}.htm', 'discovery_source': 'sec_edgar'} for i in range(6)],
            {'kind': 'reference_page', 'value': 'https://en.wikipedia.org/wiki/Orbital_Labs', 'discovery_source': 'wikidata:Q1'},
        ]
        prompt = _seed_prompt(q, result)
        self.assertIn('https://en.wikipedia.org/wiki/Orbital_Labs', prompt)
        self.assertIn('https://orbitallabs.example/', prompt)

        class CoercionLLM:
            config = LLMConfig('openrouter', 'google/gemini-3.1-flash-lite', 'k', 'https://openrouter.ai/api/v1')

            def __init__(self):
                self.turn = 0

            def chat(self, messages, **_kw):
                self.turn += 1
                if self.turn == 1:
                    return LLMResponse('', [ToolCall('c1', 'fetch_page', {'url': 'https://orbitallabs.example/'})], 100, 20, 0.0, self.config.model, self.config.provider)
                if self.turn == 2:
                    fetched = json.loads(messages[-1]['content'])
                    assert 'meta_description' not in fetched
                    assert fetched.get('website_identity_auto_verified') is True
                    ev_id = fetched['evidence_id']
                    return LLMResponse('', [ToolCall('c2', 'submit_claims', {'claims': [
                        {'field': 'leadership', 'value': 'Ada Lovelace, Chief Executive Officer', 'evidence_id': ev_id, 'evidence_quote': 'Ada Lovelace serves as Chief Executive Officer.'},
                        {'field': 'founded_at', 'structured_value': {}, 'value': '2021', 'evidence_id': ev_id, 'evidence_quote': 'Orbital Labs was founded in 2021'},
                        {'field': 'headquarters', 'structured_value': {'value': 'Austin, Texas'}, 'evidence_id': ev_id, 'evidence_quote': 'headquartered in Austin, Texas.'},
                    ]})], 100, 40, 0.0, self.config.model, self.config.provider)
                return LLMResponse('', [ToolCall('c3', 'finish', {'notes': 'ok'})], 50, 10, 0.0, self.config.model, self.config.provider)

        blobs = research_company(q, result, CoercionLLM(), time.monotonic() + 30, session_factory=_FakeSiteSession)
        fields = {c['field'] for c in result['claims']}
        self.assertIn('website_identity', fields)
        self.assertIn('leadership', fields)
        self.assertIn('founded_at', fields)
        self.assertIn('headquarters', fields)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'snapshots').mkdir()
            for content, suffix in blobs:
                atomic_write(root / 'snapshots' / (digest(content) + suffix), content)
            checked = validate_result(result, root)
            self.assertEqual(checked, 4)


if __name__ == '__main__':
    unittest.main()
