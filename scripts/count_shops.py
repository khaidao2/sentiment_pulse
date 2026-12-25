#!/usr/bin/env python3
"""Count online shops per product category -> product_scout/shops.json.

    pip install pyyaml curl_cffi && python scripts/count_shops.py CC-MAIN-2026-51

Reads a random sample of Common Crawl's page-text files. A site is a shop when a
page mentions a cart or checkout; it counts for a category when such a page names
it. That overcounts broad words, so the numbers compare categories, they are not
totals. Takes about 35 minutes. Run it once or twice a year, and after adding a
category: a category without a count falls back to the model's guess.

Two downloads at a time and no retries, on purpose: it is a free public service.
"""

from __future__ import annotations

import gzip
import io
import json
import random
import re
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "product_scout"))
from trends import term  # noqa: E402  same words as the demand measure

BASE = "https://data.commoncrawl.org/"
FILES = 120
MAX_FAILURES = 5
CART = re.compile(rb"add to (?:cart|bag|basket)|shopping cart|view cart|checkout", re.I)
HOST = re.compile(rb"WARC-Target-URI: https?://(?:www\.)?([^/:\s]+)")


def categories() -> list[str]:
    contract = ROOT / "data-contracts/contracts/producer/products.yaml"
    crawler = yaml.safe_load(contract.read_text())["crawler"]
    return [" ".join(q.split()) for key in ("keywords", "collections") for q in crawler[key].split(",")]


def pattern(query: str) -> re.Pattern[bytes]:
    words = [w.replace(" ", "[ -]?") for w in term(query).split(" + ")]
    return re.compile(rf"\b(?:{'|'.join(words)})\b".encode(), re.I)


PATTERNS = {q: pattern(q) for q in categories()}


def fetch(path: str) -> bytes:
    raw = subprocess.run(["curl", "-sf", "-m", "180", BASE + path], capture_output=True, check=True).stdout
    # Not gzip.decompress: a file is ~23,000 gzip members, and it copies the rest for each.
    return gzip.GzipFile(fileobj=io.BytesIO(raw)).read()


def count(path: str) -> tuple[set[str], dict[str, set[str]]] | None:
    try:
        text = fetch(path)
    except (subprocess.CalledProcessError, OSError, EOFError):
        return None
    shops: set[str] = set()
    hits: dict[str, set[str]] = defaultdict(set)
    for record in text.split(b"WARC/1.0\r\n")[1:]:
        head, _, body = record.partition(b"\r\n\r\n")
        host = HOST.search(head)
        if not host or not CART.search(body):
            continue
        name = host[1].decode(errors="replace").lower()
        shops.add(name)
        for query, regex in PATTERNS.items():
            if regex.search(body):
                hits[query].add(name)
    return shops, dict(hits)


def main(crawl: str) -> None:
    paths = random.Random(7).sample(fetch(f"crawl-data/{crawl}/wet.paths.gz").decode().split(), FILES)
    shops: set[str] = set()
    hits: dict[str, set[str]] = defaultdict(set)
    failed = 0
    with ProcessPoolExecutor(2) as pool:
        for i, result in enumerate(pool.map(count, paths), start=1):
            if result is None:
                failed += 1
                if failed >= MAX_FAILURES:
                    pool.shutdown(cancel_futures=True)
                    sys.exit("too many failed downloads; shops.json is unchanged")
                continue
            shops |= result[0]
            for query, names in result[1].items():
                hits[query] |= names
            print(f"{i}/{FILES} files, {len(shops)} shops", flush=True)
    out = {"crawl": crawl, "files": FILES - failed, "shops": len(shops),
           "counts": {q: len(hits[q]) for q in sorted(PATTERNS)}}
    (ROOT / "product_scout/shops.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
