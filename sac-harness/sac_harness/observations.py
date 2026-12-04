"""Per-action image side channel; independent of bounded shell stdout."""
import base64
import io
import json
import os
from pathlib import Path
import tempfile

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5_000_000
MAX_INPUT_BYTES = 20_000_000


def view_image(path: str | Path) -> dict:
    """Attach a local image to the next model observation; no print is needed.

    Requires an active image observation channel and the optional media extra.
    PNG/JPEG/WebP are preserved; other Pillow formats use their first frame as PNG.
    """
    directory = os.environ.get("SAC_IMAGE_OBSERVATIONS")
    if not directory or not Path(directory).is_dir():
        raise RuntimeError("view_image requires an active harness image observation channel")
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("view_image requires pip install 'sac-harness[media]'") from exc
    source = Path(path).expanduser()
    if not source.is_absolute():
        source = Path(os.environ.get("SAC_WORKSPACE", os.getcwd())) / source
    source = source.resolve()
    with source.open("rb") as handle:
        payload = handle.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError("view_image input exceeds 20 MB; resize or crop it first")
    with Image.open(io.BytesIO(payload)) as image:
        width, height = image.size
        if width * height > 40_000_000:
            raise ValueError("view_image exceeds 40 million pixels; resize or crop it first")
        image.load()
        fmt = image.format
        if fmt not in {"PNG", "JPEG", "WEBP"}:
            output = io.BytesIO()
            image.convert("RGBA").save(output, format="PNG")
            payload, fmt = output.getvalue(), "PNG"
    if len(payload) > MAX_IMAGE_BYTES:
        raise ValueError("view_image attachment exceeds 5 MB; resize or crop it first")
    mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}[fmt]
    metadata = {"path": str(source), "mime_type": mime, "width": width, "height": height}
    record = {**metadata, "data_url": f"data:{mime};base64," + base64.b64encode(payload).decode("ascii")}
    # Reserve one of four slots atomically, including when Python threads call us.
    for slot in range(MAX_IMAGES):
        destination = Path(directory) / f"image-{slot}.json"
        try:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        return {"queued": True, **metadata}
    raise ValueError("At most four images may be viewed per shell action")


class ImageObservationChannel:
    """Use inside the execution environment, where image paths are accessible.

    Remote adapters must create/collect this channel inside their container and
    return its JSON-safe attachments, rather than read container paths on host.
    """
    def __init__(self, workspace):
        self.workspace = Path(workspace)

    def __enter__(self):
        directory = self.workspace / ".sac" / "observations"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="action-", dir=directory)
        self.env = {"SAC_IMAGE_OBSERVATIONS": self.temporary.name}
        return self

    def collect(self):
        images, errors = [], []
        for path in sorted(Path(self.temporary.name).glob("image-*.json"))[:MAX_IMAGES]:
            try:
                if path.stat().st_size > MAX_IMAGE_BYTES * 4 // 3 + 8192:
                    raise ValueError("Attachment exceeds size limit")
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict) or not isinstance(record.get("data_url"), str):
                    raise ValueError("Invalid image attachment record")
                mime = record["mime_type"]
                if mime not in {"image/png", "image/jpeg", "image/webp"}:
                    raise ValueError("Unsupported image MIME type")
                prefix = f"data:{mime};base64,"
                if not record["data_url"].startswith(prefix):
                    raise ValueError("Invalid image data URL")
                data = base64.b64decode(record["data_url"][len(prefix):], validate=True)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("Attachment exceeds size limit")
                images.append(record)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                errors.append({"code": "invalid_image_observation", "message": str(exc)})
        result = {}
        if images:
            result["images"] = images
        if errors:
            result["image_errors"] = errors
        return result

    def __exit__(self, *args):
        self.temporary.cleanup()


def split_observation(observation: dict, tool_call_id: str):
    """Return a text tool response and image blocks for a subsequent user message.

    Chat Completions tool messages carry text. Send image blocks as a user
    message AFTER all tool responses for the assistant's pending calls.
    """
    text = {key: value for key, value in observation.items() if key != "images"}
    blocks = []
    if observation.get("images"):
        text["images"] = []
        for image in observation["images"]:
            metadata = {key: value for key, value in image.items() if key != "data_url"}
            text["images"].append(metadata)
            blocks.extend([
                {"type": "text", "text": f"Image from shell tool call {tool_call_id}: " + json.dumps(metadata, ensure_ascii=False)},
                {"type": "image_url", "image_url": {"url": image["data_url"]}},
            ])
    return {"role": "tool", "tool_call_id": tool_call_id,
            "content": json.dumps(text, ensure_ascii=False)}, blocks
