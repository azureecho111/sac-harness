from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest

from sac_harness.tools import Response, SearchTools, ToolError


class FakeTransport:
    def __init__(self, response=None, error=None):
        self.response = response or Response(b'{"organic": []}', "https://example.com", "application/json")
        self.error = error
        self.requests = []

    def request(self, *args, **kwargs):
        self.requests.append((args, kwargs))
        if self.error:
            raise self.error
        return self.response


class ToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def tools(self, **kwargs):
        return SearchTools(self.path, api_key="test-secret", reader_url=None, **kwargs)

    def test_search_contract_and_no_credentials_in_logs(self):
        transport = FakeTransport(Response(json.dumps({"organic": [
            {"title": "Result", "link": "https://example.com/a", "snippet": "Evidence"}
        ]}).encode(), "https://google.serper.dev/search", "application/json"))
        sdk = self.tools(transport=transport)
        result = sdk.search("my query", 3)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["results"][0]["snippet"], "Evidence")
        self.assertEqual(json.loads(transport.requests[0][1]["body"]), {"q": "my query", "num": 3})
        self.assertEqual(transport.requests[0][1]["headers"]["X-API-KEY"], "test-secret")
        self.assertFalse(transport.requests[0][1]["redirects"])
        self.assertNotIn("test-secret", json.dumps(sdk.store.events()))
        self.assertTrue(Path(result["raw_path"]).exists())

    def test_fetch_saves_full_text_but_returns_preview(self):
        transport = FakeTransport(Response(b"<h1>Title</h1><script>secret()</script><p>Hello &amp; world</p>",
                                           "https://example.com/final", "text/html"))
        sdk = self.tools(transport=transport, preview_chars=5)
        result = sdk.fetch("https://example.com/start")
        self.assertEqual(result["preview"], "Title")
        self.assertTrue(result["preview_truncated"])
        self.assertEqual(Path(result["text_path"]).read_text(), "Title\nHello & world")
        self.assertEqual(result["final_url"], "https://example.com/final")

    def test_error_and_missing_key_are_structured(self):
        sdk = self.tools(transport=FakeTransport(error=ToolError("rate_limit", "HTTP 429")))
        self.assertEqual(sdk.search("query")["error"]["code"], "rate_limit")
        sdk.api_key = ""
        self.assertEqual(sdk.search("query")["error"]["code"], "missing_api_key")
        self.assertEqual(len(sdk.store.events()), 2)

    def test_parallel_limit_is_shared_across_instances(self):
        sdk = self.tools(transport=FakeTransport(), max_search=3)
        other = self.tools(transport=FakeTransport(), max_search=100)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: (sdk if i % 2 else other).search(str(i)), range(12)))
        self.assertEqual(sum(r["status"] == "ok" for r in results), 3)
        self.assertEqual(len(sdk.store.events()), 3)
        self.assertTrue(all(r["error"]["code"] == "budget_exceeded" for r in results if r["status"] == "error"))

    def test_bad_response_and_unsupported_fetch(self):
        for body in [b"not json", b"[]", b'{"error": "bad"}', b'{"organic": [null]}']:
            sdk = self.tools(transport=FakeTransport(Response(body, "https://example.com", "application/json")))
            self.assertEqual(sdk.search("q")["error"]["code"], "invalid_response")
        sdk = self.tools(transport=FakeTransport(Response(b"PDF", "https://example.com", "application/pdf")))
        self.assertEqual(sdk.fetch("https://example.com")["error"]["code"], "unsupported_content_type")
        self.assertEqual(sdk.fetch("file:///etc/passwd")["error"]["code"], "invalid_url")

    def test_invalid_search_does_not_send_request(self):
        transport = FakeTransport()
        sdk = self.tools(transport=transport)
        for query, top_k in [("", 5), ("q", 0), ("q", True), ("q", 11)]:
            self.assertEqual(sdk.search(query, top_k)["error"]["code"], "invalid_argument")
        self.assertEqual(transport.requests, [])

    def test_reader_relay_contract(self):
        transport = FakeTransport(Response(json.dumps({"data": {"content": "# Evidence", "url": "https://example.com/final"}, "resolved_via": "enhanced_reader"}).encode(), "http://localhost/reader", "application/json"))
        sdk = SearchTools(self.path, transport=transport)
        result = sdk.fetch("https://example.com/page?q=a&b=2")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["resolved_via"], "enhanced_reader")
        self.assertEqual(transport.requests[0][0][1], "http://127.0.0.1:18004/https://example.com/page?q=a&b=2")
        self.assertEqual(transport.requests[0][1]["timeout_s"], 330)
        self.assertEqual(Path(result["text_path"]).read_text(), "# Evidence")

    def test_reader_failure_does_not_fall_back_to_direct_fetch(self):
        transport = FakeTransport(Response(b'{"error":"unavailable"}', "http://localhost", "application/json"))
        result = SearchTools(self.path, transport=transport).fetch("https://example.com")
        self.assertEqual(result["error"]["code"], "invalid_response")
        self.assertEqual(len(transport.requests), 1)
