"""Vietnamese financial news RSS + article-page source (CafeF, Vietstock, VnEconomy).

Discovers recent articles from each configured RSS feed, filters out items older
than `lookback_hours`, fetches each article page sequentially with a polite
delay and project User-Agent, and yields a JSON envelope per article for
`VnNewsParser`.

Failures on any single feed or article are logged and skipped — never fatal.
"""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi

from api_crawler.jobs.vnnews.parser import parse_published_datetime
from api_crawler.shared.ports.source import ISource

_LOG = logging.getLogger(__name__)
_ICT = ZoneInfo("Asia/Ho_Chi_Minh")
USER_AGENT = "sentiment-pulse-vnnews/0.1 (+https://github.com/khaidao2/sentiment_pulse)"


def parse_rss_items(xml_text: str) -> list[dict[str, str | None]]:
    """Parse RSS 2.0 XML into a list of item metadata dicts."""
    root = ET.fromstring(xml_text.strip())
    items: list[dict[str, str | None]] = []
    for item in root.findall(".//item"):
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if not link:
            continue
        title = (item.findtext("title") or "").strip() or None
        raw_desc = (item.findtext("description") or "").strip()
        summary: str | None = None
        if raw_desc:
            summary = BeautifulSoup(unescape(raw_desc), "html.parser").get_text(" ", strip=True) or None
        pub_date = (item.findtext("pubDate") or "").strip() or None
        category = (item.findtext("category") or "").strip() or None
        author = (item.findtext("author") or "").strip() or None
        items.append(
            {
                "url": link,
                "rss_title": title,
                "rss_summary": summary,
                "rss_published_at": pub_date,
                "rss_category": category,
                "rss_author": author,
            }
        )
    return items


class VnNewsSource(ISource):
    def __init__(
        self,
        feeds: list[tuple[str, str]],
        delay: float = 1.0,
        max_articles_per_feed: int = 50,
        max_retries: int = 3,
        lookback_hours: float = 48.0,
        timeout: float = 30.0,
        impersonate: str = "chrome",
        now: datetime | None = None,
    ) -> None:
        self._feeds = feeds
        self._delay = delay
        self._max_articles_per_feed = max_articles_per_feed
        self._max_retries = max(1, max_retries)
        self._lookback_hours = lookback_hours
        self._timeout = timeout
        self._impersonate = impersonate
        self._now = now
        self._headers = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        }

    def _cutoff(self) -> datetime:
        now = self._now if self._now is not None else datetime.now(_ICT)
        now_ict = now.astimezone(_ICT) if now.tzinfo is not None else now.replace(tzinfo=_ICT)
        return now_ict - timedelta(hours=self._lookback_hours)

    def fetch(self) -> Iterable[str]:
        cutoff = self._cutoff()
        seen_urls: set[str] = set()
        first_request = True

        with cffi.Session(impersonate=self._impersonate, headers=self._headers) as session:
            for source_name, feed_url in self._feeds:
                if not first_request and self._delay > 0:
                    time.sleep(self._delay)
                first_request = False

                rss_xml = self._get(session, feed_url)
                if rss_xml is None:
                    continue

                try:
                    items = parse_rss_items(rss_xml)
                except ET.ParseError as exc:
                    _LOG.warning(
                        "rss parse failed | source=%s feed=%s err=%s",
                        source_name,
                        feed_url,
                        exc,
                    )
                    continue

                _LOG.info(
                    "feed loaded | source=%s feed=%s items=%d",
                    source_name,
                    feed_url,
                    len(items),
                )

                fetched_for_feed = 0
                for item in items:
                    if fetched_for_feed >= self._max_articles_per_feed:
                        break
                    url = item["url"]
                    if not url or url in seen_urls:
                        continue

                    pub_dt = parse_published_datetime(item["rss_published_at"])
                    if pub_dt is not None and pub_dt < cutoff:
                        continue

                    seen_urls.add(url)
                    if self._delay > 0:
                        time.sleep(self._delay)

                    html = self._get(session, url)
                    if html is None:
                        continue

                    fetched_for_feed += 1
                    envelope = {
                        "source": source_name,
                        "url": url,
                        "html": html,
                        "rss_title": item["rss_title"],
                        "rss_summary": item["rss_summary"],
                        "rss_published_at": item["rss_published_at"],
                        "rss_category": item["rss_category"],
                        "rss_author": item["rss_author"],
                    }
                    yield json.dumps(envelope, ensure_ascii=False)

    def _get(self, session, url: str) -> str | None:
        last_err: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                resp = session.get(url, timeout=self._timeout)
                resp.raise_for_status()
                return resp.text
            except Exception as exc:  # curl_cffi raises its own error types
                last_err = exc
                if attempt < self._max_retries and self._delay > 0:
                    time.sleep(self._delay)
        _LOG.warning(
            "fetch failed after %d attempts | url=%s | err=%s",
            self._max_retries,
            url,
            last_err,
        )
        return None
