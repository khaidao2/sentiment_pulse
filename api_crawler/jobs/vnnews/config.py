"""Per-source config for the vnnews (Vietnamese financial news) crawler.

Values come from the environment, which in production is injected by the
sent-gen-generated Airflow DAG from the contract YAML
(data-contracts/contracts/producer/vnnews.yaml) — that YAML is the single source
of truth. The literals below are only dev fallbacks for running locally without
the DAG.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]

VALID_SOURCES = frozenset({"cafef", "vietstock", "vneconomy"})

DEFAULT_FEEDS_RAW = ",".join(
    [
        "cafef|https://cafef.vn/thi-truong-chung-khoan.rss",
        "cafef|https://cafef.vn/tai-chinh-ngan-hang.rss",
        "cafef|https://cafef.vn/doanh-nghiep.rss",
        "vietstock|https://vietstock.vn/830/chung-khoan/co-phieu.rss",
        "vietstock|https://vietstock.vn/737/doanh-nghiep/hoat-dong-kinh-doanh.rss",
        "vietstock|https://vietstock.vn/757/tai-chinh/ngan-hang.rss",
        "vneconomy|https://vneconomy.vn/chung-khoan.rss",
        "vneconomy|https://vneconomy.vn/tai-chinh.rss",
        "vneconomy|https://vneconomy.vn/thi-truong.rss",
    ]
)


def parse_feeds(raw: str) -> list[tuple[str, str]]:
    """Parse comma-separated `source|url` pairs from the FEEDS env var."""
    feeds: list[tuple[str, str]] = []
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        if "|" not in entry:
            raise ValueError(f"invalid FEEDS entry (expected 'source|url'): {entry!r}")
        source, url = entry.split("|", 1)
        source = source.strip().lower()
        url = url.strip()
        if source not in VALID_SOURCES:
            raise ValueError(
                f"unsupported vnnews source {source!r}; expected one of {sorted(VALID_SOURCES)}"
            )
        if not url:
            raise ValueError(f"empty feed URL for source {source!r}")
        feeds.append((source, url))
    return feeds


@dataclass(frozen=True)
class VnNewsConfig:
    feeds: list[tuple[str, str]]
    delay: float
    max_articles_per_feed: int
    max_retries: int
    lookback_hours: float
    kafka_topic: str
    schema_subject: str
    schema_path: Path


def load_config(env: Mapping[str, str] | None = None) -> VnNewsConfig:
    """Read vnnews crawler settings strictly from environment variables."""
    src = os.environ if env is None else env
    feeds_raw = src.get("FEEDS", DEFAULT_FEEDS_RAW)
    kafka_topic = src.get("KAFKA_TOPIC", "sentiment-pulse.vnnews")
    schema_path = Path(
        src.get(
            "SCHEMA_PATH",
            str(_REPO_ROOT / "data-contracts" / "schemas" / "raw" / "vnnews.avsc"),
        )
    )
    return VnNewsConfig(
        feeds=parse_feeds(feeds_raw),
        delay=float(src.get("DELAY", "1.0")),
        max_articles_per_feed=int(src.get("MAX_ARTICLES_PER_FEED", "50")),
        max_retries=int(src.get("MAX_RETRIES", "3")),
        lookback_hours=float(src.get("LOOKBACK_HOURS", "48")),
        kafka_topic=kafka_topic,
        schema_subject=f"{kafka_topic}-value",
        schema_path=schema_path,
    )


_DEFAULT = load_config()

# ── from the contract's `crawler:` block (DAG injects as UPPER_CASE env) ──
FEEDS = _DEFAULT.feeds
DELAY = _DEFAULT.delay
MAX_ARTICLES_PER_FEED = _DEFAULT.max_articles_per_feed
MAX_RETRIES = _DEFAULT.max_retries
LOOKBACK_HOURS = _DEFAULT.lookback_hours

# ── from the contract's `kafka:` block ───────────────────────────────────
KAFKA_TOPIC = _DEFAULT.kafka_topic
SCHEMA_SUBJECT = _DEFAULT.schema_subject

# The .avsc ships at a fixed path inside the image, so this is not contract-fed.
SCHEMA_PATH = _DEFAULT.schema_path
