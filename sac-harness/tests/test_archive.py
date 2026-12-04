import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sac_harness.tools import Response, SearchTools, ToolError
from test_tools import FakeTransport


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name).resolve()

    def index(self):
        return [json.loads(line) for line in (self.path / "sources/index.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_default_fetch_archive_can_be_reloaded(self):
        text = "Full evidence " * 1000
        body = json.dumps({"data": {"title": "Article", "content": text,
                                    "url": "https://example.com/final"}}).encode()
        sdk = SearchTools(self.path, transport=FakeTransport(Response(body, "https://reader.example", "application/json")))
        result = sdk.fetch("https://example.com/start")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["content"], text)
        self.assertIsNone(result["text_path"])
        self.assertFalse(result["saved"])  # This flag describes the optional text export.
        snapshot = json.loads(Path(result["saved_path"]).read_text(encoding="utf-8"))
        self.assertEqual(snapshot["result"], result)
        entry, = self.index()
        self.assertEqual(entry["path"], result["saved_path"])
        self.assertEqual(entry["title"], "Article")
        self.assertEqual(entry["url"], "https://example.com/start")
        self.assertEqual(entry["final_url"], "https://example.com/final")
        self.assertEqual(result["index_path"], str(self.path / "sources/index.jsonl"))
        self.assertNotIn("content", sdk.store.events()[0]["result"])
        self.assertNotIn("preview", snapshot["result"])

    def test_search_variants_archive_inputs_results_and_paths(self):
        body = b'{"organic": [{"title":"Candidate","link":"https://example.com/page"}], "images": []}'
        sdk = SearchTools(self.path, api_key="test-secret", sanitize_search_query=True,
                          transport=FakeTransport(Response(body, "https://example.com", "application/json")))
        for method, value in [("search", '"query"'), ("search_image", "photo"),
                              ("reverse_image", "https://example.com/photo.jpg")]:
            result = getattr(sdk, method)(value)
            self.assertEqual(result["status"], "ok")
            saved = json.loads(Path(result["saved_path"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["tool"], method)
            self.assertEqual(saved["result"]["results"], result["results"])
            self.assertNotIn("test-secret", json.dumps(saved))
        entries = self.index()
        self.assertEqual([e["tool"] for e in entries], ["search", "search_image", "reverse_image"])
        self.assertEqual(entries[0]["query"], '"query"')
        self.assertEqual(entries[0]["effective_query"], "query")
        self.assertEqual(entries[2]["image_url"], "https://example.com/photo.jpg")

    def test_repeated_fetches_keep_distinct_snapshots_and_explicit_export(self):
        transport = FakeTransport(Response(b"<title>Page</title><p>first</p>", "https://example.com", "text/html"))
        sdk = SearchTools(self.path, reader_url=None, transport=transport)
        first = sdk.fetch("https://example.com")
        transport.response = Response(b"second", "https://example.com", "text/plain")
        second = sdk.fetch("https://example.com", save=True, save_path="notes/page.txt")
        self.assertEqual(first["title"], "Page")
        self.assertNotEqual(first["saved_path"], second["saved_path"])
        self.assertEqual(Path(second["text_path"]).read_text(encoding="utf-8"), second["content"])
        self.assertIn("first", json.loads(Path(first["saved_path"]).read_text())["result"]["content"])
        self.assertEqual(len(self.index()), 2)

    def test_failed_attempts_not_indexed(self):
        transport = FakeTransport(error=ToolError("timeout", "timed out"))
        sdk = SearchTools(self.path, api_key="test-secret", transport=transport, max_retries=1)
        self.assertEqual(sdk.search("q")["status"], "error")
        self.assertFalse((self.path / "sources").exists())
        self.assertEqual(len(sdk.store.events()), 2)

    def test_archive_io_failure_is_reported_without_network_retry(self):
        transport = FakeTransport(Response(b'{"organic": []}', "https://example.com", "application/json"))
        sdk = SearchTools(self.path, api_key="offline", transport=transport)
        with patch("sac_harness.archive._atomic_text", side_effect=OSError("disk unavailable")):
            result = sdk.search("q")
        self.assertEqual(result["error"]["code"], "io_error")
        self.assertEqual(len(transport.requests), 1)
        self.assertFalse((self.path / "sources/index.jsonl").exists())

    def test_auto_save_can_be_disabled_and_explicit_export_still_works(self):
        config = self.path / "settings.toml"
        config.write_text("[tools]\nauto_save = true\n")
        with patch.dict(os.environ, {"SAC_TOOLS_CONFIG": str(config), "SAC_WORKSPACE": str(self.path),
                                     "SAC_AUTO_SAVE": "0"}, clear=True):
            sdk = SearchTools.from_env()
        sdk.reader_url = None
        sdk.transport = FakeTransport(Response(b"full text", "https://example.com", "text/plain"))
        result = sdk.fetch("https://example.com", save=True, save_path="notes/article.txt")
        self.assertIsNone(result["saved_path"])
        self.assertIsNone(result["index_path"])
        self.assertFalse((self.path / "sources").exists())
        self.assertEqual(Path(result["text_path"]).read_text(), "full text")

    def test_index_survives_parallel_python_processes(self):
        code = '''
import json, sys
from sac_harness.tools import SearchTools, Response
class Transport:
    def request(self, *args, **kwargs):
        return Response(b'{"organic": []}', 'https://example.com', 'application/json')
result = SearchTools(sys.argv[1], api_key='offline', transport=Transport()).search(sys.argv[2])
assert result['status'] == 'ok', result
print(result['saved_path'])
'''
        processes = [subprocess.Popen([sys.executable, "-c", code, str(self.path), str(i)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for i in range(6)]
        outputs = []
        try:
            for process in processes:
                stdout, stderr = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, stderr)
                outputs.append(stdout.strip())
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        entries = self.index()
        self.assertEqual(len(entries), 6)
        self.assertEqual({e["path"] for e in entries}, set(outputs))
        for entry in entries:
            self.assertEqual(json.loads(Path(entry["path"]).read_text())["tool"], "search")
