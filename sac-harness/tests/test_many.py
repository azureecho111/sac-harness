from collections import Counter
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from sac_harness import tools as module
from sac_harness.tools import Response, SearchTools, ToolError
from test_tools import FakeTransport


class ManyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name).resolve()

    def sdk(self, **kwargs):
        return SearchTools(self.path, api_key="offline", reader_url=None, **kwargs)

    def test_real_parallel_execution_respects_limit(self):
        lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=5)
        active = peak = 0

        class Transport:
            def request(self, *args, **kwargs):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    barrier.wait()
                    return Response(b'{"organic":[]}', "https://example.com", "application/json")
                finally:
                    with lock:
                        active -= 1

        sdk = self.sdk(transport=Transport(), max_concurrency=3)
        results = sdk.search_many([str(i) for i in range(8)], concurrency=2)
        self.assertTrue(all(r["status"] == "ok" for r in results))
        self.assertEqual(peak, 2)
        self.assertEqual([r["input"] for r in results], [str(i) for i in range(8)])

    def test_return_order_is_not_completion_order(self):
        second_finished = threading.Event()
        finished = []

        class Transport:
            def request(self, *args, **kwargs):
                q = json.loads(kwargs["body"])["q"]
                if q == "first":
                    if not second_finished.wait(5):
                        raise RuntimeError("second request did not execute concurrently")
                finished.append(q)
                if q == "second":
                    second_finished.set()
                return Response(b'{"organic":[]}', "https://example.com", "application/json")

        results = self.sdk(transport=Transport()).search_many(["first", "second"], concurrency=2)
        self.assertEqual(finished, ["second", "first"])
        self.assertEqual([r["input"] for r in results], ["first", "second"])

    def test_partial_failure_retries_duplicates_and_archives(self):
        lock = threading.Lock()
        attempts = Counter()

        class Transport:
            def request(self, *args, **kwargs):
                q = json.loads(kwargs["body"])["q"]
                with lock:
                    attempts[q] += 1
                    attempt = attempts[q]
                if q == "slow" and attempt == 1:
                    raise ToolError("timeout", "timed out")
                if q == "bad":
                    raise ToolError("rate_limit", "HTTP 429")
                return Response(b'{"organic":[]}', "https://example.com", "application/json")

        sdk = self.sdk(transport=Transport(), max_retries=1)
        results = sdk.search_many(["ok", "slow", "bad", "ok"])
        self.assertEqual([r["status"] for r in results], ["ok", "ok", "error", "ok"])
        self.assertEqual(results[1]["attempt"], 2)
        self.assertEqual(results[2]["error"]["code"], "rate_limit")
        self.assertEqual(attempts, {"ok": 2, "slow": 2, "bad": 1})
        self.assertEqual(len(sdk.store.events()), 5)
        paths = [r["saved_path"] for r in results if r["status"] == "ok"]
        self.assertEqual(len(set(paths)), 3)
        self.assertEqual(len((self.path / "sources/index.jsonl").read_text().splitlines()), 3)

    def test_fetch_many_returns_full_bodies_and_per_item_errors(self):
        class Transport:
            def request(self, method, url, **kwargs):
                if url.endswith("/bad"):
                    raise ToolError("forbidden", "HTTP 403")
                return Response((url + " body " * 1000).encode(), url, "text/plain")

        sdk = self.sdk(transport=Transport())
        urls = ["https://example.com/a", "https://example.com/bad", "https://example.com/b"]
        results = sdk.fetch_many(urls)
        self.assertEqual([r["input"] for r in results], urls)
        self.assertEqual([r["status"] for r in results], ["ok", "error", "ok"])
        for result in (results[0], results[2]):
            self.assertEqual(result["content"], result["input"] + " body " * 1000)
            saved = json.loads(Path(result["saved_path"]).read_text())["result"]
            self.assertEqual(saved["content"], result["content"])
            self.assertIsNone(result["text_path"])

    def test_batch_cannot_bypass_shared_budget(self):
        transport = FakeTransport()
        sdk = self.sdk(transport=transport, max_search=2)
        results = sdk.search_many([str(i) for i in range(6)])
        self.assertEqual(sum(r["status"] == "ok" for r in results), 2)
        self.assertTrue(all(r["error"]["code"] == "budget_exceeded" for r in results if r["status"] == "error"))
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sdk.store.events()), 2)

    def test_batch_validation_happens_before_dispatch(self):
        transport = FakeTransport()
        sdk = self.sdk(transport=transport, max_batch_size=2, max_concurrency=2)
        for values, kwargs in [("q", {}), ([123], {}), (["a", "b", "c"], {}),
                               (["a"], {"concurrency": True}), (["a"], {"concurrency": 0}),
                               (["a"], {"concurrency": 3}), (["a"], {"top_k": 0})]:
            with self.subTest(values=values, kwargs=kwargs), self.assertRaises(ValueError):
                sdk.search_many(values, **kwargs)
        self.assertEqual(sdk.search_many([]), [])
        self.assertEqual(sdk.fetch_many([]), [])
        self.assertEqual(transport.requests, [])
        self.assertEqual(sdk.store.events(), [])

    def test_image_batches_and_module_many_attributes(self):
        transport = FakeTransport(Response(b'{"images":[], "organic":[]}', "https://example.com", "application/json"))
        sdk = self.sdk(transport=transport)
        self.assertTrue(all(r["status"] == "ok" for r in sdk.search_image_many(["a", "b"])))
        self.assertTrue(all(r["status"] == "ok" for r in sdk.reverse_image_many(["https://example.com/a.jpg"])))
        for name in ("search", "fetch", "search_image", "reverse_image"):
            with patch.object(module, "_default_tools") as default:
                function = getattr(module, name)
                function.many(["input"], concurrency=2)
                called = getattr(default.return_value, name + "_many")
                if name == "fetch":
                    called.assert_called_once_with(["input"], concurrency=2)
                else:
                    called.assert_called_once_with(["input"], 5, concurrency=2)
                self.assertTrue(callable(function))

    def test_batch_config_file_and_environment(self):
        path = self.path / "settings.toml"
        path.write_text("[tools]\nmax_concurrency=3\nmax_batch_size=8\n")
        settings = {"SAC_WORKSPACE": str(self.path), "SAC_TOOLS_CONFIG": str(path)}
        with patch.dict(os.environ, settings, clear=True):
            sdk = SearchTools.from_env()
        self.assertEqual((sdk.max_concurrency, sdk.max_batch_size), (3, 8))
        with patch.dict(os.environ, settings | {"SAC_MAX_CONCURRENCY": "2", "SAC_MAX_BATCH_SIZE": "4"}, clear=True):
            sdk = SearchTools.from_env()
        self.assertEqual((sdk.max_concurrency, sdk.max_batch_size), (2, 4))
        for name in ("max_concurrency", "max_batch_size"):
            for value in (0, -1, True, 1.5):
                with self.assertRaises(ValueError):
                    self.sdk(**{name: value})
