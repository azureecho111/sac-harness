"""Task-local source snapshots and a human/model-readable JSONL index."""

import json
import os
from pathlib import Path
import tempfile
import time


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".archive-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class SourceArchive:
    def __init__(self, workspace: Path, store):
        self.directory = workspace / "sources"
        self.index_path = self.directory / "index.jsonl"
        self.store = store

    def save(self, tool: str, inputs: dict, result: dict) -> None:
        """Add an immutable snapshot; serialize index updates across processes."""
        kind = "page" if tool == "fetch" else "search"
        path = self.directory / f"{kind}_{result['request_id']}.json"
        result["saved_path"] = str(path)
        result["index_path"] = str(self.index_path)
        saved_at = time.time()
        snapshot = {"tool": tool, "inputs": inputs, "saved_at": saved_at, "result": result}
        _atomic_text(path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
        entry = {"path": str(path), "kind": kind, "tool": tool,
                 "request_id": result["request_id"], "saved_at": saved_at}
        if kind == "page":
            entry.update(url=result["url"], final_url=result["final_url"],
                         title=result["title"], text_chars=result["text_chars"],
                         source_id=result["source_id"])
            entry.update(resource_kind=result.get("kind", "text"),
                         content_type=result.get("content_type"), local_path=result.get("local_path"))
        else:
            entry.update(query=inputs.get("query"), image_url=inputs.get("image_url"),
                         effective_query=inputs.get("effective_query"),
                         result_count=len(result["results"]))
        # SQLite is the canonical index. Rebuilding under its write lock avoids
        # interleaved/lost JSONL writes, including when separate Python actions
        # share a workspace. The next save reconstructs any interrupted export.
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO sources VALUES (?, ?)",
                       (result["request_id"], json.dumps(entry, ensure_ascii=False)))
            records = db.execute("SELECT entry FROM sources ORDER BY rowid").fetchall()
            _atomic_text(self.index_path, "".join(row[0] + "\n" for row in records))
