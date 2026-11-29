import json
from pathlib import Path
import tempfile
import time
import unittest

from sac_harness.agent import Agent, AgentConfig, execute_tool
from sac_harness.environment import LocalEnvironment


def action(command="printf evidence", arguments=None):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": "call_1", "type": "function", "function": {
            "name": "shell", "arguments": arguments or json.dumps({"command": command})}}]}


class ScriptedModel:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.requests = []

    def query(self, messages, **kwargs):
        self.requests.append(messages)
        return next(self.messages)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.env = LocalEnvironment(self.path / "work", allow_host_execution=True)

    def run_agent(self, model, **config):
        return Agent(model, self.env, config=AgentConfig(**config)).run("question", trace_dir=self.path / "traces")

    def test_loop_logs_actual_observations_and_returns_answer(self):
        model = ScriptedModel([action(), {"role": "assistant", "content": "Answer with URL"}])
        result = self.run_agent(model)
        self.assertEqual(result["termination_reason"], "completed")
        self.assertEqual(result["answer"], "Answer with URL")
        self.assertEqual(json.loads(model.requests[1][-1]["content"])["output"], "evidence")
        events = [json.loads(line) for line in Path(result["trace_path"]).read_text().splitlines()]
        self.assertEqual(events[0]["tools"][0]["function"]["name"], "shell")
        self.assertEqual(events[-1]["event"], "result")

    def test_bad_arguments_are_returned_to_model(self):
        model = ScriptedModel([action(arguments="{bad"), {"role": "assistant", "content": "Recovered"}])
        self.assertEqual(self.run_agent(model)["termination_reason"], "completed")
        self.assertEqual(json.loads(model.requests[1][-1]["content"])["error"]["code"], "invalid_arguments")

    def test_step_and_action_limits(self):
        self.assertEqual(self.run_agent(ScriptedModel([action()] * 3), max_steps=2)["termination_reason"], "step_limit")
        result = self.run_agent(ScriptedModel([action()] * 3), max_actions=1)
        self.assertEqual(result["termination_reason"], "action_limit")
        self.assertEqual(result["actions"], 1)

    def test_model_failure_keeps_trace(self):
        result = self.run_agent(ScriptedModel([]))
        self.assertEqual(result["termination_reason"], "model_error")
        self.assertIn('"event": "model_error"', Path(result["trace_path"]).read_text())

    def test_timeout_capped_and_unknown_tool_rejected(self):
        result = execute_tool(self.env, "shell", {"command": "sleep 1", "timeout_s": 100}, timeout_s=0.02)
        self.assertTrue(result["timed_out"])
        self.assertEqual(execute_tool(self.env, "other", {})["error"]["code"], "unknown_tool")

    def test_reusing_agent_starts_new_history_and_trace(self):
        model = ScriptedModel([{"role": "assistant", "content": "first"}, {"role": "assistant", "content": "second"}])
        agent = Agent(model, self.env)
        first = agent.run("one", trace_dir=self.path)
        second = agent.run("two", trace_dir=self.path)
        self.assertNotEqual(first["trace_path"], second["trace_path"])
        self.assertEqual(len(model.requests[1]), 2)

    def test_invalid_responses_and_limits_do_not_crash_loop(self):
        for message in [{"role": "assistant", "tool_calls": "bad"},
                        {"role": "assistant", "content": ["not text"]},
                        {"role": "user", "content": "wrong role"},
                        {"role": "assistant", "tool_calls": [{"function": {}}]}]:
            with self.subTest(message=message):
                self.assertEqual(self.run_agent(ScriptedModel([message]))["termination_reason"], "invalid_model_response")
        with self.assertRaises(ValueError):
            AgentConfig(max_steps=1.5)

    def test_expired_deadline_does_not_execute_late_model_action(self):
        class SlowModel:
            def query(self, *args, **kwargs):
                time.sleep(0.02)
                return action("touch should_not_exist")
        result = self.run_agent(SlowModel(), wall_timeout_s=0.005)
        self.assertEqual(result["termination_reason"], "time_limit")
        self.assertEqual(result["actions"], 0)
        self.assertFalse((self.env.workspace / "should_not_exist").exists())
