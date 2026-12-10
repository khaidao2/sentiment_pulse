"""OpenAI-compatible chat client: local Ollama (Qwen) today, any gateway tomorrow.

Ollama serves /v1/chat/completions with the OpenAI request shape, so moving to
a hosted model is an LLM_ENDPOINT/LLM_MODEL change, not a code change. The
model is recorded in model_version on every row, so the two never mix.
"""

from __future__ import annotations

import json
import urllib.request


class OpenAICompatible:
    def __init__(self, endpoint: str, model: str, api_key: str = "",
                 timeout: float = 300.0) -> None:
        self.url = endpoint.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    def __call__(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            # JSON mode: Ollama constrains decoding to valid JSON, which is what
            # makes a 4B model usable here at all.
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.load(r)["choices"][0]["message"]["content"]
