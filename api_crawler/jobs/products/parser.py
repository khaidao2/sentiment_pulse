"""Listing page -> product records (data-contracts/schemas/raw/products.avsc)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from api_crawler.shared.ports.parser import IParser


def _clean(text: str | None) -> str | None:
    return " ".join((text or "").split()) or None


def parse_usd_range(text: str | None) -> tuple[float | None, float | None]:
    """'US$1,148.00-1,181.00' -> (1148.0, 1181.0). Any other currency -> (None, None)."""
    if not text or "US$" not in text:
        return None, None
    values = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)]
    return (min(values), max(values)) if values else (None, None)


def parse_moq(text: str | None) -> tuple[int | None, str | None]:
    """'50 Pieces (MOQ)' -> (50, 'Pieces')."""
    match = re.search(r"(\d[\d,]*)\s*([A-Za-z]+)?", text or "")
    return (int(match[1].replace(",", "")), match[2]) if match else (None, None)


def canonical(url: str) -> str:
    parts = urlsplit(url)
    return f"https://{parts.netloc}{parts.path}"


class ProductsParser(IParser):
    def __init__(self, now=lambda: datetime.now(UTC)) -> None:
        self._now = now

    def parse(self, raw: str) -> Iterable[dict]:
        page = json.loads(raw)
        rows = _gooddiy(page["body"]) if page["source"] == "gooddiy" else _madeinchina(page["body"])
        crawled_at = self._now().isoformat(timespec="seconds")
        for row in rows:
            yield {
                "product_id": hashlib.sha256(row["url"].encode()).hexdigest(),
                "source": page["source"],
                "query": page["query"],
                **row,
                "image_s3_uri": None,
                "crawled_at": crawled_at,
            }


def _gooddiy(body: str) -> Iterable[dict]:
    for product in json.loads(body)["products"]:
        variants = product["variants"]
        if not variants:
            continue
        prices = [float(v["price"]) for v in variants]
        # Shopify writes 0 grams when the seller left the weight empty.
        weights = [v["grams"] for v in variants if v.get("grams")]
        images = product.get("images") or []
        yield {
            "url": f"https://www.gooddiy.com/products/{product['handle']}",
            "title": _clean(product["title"]),
            "price_min_usd": min(prices),
            "price_max_usd": max(prices),
            # The site states "no minimum order quantity limit" on every product.
            "moq": 1,
            "moq_unit": "Piece",
            "supplier": _clean(product.get("vendor")),
            "weight_g": max(weights) if weights else None,
            "available": any(v.get("available") for v in variants),
            "image_url": images[0]["src"] if images else None,
        }


def _madeinchina(body: str) -> Iterable[dict]:
    def text(card, selector: str) -> str | None:
        node = card.select_one(selector)
        return _clean(node.get_text(" ")) if node else None

    for card in BeautifulSoup(body, "html.parser").select(".products-item"):
        link = card.select_one("h2.product-name a[href]")
        title = _clean(link.get("title") or link.get_text(" ")) if link else None
        if not title:
            continue
        low, high = parse_usd_range(text(card, ".price"))
        moq, unit = parse_moq(text(card, ".moq-new"))
        image = card.select_one("img[data-original]")
        yield {
            "url": canonical(urljoin("https://www.made-in-china.com", link["href"])),
            "title": title,
            "price_min_usd": low,
            "price_max_usd": high,
            "moq": moq,
            "moq_unit": unit,
            "supplier": text(card, "a.compnay-name"),  # the site's own spelling
            "weight_g": None,
            "available": None,
            "image_url": urljoin("https:", image["data-original"]) if image else None,
        }
