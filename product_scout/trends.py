"""Search demand from Google Trends: US, the last 52 weeks.

This is the endpoint behind trends.google.com, not a documented API: the
official one is an application-only alpha (checked 2026-12-25). It can change
or refuse at any time, so callers must work without it.

Trends scales every response to its own peak, so values from two requests do
not compare. Each request therefore carries the same ANCHOR term, and a demand
index is a term's interest as a percentage of the anchor's.
"""

from __future__ import annotations

import json
import time

from curl_cffi import requests

ANCHOR = "posture corrector"
BASE = "https://trends.google.com/trends"


class TrendsUnavailable(RuntimeError):
    """Google refused, or the response changed shape."""


def term(query: str) -> str:
    """'hair-claws' -> 'hair claw + hair claws': singular and plural together."""
    words = query.replace("-", " ").strip().lower()
    if words.endswith(("xes", "sses", "ches", "shes")):
        single = words[:-2]
    else:
        single = words if words.endswith("ss") else words.removesuffix("s")
    plural = single + ("es" if single.endswith(("x", "ss", "ch", "sh")) else "s")
    return f"{single} + {plural}"


def demand_index(timeline: list[dict]) -> float:
    """Percentage of the anchor's interest, from [{'value': [anchor, term]}, ...]."""
    weeks = [point["value"] for point in timeline][-52:]
    anchor = sum(week[0] for week in weeks)
    if not anchor:
        raise TrendsUnavailable("no data for the anchor term")
    return round(100 * sum(week[1] for week in weeks) / anchor, 1)


class GoogleTrends:
    def __init__(self, session=None, delay: float = 2.0, sleep=time.sleep) -> None:
        self._session = session or requests.Session(impersonate="chrome")
        self._delay = delay
        self._sleep = sleep
        self._ready = False

    def __call__(self, query: str) -> float:
        if not self._ready:
            self._get("/", geo="US")   # sets the cookie the data calls need
            self._ready = True
        items = [{"keyword": t, "geo": "US", "time": "today 5-y"} for t in (term(ANCHOR), term(query))]
        try:
            explore = self._json("/api/explore", {"comparisonItem": items, "category": 0, "property": ""})
            widget = next(w for w in explore["widgets"] if w["id"] == "TIMESERIES")
            data = self._json("/api/widgetdata/multiline", widget["request"], token=widget["token"])
            return demand_index(data["default"]["timelineData"])
        except (ValueError, KeyError, IndexError, StopIteration) as exc:
            raise TrendsUnavailable(f"unexpected response: {exc!r}") from exc

    def _json(self, path: str, req: dict, **params: str) -> dict:
        text = self._get(path, hl="en-US", tz="0", req=json.dumps(req), **params)
        return json.loads(text[text.index("{"):])   # skips the )]}' guard

    def _get(self, path: str, **params: str) -> str:
        self._sleep(self._delay)
        try:
            resp = self._session.get(BASE + path, params=params, timeout=20)
        except Exception as exc:  # curl_cffi raises its own error types
            raise TrendsUnavailable(str(exc)) from exc
        if resp.status_code != 200:
            raise TrendsUnavailable(f"HTTP {resp.status_code}")
        return resp.text
