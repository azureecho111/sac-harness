"""Verify a live model and its tool-call round trip without executing model code."""

import json
import os
from sac_harness.agent import TOOLS
from sac_harness.model import HTTPModel


def main():
    model = HTTPModel(base_url=os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8000/v1"),
                      model=os.getenv("MODEL_NAME", "sac-model"),
                      api_key=os.getenv("MODEL_API_KEY", ""))
    plain = model.query([{"role": "user", "content": "What is 17 + 25? Reply with only the integer."}], tools=[], timeout_s=120)
    assert "42" in plain.get("content", ""), plain
    messages = [{"role": "user", "content": "Call the shell tool with command printf SAC_TOOL_OK. You must call the tool first. After receiving the result, repeat the output exactly."}]
    action = model.query(messages, tools=TOOLS, timeout_s=120)
    calls = action.get("tool_calls", [])
    assert len(calls) == 1, action
    function = calls[0]["function"]
    assert function["name"] == "shell", action
    arguments = json.loads(function["arguments"])
    assert "SAC_TOOL_OK" in arguments["command"], action
    # Simulate observation: do not run arbitrary model output on the GPU host.
    messages += [action, {"role": "tool", "tool_call_id": calls[0]["id"],
                         "content": json.dumps({"output": "SAC_TOOL_OK", "returncode": 0})}]
    answer = model.query(messages, tools=TOOLS, timeout_s=120)
    assert "SAC_TOOL_OK" in answer.get("content", ""), answer
    print(json.dumps({"plain_inference": "passed", "tool_call_roundtrip": "passed",
                      "answer": answer["content"], "executed_model_code": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
