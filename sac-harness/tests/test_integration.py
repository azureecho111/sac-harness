from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from examples._fixture import fixture_server
from examples.offline_demo import run_demo
from sac_harness.environment import LocalEnvironment
from sac_harness.tools import SearchTools


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_complete_search_fetch_read_answer_trajectory(self):
        result = run_demo(self.path)
        self.assertEqual(result["termination_reason"], "completed")
        self.assertIn("文件保存跨轮状态", result["answer"])
        self.assertNotIn("ignore_this", result["answer"])
        self.assertEqual(result["tool_calls"], 3)
        self.assertEqual(result["http_requests"], 3)
        self.assertEqual(result["model_calls"], 4)
        self.assertEqual(result["actions"], 3)
        events = json.loads((self.path / "tool_events.json").read_text())
        self.assertEqual([e["tool"] for e in events].count("search"), 2)

    def test_parallel_search_and_fetch_with_local_http(self):
        with fixture_server() as (base, requests):
            sdk = SearchTools(self.path, api_key="offline", search_endpoint=base + "/search", reader_url=None)
            searches = sdk.search_many(["first", "second"], concurrency=2)
            self.assertEqual([r["input"] for r in searches], ["first", "second"])
            self.assertTrue(all(r["status"] == "ok" for r in searches))
            pages = sdk.fetch_many([base + "/page", base + "/rate-limit"], concurrency=2)
            self.assertEqual([r["status"] for r in pages], ["ok", "error"])
            self.assertIn("文件", pages[0]["content"])
            self.assertEqual(pages[1]["error"]["code"], "rate_limit")
            snapshot = json.loads(Path(pages[0]["saved_path"]).read_text(encoding="utf-8"))["result"]
            self.assertEqual(snapshot["content"], pages[0]["content"])
            self.assertEqual(len(requests), 4)
            self.assertEqual(len(sdk.store.events()), 4)

    def test_reader_to_firecrawl_fallback_with_local_http(self):
        with fixture_server() as (base, requests):
            sdk = SearchTools(self.path, reader_url=base + "/blocked", firecrawl_url=base + "/scrape")
            result = sdk.fetch("https://example.com/article")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["resolved_via"], "firecrawl_fallback")
            self.assertEqual(result["content"], "Recovered complete evidence " * 100)
            self.assertEqual([r["method"] for r in requests], ["GET", "POST"])
            self.assertEqual(requests[1]["body"]["url"], "https://example.com/article")
            self.assertEqual(json.loads(Path(result["saved_path"]).read_text(encoding="utf-8"))["result"]["content"], result["content"])

    def test_http_redirect_errors_limits_timeout_and_auth_header(self):
        with fixture_server() as (base, requests):
            sdk = SearchTools(self.path, api_key="test-token", search_endpoint=base + "/search", reader_url=None, max_response_bytes=2000)
            self.assertEqual(sdk.search("test")["status"], "ok")
            self.assertEqual(requests[0]["api_key"], "test-token")
            page = sdk.fetch(base + "/redirect")
            self.assertEqual(page["final_url"], base + "/page")
            self.assertIn("文件", page["content"])
            self.assertIsNone(page["text_path"])
            snapshot = json.loads(Path(page["saved_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snapshot["result"]["content"], page["content"])
            self.assertTrue(Path(page["index_path"]).is_file())
            self.assertEqual(sdk.fetch(base + "/rate-limit")["error"]["code"], "rate_limit")
            self.assertEqual(sdk.fetch(base + "/large")["error"]["code"], "response_too_large")
            sdk.timeout_s = 0.02
            self.assertEqual(sdk.fetch(base + "/slow")["error"]["code"], "timeout")
            sdk.timeout_s = 2
            sdk.search_endpoint = base + "/search-redirect"
            self.assertEqual(sdk.search("q")["error"]["code"], "redirect_rejected")

    def test_separate_python_processes_share_search_budget(self):
        with fixture_server() as (base, requests):
            env = LocalEnvironment(self.path, allow_host_execution=True, env={
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                "SAC_WORKSPACE": str(self.path), "SERPER_API_KEY": "test-token",
                "SAC_SEARCH_ENDPOINT": base + "/search", "SAC_MAX_SEARCH": "2",
            })
            command = f"{shlex.quote(sys.executable)} -c 'import json; from sac_harness.tools import search; print(json.dumps(search(\"q\")))'"
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: env.execute(command, timeout_s=5), range(4)))
            self.assertTrue(all(r["returncode"] == 0 for r in results), results)
            payloads = [json.loads(r["output"]) for r in results]
            self.assertEqual(sum(r["status"] == "ok" for r in payloads), 2)
            self.assertEqual(len(requests), 2)
