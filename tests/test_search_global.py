"""Tests for multi-backend global search discovery."""
import json
import os
import unittest
from unittest.mock import patch

from traceatlas.search import parse_duckduckgo_html, resolve_search_provider, search_web


class GlobalSearchTests(unittest.TestCase):
    def test_resolve_search_provider_priority(self):
        clean_env = {'TAVILY_API_KEY': '', 'EXA_API_KEY': '', 'BRAVE_SEARCH_API_KEY': '', 'SEARXNG_BASE_URL': ''}
        with patch.dict(os.environ, clean_env, clear=False):
            self.assertEqual(resolve_search_provider('auto'), 'duckduckgo')
            self.assertEqual(resolve_search_provider('none'), 'none')
        with patch.dict(os.environ, {**clean_env, 'BRAVE_SEARCH_API_KEY': 'b'}, clear=False):
            self.assertEqual(resolve_search_provider('auto'), 'brave')
        with patch.dict(os.environ, {**clean_env, 'TAVILY_API_KEY': 't', 'BRAVE_SEARCH_API_KEY': 'b'}, clear=False):
            self.assertEqual(resolve_search_provider('auto'), 'tavily')

    def test_parse_duckduckgo_html_decodes_uddg_redirects(self):
        html = (
            b'<div class="result">'
            b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fstripe.com%2F&amp;rut=1">Stripe | Financial Infrastructure</a>'
            b'<a class="result__snippet">Online payment processing for internet businesses.</a>'
            b'</div>'
            b'<div class="result">'
            b'<a class="result__a" href="http://127.0.0.1/admin">Unsafe</a>'
            b'</div>'
        )
        rows = parse_duckduckgo_html(html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['url'], 'https://stripe.com/')
        self.assertIn('payment processing', rows[0]['snippet'])

    def test_duckduckgo_captcha_fails_closed(self):
        def transport(*_args):
            return 202, {}, b'<html>anomaly-modal</html>'

        res = search_web('Stripe', provider='duckduckgo', transport=transport)
        self.assertEqual(res.results, [])
        self.assertEqual(res.error, 'search_captcha_or_challenge')

    def test_wikipedia_search_and_auto_fallback_from_ddg_challenge(self):
        def transport(provider, _url, _headers, _data, _timeout):
            if provider == 'duckduckgo':
                return 202, {}, b'<html>anomaly-modal</html>'
            if provider == 'wikipedia':
                payload = {
                    'query': {
                        'search': [
                            {'title': 'Stripe, LLC', 'snippet': 'American <b>financial</b> services company.'},
                        ]
                    }
                }
                return 200, {}, json.dumps(payload).encode()
            raise AssertionError(provider)

        clean_env = {'TAVILY_API_KEY': '', 'EXA_API_KEY': '', 'BRAVE_SEARCH_API_KEY': '', 'SEARXNG_BASE_URL': ''}
        with patch.dict(os.environ, clean_env, clear=False):
            res = search_web('Stripe', provider='auto', transport=transport)
        self.assertIsNone(res.error)
        self.assertEqual(res.provider, 'wikipedia')
        self.assertEqual(res.results[0]['url'], 'https://en.wikipedia.org/wiki/Stripe,_LLC')
        self.assertIn('financial services', res.results[0]['snippet'])

    def test_tavily_exa_and_searxng_adapters(self):
        def transport(provider, _url, _headers, _data, _timeout):
            if provider == 'searxng':
                return 200, {}, json.dumps({'results': [{'url': 'https://wise.com/', 'title': 'Wise', 'content': 'Transfers'}]}).encode()
            if provider == 'tavily':
                return 200, {}, json.dumps({'results': [{'url': 'https://linear.app/', 'title': 'Linear', 'content': 'Issues'}]}).encode()
            if provider == 'exa':
                return 200, {}, json.dumps({'results': [{'url': 'https://mistral.ai/', 'title': 'Mistral', 'text': 'Models'}]}).encode()
            raise AssertionError(provider)

        with patch.dict(os.environ, {'SEARXNG_BASE_URL': 'https://searx.example', 'TAVILY_API_KEY': 'tv', 'EXA_API_KEY': 'ex'}, clear=False):
            self.assertEqual(search_web('Wise', 'searxng', transport=transport).results[0]['url'], 'https://wise.com/')
            self.assertEqual(search_web('Linear', 'tavily', transport=transport).results[0]['url'], 'https://linear.app/')
            self.assertEqual(search_web('Mistral', 'exa', transport=transport).results[0]['url'], 'https://mistral.ai/')


if __name__ == '__main__':
    unittest.main()
