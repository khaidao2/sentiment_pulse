"""Listing pages from gooddiy.com (Shopify JSON) and made-in-china.com (HTML).

Yields one JSON envelope per listing page. A page that fails is logged and
skipped; if EVERY page fails, fetch() raises, so a site-wide block turns the
Airflow run red instead of publishing nothing and reporting success.

The two sites need opposite clients (checked 2026-12-25): gooddiy answers 403
without browser impersonation, made-in-china answers a Cloudflare challenge
with it. Both URL shapes are allowed by each site's robots.txt; made-in-china
disallows /multi-search/, /price-search/ and most `.html?` URLs, so do not
switch to those.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable
from urllib.parse import quote

from curl_cffi import requests as cffi

from api_crawler.shared.ports.source import ISource

_LOG = logging.getLogger(__name__)
IMPERSONATE = {"gooddiy": "chrome", "madeinchina": None}


class AllPagesFailed(RuntimeError):
    """No listing page could be fetched: blocked, or the sites changed."""


def listing_url(source: str, query: str) -> str:
    if source == "gooddiy":
        return f"https://www.gooddiy.com/collections/{quote(query)}/products.json?limit=50"
    slug = "_".join(word.capitalize() for word in re.findall(r"\w+", query))
    return f"https://www.made-in-china.com/products-search/hot-china-products/{quote(slug)}.html"


class ProductsSource(ISource):
    def __init__(self, keywords: list[str], collections: list[str], delay: float = 1.5,
                 timeout: float = 30.0, attempts: int = 2, session_factory=cffi.Session,
                 sleep=time.sleep) -> None:
        self._pages = [("madeinchina", k) for k in keywords] + [("gooddiy", c) for c in collections]
        self._delay = delay
        self._timeout = timeout
        self._attempts = attempts
        self._session_factory = session_factory
        self._sleep = sleep

    def fetch(self) -> Iterable[str]:
        sessions: dict[str, object] = {}
        fetched = 0
        for source, query in self._pages:
            if source not in sessions:
                sessions[source] = self._session_factory(impersonate=IMPERSONATE[source])
            body = self._get(sessions[source], listing_url(source, query))
            if body is None:
                continue
            fetched += 1
            yield json.dumps({"source": source, "query": query, "body": body})
        if self._pages and not fetched:
            raise AllPagesFailed(f"0 of {len(self._pages)} listing pages fetched")
        _LOG.info("listing pages fetched | %d of %d", fetched, len(self._pages))

    def _get(self, session, url: str) -> str | None:
        error = ""
        for _ in range(self._attempts):
            self._sleep(self._delay)
            try:
                resp = session.get(url, timeout=self._timeout)
            except Exception as exc:  # curl_cffi raises its own error types
                error = str(exc)
                continue
            if resp.status_code == 200 and "<title>Just a moment" not in resp.text[:5000]:
                return resp.text
            error = f"HTTP {resp.status_code}"
            if resp.status_code < 500 and resp.status_code != 429:
                break  # a refusal or a missing page: asking again will not help
        _LOG.warning("listing page skipped | url=%s | %s", url, error)
        return None
