"""SSI FastConnect API v3 client (https://api.ssi.com.vn/api/v3), stdlib only.

DATA-ONLY: the token is requested with apiKey + apiSecret and no OTP, which
SSI documents as a token that cannot trade. Nothing in this package may send
an otp or a transactionId.

Throttled below the documented limit (X-RateLimit-Limit: 20, measured to
refill within about a second) and retries a 429 or a 5xx with backoff, so a
1,500-symbol daily sync is a couple of minutes, not a ban.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://api.ssi.com.vn/api/v3"


class SsiError(RuntimeError):
    pass


class SsiClient:
    def __init__(self, api_key: str, api_secret: str, base_url: str = BASE_URL,
                 min_interval: float = 0.08, timeout: float = 30.0, retries: int = 4,
                 sleep=time.sleep, clock=time.monotonic) -> None:
        self.base = base_url.rstrip("/")
        self._key, self._secret = api_key, api_secret
        self.min_interval, self.timeout, self.retries = min_interval, timeout, retries
        self._sleep, self._clock = sleep, clock
        self._token: str | None = None
        self._last = 0.0

    def _open(self, req: urllib.request.Request) -> Any:
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.load(r)

    def _auth(self) -> str:
        body = json.dumps({"apiKey": self._key, "apiSecret": self._secret}).encode()
        req = urllib.request.Request(self.base + "/auth/token", data=body,
                                     headers={"Content-Type": "application/json"})
        d = self._open(req)
        token = (d.get("data") or d).get("accessToken")
        if not token:
            raise SsiError("SSI auth returned no accessToken")
        self._token = token
        return token

    def token(self) -> str:
        """A fresh data-only access token (also what the trade stream accepts)."""
        return self._auth()

    def get(self, path: str, **params: Any) -> Any:
        """GET /<path>; returns the `data` member when the reply wraps one."""
        url = f"{self.base}/{path.lstrip('/')}?{urllib.parse.urlencode(params)}"
        for attempt in range(self.retries + 1):
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = self._clock()
            token = self._token or self._auth()
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            try:
                d = self._open(req)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt < self.retries:
                    self._token = None          # expired: re-authenticate once and retry
                    continue
                if (e.code == 429 or e.code >= 500) and attempt < self.retries:
                    self._sleep(2 ** attempt)
                    continue
                raise SsiError(f"GET {path} -> HTTP {e.code}: {e.read()[:200]!r}") from e
            if isinstance(d, dict) and str(d.get("code")) == "204":
                # "No Content": an unknown symbol or an empty window. SSI sends
                # {"code": 204, "msg": ...} with no `data`; returning the dict
                # made callers iterate over its keys.
                return []
            return d.get("data", d) if isinstance(d, dict) else d
        raise SsiError(f"GET {path}: retries exhausted")  # pragma: no cover
