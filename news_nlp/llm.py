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

#: Ceiling on reply length. Truncated replies seen on 2026-12-17 were not loops:
#: a 33-candidate market wrap legitimately needs ~5.7k tokens (~170 per entity,
#: plus ~500 of hidden reasoning). extract.CHUNK_SIZE keeps each call near 2k,
#: so 4096 is a safety stop that ends a runaway reply with an honest error
#: instead of a 408 at the gateway's ~240s receive timeout.
MAX_TOKENS = 4096


class ReplyTruncated(ValueError):
    """The model hit max_tokens: the reply is cut mid-JSON. At temperature 0 a
    retry is cut the same way, so this is not retried and run.py parks the
    article."""


#: Time one call may need: the gateway answers 408 after ~240s at the latest.
#: A call (or a retry) starts only while this much of the run budget is left.
CALL_RESERVE_SECONDS = 260.0


class RunBudgetSpent(Exception):
    """Not enough run budget left to start another model call. Not an article
    failure: the article stays pending and the next run takes it."""


class OpenAICompatible:
    def __init__(self, endpoint: str, model: str, api_key: str = "",
                 timeout: float = 300.0, attempts: int = 3, backoff: float = 5.0,
                 sleep=time.sleep, max_tokens: int = MAX_TOKENS,
                 remaining=None) -> None:
        self.url = endpoint.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.attempts = attempts
        self.backoff = backoff
        self.sleep = sleep
        self.max_tokens = max_tokens
        #: Seconds of run budget left, or None for no limit. Checked before
        #: every attempt, retries included: a chunked article makes several
        #: calls, so a check between articles alone let one started at minute
        #: 24 run past the DAG's 28-minute execution_timeout (2026-12-17).
        self.remaining = remaining

    def __call__(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_tokens,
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
            left = None if self.remaining is None else self.remaining()
            if left is not None and left < CALL_RESERVE_SECONDS:
                raise RunBudgetSpent(f"{left:.0f}s left, a call needs "
                                     f"{CALL_RESERVE_SECONDS:.0f}s")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    choice = json.load(r)["choices"][0]
                if choice.get("finish_reason") == "length":
                    raise ReplyTruncated(f"reply hit max_tokens={self.max_tokens}")
                return choice["message"]["content"]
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
