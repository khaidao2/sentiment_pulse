"""Composition root for the wholesale products crawler.

Run with:  python -m api_crawler.jobs.products
"""

from __future__ import annotations

import logging

from api_crawler.jobs.products.config import load_config
from api_crawler.jobs.products.parser import ProductsParser
from api_crawler.jobs.products.source import ProductsSource
from api_crawler.shared.adapters.kafka_publisher import AvroKafkaProducer
from api_crawler.shared.adapters.minio_image_store import MinioImageStore
from api_crawler.shared.config import KAFKA_BOOTSTRAP_SERVERS, SCHEMA_REGISTRY_URL
from api_crawler.shared.pipeline.crawl_service import CrawlService
from api_crawler.shared.pipeline.image_archiving_publisher import ImageArchivingPublisher


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_config()
    publisher = ImageArchivingPublisher(
        AvroKafkaProducer(
            topic=config.kafka_topic,
            schema_path=config.schema_path,
            subject=config.schema_subject,
            bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
            registry_url=SCHEMA_REGISTRY_URL,
        ),
        MinioImageStore(
            endpoint=config.minio_endpoint,
            access_key=config.minio_access_key,
            secret_key=config.minio_secret_key,
            bucket=config.bucket,
            prefix="product-images",
            delay=config.image_delay,
        ),
    )
    source = ProductsSource(config.keywords, config.collections, delay=config.delay)
    count = CrawlService(source, ProductsParser(), publisher,
                         key_fn=lambda record: record["product_id"]).run()
    if not count:
        raise SystemExit("pages were fetched but no product was parsed: the page layout changed")


if __name__ == "__main__":
    main()
