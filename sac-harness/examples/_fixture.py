"""Local HTTP fixtures. Never accesses a real search service."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time


@contextmanager
def fixture_server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, body, content_type="text/html; charset=utf-8", **headers):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append({"method": "POST", "body": data, "api_key": self.headers.get("X-API-KEY")})
            if self.path == "/scrape":
                self.respond(200, json.dumps({"success": True, "data": {"markdown": "Recovered complete evidence " * 100, "metadata": {"title": "Recovered"}}}).encode(), "application/json")
                return
            if self.path == "/search-redirect":
                self.respond(302, b"", Location="/page")
                return
            body = {"organic": [{"title": "SaC fixture", "link": base + "/page", "snippet": "A local test page."}]}
            self.respond(200, json.dumps(body).encode(), "application/json")

        def do_GET(self):
            requests.append({"method": "GET", "path": self.path})
            if self.path.startswith("/blocked/"):
                self.respond(200, json.dumps({"data": {"content": "403 Forbidden", "content_quality": "blocked"}}).encode(), "application/json")
            elif self.path.startswith("/http"):
                self.respond(200, json.dumps({"data": {"content": "Search as Code\n文件保存跨轮状态。", "url": base + "/page"}, "resolved_via": "enhanced_reader"}).encode(), "application/json")
            elif self.path == "/redirect":
                self.respond(302, b"", Location="/page")
            elif self.path == "/rate-limit":
                self.respond(429, b"too many requests")
            elif self.path == "/large":
                self.respond(200, b"x" * 10000, "text/plain")
            elif self.path == "/slow":
                time.sleep(0.15)
                self.respond(200, b"slow", "text/plain")
            else:
                self.respond(200, "<h1>Search as Code</h1><script>ignore_this()</script><p>文件保存跨轮状态。</p>".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield base, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
