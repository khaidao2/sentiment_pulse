"""Publisher decorator: archive a record's image, then publish the record.

Wrapping the publisher keeps CrawlService generic and keeps image bytes out of
Kafka: the topic carries only the s3:// link.
"""

from __future__ import annotations

from api_crawler.shared.ports.image_store import IImageStore
from api_crawler.shared.ports.publisher import IPublisher


class ImageArchivingPublisher(IPublisher):
    def __init__(self, inner: IPublisher, images: IImageStore) -> None:
        self._inner = inner
        self._images = images

    def produce(self, key: str, record: dict) -> None:
        url = record.get("image_url")
        uri = self._images.archive(url, f"{record['source']}/{key}") if url else None
        self._inner.produce(key, {**record, "image_s3_uri": uri})

    def flush(self, timeout: float = 30.0) -> None:
        self._inner.flush(timeout)
