"""Kafka dead-letter adapter: rejected records as JSON on `<topic>.dlt`.

JSON, not Avro, on purpose: a dead letter is by definition a record the normal
path could not handle, so its envelope must not depend on the schema that
rejected it, and anyone can read it with kafka-console-consumer.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from confluent_kafka import KafkaError, Producer

from api_crawler.shared.ports.dead_letter import IDeadLetter

_LOG = logging.getLogger(__name__)


class KafkaDeadLetter(IDeadLetter):
    def __init__(self, topic: str, bootstrap_servers: str, source_topic: str) -> None:
        self._topic = topic
        self._source_topic = source_topic
        self._producer = Producer({"bootstrap.servers": bootstrap_servers, "acks": "all"})
        self._errors: list[str] = []
        _LOG.info("KafkaDeadLetter ready | topic=%s", topic)

    def _on_delivery(self, err: KafkaError | None, _msg: object) -> None:
        if err is not None:
            self._errors.append(str(err))

    def send(self, record: dict, reason: str) -> None:
        envelope = {
            "source_topic": self._source_topic,
            "reason": reason,
            "failed_at": datetime.now(UTC).isoformat(),
            "record": record,
        }
        value = json.dumps(envelope, default=str, ensure_ascii=False).encode("utf-8")
        self._producer.produce(self._topic, value=value, on_delivery=self._on_delivery)
        self._producer.poll(0)

    def flush(self, timeout: float = 30.0) -> None:
        remaining = self._producer.flush(timeout)
        errors, self._errors = self._errors, []
        if remaining or errors:
            raise RuntimeError(
                f"dead-letter delivery to {self._topic} failed: "
                f"{remaining} undelivered, errors={errors[:3]}"
            )
