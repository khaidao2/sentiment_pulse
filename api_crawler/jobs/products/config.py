"""Config for the products crawler, read from the environment.

In production the sent-gen-generated DAG injects it from
data-contracts/contracts/producer/products.yaml, the single source of truth.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _split(raw: str) -> list[str]:
    return [" ".join(item.split()) for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class ProductsConfig:
    keywords: list[str]
    collections: list[str]
    delay: float
    image_delay: float
    minio_endpoint: str
    minio_access_key: str
    minio_secret_key: str
    bucket: str
    kafka_topic: str
    schema_path: Path

    @property
    def schema_subject(self) -> str:
        return f"{self.kafka_topic}-value"


def load_config(env: Mapping[str, str] | None = None) -> ProductsConfig:
    src = os.environ if env is None else env
    return ProductsConfig(
        keywords=_split(src.get("KEYWORDS", "")),
        collections=_split(src.get("COLLECTIONS", "")),
        delay=float(src.get("DELAY", "1.5")),
        image_delay=float(src.get("IMAGE_DELAY", "0.2")),
        minio_endpoint=src.get("MINIO_ENDPOINT", "http://localhost:9000"),
        minio_access_key=src.get("MINIO_ACCESS_KEY", ""),
        minio_secret_key=src.get("MINIO_SECRET_KEY", ""),
        bucket=src.get("MINIO_RAW_BUCKET", "sentiment-pulse-raw"),
        kafka_topic=src.get("KAFKA_TOPIC", "sentiment-pulse.products"),
        schema_path=_REPO_ROOT / "data-contracts" / "schemas" / "raw" / "products.avsc",
    )
