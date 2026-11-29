"""Search/fetch SDK callable from generated Python, with cross-process accounting."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import socket
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def validate_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ToolError("invalid_url", "Only HTTP(S) URLs without embedded credentials are supported")


class _Redirects(HTTPRedirectHandler):
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.enabled:
            raise ToolError("redirect_rejected", "API redirects are disabled to protect credentials")
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass
class Response:
    body: bytes
    url: str
    content_type: str
    charset: str = "utf-8"


class HTTPTransport:
    def request(self, method: str, url: str, *, headers: dict | None = None,
                body: bytes | None = None, timeout_s: float = 20,
                max_bytes: int = 2_000_000, redirects: bool = True) -> Response:
        validate_url(url)
        request = Request(url, data=body, method=method, headers=headers or {})
        try:
            with build_opener(_Redirects(redirects)).open(request, timeout=timeout_s) as response:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ToolError("response_too_large", f"Response exceeds {max_bytes} bytes")
                return Response(data, response.url, response.headers.get_content_type(),
                                response.headers.get_content_charset() or "utf-8")
        except HTTPError as exc:
            code = {401: "authentication", 403: "forbidden", 429: "rate_limit"}.get(exc.code, "http_error")
            exc.close()
            raise ToolError(code, f"HTTP {exc.code}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise ToolError("timeout", "Network operation timed out") from exc
        except URLError as exc:
            code = "timeout" if isinstance(exc.reason, (TimeoutError, socket.timeout)) else "network_error"
            raise ToolError(code, "Network request failed") from exc


class ToolStore:
    """SQLite transactions enforce per-rollout limits across threads/processes.

    Local SDK logs are not tamper-proof. An RL platform must enforce authoritative
    accounting outside the agent's writable environment when that is required.
    """

    def __init__(self, path: Path, *, max_search: int, max_fetch: int):
        if max_search < 0 or max_fetch < 0:
            raise ValueError("Tool limits must be nonnegative")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS limits (tool TEXT PRIMARY KEY, cap INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, tool TEXT, started REAL, input TEXT, result TEXT)")
            for tool, cap in [("search", max_search), ("fetch", max_fetch)]:
                db.execute("INSERT OR IGNORE INTO limits VALUES (?, ?)", (tool, cap))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def reserve(self, tool: str, inputs: dict) -> str:
        request_id = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT count(*) FROM calls WHERE tool = ?", (tool,)).fetchone()[0]
            cap = db.execute("SELECT cap FROM limits WHERE tool = ?", (tool,)).fetchone()[0]
            if count >= cap:
                raise ToolError("budget_exceeded", f"{tool} limit ({cap}) reached")
            db.execute("INSERT INTO calls VALUES (?, ?, ?, ?, NULL)",
                       (request_id, tool, time.time(), json.dumps(inputs)))
        return request_id

    def finish(self, request_id: str, result: dict):
        with self.connect() as db:
            db.execute("UPDATE calls SET result = ? WHERE id = ?", (json.dumps(result), request_id))

    def events(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT id, tool, started, input, result FROM calls ORDER BY started, id").fetchall()
        return [{"request_id": r[0], "tool": r[1], "started": r[2], "input": json.loads(r[3]),
                 "result": json.loads(r[4]) if r[4] else None} for r in rows]


class _HTMLText(HTMLParser):
    SKIP = {"script", "style", "noscript", "template"}
    BREAK = {"p", "div", "br", "li", "h1", "h2", "h3", "section", "article", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.hidden.append(tag)
        elif tag in self.BREAK and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif tag in self.BREAK and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def text(self):
        return "\n".join(line for raw in "".join(self.parts).splitlines() if (line := " ".join(raw.split())))


def source_id(url: str) -> str:
    return "src_" + sha256(url.encode()).hexdigest()[:16]


class SearchTools:
    def __init__(self, workspace: str | Path, *, api_key: str = "",
                 search_endpoint: str = "https://google.serper.dev/search",
                 reader_url: str | None = "http://127.0.0.1:18004",
                 reader_timeout_s: float = 330,
                 max_search: int = 20, max_fetch: int = 30, timeout_s: float = 20,
                 max_response_bytes: int = 2_000_000, preview_chars: int = 1500,
                 transport=None):
        if timeout_s <= 0 or max_response_bytes < 1 or preview_chars < 0:
            raise ValueError("Invalid timeout or response limits")
        self.workspace = Path(workspace).resolve()
        self.artifacts = self.workspace / ".sac" / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.store = ToolStore(self.workspace / ".sac" / "tools.sqlite3", max_search=max_search, max_fetch=max_fetch)
        self.api_key = api_key
        self.search_endpoint = search_endpoint
        self.reader_url = reader_url.rstrip("/") if reader_url else None
        if reader_timeout_s <= 0:
            raise ValueError("reader_timeout_s must be positive")
        self.reader_timeout_s = reader_timeout_s
        self.timeout_s = timeout_s
        self.max_response_bytes = max_response_bytes
        self.preview_chars = preview_chars
        self.transport = transport or HTTPTransport()

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("SAC_WORKSPACE", os.getcwd()),
                   api_key=os.environ.get("SERPER_API_KEY", ""),
                   search_endpoint=os.environ.get("SERPER_SEARCH_URL", os.environ.get("SAC_SEARCH_ENDPOINT", "https://google.serper.dev/search")),
                   reader_url=os.environ.get("ENHANCED_READER_URL", os.environ.get("JINA_READER_URL", "http://127.0.0.1:18004")),
                   max_search=int(os.environ.get("SAC_MAX_SEARCH", "20")),
                   max_fetch=int(os.environ.get("SAC_MAX_FETCH", "30")))

    def _call(self, tool: str, inputs: dict, operation):
        request_id = None
        try:
            request_id = self.store.reserve(tool, inputs)
            payload = operation(request_id)
            result = {"status": "ok", "request_id": request_id, **payload, "error": None}
        except ToolError as exc:
            result = {"status": "error", "request_id": request_id,
                      "error": {"code": exc.code, "message": str(exc)}}
        except (ValueError, TypeError, KeyError, UnicodeError, LookupError):
            result = {"status": "error", "request_id": request_id,
                      "error": {"code": "invalid_response", "message": "Response has an invalid format or encoding"}}
        except OSError:
            result = {"status": "error", "request_id": request_id,
                      "error": {"code": "io_error", "message": "Network or artifact I/O failed"}}
        if request_id:
            self.store.finish(request_id, result)
        return result

    def search(self, query: str, top_k: int = 5) -> dict:
        def operation(request_id):
            if not isinstance(query, str) or not query.strip() or type(top_k) is not int or not 1 <= top_k <= 10:
                raise ToolError("invalid_argument", "query must be nonempty and top_k an integer from 1 to 10")
            if not self.api_key:
                raise ToolError("missing_api_key", "Set SERPER_API_KEY before using search")
            response = self.transport.request(
                "POST", self.search_endpoint,
                headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
                body=json.dumps({"q": query, "num": top_k}).encode(),
                timeout_s=self.timeout_s, max_bytes=self.max_response_bytes, redirects=False,
            )
            data = json.loads(response.body)
            if not isinstance(data, dict) or not isinstance(data.get("organic"), list):
                raise ToolError("invalid_response", "Search response must contain an organic results list")
            results = []
            for item in data["organic"][:top_k]:
                if not isinstance(item, dict) or not isinstance(item.get("link"), str):
                    raise ToolError("invalid_response", "Search result is missing a URL")
                validate_url(item["link"])
                results.append({"source_id": source_id(item["link"]), "url": item["link"],
                                "title": item.get("title", ""), "snippet": item.get("snippet", "")})
            raw_path = self.artifacts / f"{request_id}.json"
            raw_path.write_bytes(response.body)
            return {"results": results, "raw_path": str(raw_path)}
        return self._call("search", {"query": query, "top_k": top_k}, operation)

    def fetch(self, url: str) -> dict:
        def operation(request_id):
            validate_url(url)
            if self.reader_url:
                response = self.transport.request(
                    "GET", self.reader_url + "/" + url,
                    headers={"Accept": "application/json"},
                    timeout_s=self.reader_timeout_s, max_bytes=self.max_response_bytes,
                )
                payload = json.loads(response.body)
                data = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(data, dict) or not isinstance(data.get("content"), str):
                    raise ToolError("invalid_response", "Reader response must contain data.content")
                text = data["content"]
                final_url = data.get("url") or url
                validate_url(final_url)
                raw_path = self.artifacts / f"{request_id}.json"
                text_path = self.artifacts / f"{request_id}.txt"
                raw_path.write_bytes(response.body)
                text_path.write_text(text, encoding="utf-8")
                return {"source_id": source_id(final_url), "url": url, "final_url": final_url,
                        "content_type": "text/markdown", "text_path": str(text_path),
                        "raw_path": str(raw_path), "preview": text[:self.preview_chars],
                        "preview_truncated": len(text) > self.preview_chars, "text_chars": len(text),
                        "resolved_via": payload.get("resolved_via", data.get("resolved_via"))}
            response = self.transport.request("GET", url, headers={"User-Agent": "SaC-Harness/0.1"},
                                              timeout_s=self.timeout_s, max_bytes=self.max_response_bytes)
            if response.content_type not in {"text/html", "application/xhtml+xml", "application/json"} and not response.content_type.startswith("text/"):
                raise ToolError("unsupported_content_type", f"Unsupported content type: {response.content_type}")
            text = response.body.decode(response.charset, errors="replace")
            if response.content_type in {"text/html", "application/xhtml+xml"}:
                parser = _HTMLText()
                parser.feed(text)
                text = parser.text()
            raw_path = self.artifacts / f"{request_id}.raw"
            text_path = self.artifacts / f"{request_id}.txt"
            raw_path.write_bytes(response.body)
            text_path.write_text(text, encoding="utf-8")
            return {"source_id": source_id(response.url), "url": url, "final_url": response.url,
                    "content_type": response.content_type, "text_path": str(text_path),
                    "raw_path": str(raw_path), "preview": text[:self.preview_chars],
                    "preview_truncated": len(text) > self.preview_chars, "text_chars": len(text)}
        return self._call("fetch", {"url": url}, operation)


@lru_cache(maxsize=1)
def _default_tools():
    return SearchTools.from_env()


def search(query: str, top_k: int = 5) -> dict:
    return _default_tools().search(query, top_k)


def fetch(url: str) -> dict:
    return _default_tools().fetch(url)
