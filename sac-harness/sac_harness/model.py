"""Adapter for an existing OpenAI-compatible inference server, including vLLM."""

import json
from .tools import HTTPTransport


class HTTPModel:
    def __init__(self, base_url="http://127.0.0.1:8000/v1", model="sac-model", *,
                 api_key="", max_tokens=2048, transport=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.transport = transport or HTTPTransport()

    def query(self, messages, *, tools, timeout_s):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        payload = {"model": self.model, "messages": messages,
                   "max_tokens": self.max_tokens, "temperature": 0,
                   "chat_template_kwargs": {"enable_thinking": False}}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        response = self.transport.request(
            "POST", self.base_url + "/chat/completions", headers=headers,
            body=json.dumps(payload).encode(), timeout_s=timeout_s,
            max_bytes=4_000_000, redirects=False,
        )
        result = json.loads(response.body)
        choice = result["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ValueError("Model output reached max_tokens; refusing partial answer/action")
        message = choice["message"]
        if message.get("role") != "assistant":
            raise ValueError("Expected an assistant response")
        return message
