"""Tests for multi-provider LLM client and deterministic quote-span verifier."""
import json
import os
import unittest
from unittest.mock import patch

from traceatlas.llm import LLMClient, LLMConfig, LLMError, resolve_llm_config
from traceatlas.models import digest
from traceatlas.verifier import (
    anchor_quote,
    audit_verified_span_claim,
    verify_extracted_claim,
)
from traceatlas.web import Document


class LLMClientTests(unittest.TestCase):
    def test_resolve_llm_config_priority_and_disable(self):
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'or-key', 'OPENAI_API_KEY': '', 'ANTHROPIC_API_KEY': '', 'GEMINI_API_KEY': '', 'GOOGLE_API_KEY': '', 'TRACEATLAS_LLM_PROVIDER': ''}, clear=False):
            cfg = resolve_llm_config('auto')
            self.assertEqual(cfg.provider, 'openrouter')
            self.assertIsNone(resolve_llm_config('none'))
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'oa-key', 'OPENROUTER_API_KEY': 'or-key', 'TRACEATLAS_LLM_PROVIDER': ''}, clear=False):
            self.assertEqual(resolve_llm_config('auto').provider, 'openai')
        self.assertEqual(resolve_llm_config('ollama', 'llama3.2').provider, 'ollama')

    def test_openai_style_tool_call_parsing(self):
        seen = {}

        def transport(url, headers, payload, timeout):
            seen['url'] = url
            seen['headers'] = headers
            seen['payload'] = payload
            body = {
                'model': 'gpt-4o-mini',
                'choices': [{
                    'message': {
                        'content': '',
                        'tool_calls': [{
                            'id': 'call_1',
                            'type': 'function',
                            'function': {'name': 'search_web', 'arguments': '{"query":"Stripe HQ"}'},
                        }],
                    }
                }],
                'usage': {'prompt_tokens': 1000, 'completion_tokens': 200},
            }
            return 200, json.dumps(body).encode()

        client = LLMClient(LLMConfig('openrouter', 'google/gemini-2.5-flash', 'secret-k', 'https://openrouter.ai/api/v1'), transport=transport)
        resp = client.chat([{'role': 'user', 'content': 'Research Stripe'}], tools=[{'name': 'search_web', 'description': 'd', 'parameters': {'type': 'object', 'properties': {}}}])
        self.assertEqual(seen['url'], 'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual(seen['headers']['Authorization'], 'Bearer secret-k')
        self.assertEqual(resp.tool_calls[0].name, 'search_web')
        self.assertEqual(resp.tool_calls[0].arguments, {'query': 'Stripe HQ'})
        self.assertEqual(resp.prompt_tokens, 1000)

    def test_anthropic_request_and_response_format(self):
        captured = {}

        def transport(url, headers, payload, timeout):
            captured['url'] = url
            captured['headers'] = headers
            captured['payload'] = payload
            body = {
                'model': 'claude-3-5-haiku-latest',
                'content': [
                    {'type': 'text', 'text': 'Checking.'},
                    {'type': 'tool_use', 'id': 'tu_1', 'name': 'finish', 'input': {'notes': 'done'}},
                ],
                'usage': {'input_tokens': 500, 'output_tokens': 100},
            }
            return 200, json.dumps(body).encode()

        client = LLMClient(LLMConfig('anthropic', 'claude-3-5-haiku-latest', 'ant-k', 'https://api.anthropic.com'), transport=transport)
        resp = client.chat(
            [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'hi'}],
            tools=[{'name': 'finish', 'description': 'done', 'parameters': {'type': 'object', 'properties': {}}}],
        )
        self.assertTrue(captured['url'].endswith('/v1/messages'))
        self.assertEqual(captured['payload']['system'], 'sys')
        self.assertEqual(resp.tool_calls[0].name, 'finish')
        self.assertGreater(resp.cost_usd, 0)

    def test_gemini_request_and_response_format(self):
        captured = {}

        def transport(url, headers, payload, timeout):
            captured['url'] = url
            captured['payload'] = payload
            body = {
                'candidates': [{'content': {'parts': [{'functionCall': {'name': 'fetch_page', 'args': {'url': 'https://stripe.com'}}}]}}],
                'usageMetadata': {'promptTokenCount': 300, 'candidatesTokenCount': 50},
            }
            return 200, json.dumps(body).encode()

        client = LLMClient(LLMConfig('gemini', 'gemini-2.5-flash', 'gem-k', 'https://generativelanguage.googleapis.com/v1beta'), transport=transport)
        resp = client.chat([{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}])
        self.assertIn('generateContent?key=gem-k', captured['url'])
        self.assertEqual(resp.tool_calls[0].name, 'fetch_page')
        self.assertEqual(resp.tool_calls[0].arguments['url'], 'https://stripe.com')

    def test_error_redacts_api_key(self):
        def transport(*_args):
            return 401, json.dumps({'error': {'message': 'Invalid key super-secret-key'}}).encode()

        client = LLMClient(LLMConfig('openai', 'gpt-4o-mini', 'super-secret-key', 'https://api.openai.com/v1'), transport=transport, max_retries=0)
        with self.assertRaises(LLMError) as ctx:
            client.chat([{'role': 'user', 'content': 'hi'}])
        self.assertNotIn('super-secret-key', str(ctx.exception))


class VerifierTests(unittest.TestCase):
    def test_anchor_quote_handles_exact_and_whitespace_variants(self):
        doc = 'Acme Corp was founded in   2010 in San\nFrancisco, California.'
        s1, e1 = anchor_quote('founded in 2010 in San Francisco', doc)
        self.assertIn('2010', doc[s1:e1])
        self.assertIsNone(anchor_quote('short', doc))
        self.assertIsNone(anchor_quote('never appears anywhere here', doc))

    def test_verify_and_audit_roundtrip_on_html(self):
        html_body = (
            b'<html><body><h1>Acme Corp</h1>'
            b'<p>Acme Corp was founded in 2010 and is headquartered in San Francisco, California.</p>'
            b'<p>Jane Doe serves as Chief Executive Officer of Acme Corp.</p>'
            b'<p>In 2024 Acme Corp raised $50 million in a Series B round led by Sequoia Capital.</p>'
            b'</body></html>'
        )
        doc_text = Document(html_body).text
        ev_id = digest(html_body)

        candidates = [
            {'field': 'founded_at', 'value': '2010', 'evidence_quote': 'Acme Corp was founded in 2010'},
            {'field': 'headquarters', 'value': 'San Francisco, California', 'evidence_quote': 'headquartered in San Francisco, California.'},
            {'field': 'leadership', 'value': {'name': 'Jane Doe', 'role': 'CEO'}, 'evidence_quote': 'Jane Doe serves as Chief Executive Officer'},
            {'field': 'funding', 'value': {'round': 'Series B', 'amount': 50_000_000, 'currency': 'USD', 'date': '2024'}, 'evidence_quote': 'In 2024 Acme Corp raised $50 million in a Series B round'},
            {'field': 'investors', 'value': ['Sequoia Capital'], 'evidence_quote': 'Series B round led by Sequoia Capital.'},
        ]
        ev_item = {
            'id': ev_id,
            'source_url': 'https://acme.example.com/about',
            'source_class': 'verified_company_website',
            'legal_name': 'Acme Corp',
            'target_domain': 'acme.example.com',
        }
        result = {'entity_id': 'domain:acme.example.com', 'legal_identity': {'name': 'Acme Corp'}, 'query': {'domain': 'acme.example.com'}}

        for cand in candidates:
            claim, err = verify_extracted_claim(
                cand, doc_text, 'https://acme.example.com/about', ev_id,
                'Acme Corp', 'acme.example.com', 'domain:acme.example.com',
                'verified_company_website', 'gpt-4o-mini',
            )
            self.assertIsNone(err, msg=f'Unexpected error for {cand["field"]}: {err}')
            ok, audit_err = audit_verified_span_claim(claim, ev_item, html_body, result)
            self.assertTrue(ok, msg=f'Audit failed for {cand["field"]}: {audit_err}')

    def test_rejects_hallucinated_year_number_and_unattributed_entity(self):
        doc = 'Beta Systems builds cloud monitoring tools in Austin, Texas.'
        ev_id = 'a' * 64
        # Hallucinated founding year
        claim, err = verify_extracted_claim(
            {'field': 'founded_at', 'value': '2018', 'evidence_quote': 'Beta Systems builds cloud monitoring'},
            doc, 'https://beta.example.com/', ev_id, 'Beta Systems', 'beta.example.com', 'domain:beta.example.com',
            'verified_company_website', 'gpt-4o-mini',
        )
        self.assertIsNone(claim)
        self.assertEqual(err, 'founded_year_not_in_quote')

        # Unattributed third-party page
        claim, err = verify_extracted_claim(
            {'field': 'company_description', 'value': 'cloud monitoring tools', 'evidence_quote': 'Beta Systems builds cloud monitoring'},
            doc, 'https://news.example.org/story', ev_id, 'Completely Different Inc', 'different.example.com', 'domain:different.example.com',
            'verified_web_document', 'gpt-4o-mini',
        )
        self.assertIsNone(claim)
        self.assertEqual(err, 'entity_attribution_failed')

        # Hallucinated funding figure
        claim, err = verify_extracted_claim(
            {'field': 'funding', 'value': {'round': 'Series A', 'amount': 900_000_000}, 'evidence_quote': 'Beta Systems builds cloud monitoring'},
            doc, 'https://beta.example.com/', ev_id, 'Beta Systems', 'beta.example.com', 'domain:beta.example.com',
            'verified_company_website', 'gpt-4o-mini',
        )
        self.assertIsNone(claim)
        self.assertEqual(err, 'funding_amount_not_in_quote')

        # Tampered quote fails audit
        good, _ = verify_extracted_claim(
            {'field': 'headquarters', 'value': 'Austin, Texas', 'evidence_quote': 'monitoring tools in Austin, Texas.'},
            doc, 'https://beta.example.com/', ev_id, 'Beta Systems', 'beta.example.com', 'domain:beta.example.com',
            'verified_company_website', 'gpt-4o-mini',
        )
        bad = dict(good, evidence_quote='tampered quote text here')
        ok, err = audit_verified_span_claim(
            bad,
            {'id': ev_id, 'source_url': 'https://beta.example.com/', 'source_class': 'verified_company_website', 'legal_name': 'Beta Systems', 'target_domain': 'beta.example.com'},
            b'<p>Beta Systems builds cloud monitoring tools in Austin, Texas.</p>',
            {'entity_id': 'domain:beta.example.com', 'legal_identity': {'name': 'Beta Systems'}},
        )
        self.assertFalse(ok)
        self.assertEqual(err, 'evidence_quote_mismatch')

    def test_wikipedia_article_extract_verify_and_audit_roundtrip(self):
        from traceatlas.registries.wikidata import extract_wikipedia_text

        wiki_body = json.dumps({
            'query': {
                'pages': {
                    '12345': {
                        'pageid': 12345,
                        'title': 'Acme Corp',
                        'extract': 'Acme Corp is a global software company founded in 2012.\n\nJane Smith is CEO of Acme Corp.',
                    }
                }
            }
        }).encode('utf-8')
        text = extract_wikipedia_text(wiki_body)
        ev_id = digest(wiki_body)
        wiki_url = 'https://en.wikipedia.org/w/api.php?action=query&prop=extracts&explaintext=1&titles=Acme+Corp&format=json'
        claim, err = verify_extracted_claim(
            {'field': 'leadership', 'value': {'name': 'Jane Smith', 'role': 'CEO'}, 'evidence_quote': 'Jane Smith is CEO of Acme Corp.'},
            text, wiki_url, ev_id, 'Acme Corp', 'acme.example.com', 'domain:acme.example.com',
            'wikipedia_article', 'google/gemini-3.1-flash-lite',
        )
        self.assertIsNone(err)
        ok, audit_err = audit_verified_span_claim(
            claim,
            {'id': ev_id, 'source_url': wiki_url, 'source_class': 'wikipedia_article', 'legal_name': 'Acme Corp', 'target_domain': 'acme.example.com'},
            wiki_body,
            {'entity_id': 'domain:acme.example.com', 'legal_identity': {'name': 'Acme Corp'}},
        )
        self.assertTrue(ok, msg=audit_err)

    def test_anchor_quote_handles_ellipsis_and_zero_width_chars(self):
        doc = 'Acme\u200b Corp is a global software company founded in 2012 in Seattle, Washington.'
        span = anchor_quote('Acme Corp is a global software company ... founded in 2012 in Seattle', doc)
        self.assertIsNotNone(span)
        exact = doc[span[0]:span[1]]
        self.assertIn('Acme\u200b Corp', exact)
        # Longest contiguous segment after ellipsis split should match verbatim.
        span2 = anchor_quote('short ... founded in 2012 in Seattle, Washington.', doc)
        self.assertIsNotNone(span2)
        self.assertEqual(doc[span2[0]:span2[1]], 'founded in 2012 in Seattle, Washington.')

    def test_founder_role_matches_founded_and_established(self):
        doc = 'Acme Systems was founded in 1993 by Jensen Huang and established by Chris Malachowsky.'
        claim, err = verify_extracted_claim(
            {'field': 'leadership', 'value': {'name': 'Jensen Huang', 'role': 'Co-founder'}, 'evidence_quote': 'founded in 1993 by Jensen Huang'},
            doc, 'https://acme.example.com/', 'b' * 64, 'Acme Systems', 'acme.example.com', 'domain:acme.example.com',
            'verified_company_website', 'google/gemini-3.1-flash-lite',
        )
        self.assertIsNone(err)
        self.assertEqual(claim['value']['name'], 'Jensen Huang')

    def test_transient_inflight_402_is_retried(self):
        calls = {'n': 0}

        def transport(*_args):
            calls['n'] += 1
            if calls['n'] == 1:
                return 402, json.dumps({'error': {'message': 'exceed available credits given your current in-flight requests'}}).encode()
            return 200, json.dumps({'model': 'google/gemini-3.1-flash-lite', 'choices': [{'message': {'content': 'OK'}}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}).encode()

        from unittest.mock import patch as _patch
        client = LLMClient(LLMConfig('openrouter', 'google/gemini-3.1-flash-lite', 'k', 'https://openrouter.ai/api/v1'), transport=transport, max_retries=2)
        with _patch('traceatlas.llm.time.sleep'):
            resp = client.chat([{'role': 'user', 'content': 'ping'}])
        self.assertEqual(calls['n'], 2)
        self.assertEqual(resp.text, 'OK')


if __name__ == '__main__':
    unittest.main()
