import json
import unittest
from sac_harness.model import HTTPModel
from sac_harness.tools import Response
from test_tools import FakeTransport


class ModelTests(unittest.TestCase):
    def test_http_adapter_and_tool_contract(self):
        transport = FakeTransport(Response(json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode(), "http://localhost", "application/json"))
        model = HTTPModel(transport=transport)
        self.assertEqual(model.query([{"role": "user", "content": "hi"}], tools=[{"type": "function"}], timeout_s=30)["content"], "ok")
        payload = json.loads(transport.requests[0][1]["body"])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertFalse(payload["chat_template_kwargs"]["enable_thinking"])

    def test_truncated_completion_is_not_a_final_answer(self):
        transport = FakeTransport(Response(b'{"choices":[{"finish_reason":"length","message":{"role":"assistant","content":"partial"}}]}', "http://localhost", "application/json"))
        with self.assertRaises(ValueError):
            HTTPModel(transport=transport).query([], tools=[], timeout_s=1)
