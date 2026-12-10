"""Pure HTML -> record parser for Vietnamese financial news (CafeF, Vietstock, VnEconomy).

Receives a JSON envelope string yielded by VnNewsSource:
    {
        "source": "cafef" | "vietstock" | "vneconomy",
        "url": "...",
        "html": "...",
        "rss_title": "...",          # optional fallback
        "rss_summary": "...",        # optional fallback
        "rss_published_at": "...",   # optional fallback
        "rss_category": "...",       # optional fallback
        "rss_author": "..."          # optional fallback
    }

Produces one Avro-compliant record matching `data-contracts/schemas/raw/vnnews.avsc`.
No I/O or network calls — testable completely offline with saved HTML fixtures.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Iterable
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from api_crawler.shared.ports.parser import IParser

_LOG = logging.getLogger(__name__)
ICT = ZoneInfo("Asia/Ho_Chi_Minh")

_WS_RE = re.compile(r"\s+")
# CafeF: "10-12-2026 - 10:48 AM"
_CAFEF_DATE_RE = re.compile(
    r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})\s*-\s*(\d{1,2}):(\d{2})\s*(AM|PM)?",
    re.IGNORECASE,
)
# VnEconomy: "09:40, 10/12/2026"
_VNECON_DATE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*,?\s*(\d{1,2})[-/](\d{1,2})[-/](\d{4})")
# DD/MM/YYYY HH:MM(:SS)?
_DMY_TIME_RE = re.compile(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?")


def _clean_text(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = _WS_RE.sub(" ", text).strip()
    return cleaned or None


def normalize_for_hash(title: str, body_text: str | None) -> str:
    """Normalize title + body for syndication dedup: Unicode NFC, lower, collapsed whitespace."""
    combined = f"{title}\n{body_text}" if body_text else title
    nfc = unicodedata.normalize("NFC", combined).lower()
    return _WS_RE.sub(" ", nfc).strip()


def compute_content_hash(title: str, body_text: str | None) -> str:
    """SHA-256 hex digest of normalized title + body_text."""
    normalized = normalize_for_hash(title, body_text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def parse_published_datetime(raw: str | None) -> datetime | None:
    """Parse an ISO-8601, RFC-2822, or Vietnamese timestamp into an Asia/Ho_Chi_Minh datetime."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None

    # 1. ISO-8601 (handles 'Z', '+07:00', or naive timestamps from meta tags)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(ICT) if dt.tzinfo is not None else dt.replace(tzinfo=ICT)
    except ValueError:
        pass

    # 2. RFC-2822 (RSS pubDate, including 2-digit year like "Thu, 10 Dec 26 10:48:00 +0700")
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(ICT) if dt.tzinfo is not None else dt.replace(tzinfo=ICT)
    except (TypeError, ValueError):
        pass

    # 3. CafeF "10-12-2026 - 10:48 AM"
    m = _CAFEF_DATE_RE.search(s)
    if m:
        day, month, year, hour, minute, ampm = m.groups()
        h = int(hour)
        if ampm:
            ampm_u = ampm.upper()
            if ampm_u == "PM" and h < 12:
                h += 12
            elif ampm_u == "AM" and h == 12:
                h = 0
        try:
            return datetime(int(year), int(month), int(day), h, int(minute), tzinfo=ICT)
        except ValueError:
            return None

    # 4. VnEconomy "09:40, 10/12/2026"
    m = _VNECON_DATE_RE.search(s)
    if m:
        hour, minute, day, month, year = m.groups()
        try:
            return datetime(int(year), int(month), int(day), int(hour), int(minute), tzinfo=ICT)
        except ValueError:
            return None

    # 5. Generic DD/MM/YYYY HH:MM(:SS)?
    m = _DMY_TIME_RE.search(s)
    if m:
        day, month, year, hour, minute, second = m.groups()
        try:
            return datetime(
                int(year),
                int(month),
                int(day),
                int(hour),
                int(minute),
                int(second or 0),
                tzinfo=ICT,
            )
        except ValueError:
            return None

    return None


def parse_published_at(raw: str | None) -> str | None:
    """Format a parsed publication timestamp as ISO-8601 with +07:00 offset."""
    dt = parse_published_datetime(raw)
    return dt.isoformat(timespec="seconds") if dt is not None else None


def _meta(soup: BeautifulSoup, *keys: str) -> str | None:
    for key in keys:
        tag = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
        if tag and tag.get("content"):
            val = _clean_text(str(tag["content"]))
            if val:
                return val
    return None


def _extract_jsonld_article(soup: BeautifulSoup) -> dict:
    """Return the first NewsArticle/Article JSON-LD object if present."""
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates: list[dict] = []
        if isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                candidates.extend(x for x in data["@graph"] if isinstance(x, dict))
            candidates.append(data)
        elif isinstance(data, list):
            candidates.extend(x for x in data if isinstance(x, dict))
        for item in candidates:
            t = item.get("@type")
            types = t if isinstance(t, list) else [t]
            if any(x in ("NewsArticle", "Article", "ReportageNewsArticle") for x in types):
                return item
    return {}


def _extract_paragraphs(container: Tag | None, *, drop_selectors: tuple[str, ...] = ()) -> str | None:
    """Extract cleaned plain-text paragraphs from an article body container."""
    if container is None:
        return None
    # Work on a detached copy so we never mutate the caller's soup tree.
    clone = BeautifulSoup(str(container), "html.parser")
    for sel in ("script", "style", "noscript", "iframe", *drop_selectors):
        for bad in clone.select(sel):
            bad.decompose()

    paras: list[str] = []
    for p in clone.find_all(["p", "h2", "h3", "li"]):
        txt = _clean_text(p.get_text(" ", strip=True))
        if txt:
            paras.append(txt)
    if paras:
        return "\n\n".join(paras)
    return _clean_text(clone.get_text(" ", strip=True))


def _canonical_url(soup: BeautifulSoup, fallback_url: str) -> str:
    canon = soup.find("link", rel="canonical")
    if canon and canon.get("href"):
        href = str(canon["href"]).strip()
        if href:
            return href
    og = _meta(soup, "og:url")
    if og:
        return og
    return fallback_url


def _strip_site_suffix(title: str | None, suffix: str) -> str | None:
    if not title:
        return None
    if title.endswith(suffix):
        return title[: -len(suffix)].strip() or None
    return title


def _parse_cafef(soup: BeautifulSoup, jsonld: dict, env: dict) -> dict[str, str | None]:
    h1 = soup.select_one("h1.title") or soup.find("h1")
    title = _clean_text(h1.get_text(" ", strip=True) if h1 else None) or _meta(soup, "og:title") or _clean_text(env.get("rss_title"))

    sapo = soup.select_one("h2.sapo, .sapo")
    summary = (
        _clean_text(sapo.get_text(" ", strip=True) if sapo else None)
        or _meta(soup, "og:description", "description")
        or _clean_text(env.get("rss_summary"))
    )

    body_el = soup.select_one(".detail-content, [data-role='content'], .contentdetail")
    body_text = _extract_paragraphs(
        body_el,
        drop_selectors=(".tindnd", ".VCSortableInPreviewMode", ".link-content-footer", ".box-tinlienquanv2"),
    )

    author_el = soup.select_one(".author, .detail-author, [data-role='author']")
    author = (
        _clean_text(author_el.get_text(" ", strip=True) if author_el else None)
        or _meta(soup, "article:author")
        or _clean_text(env.get("rss_author"))
    )

    cat_el = soup.select_one("[data-role='cate-name'], a.cat, .cat, .category-page__name")
    category = (
        _clean_text(cat_el.get_text(" ", strip=True) if cat_el else None)
        or _meta(soup, "article:section")
        or _clean_text(env.get("rss_category"))
    )

    date_el = soup.select_one("[data-role='publishdate'], .pdate")
    published_at = (
        parse_published_at(_meta(soup, "article:published_time"))
        or parse_published_at(jsonld.get("datePublished"))
        or parse_published_at(date_el.get_text(" ", strip=True) if date_el else None)
        or parse_published_at(env.get("rss_published_at"))
    )

    return {
        "title": title,
        "summary": summary,
        "body_text": body_text,
        "author": author,
        "category": category,
        "published_at": published_at,
    }


def _parse_vietstock(soup: BeautifulSoup, jsonld: dict, env: dict) -> dict[str, str | None]:
    h1 = soup.select_one("h1.article-title") or soup.select_one("p.pTitle") or soup.find("h1")
    title = (
        _clean_text(h1.get_text(" ", strip=True) if h1 else None)
        or _strip_site_suffix(_meta(soup, "og:title"), "| Vietstock")
        or _clean_text(env.get("rss_title"))
    )

    sapo = soup.select_one("p.pHead, .pHead")
    summary = (
        _clean_text(sapo.get_text(" ", strip=True) if sapo else None)
        or _meta(soup, "og:description", "description")
        or _clean_text(env.get("rss_summary"))
    )

    vst = soup.select_one("#vst_detail")
    body_text: str | None = None
    if vst is not None:
        # Vietstock puts title (pTitle), lead (pHead), and author (pAuthor) inside #vst_detail.
        body_nodes = vst.select("p.pBody, p.pSubTitle")
        if body_nodes:
            parts = [_clean_text(n.get_text(" ", strip=True)) for n in body_nodes]
            parts = [p for p in parts if p]
            body_text = "\n\n".join(parts) if parts else None
        if body_text is None:
            body_text = _extract_paragraphs(
                vst,
                drop_selectors=("p.pTitle", "p.pHead", "p.pAuthor", "p.pSource", ".related-news"),
            )

    author_el = soup.select_one("p.pAuthor, .pAuthor")
    author = (
        _clean_text(author_el.get_text(" ", strip=True) if author_el else None)
        or _meta(soup, "dable:author", "author")
        or _clean_text(env.get("rss_author"))
    )

    category = _meta(soup, "article:section") or _clean_text(env.get("rss_category"))

    published_at = (
        parse_published_at(_meta(soup, "article:published_time", "pubdate"))
        or parse_published_at(jsonld.get("datePublished"))
        or parse_published_at(env.get("rss_published_at"))
    )

    return {
        "title": title,
        "summary": summary,
        "body_text": body_text,
        "author": author,
        "category": category,
        "published_at": published_at,
    }


def _parse_vneconomy(soup: BeautifulSoup, jsonld: dict, env: dict) -> dict[str, str | None]:
    h1 = soup.select_one("h1.article-header__title, h1.detail__title")
    title = (
        _clean_text(h1.get_text(" ", strip=True) if h1 else None)
        or _meta(soup, "og:title")
        or _clean_text(env.get("rss_title"))
    )

    sapo = soup.select_one(".article-header__sapo, .detail__summary, h2.detail__summary")
    summary = (
        _clean_text(sapo.get_text(" ", strip=True) if sapo else None)
        or _meta(soup, "og:description", "description")
        or _clean_text(env.get("rss_summary"))
    )

    body_el = soup.select_one("main#article-editor, .article-editor, .detail__content")
    body_text = _extract_paragraphs(
        body_el,
        drop_selectors=(".related", ".box-related", ".article-tags", "figcaption"),
    )

    author = (
        _meta(soup, "article:author", "author")
        or _clean_text(env.get("rss_author"))
    )

    category = _meta(soup, "article:section") or _clean_text(env.get("rss_category"))

    time_el = soup.find("time")
    published_at = (
        parse_published_at(_meta(soup, "article:published_time"))
        or parse_published_at(jsonld.get("datePublished"))
        or parse_published_at(time_el.get_text(" ", strip=True) if time_el else None)
        or parse_published_at(env.get("rss_published_at"))
    )

    return {
        "title": title,
        "summary": summary,
        "body_text": body_text,
        "author": author,
        "category": category,
        "published_at": published_at,
    }


_EXTRACTORS = {
    "cafef": _parse_cafef,
    "vietstock": _parse_vietstock,
    "vneconomy": _parse_vneconomy,
}


class VnNewsParser(IParser):
    """Parse a single JSON-enveloped Vietnamese financial news article into an Avro record."""

    def __init__(self, now: datetime | None = None) -> None:
        self._now = now

    def _current_time_ict(self) -> datetime:
        if self._now is None:
            return datetime.now(ICT)
        return (
            self._now.astimezone(ICT)
            if self._now.tzinfo is not None
            else self._now.replace(tzinfo=ICT)
        )

    def parse(self, raw: str) -> Iterable[dict]:
        try:
            env = json.loads(raw)
        except json.JSONDecodeError as exc:
            _LOG.warning("skipping non-JSON envelope | err=%s", exc)
            return

        source = (env.get("source") or "").strip().lower()
        extractor = _EXTRACTORS.get(source)
        if extractor is None:
            _LOG.warning("unsupported source=%r | skipping", source)
            return

        url = (env.get("url") or "").strip()
        html = env.get("html") or ""
        if not url and not html:
            _LOG.warning("empty envelope for source=%s | skipping", source)
            return

        soup = BeautifulSoup(html, "html.parser")
        jsonld = _extract_jsonld_article(soup)
        canonical = _canonical_url(soup, url)
        if not canonical:
            _LOG.warning("could not resolve canonical_url for source=%s | skipping", source)
            return

        extracted = extractor(soup, jsonld, env)
        title = extracted["title"]
        if not title:
            _LOG.warning("missing title | source=%s url=%s | skipping", source, canonical)
            return

        body_text = extracted["body_text"]
        now_iso = self._current_time_ict().isoformat(timespec="seconds")
        article_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        content_hash = compute_content_hash(title, body_text)
        raw_html_sha256 = hashlib.sha256(html.encode("utf-8")).hexdigest() if html else None

        yield {
            "source": source,
            "article_id": article_id,
            "url": url or canonical,
            "canonical_url": canonical,
            "title": title,
            "summary": extracted["summary"],
            "body_text": body_text,
            "author": extracted["author"],
            "category": extracted["category"],
            "published_at": extracted["published_at"],
            "first_seen_at": now_iso,
            "crawled_at": now_iso,
            "content_hash": content_hash,
            "raw_html_sha256": raw_html_sha256,
        }
