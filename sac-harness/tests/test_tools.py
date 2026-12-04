from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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
        kwargs.setdefault("auto_save", False)
        return SearchTools(self.path, api_key="test-secret", reader_url=None, **kwargs)

    def test_search_contract_and_no_credentials_in_logs(self):
        transport = FakeTransport(Response(json.dumps({"organic": [
            {"title": "Result", "link": "https://example.com/a", "snippet": "Evidence"}
        ]}).encode(), "https://google.serper.dev/search", "application/json"))
        sdk = self.tools(transport=transport)
        result = sdk.search("my query", 3)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["results"][0]["snippet"], "Evidence")
        self.assertEqual(json.loads(transport.requests[0][1]["body"]), {"q": "my query", "num": 6})
        self.assertEqual(transport.requests[0][1]["headers"]["X-API-KEY"], "test-secret")
        self.assertFalse(transport.requests[0][1]["redirects"])
        self.assertNotIn("test-secret", json.dumps(sdk.store.events()))
        self.assertTrue(Path(result["raw_path"]).exists())

    def test_fetch_returns_full_text_without_saving(self):
        transport = FakeTransport(Response(b"<h1>Title</h1><script>secret()</script><p>Hello &amp; world</p>",
                                           "https://example.com/final", "text/html"))
        sdk = self.tools(transport=transport)
        result = sdk.fetch("https://example.com/start")
        self.assertEqual(result["content"], "Title\nHello & world")
        self.assertFalse(result["saved"])
        self.assertIsNone(result["text_path"])
        self.assertNotIn("preview", result)
        self.assertNotIn("raw_path", result)
        self.assertEqual(list(sdk.artifacts.iterdir()), [])
        self.assertNotIn("content", sdk.store.events()[0]["result"])
        self.assertEqual(result["final_url"], "https://example.com/final")

    def test_fetch_optional_save_keeps_full_content_for_both_backends(self):
        text = "Evidence " * 1000
        for reader_url in (None, "http://reader.example"):
            body = text.encode() if reader_url is None else json.dumps({"data": {"content": text}}).encode()
            transport = FakeTransport(Response(body, "https://example.com/page", "text/plain"))
            sdk = self.tools(transport=transport)
            sdk.reader_url = reader_url
            unsaved = sdk.fetch("https://example.com/page")
            self.assertEqual(unsaved["content"], text)
            self.assertIsNone(unsaved["text_path"])
            saved = sdk.fetch("https://example.com/page", save=True, save_path="pages/article.txt")
            self.assertEqual(saved["content"], unsaved["content"])
            self.assertEqual(saved["text_chars"], len(text))
            self.assertTrue(saved["saved"])
            self.assertEqual(Path(saved["text_path"]), (self.path / "pages" / "article.txt").resolve())
            self.assertEqual(Path(saved["text_path"]).read_text(encoding="utf-8"), text)
            self.assertNotIn("preview", saved)
            self.assertNotIn("content", sdk.store.events()[-1]["result"])
            self.assertEqual(list(sdk.artifacts.iterdir()), [])
        absolute = self.path / "absolute.txt"
        saved = sdk.fetch("https://example.com/page", save=True, save_path=absolute)
        self.assertEqual(saved["text_path"], str(absolute.resolve()))
        self.assertEqual(absolute.read_text(encoding="utf-8"), text)

    def test_fetch_save_arguments_validated_before_network(self):
        transport = FakeTransport()
        sdk = self.tools(transport=transport)
        for kwargs in ({"save": True}, {"save": True, "save_path": " "},
                       {"save": True, "save_path": 42}, {"save": 1}, {"save_path": "page.txt"}):
            with self.subTest(kwargs=kwargs):
                result = sdk.fetch("https://example.com", **kwargs)
                self.assertEqual(result["error"]["code"], "invalid_argument")
        self.assertEqual(transport.requests, [])

    def test_fetch_module_wrapper_passes_save_arguments(self):
        from sac_harness import tools as module
        with patch.object(module, "_default_tools") as default:
            module.fetch("https://example.com", save=True, save_path="page.txt")
            default.return_value.fetch.assert_called_once_with("https://example.com", save=True, save_path="page.txt")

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
        for body in [b"not json", b"[]", b'{"error": "bad"}']:
            sdk = self.tools(transport=FakeTransport(Response(body, "https://example.com", "application/json")))
            self.assertEqual(sdk.search("q")["error"]["code"], "invalid_response")
        sdk = self.tools(transport=FakeTransport(Response(b"PDF", "https://example.com", "application/pdf")))
        self.assertEqual(sdk.fetch("https://example.com")["error"]["code"], "invalid_pdf")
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
        self.assertEqual(transport.requests[0][1]["timeout_s"], 20)
        self.assertEqual(result["content"], "# Evidence")
        self.assertIsNone(result["text_path"])

    def test_reader_failure_does_not_fall_back_to_direct_fetch(self):
        transport = FakeTransport(Response(b'{"error":"unavailable"}', "http://localhost", "application/json"))
        result = SearchTools(self.path, transport=transport).fetch("https://example.com")
        self.assertEqual(result["error"]["code"], "invalid_response")
        self.assertEqual(len(transport.requests), 1)

    def test_image_search_requests_and_results(self):
        item = {"title": "Photo", "source": "Example", "imageUrl": "https://img.example/a.jpg",
                "thumbnailUrl": "https://img.example/thumb.jpg", "link": "https://example.com/page"}
        for method, field, endpoint, value, body in [
            ("search_image", "images", "https://google.serper.dev/images", "a photo", {"q": "a photo", "num": 2}),
            ("reverse_image", "organic", "https://google.serper.dev/lens", "https://img.example/query.jpg",
             {"url": "https://img.example/query.jpg", "num": 2}),
        ]:
            with self.subTest(method=method):
                transport = FakeTransport(Response(json.dumps({field: [item, item]}).encode(), endpoint, "application/json"))
                sdk = self.tools(transport=transport)
                result = getattr(sdk, method)(value, top_k=1)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(len(result["results"]), 1)
                self.assertEqual(result["results"][0]["image_url"], item["imageUrl"])
                self.assertEqual(result["results"][0]["source_page_url"], item["link"])
                self.assertEqual(result["results"][0]["thumbnail_url"], item["thumbnailUrl"])
                args, kwargs = transport.requests[0]
                self.assertEqual(args, ("POST", endpoint))
                self.assertEqual(json.loads(kwargs["body"]), body)
                self.assertEqual(kwargs["headers"]["X-API-KEY"], "test-secret")
                self.assertFalse(kwargs["redirects"])
                self.assertEqual(json.loads(Path(result["raw_path"]).read_text()), {field: [item, item]})
                self.assertNotIn("test-secret", json.dumps(sdk.store.events()))

    def test_image_search_validation_and_errors(self):
        transport = FakeTransport()
        sdk = self.tools(transport=transport)
        for method, value, top_k in [("search_image", "", 5), ("search_image", "q", True),
                                     ("reverse_image", "https://example.com/a.jpg", 11)]:
            self.assertEqual(getattr(sdk, method)(value, top_k)["error"]["code"], "invalid_argument")
        self.assertEqual(sdk.reverse_image("file:///tmp/a.jpg")["error"]["code"], "invalid_url")
        self.assertEqual(transport.requests, [])
        sdk.api_key = ""
        self.assertEqual(sdk.search_image("q")["error"]["code"], "missing_api_key")
        sdk.api_key = "test-secret"
        transport.error = ToolError("rate_limit", "HTTP 429")
        self.assertEqual(sdk.reverse_image("https://example.com/a.jpg")["error"]["code"], "rate_limit")

    def test_image_search_empty_and_malformed_results(self):
        for method, field in [("search_image", "images"), ("reverse_image", "organic")]:
            for payload, expected in [({field: []}, "ok"), ({}, "error"), ({field: [None]}, "ok"),
                                      ({field: [{}]}, "ok"), ({field: [{"imageUrl": 123}]}, "ok")]:
                with self.subTest(method=method, payload=payload):
                    sdk = self.tools(transport=FakeTransport(Response(json.dumps(payload).encode(), "https://example.com", "application/json")))
                    result = getattr(sdk, method)("https://example.com/a.jpg")
                    self.assertEqual(result["status"], expected)
                    if expected == "error":
                        self.assertEqual(result["error"]["code"], "invalid_response")

    def test_image_budgets_persist_and_are_independent(self):
        transport = FakeTransport(Response(b'{"images": [], "organic": []}', "https://example.com", "application/json"))
        sdk = self.tools(transport=transport, max_search_image=1, max_reverse_image=1)
        other = self.tools(transport=transport, max_search_image=100, max_reverse_image=100)
        self.assertEqual(sdk.search_image("q")["status"], "ok")
        self.assertEqual(other.search_image("q")["error"]["code"], "budget_exceeded")
        self.assertEqual(other.reverse_image("https://example.com/a.jpg")["status"], "ok")
        self.assertEqual(sdk.reverse_image("https://example.com/a.jpg")["error"]["code"], "budget_exceeded")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual([e["tool"] for e in sdk.store.events()], ["search_image", "reverse_image"])

    def test_image_configuration_and_module_wrappers(self):
        from sac_harness import tools as module
        with patch.dict("os.environ", {"SAC_WORKSPACE": str(self.path), "SERPER_API_KEY": "test-secret",
                                      "SERPER_IMAGES_URL": "https://example.com/images",
                                      "SERPER_LENS_URL": "https://example.com/lens",
                                      "SAC_MAX_SEARCH_IMAGE": "2", "SAC_MAX_REVERSE_IMAGE": "3"}):
            sdk = SearchTools.from_env()
        self.assertEqual(sdk.images_endpoint, "https://example.com/images")
        self.assertEqual(sdk.lens_endpoint, "https://example.com/lens")
        with sdk.store.connect() as db:
            limits = dict(db.execute("SELECT tool, cap FROM limits"))
        self.assertEqual(limits["search_image"], 2)
        self.assertEqual(limits["reverse_image"], 3)
        with patch.object(module, "_default_tools", return_value=sdk), \
             patch.object(sdk, "search_image", return_value={"status": "ok"}) as search_image, \
             patch.object(sdk, "reverse_image", return_value={"status": "ok"}) as reverse_image:
            module.search_image("q", 2)
            module.reverse_image("https://example.com/a.jpg", 3)
            search_image.assert_called_once_with("q", 2)
            reverse_image.assert_called_once_with("https://example.com/a.jpg", 3)

    def test_timeout_retry_recovers_for_all_tools(self):
        from unittest.mock import Mock
        for method, value, payload in [
            ("search", "q", {"organic": []}),
            ("search_image", "q", {"images": []}),
            ("reverse_image", "https://example.com/a.jpg", {"organic": []}),
            ("fetch", "https://example.com", {"data": {"content": "Evidence"}}),
        ]:
            with self.subTest(method=method), tempfile.TemporaryDirectory() as folder:
                transport = Mock()
                transport.request.side_effect = [ToolError("timeout", "timed out"),
                    Response(json.dumps(payload).encode(), "https://example.com", "application/json")]
                sdk = SearchTools(folder, api_key="test-secret", transport=transport,
                                  timeout_s=7, max_retries=2)
                result = getattr(sdk, method)(value)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["attempt"], 2)
                self.assertEqual(transport.request.call_count, 2)
                self.assertTrue(all(c.kwargs["timeout_s"] == 7 for c in transport.request.call_args_list))
                events = sdk.store.events()
                self.assertEqual([e["result"]["status"] for e in events], ["error", "ok"])
                self.assertNotEqual(events[0]["request_id"], events[1]["request_id"])

    def test_retry_limit_and_disabled_retries(self):
        for retries in (0, 2):
            with tempfile.TemporaryDirectory() as folder:
                transport = FakeTransport(error=ToolError("timeout", "timed out"))
                sdk = SearchTools(folder, api_key="test-secret", transport=transport, max_retries=retries)
                result = sdk.search("q")
                self.assertEqual(result["error"]["code"], "timeout")
                self.assertEqual(result["attempt"], retries + 1)
                self.assertEqual(len(transport.requests), retries + 1)
                self.assertEqual(len(sdk.store.events()), retries + 1)

    def test_non_timeout_errors_do_not_retry(self):
        for code in ("rate_limit", "authentication", "network_error", "http_error"):
            transport = FakeTransport(error=ToolError(code, "failed"))
            sdk = self.tools(transport=transport, max_retries=2)
            self.assertEqual(sdk.search("q")["error"]["code"], code)
            self.assertEqual(len(transport.requests), 1)

    def test_retries_cannot_exceed_shared_budget(self):
        transport = FakeTransport(error=ToolError("timeout", "timed out"))
        sdk = self.tools(transport=transport, max_retries=5, max_search=2)
        result = sdk.search("q")
        self.assertEqual(result["error"]["code"], "budget_exceeded")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sdk.store.events()), 2)

    def test_timeout_transport_mapping_and_direct_fetch_retry(self):
        from urllib.error import URLError
        from sac_harness.tools import HTTPTransport
        for error in (TimeoutError(), URLError(TimeoutError())):
            with patch("sac_harness.tools.build_opener") as opener:
                opener.return_value.open.side_effect = error
                sdk = self.tools(transport=HTTPTransport(), max_retries=1, timeout_s=0.1)
                result = sdk.fetch("https://example.com")
                self.assertEqual(result["error"]["code"], "timeout")
                self.assertEqual(opener.return_value.open.call_count, 2)

    def test_network_config_file_and_environment_precedence(self):
        config_path = self.path / "tools.toml"
        config_path.write_text("[tools]\ntimeout_s = 7.5\nmax_retries = 3\n", encoding="utf-8")
        settings = {"SAC_WORKSPACE": str(self.path), "SAC_TOOLS_CONFIG": str(config_path)}
        with patch.dict("os.environ", settings, clear=True):
            sdk = SearchTools.from_env()
        self.assertEqual((sdk.timeout_s, sdk.reader_timeout_s, sdk.max_retries), (7.5, 7.5, 3))
        with patch.dict("os.environ", settings | {"SAC_TOOL_TIMEOUT_S": "9", "SAC_TOOL_MAX_RETRIES": "0"}, clear=True):
            sdk = SearchTools.from_env()
        self.assertEqual((sdk.timeout_s, sdk.max_retries), (9, 0))
        for content in ("[tools]\ntimeout_s = 0", "[tools]\nmax_retries = -1",
                        "[tools]\nmax_retries = true", "[tools]\ntimeout_s = nan",
                        "[tools]\nmax_retries = 1.5", "[tools]\nunknown = 1"):
            config_path.write_text(content, encoding="utf-8")
            with patch.dict("os.environ", settings, clear=True), self.assertRaises(ValueError):
                SearchTools.from_env()
        with patch.dict("os.environ", settings | {"SAC_TOOLS_CONFIG": str(self.path / "missing.toml")}, clear=True):
            with self.assertRaises(FileNotFoundError):
                SearchTools.from_env()

    def test_default_config_in_current_directory(self):
        from sac_harness.config import load_tool_network_config
        with patch.dict("os.environ", {}, clear=True), patch("sac_harness.config.Path.cwd", return_value=self.path):
            self.assertEqual(load_tool_network_config(), {})
            (self.path / "sac-tools.toml").write_text("[tools]\ntimeout_s=11\nmax_retries=1\n")
            self.assertEqual(load_tool_network_config(), {"timeout_s": 11, "max_retries": 1})

    def test_query_cleanup_is_optional_and_logged(self):
        query = '  site:example.com "hello-world" -excluded  '
        for enabled in (False, True):
            transport = FakeTransport(Response(b'{"organic": [], "images": []}', "https://example.com", "application/json"))
            sdk = self.tools(transport=transport, sanitize_search_query=enabled)
            expected = "site example com hello world excluded" if enabled else query
            for method in ("search", "search_image"):
                result = getattr(sdk, method)(query)
                self.assertEqual(result["effective_query"], expected)
                self.assertEqual(json.loads(transport.requests[-1][1]["body"])["q"], expected)
                event = sdk.store.events()[-1]
                self.assertEqual(event["input"]["query"], query)
                self.assertEqual(event["input"]["effective_query"], expected)
            url = "https://example.com/a-b.jpg?size=3&v=2"
            sdk.reverse_image(url)
            self.assertEqual(json.loads(transport.requests[-1][1]["body"])["url"], url)

    def test_overfetch_filter_and_stable_url_deduplication(self):
        items = [None, {"link": "file:///tmp/a"}, {"link": "https://sub.blocked.test/x"},
                 {"title": "first", "link": "https://EXAMPLE.com:443/a#one"},
                 {"title": "duplicate", "link": "https://example.com/a#two"},
                 {"title": "second", "link": "https://example.com/b?x=1"}]
        transport = FakeTransport(Response(json.dumps({"organic": items}).encode(), "https://example.com", "application/json"))
        sdk = self.tools(transport=transport, blocked_domains=("blocked.test",), search_fetch_multiplier=3)
        result = sdk.search("q", top_k=2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([r["title"] for r in result["results"]], ["first", "second"])
        self.assertEqual(json.loads(transport.requests[0][1]["body"])["num"], 6)
        self.assertEqual(json.loads(Path(result["raw_path"]).read_text())["organic"], items)

    def test_image_filter_deduplicates_images_not_source_pages(self):
        items = [
            {"imageUrl": "https://img.test/a.jpg", "link": "https://blocked.test/page"},
            {"imageUrl": "https://img.test/b.jpg", "link": "https://example.com/page"},
            {"imageUrl": "https://img.test/b.jpg#duplicate", "link": "https://other.test/page"},
            {"imageUrl": "https://img.test/c.jpg", "link": "https://example.com/page"},
        ]
        for method, field in (("search_image", "images"), ("reverse_image", "organic")):
            transport = FakeTransport(Response(json.dumps({field: items}).encode(), "https://example.com", "application/json"))
            sdk = self.tools(transport=transport, blocked_domains=("blocked.test",))
            result = getattr(sdk, method)("https://example.com/input.jpg", top_k=2)
            self.assertEqual([r["image_url"] for r in result["results"]],
                             ["https://img.test/b.jpg", "https://img.test/c.jpg"])
            self.assertEqual(json.loads(transport.requests[0][1]["body"])["num"], 4)

    def test_underfilled_results_do_not_trigger_more_requests(self):
        transport = FakeTransport(Response(b'{"organic":[null, {"link":"https://example.com/a"}]}', "https://example.com", "application/json"))
        sdk = self.tools(transport=transport, search_fetch_multiplier=100)
        result = sdk.search("q", top_k=10)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["requested_results"], 100)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(len(sdk.store.events()), 1)

    def test_search_processing_configuration(self):
        path = self.path / "settings.toml"
        path.write_text("[tools]\nsearch_fetch_multiplier=3\n")
        settings = {"SAC_TOOLS_CONFIG": str(path), "SAC_WORKSPACE": str(self.path),
                    "SAC_SANITIZE_SEARCH_QUERY": "true", "SAC_SEARCH_BLOCKED_DOMAINS": "BLOCKED.TEST, sub.test"}
        with patch.dict("os.environ", settings, clear=True):
            sdk = SearchTools.from_env()
        self.assertTrue(sdk.sanitize_search_query)
        self.assertEqual(sdk.search_fetch_multiplier, 3)
        self.assertEqual(sdk.blocked_domains, ("blocked.test", "sub.test"))
        with patch.dict("os.environ", settings | {"SAC_SANITIZE_SEARCH_QUERY": "off", "SAC_SEARCH_FETCH_MULTIPLIER": "1"}, clear=True):
            sdk = SearchTools.from_env()
        self.assertFalse(sdk.sanitize_search_query)
        self.assertEqual(sdk.search_fetch_multiplier, 1)
        with patch.dict("os.environ", settings | {"SAC_SANITIZE_SEARCH_QUERY": "typo"}, clear=True), self.assertRaises(ValueError):
            SearchTools.from_env()
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                self.tools(search_fetch_multiplier=value)
