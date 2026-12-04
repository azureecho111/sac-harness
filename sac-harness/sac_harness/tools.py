"""Search/fetch SDK callable from generated Python, with cross-process accounting."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from hashlib import sha256
from html.parser import HTMLParser
import json
import math
import os
import re
from pathlib import Path
import socket
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .config import load_tool_network_config
from .archive import SourceArchive
from .observations import view_image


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

    def __init__(self, path: Path, *, max_search: int, max_fetch: int,
                 max_search_image: int = 20, max_reverse_image: int = 20):
        limits = {"search": max_search, "fetch": max_fetch,
                  "search_image": max_search_image, "reverse_image": max_reverse_image}
        if any(cap < 0 for cap in limits.values()):
            raise ValueError("Tool limits must be nonnegative")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS limits (tool TEXT PRIMARY KEY, cap INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, tool TEXT, started REAL, input TEXT, result TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, entry TEXT NOT NULL)")
            for tool, cap in limits.items():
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
        self.title_parts: list[str] = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag in self.SKIP:
            self.hidden.append(tag)
        elif tag in self.BREAK and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif tag in self.BREAK and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            if self.in_title:
                self.title_parts.append(data)

    def text(self):
        return "\n".join(line for raw in "".join(self.parts).splitlines() if (line := " ".join(raw.split())))


def source_id(url: str) -> str:
    return "src_" + sha256(url.encode()).hexdigest()[:16]


def sanitize_query(query: str) -> str:
    """Match deepsearch's rule-based punctuation cleanup; no LLM rewriting."""
    normalized = query.strip()
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff]", " ", normalized)
    return re.sub(r"\s+", " ", cleaned).strip() or normalized


def _url_key(url: str) -> str:
    """Conservative deduplication: preserve path/query, drop fragment/default port."""
    validate_url(url)
    parsed = urlsplit(url)
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and (parsed.scheme, port) not in {("http", 80), ("https", 443)}:
        host += f":{port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", parsed.query, ""))


class SearchTools:
    def __init__(self, workspace: str | Path, *, api_key: str = "",
                 search_endpoint: str = "https://google.serper.dev/search",
                 images_endpoint: str = "https://google.serper.dev/images",
                 lens_endpoint: str = "https://google.serper.dev/lens",
                 reader_url: str | None = "http://127.0.0.1:18004",
                 reader_timeout_s: float | None = None,
                 reader_api_key: str = "", firecrawl_url: str | None = None,
                 firecrawl_api_key: str = "", max_resource_bytes: int = 20_000_000,
                 max_search: int = 20, max_fetch: int = 30, timeout_s: float = 20,
                 max_retries: int = 2,
                 sanitize_search_query: bool = False, search_fetch_multiplier: int = 2,
                 blocked_domains: tuple[str, ...] = (),
                 auto_save: bool = True,
                 max_concurrency: int = 5, max_batch_size: int = 32,
                 max_search_image: int = 20, max_reverse_image: int = 20,
                 max_response_bytes: int = 2_000_000,
                 transport=None):
        if type(timeout_s) not in {int, float} or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive and finite")
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a nonnegative integer")
        if type(sanitize_search_query) is not bool:
            raise ValueError("sanitize_search_query must be a boolean")
        if type(auto_save) is not bool:
            raise ValueError("auto_save must be a boolean")
        for name, value in (("max_concurrency", max_concurrency), ("max_batch_size", max_batch_size)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if type(search_fetch_multiplier) is not int or search_fetch_multiplier < 1:
            raise ValueError("search_fetch_multiplier must be a positive integer")
        if not isinstance(blocked_domains, (tuple, list)) or any(not isinstance(d, str) for d in blocked_domains):
            raise ValueError("blocked_domains must be a sequence of domain strings")
        reader_timeout_s = timeout_s if reader_timeout_s is None else reader_timeout_s
        if type(reader_timeout_s) not in {int, float} or not math.isfinite(reader_timeout_s) or reader_timeout_s <= 0:
            raise ValueError("reader_timeout_s must be positive and finite")
        if max_response_bytes < 1:
            raise ValueError("Invalid timeout or response limits")
        self.workspace = Path(workspace).resolve()
        self.artifacts = self.workspace / ".sac" / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.store = ToolStore(self.workspace / ".sac" / "tools.sqlite3", max_search=max_search,
                               max_fetch=max_fetch, max_search_image=max_search_image,
                               max_reverse_image=max_reverse_image)
        self.api_key = api_key
        self.search_endpoint = search_endpoint
        self.images_endpoint = images_endpoint
        self.lens_endpoint = lens_endpoint
        self.reader_url = reader_url.rstrip("/") if reader_url else None
        self.reader_timeout_s = reader_timeout_s
        self.reader_api_key = reader_api_key
        self.firecrawl_url = firecrawl_url.rstrip("/") if firecrawl_url else None
        self.firecrawl_api_key = firecrawl_api_key
        if type(max_resource_bytes) is not int or max_resource_bytes < 1:
            raise ValueError("max_resource_bytes must be a positive integer")
        self.max_resource_bytes = max_resource_bytes
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.sanitize_search_query = sanitize_search_query
        self.search_fetch_multiplier = search_fetch_multiplier
        self.blocked_domains = tuple(d.strip().lower().strip(".") for d in blocked_domains if d.strip().strip("."))
        self.max_response_bytes = max_response_bytes
        self.transport = transport or HTTPTransport()
        self.auto_save = auto_save
        self.archive = SourceArchive(self.workspace, self.store)
        self.max_concurrency = max_concurrency
        self.max_batch_size = max_batch_size

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("SAC_WORKSPACE", os.getcwd()),
                   api_key=os.environ.get("SERPER_API_KEY", ""),
                   search_endpoint=os.environ.get("SERPER_SEARCH_URL", os.environ.get("SAC_SEARCH_ENDPOINT", "https://google.serper.dev/search")),
                   images_endpoint=os.environ.get("SERPER_IMAGES_URL", "https://google.serper.dev/images"),
                   lens_endpoint=os.environ.get("SERPER_LENS_URL", "https://google.serper.dev/lens"),
                   reader_url=os.environ.get("ENHANCED_READER_URL", os.environ.get("JINA_READER_URL", "http://127.0.0.1:18004")),
                   reader_api_key=os.environ.get("JINA_API_KEY", ""),
                   firecrawl_url=os.environ.get("FIRECRAWL_SCRAPE_URL") or ("https://api.firecrawl.dev/v1/scrape" if os.environ.get("FIRECRAWL_API_KEY") else None),
                   firecrawl_api_key=os.environ.get("FIRECRAWL_API_KEY", ""),
                   max_search=int(os.environ.get("SAC_MAX_SEARCH", "20")),
                   max_fetch=int(os.environ.get("SAC_MAX_FETCH", "30")),
                   max_search_image=int(os.environ.get("SAC_MAX_SEARCH_IMAGE", "20")),
                   max_reverse_image=int(os.environ.get("SAC_MAX_REVERSE_IMAGE", "20")),
                   **load_tool_network_config())

    def _call(self, tool: str, inputs: dict, operation):
        # Every retry reserves and records a separate attempt. A timeout never
        # refunds budget; retries stop early when the shared budget is exhausted.
        for attempt in range(1, self.max_retries + 2):
            request_id = None
            try:
                request_id = self.store.reserve(tool, inputs)
                payload = operation(request_id)
                result = {"status": "ok", "request_id": request_id, **payload, "error": None}
                result.update(attempt=attempt, saved_path=None, index_path=None)
                if self.auto_save:
                    self.archive.save(tool, inputs, result)
            except ToolError as exc:
                result = {"status": "error", "request_id": request_id,
                          "error": {"code": exc.code, "message": str(exc)}}
            except TimeoutError:
                result = {"status": "error", "request_id": request_id,
                          "error": {"code": "timeout", "message": "Network operation timed out"}}
            except (ValueError, TypeError, KeyError, UnicodeError, LookupError):
                result = {"status": "error", "request_id": request_id,
                          "error": {"code": "invalid_response", "message": "Response has an invalid format or encoding"}}
            except OSError:
                result = {"status": "error", "request_id": request_id,
                          "error": {"code": "io_error", "message": "Network or artifact I/O failed"}}
            result["attempt"] = attempt
            if request_id:
                # Keep bodies in source snapshots, not duplicated in call logs.
                logged_result = {k: v for k, v in result.items() if k != "content"} if tool == "fetch" else result
                self.store.finish(request_id, logged_result)
            if result["status"] == "ok" or result["error"]["code"] != "timeout":
                return result
        return result

    def _allowed_result_urls(self, *urls: str) -> bool:
        """Filter malformed/unsupported links and configured domains locally."""
        for url in urls:
            if not url:
                continue
            if not isinstance(url, str):
                return False
            try:
                _url_key(url)
                host = urlsplit(url).hostname.lower()
            except (ToolError, ValueError):
                return False
            if any(host == domain or host.endswith("." + domain) for domain in self.blocked_domains):
                return False
        return True

    def search(self, query: str, top_k: int = 5) -> dict:
        effective_query = sanitize_query(query) if self.sanitize_search_query and isinstance(query, str) else query
        def operation(request_id):
            if not isinstance(query, str) or not query.strip() or type(top_k) is not int or not 1 <= top_k <= 10:
                raise ToolError("invalid_argument", "query must be nonempty and top_k an integer from 1 to 10")
            if not self.api_key:
                raise ToolError("missing_api_key", "Set SERPER_API_KEY before using search")
            fetch_limit = min(100, top_k * self.search_fetch_multiplier)
            response = self.transport.request(
                "POST", self.search_endpoint,
                headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
                body=json.dumps({"q": effective_query, "num": fetch_limit}).encode(),
                timeout_s=self.timeout_s, max_bytes=self.max_response_bytes, redirects=False,
            )
            data = json.loads(response.body)
            if not isinstance(data, dict) or not isinstance(data.get("organic"), list):
                raise ToolError("invalid_response", "Search response must contain an organic results list")
            results = []
            seen = set()
            for item in data["organic"][:fetch_limit]:
                if not isinstance(item, dict) or not item.get("link") or not self._allowed_result_urls(item["link"]):
                    continue
                key = _url_key(item["link"])
                if key in seen:
                    continue
                seen.add(key)
                results.append({"source_id": source_id(item["link"]), "url": item["link"],
                                "title": item.get("title", ""), "snippet": item.get("snippet", "")})
                if len(results) >= top_k:
                    break
            raw_path = self.artifacts / f"{request_id}.json"
            raw_path.write_bytes(response.body)
            return {"results": results, "raw_path": str(raw_path), "effective_query": effective_query,
                    "requested_results": fetch_limit}
        return self._call("search", {"query": query, "effective_query": effective_query, "top_k": top_k}, operation)

    def _image_search(self, tool: str, value: str, top_k: int) -> dict:
        """Thin Serper images/Lens adapter; returns URLs without downloading images."""
        is_reverse = tool == "reverse_image"
        input_name = "image_url" if is_reverse else "query"
        effective_value = sanitize_query(value) if not is_reverse and self.sanitize_search_query and isinstance(value, str) else value

        def operation(request_id):
            if not isinstance(value, str) or not value.strip() or type(top_k) is not int or not 1 <= top_k <= 10:
                raise ToolError("invalid_argument", f"{input_name} must be nonempty and top_k an integer from 1 to 10")
            if is_reverse:
                validate_url(value)
            if not self.api_key:
                raise ToolError("missing_api_key", "Set SERPER_API_KEY before using image search")
            fetch_limit = min(100, top_k * self.search_fetch_multiplier)
            response = self.transport.request(
                "POST", self.lens_endpoint if is_reverse else self.images_endpoint,
                headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
                body=json.dumps({"url": value, "num": fetch_limit} if is_reverse else
                                {"q": effective_value, "num": fetch_limit}).encode(),
                timeout_s=self.timeout_s, max_bytes=self.max_response_bytes, redirects=False,
            )
            data = json.loads(response.body)
            field = "organic" if is_reverse else "images"
            if not isinstance(data, dict) or not isinstance(data.get(field), list):
                raise ToolError("invalid_response", f"Image search response must contain a {field} list")
            results = []
            seen = set()
            for item in data[field][:fetch_limit]:
                if not isinstance(item, dict):
                    continue
                image_url = item.get("imageUrl") or ""
                thumbnail_url = item.get("thumbnailUrl") or ""
                page_url = item.get("link") or ""
                if not (image_url or page_url) or not self._allowed_result_urls(image_url, thumbnail_url, page_url):
                    continue
                # Different images on one page remain distinct candidates.
                key = _url_key(image_url or page_url)
                if key in seen:
                    continue
                seen.add(key)
                results.append({"source_id": source_id(page_url or image_url),
                                "title": item.get("title", ""), "source": item.get("source", ""),
                                "image_url": image_url, "thumbnail_url": thumbnail_url,
                                "source_page_url": page_url})
                if len(results) >= top_k:
                    break
            raw_path = self.artifacts / f"{request_id}.json"
            raw_path.write_bytes(response.body)
            payload = {"results": results, "raw_path": str(raw_path), "requested_results": fetch_limit}
            if not is_reverse:
                payload["effective_query"] = effective_value
            return payload

        inputs = {input_name: value, "top_k": top_k}
        if not is_reverse:
            inputs["effective_query"] = effective_value
        return self._call(tool, inputs, operation)

    def search_image(self, query: str, top_k: int = 5) -> dict:
        """Search images by text using Serper Images."""
        return self._image_search("search_image", query, top_k)

    def reverse_image(self, image_url: str, top_k: int = 5) -> dict:
        """Search by a public HTTP(S) image URL using Serper Lens."""
        return self._image_search("reverse_image", image_url, top_k)

    def _many(self, function, inputs: list[str], *, concurrency: int | None = None, **kwargs) -> list[dict]:
        """Run independent calls with bounded threads; preserve input order and errors."""
        if not isinstance(inputs, (list, tuple)) or any(not isinstance(item, str) for item in inputs):
            raise ValueError("Batch inputs must be a list or tuple of strings")
        items = list(inputs)
        if len(items) > self.max_batch_size:
            raise ValueError(f"Batch exceeds max_batch_size ({self.max_batch_size})")
        workers = self.max_concurrency if concurrency is None else concurrency
        if type(workers) is not int or not 1 <= workers <= self.max_concurrency:
            raise ValueError(f"concurrency must be an integer from 1 to {self.max_concurrency}")
        if "top_k" in kwargs and (type(kwargs["top_k"]) is not int or not 1 <= kwargs["top_k"] <= 10):
            raise ValueError("top_k must be an integer from 1 to 10")
        if not items:
            return []

        def one(item):
            return {"input": item, **function(item, **kwargs)}

        # All network work uses the existing single-call path: per-attempt
        # timeout/retries, cross-process budget and automatic source snapshots.
        # map returns input order, even when requests finish out of order.
        with ThreadPoolExecutor(max_workers=min(workers, len(items))) as executor:
            return list(executor.map(one, items))

    def search_many(self, queries: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
        return self._many(self.search, queries, top_k=top_k, concurrency=concurrency)

    def fetch_many(self, urls: list[str], *, concurrency: int | None = None) -> list[dict]:
        # Automatic snapshots have unique paths. No shared explicit export path
        # is accepted here, to avoid concurrent overwrites.
        return self._many(self.fetch, urls, concurrency=concurrency)

    def search_image_many(self, queries: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
        return self._many(self.search_image, queries, top_k=top_k, concurrency=concurrency)

    def reverse_image_many(self, urls: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
        return self._many(self.reverse_image, urls, top_k=top_k, concurrency=concurrency)

    def fetch(self, url: str, *, save: bool = False, save_path: str | Path | None = None) -> dict:
        """Read webpage/PDF text or download an image; archive successful results."""
        from .reader import URLReader
        attempt = 0
        def operation(request_id):
            nonlocal attempt
            attempt += 1
            if type(save) is not bool:
                raise ToolError("invalid_argument", "save must be a boolean")
            if save:
                if not isinstance(save_path, (str, Path)) or not str(save_path).strip():
                    raise ToolError("invalid_argument", "save=True requires a nonempty save_path")
            elif save_path is not None:
                raise ToolError("invalid_argument", "save_path requires save=True")
            validate_url(url)
            document = URLReader(self, request_id, allow_timeout_fallback=attempt > self.max_retries).read(url)
            text = document["content"]
            final_url = document["final_url"]
            if save and document["kind"] != "text":
                raise ToolError("invalid_argument", "save=True exports text only; images are already saved at local_path")
            text_path = None
            if save:
                target = Path(save_path)
                if not target.is_absolute():
                    target = self.workspace / target
                target = target.resolve()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
                text_path = str(target)
            return {"source_id": source_id(final_url), "url": url, **document,
                    "text_chars": len(text) if text is not None else 0,
                    "saved": save, "text_path": text_path}
        logged_path = str(save_path) if isinstance(save_path, Path) else save_path
        return self._call("fetch", {"url": url, "save": save, "save_path": logged_path}, operation)


@lru_cache(maxsize=1)
def _default_tools():
    return SearchTools.from_env()


def search(query: str, top_k: int = 5) -> dict:
    return _default_tools().search(query, top_k)


def fetch(url: str, *, save: bool = False, save_path: str | Path | None = None) -> dict:
    return _default_tools().fetch(url, save=save, save_path=save_path)


def search_image(query: str, top_k: int = 5) -> dict:
    return _default_tools().search_image(query, top_k)


def reverse_image(image_url: str, top_k: int = 5) -> dict:
    return _default_tools().reverse_image(image_url, top_k)


def search_many(queries: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
    return _default_tools().search_many(queries, top_k, concurrency=concurrency)


def fetch_many(urls: list[str], *, concurrency: int | None = None) -> list[dict]:
    return _default_tools().fetch_many(urls, concurrency=concurrency)


def search_image_many(queries: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
    return _default_tools().search_image_many(queries, top_k, concurrency=concurrency)


def reverse_image_many(urls: list[str], top_k: int = 5, *, concurrency: int | None = None) -> list[dict]:
    return _default_tools().reverse_image_many(urls, top_k, concurrency=concurrency)


# Keep existing functions callable while exposing an ergonomic batch namespace.
search.many = search_many
fetch.many = fetch_many
search_image.many = search_image_many
reverse_image.many = reverse_image_many
