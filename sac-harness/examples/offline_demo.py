"""Run with python3 -m examples.offline_demo. Uses fixed commands and a fake model."""

import json
from pathlib import Path
import shlex
import sys
from uuid import uuid4

from sac_harness.agent import Agent
from sac_harness.environment import LocalEnvironment
from sac_harness.tools import SearchTools
from ._fixture import fixture_server


PROGRAMS = [
    '''import json
from pathlib import Path
from sac_harness.tools import search
results = search.many(["Search as Code", "file state persistence"], concurrency=2)
assert all(r["status"] == "ok" for r in results), results
Path("searches.json").write_text(json.dumps(results))
print("Saved", len(results), "search responses")''',
    '''import json
from pathlib import Path
from sac_harness.tools import fetch
results = json.loads(Path("searches.json").read_text())
page = fetch(results[0]["results"][0]["url"])
assert page["status"] == "ok", page
print(json.dumps({"title": page["title"], "url": page["final_url"],
                  "saved_path": page["saved_path"], "evidence": page["content"][:500]}))''',
    '''import json
from pathlib import Path
entries = [json.loads(line) for line in Path("sources/index.jsonl").read_text(encoding="utf-8").splitlines()]
entry = next(e for e in reversed(entries) if e["tool"] == "fetch")
page = json.loads(Path(entry["path"]).read_text(encoding="utf-8"))["result"]
print(page["content"])
print("Source:", page["final_url"])''',
]


class DemoModel:
    """Scripted actions validate wiring; they do not measure model intelligence."""

    def __init__(self):
        self.step = 0

    def query(self, messages, *, tools, timeout_s):
        if self.step:
            observation = json.loads(messages[-1]["content"])
            if observation.get("returncode") != 0:
                raise RuntimeError(f"Demo command failed: {observation}")
        if self.step == len(PROGRAMS):
            return {"role": "assistant", "content": json.loads(messages[-1]["content"])["output"]}
        command = f"{shlex.quote(sys.executable)} - <<'PY'\n{PROGRAMS[self.step]}\nPY"
        self.step += 1
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call_{self.step}", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": command})}}]}


def run_demo(root: Path) -> dict:
    root = root.resolve()
    workspace = root / "workspace"
    with fixture_server() as (base, requests):
        env = LocalEnvironment(workspace, allow_host_execution=True, env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "SAC_WORKSPACE": str(workspace), "SERPER_API_KEY": "offline-placeholder",
            "SAC_SEARCH_ENDPOINT": base + "/search",
            "SERPER_SEARCH_URL": base + "/search", "ENHANCED_READER_URL": base,
            "SAC_AUTO_SAVE": "1",
        })
        result = Agent(DemoModel(), env).run("检索并说明文件如何保存跨轮状态，附来源。", trace_dir=root / "traces")
        events = SearchTools(workspace).store.events()
        (root / "tool_events.json").write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
        result["tool_calls"] = len(events)
        result["http_requests"] = len(requests)
    (root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    print(json.dumps(run_demo(Path("runs") / f"offline-{uuid4().hex[:8]}"), ensure_ascii=False, indent=2))
