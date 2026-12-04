import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sac_harness.tools import Response, SearchTools, ToolError


class SequenceTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = next(self.responses)
        if isinstance(item, Exception):
            raise item
        return item


def reader(content, **fields):
    return Response(json.dumps({'data': {'content': content, **fields}}).encode(),
                    'https://reader.example', 'application/json')


def firecrawl(content):
    return Response(json.dumps({'success': True, 'data': {'markdown': content,
                    'metadata': {'title': 'Recovered', 'sourceURL': 'https://example.com/final'}}}).encode(),
                    'https://firecrawl.example/v1/scrape', 'application/json')


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def sdk(self, transport, **kwargs):
        return SearchTools(self.path, transport=transport, **kwargs)

    def test_unusable_reader_responses_fall_back_and_preserve_full_content(self):
        for first in [reader(''), reader('403 Forbidden'), reader('not a page', content_quality='anti_bot'),
                      ToolError('forbidden', 'HTTP 403'), Response(b'{}', 'https://reader.example', 'application/json')]:
            with self.subTest(first=first):
                content = 'Full evidence ' * 1000
                transport = SequenceTransport(first, firecrawl(content))
                sdk = self.sdk(transport, firecrawl_url='https://firecrawl.example/v1/scrape', firecrawl_api_key='secret')
                result = sdk.fetch('https://example.com')
                self.assertEqual(result['status'], 'ok')
                self.assertEqual(result['kind'], 'text')
                self.assertEqual(result['content'], content)
                self.assertEqual(result['resolved_via'], 'firecrawl_fallback')
                self.assertEqual(result['final_url'], 'https://example.com/final')
                self.assertEqual(json.loads(Path(result['saved_path']).read_text())['result']['content'], content)
                self.assertEqual(transport.calls[1][2]['headers']['Authorization'], 'Bearer secret')
                self.assertFalse(transport.calls[1][2]['redirects'])
                self.assertNotIn('secret', json.dumps(sdk.store.events()))

    def test_timeout_retries_before_fallback_and_no_hidden_retry_loop(self):
        transport = SequenceTransport(ToolError('timeout', 'slow'), ToolError('timeout', 'slow'), firecrawl('Recovered evidence'))
        sdk = self.sdk(transport, max_retries=1, firecrawl_url='https://firecrawl.example/v1/scrape')
        result = sdk.fetch('https://example.com')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['attempt'], 2)
        self.assertEqual([call[0] for call in transport.calls], ['GET', 'GET', 'POST'])
        self.assertEqual(len(sdk.store.events()), 2)

    def test_no_false_block_for_long_article_or_plain_mentions(self):
        content = 'Article on CAPTCHA research. ' * 200
        transport = SequenceTransport(reader(content))
        result = self.sdk(transport).fetch('https://example.com')
        self.assertEqual(result['content'], content)
        self.assertEqual(len(transport.calls), 1)

    def test_fallback_failure_reports_both_stages_and_does_not_archive(self):
        transport = SequenceTransport(reader(''), ToolError('forbidden', 'HTTP 403'))
        result = self.sdk(transport, firecrawl_url='https://firecrawl.example/v1/scrape').fetch('https://example.com')
        self.assertEqual(result['status'], 'error')
        self.assertIn('empty content', result['error']['message'])
        self.assertIn('Firecrawl fallback failed', result['error']['message'])
        self.assertFalse((self.path / 'sources/index.jsonl').exists())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "optional Pillow dependency")
    def test_image_download_is_validated_archived_and_parallel_compatible(self):
        from PIL import Image
        data = io.BytesIO()
        Image.new('RGB', (8, 6), 'red').save(data, format='PNG')
        image = Response(data.getvalue(), 'https://example.com/final.png', 'image/png')
        transport = SequenceTransport(image, image)
        sdk = self.sdk(transport)
        result = sdk.fetch_many(['https://example.com/a.png', 'https://example.com/b.png'])
        for item in result:
            self.assertEqual(item['status'], 'ok')
            self.assertEqual(item['kind'], 'image')
            self.assertIsNone(item['content'])
            self.assertEqual(Path(item['local_path']).read_bytes(), data.getvalue())
            self.assertTrue(Path(item['saved_path']).exists())
        index = [json.loads(line) for line in Path(result[0]['index_path']).read_text().splitlines()]
        self.assertTrue(all(item['resource_kind'] == 'image' for item in index))
        self.assertNotEqual(result[0]['local_path'], result[1]['local_path'])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "optional Pillow dependency")
    def test_invalid_image_is_not_saved_as_success(self):
        result = self.sdk(SequenceTransport(Response(b'<html>Login</html>', 'https://example.com/a.png', 'text/html'))).fetch('https://example.com/a.png')
        self.assertEqual(result['error']['code'], 'invalid_image')
        self.assertFalse((self.path / 'sources/index.jsonl').exists())

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "optional pypdf dependency")
    def test_pdf_full_text_and_original_file(self):
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=300)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 20 200 Td (Full PDF evidence) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        data = io.BytesIO()
        writer.write(data)
        result = self.sdk(SequenceTransport(Response(data.getvalue(), 'https://example.com/a.pdf', 'application/pdf'))).fetch('https://example.com/a.pdf')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['kind'], 'text')
        self.assertIn('Full PDF evidence', result['content'])
        self.assertEqual(Path(result['local_path']).read_bytes(), data.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "optional pypdf dependency")
    def test_empty_pdf_falls_back_to_reader(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        data = io.BytesIO()
        writer.write(data)
        transport = SequenceTransport(Response(data.getvalue(), 'https://example.com/a.pdf', 'application/pdf'), reader('PDF evidence via reader'))
        result = self.sdk(transport).fetch('https://example.com/a.pdf')
        self.assertEqual(result['resolved_via'], 'reader_fallback')
        self.assertEqual(result['content'], 'PDF evidence via reader')

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "optional Pillow dependency")
    def test_binary_survives_disabled_json_archiving(self):
        from PIL import Image
        data = io.BytesIO()
        Image.new('RGB', (1, 1)).save(data, format='PNG')
        result = self.sdk(SequenceTransport(Response(data.getvalue(), 'https://example.com/a.png', 'image/png')), auto_save=False).fetch('https://example.com/a.png')
        self.assertIsNone(result['saved_path'])
        self.assertTrue(Path(result['local_path']).exists())

    def test_missing_pdf_dependency_can_fall_back(self):
        transport = SequenceTransport(Response(b'%PDF-1.7', 'https://example.com/a.pdf', 'application/pdf'), reader('Full text'))
        with patch.dict('sys.modules', {'pypdf': None}):
            result = self.sdk(transport).fetch('https://example.com/a.pdf')
        self.assertEqual(result['status'], 'ok')
        self.assertIn('requires pip install', result['fallback_reason'])

    def test_reader_auth_and_config(self):
        transport = SequenceTransport(reader('Evidence'))
        self.sdk(transport, reader_api_key='reader-secret').fetch('https://example.com')
        self.assertFalse(transport.calls[0][2]['redirects'])
        self.assertEqual(transport.calls[0][2]['headers']['Authorization'], 'Bearer reader-secret')


if __name__ == '__main__':
    unittest.main()
