"""OpenAI-compatible chat client (the lab AI gateway today; Ollama or vLLM work too).

Any server speaking /v1/chat/completions in the OpenAI shape is an
LLM_ENDPOINT/LLM_MODEL change, not a code change. The model is recorded in
model_version on every row, so labels from two models never mix.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger("news_nlp")

#: Statuses the gateway returns when a request, not the prompt, was the problem:
#: 408 when it gave up receiving the body (the fedora node's wifi uplink), 429
#: when it is busy, 502/503/504 when the model behind it is.
RETRY_STATUS = frozenset({408, 429, 502, 503, 504})


class OpenAICompatible:
    def __init__(self, endpoint: str, model: str, api_key: str = "",
                 timeout: float = 300.0, attempts: int = 3, backoff: float = 5.0,
                 sleep=time.sleep) -> None:
        self.url = endpoint.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.attempts = attempts
        self.backoff = backoff
        self.sleep = sleep

    def __call__(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            # JSON mode: the server constrains decoding to valid JSON, so a
            # reply is parseable even when the model would have added prose.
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
        for attempt in range(1, self.attempts + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.load(r)["choices"][0]["message"]["content"]
            except urllib.error.HTTPError as exc:
                if exc.code not in RETRY_STATUS or attempt == self.attempts:
                    raise
                why = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                # No status at all: DNS, reset or read timeout on a flaky link.
                if attempt == self.attempts:
                    raise
                why = type(exc).__name__
            wait = self.backoff * 2 ** (attempt - 1)
            log.info("LLM call %s; retry %d/%d in %.0fs", why, attempt, self.attempts - 1, wait)
            self.sleep(wait)
        raise AssertionError("unreachable")
