"""Composition root for the vnnews (Vietnamese financial news) crawler.

Run with:  python -m api_crawler.jobs.vnnews

The ONLY place that knows the concrete adapters: it builds them, injects them
into the generic CrawlService, and runs.
"""

from __future__ import annotations

import logging

from api_crawler.jobs.vnnews import config
from api_crawler.jobs.vnnews.parser import VnNewsParser
from api_crawler.jobs.vnnews.source import VnNewsSource
from api_crawler.shared.adapters.kafka_publisher import AvroKafkaProducer
from api_crawler.shared.config import KAFKA_BOOTSTRAP_SERVERS, SCHEMA_REGISTRY_URL
from api_crawler.shared.pipeline.crawl_service import CrawlService


def _key(record: dict) -> str:
    """Kafka message key — canonical article_id."""
    return record["article_id"]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    source = VnNewsSource(
        feeds=config.FEEDS,
        delay=config.DELAY,
        max_articles_per_feed=config.MAX_ARTICLES_PER_FEED,
        max_retries=config.MAX_RETRIES,
        lookback_hours=config.LOOKBACK_HOURS,
    )
    parser = VnNewsParser()
    publisher = AvroKafkaProducer(
        topic=config.KAFKA_TOPIC,
        schema_path=config.SCHEMA_PATH,
        subject=config.SCHEMA_SUBJECT,
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        registry_url=SCHEMA_REGISTRY_URL,
    )
    service = CrawlService(source, parser, publisher, key_fn=_key)
    service.run()


if __name__ == "__main__":
    main()
