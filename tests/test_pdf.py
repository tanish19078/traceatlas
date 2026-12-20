"""Tests for safe PDF fetching and snapshot handling."""
import time
import unittest
from unittest.mock import patch

from traceatlas.pdf import PdfExtractionUnavailable, extract_pdf_text, fetch_pdf, page_for_span
from traceatlas.web import AccessError


class PdfTests(unittest.TestCase):
    def test_rejects_non_pdf_bytes(self):
        with self.assertRaises(ValueError):
            extract_pdf_text(b'<html>not a pdf</html>')

    def test_missing_pypdf_raises_typed_error(self):
        import builtins

        real_import = builtins.__import__

        def block_pypdf(name, *args, **kwargs):
            if name == 'pypdf':
                raise ImportError('no pypdf')
            return real_import(name, *args, **kwargs)

        with patch('builtins.__import__', side_effect=block_pypdf):
            with self.assertRaises(PdfExtractionUnavailable):
                extract_pdf_text(b'%PDF-1.4 dummy')

    def test_fetch_pdf_follows_safe_redirect_and_validates_magic_bytes(self):
        calls = []

        def transport(url, _deadline):
            calls.append(url)
            if url == 'https://example.com/report.pdf':
                return 302, '', b'', 'https://cdn.example.com/final.pdf'
            return 200, 'application/pdf', b'%PDF-1.7\nhello', None

        body, final_url = fetch_pdf('https://example.com/report.pdf', time.monotonic() + 10, transport=transport)
        self.assertTrue(body.startswith(b'%PDF-'))
        self.assertEqual(final_url, 'https://cdn.example.com/final.pdf')
        self.assertEqual(len(calls), 2)

    def test_fetch_pdf_rejects_html_masquerading_as_pdf(self):
        def transport(_url, _deadline):
            return 200, 'text/html', b'<html>blocked</html>', None

        with self.assertRaisesRegex(AccessError, 'not_a_pdf'):
            fetch_pdf('https://example.com/report.pdf', time.monotonic() + 10, transport=transport)

    def test_page_for_span(self):
        pages = [{'page': 1, 'start': 0, 'end': 100}, {'page': 2, 'start': 101, 'end': 250}]
        self.assertEqual(page_for_span(pages, 0), 1)
        self.assertEqual(page_for_span(pages, 150), 2)
        self.assertIsNone(page_for_span(pages, 300))


if __name__ == '__main__':
    unittest.main()
