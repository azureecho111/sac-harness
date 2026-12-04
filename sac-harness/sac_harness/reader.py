"""URL reading without task-specific summarization.

Inspired by deepsearch's read_url routing and quality/fallback boundaries.
Binary decoding dependencies are optional; webpage reading uses the stdlib.
"""
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


def unusable_reason(content, quality=""):
    if not content.strip():
        return "empty content"
    if str(quality).lower() in {"empty", "anti_bot", "blocked"}:
        return "Reader marked content as " + str(quality)
    normalized = re.sub(r"\s+", " ", content).strip().casefold()
    if len(normalized) <= 4096 and (
        normalized.startswith("forbidden") or re.search(
            r"\b(?:403\s+forbidden|401\s+unauthorized|access\s+denied|re?captcha|captcha|checking\s+your\s+browser|verify\s+you\s+are\s+not\s+a\s+bot)\b", normalized)
    ):
        return "blocked/interstitial page"
    return None


class URLReader:
    def __init__(self, sdk, request_id, *, allow_timeout_fallback):
        self.sdk = sdk
        self.request_id = request_id
        self.allow_timeout_fallback = allow_timeout_fallback

    def request(self, method, url, *, resource=False, **kwargs):
        return self.sdk.transport.request(method, url, timeout_s=self.sdk.timeout_s,
                                          max_bytes=self.sdk.max_resource_bytes if resource else self.sdk.max_response_bytes, **kwargs)

    def reader(self, url):
        from .tools import ToolError, validate_url
        headers = {"Accept": "application/json"}
        if self.sdk.reader_api_key:
            headers["Authorization"] = "Bearer " + self.sdk.reader_api_key
        response = self.sdk.transport.request(
            "GET", self.sdk.reader_url + "/" + url, headers=headers,
            timeout_s=self.sdk.reader_timeout_s, max_bytes=self.sdk.max_response_bytes,
            redirects=False)
        payload = json.loads(response.body)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise ToolError("invalid_response", "Reader response must contain data.content")
        reason = unusable_reason(data["content"], data.get("content_quality") or payload.get("content_quality"))
        if reason:
            raise ToolError("unusable_content", reason)
        final_url = data.get("url") or url
        validate_url(final_url)
        return dict(kind="text", final_url=final_url, title=str(data.get("title") or ""),
                    content=data["content"], content_type="text/markdown", local_path=None,
                    resolved_via=payload.get("resolved_via") or data.get("resolved_via") or "reader")

    def firecrawl(self, url, trigger):
        from .tools import ToolError, validate_url
        if not self.sdk.firecrawl_url:
            raise trigger
        headers = {"Content-Type": "application/json"}
        if self.sdk.firecrawl_api_key:
            headers["Authorization"] = "Bearer " + self.sdk.firecrawl_api_key
        try:
            response = self.request("POST", self.sdk.firecrawl_url, headers=headers, redirects=False,
                                    body=json.dumps({"url": url, "formats": ["markdown"],
                                                     "onlyMainContent": True}).encode())
            payload = json.loads(response.body)
            if not isinstance(payload, dict) or payload.get("success") is False:
                raise ToolError("invalid_response", "Firecrawl reported failure")
            data = payload.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("markdown"), str):
                raise ToolError("invalid_response", "Firecrawl response must contain data.markdown")
            reason = unusable_reason(data["markdown"])
            if reason:
                raise ToolError("unusable_content", reason)
            metadata = data.get("metadata") or {}
            if not isinstance(metadata, dict):
                raise ToolError("invalid_response", "Firecrawl metadata must be an object")
            final_url = metadata.get("sourceURL") or metadata.get("url") or url
            validate_url(final_url)
            return dict(kind="text", final_url=final_url, title=str(metadata.get("title") or ""),
                        content=data["markdown"], content_type="text/markdown", local_path=None,
                        resolved_via="firecrawl_fallback", fallback_reason=str(trigger))
        except (ToolError, ValueError, TypeError, OSError) as exc:
            code = getattr(exc, "code", "invalid_response")
            raise ToolError(code, f"Primary read failed ({trigger}); Firecrawl fallback failed ({exc})") from exc

    def text(self, url):
        from .tools import ToolError, _HTMLText
        try:
            if self.sdk.reader_url:
                return self.reader(url)
            response = self.request("GET", url, headers={"User-Agent": "SaC-Harness/0.1"})
            if response.content_type.startswith("image/") or response.content_type == "application/pdf":
                return self.binary(url, response)
            if not response.content_type.startswith("text/") and response.content_type not in {"application/xhtml+xml", "application/json"}:
                raise ToolError("unsupported_content_type", "Unsupported content type: " + response.content_type)
            content = response.body.decode(response.charset, errors="replace")
            title = ""
            if response.content_type in {"text/html", "application/xhtml+xml"}:
                parser = _HTMLText()
                parser.feed(content)
                content = parser.text()
                title = " ".join("".join(parser.title_parts).split())
            reason = unusable_reason(content)
            if reason:
                raise ToolError("unusable_content", reason)
            return dict(kind="text", final_url=response.url, title=title, content=content,
                        content_type=response.content_type, local_path=None, resolved_via="direct")
        except (ToolError, ValueError, TypeError, OSError) as exc:
            if (isinstance(exc, TimeoutError) or getattr(exc, "code", None) == "timeout") and not self.allow_timeout_fallback:
                raise
            return self.firecrawl(url, exc)

    def binary(self, url, response=None):
        from .tools import ToolError
        response = response or self.request("GET", url, resource=True, headers={"User-Agent": "SaC-Harness/0.1"})
        is_pdf = response.body.startswith(b"%PDF-")
        if not is_pdf and (response.content_type == "application/pdf" or Path(urlsplit(url).path).suffix.lower() == ".pdf"):
            raise ToolError("invalid_pdf", "Downloaded PDF has no PDF header")
        if is_pdf:
            try:
                from pypdf import PdfReader
            except ImportError as exc:
                raise ToolError("missing_dependency", "PDF extraction requires pip install 'sac-harness[media]'") from exc
            try:
                pdf = PdfReader(BytesIO(response.body))
                content = "\n\n".join(page.extract_text() or "" for page in pdf.pages)
                title = str((pdf.metadata or {}).get("/Title") or "")
            except Exception as exc:
                raise ToolError("invalid_pdf", "Unable to extract PDF text") from exc
            if not content.strip():
                raise ToolError("unusable_content", "PDF text extraction is empty (OCR is not enabled)")
            suffix, content_type, kind = ".pdf", "application/pdf", "text"
        else:
            try:
                from PIL import Image
            except ImportError as exc:
                raise ToolError("missing_dependency", "Image decoding requires pip install 'sac-harness[media]'") from exc
            try:
                with Image.open(BytesIO(response.body)) as image:
                    image.verify()
                    fmt = image.format
                content_type = Image.MIME.get(fmt, "application/octet-stream")
                suffix = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp", "TIFF": ".tiff", "BMP": ".bmp"}.get(fmt, ".img")
            except Exception as exc:
                raise ToolError("invalid_image", "Downloaded resource is not a supported raster image") from exc
            content, title, kind = None, "", "image"
        target = self.sdk.workspace / "sources" / "files" / (self.request_id + suffix)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.body)
        return dict(kind=kind, final_url=response.url, title=title, content=content,
                    content_type=content_type, local_path=str(target), resolved_via="direct")

    def read(self, url):
        from .tools import ToolError
        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix == ".pdf":
            try:
                return self.binary(url)
            except (ToolError, OSError, ValueError) as exc:
                if self.sdk.reader_url:
                    result = self.text(url)
                    result.update(resolved_via="reader_fallback" if result["resolved_via"] != "firecrawl_fallback" else result["resolved_via"],
                                  fallback_reason=str(exc))
                    return result
                return self.firecrawl(url, exc)
        if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".ico", ".avif"}:
            return self.binary(url)
        return self.text(url)
