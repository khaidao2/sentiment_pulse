"""MinIO (S3) sink — buffers records and lands them as date-partitioned Parquet.

Layout on the bucket:
    s3://<bucket>/<prefix>/dt=YYYY-MM-DD/part-<ts>-<uuid>.parquet

Parquet is columnar and compresses well, so ClickHouse can read it back with the
s3() table function. An explicit Arrow `schema` (derived from the Avro schema by
the composition root) keeps column types stable even when a batch is all-null;
without one, types are inferred per batch. Flush happens by record count or age,
whichever comes first; partitioning uses the ingest date (UTC).

This is an ISink adapter — that port is the seam. To add another store (GCS,
S3, ...) later, write a sibling ISink adapter; only extract a shared
IObjectStore then, once a second backend actually exists.
"""

from __future__ import annotations

import io
import logging
import time
import uuid
from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
from minio import Minio

from api_crawler.shared.ports.dead_letter import IDeadLetter
from api_crawler.shared.ports.sink import ISink

_LOG = logging.getLogger(__name__)

# Errors that mean "this record does not fit the schema", as opposed to the store
# being unreachable. Only these are dead-lettered.
_DATA_ERRORS = (pa.ArrowInvalid, pa.ArrowTypeError)


class MinioSink(ISink):
    def __init__(
        self,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        prefix: str,
        max_records: int = 500,
        max_seconds: float = 60.0,
        schema: pa.Schema | None = None,
        dead_letter: IDeadLetter | None = None,
    ) -> None:
        secure = endpoint.startswith("https://")
        host = endpoint.split("://", 1)[-1].rstrip("/")
        self._client = Minio(host, access_key=access_key, secret_key=secret_key, secure=secure)
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._max_records = max_records
        self._max_seconds = max_seconds
        self._schema = schema
        self._dead_letter = dead_letter
        self._buffer: list[dict] = []
        self._last_flush = time.monotonic()

        if not self._client.bucket_exists(bucket):
            self._client.make_bucket(bucket)
            _LOG.info("Created bucket %s", bucket)
        _LOG.info(
            "MinioSink ready | bucket=%s | prefix=%s | batch=%d/%.0fs",
            bucket, self._prefix, max_records, max_seconds,
        )

    def add(self, record: dict) -> None:
        self._buffer.append(record)

    def should_flush(self) -> bool:
        if not self._buffer:
            return False
        return (
            len(self._buffer) >= self._max_records
            or (time.monotonic() - self._last_flush) >= self._max_seconds
        )

    def flush(self) -> int:
        if not self._buffer:
            return 0
        records, self._buffer = self._buffer, []
        self._last_flush = time.monotonic()

        payload, written, rejected = self._encode_isolating(records)
        if rejected:
            # Dead letters land BEFORE the good rows are written: if the DLT is
            # down this raises, nothing is committed, and the batch replays.
            for record, reason in rejected:
                self._dead_letter.send(record, reason)
            self._dead_letter.flush()
            _LOG.warning(
                "Dead-lettered %d of %d record(s) | first reason: %s",
                len(rejected), len(records), rejected[0][1],
            )
        if not written:
            return len(rejected)

        now = datetime.now(UTC)
        key = f"{self._prefix}/dt={now:%Y-%m-%d}/part-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.parquet"
        self._client.put_object(
            self._bucket,
            key,
            io.BytesIO(payload),
            length=len(payload),
            content_type="application/vnd.apache.parquet",
        )
        _LOG.info("Flushed %d record(s) -> s3://%s/%s", written, self._bucket, key)
        return written + len(rejected)

    def _encode(self, records: list[dict]) -> bytes:
        table = pa.Table.from_pylist(records, schema=self._schema)
        buf = io.BytesIO()
        # write_table is where a null in a non-nullable column surfaces;
        # from_pylist accepts it silently.
        pq.write_table(table, buf, compression="snappy")
        return buf.getvalue()

    def _encode_isolating(self, records: list[dict]) -> tuple[bytes, int, list[tuple[dict, str]]]:
        """Encode a batch to Parquet, isolating records that do not fit the schema.

        Returns (payload, rows in payload, rejected records with reasons). The fast
        path encodes the whole batch. Only if that fails with a DATA error (and a
        dead letter is wired) is each record encoded alone, so one poison pill
        costs one record, not the batch. Without a dead letter the error
        propagates as before: crash, no commit, replay.
        """
        try:
            return self._encode(records), len(records), []
        except _DATA_ERRORS:
            if self._dead_letter is None:
                raise
        good: list[dict] = []
        rejected: list[tuple[dict, str]] = []
        for record in records:
            try:
                self._encode([record])
            except _DATA_ERRORS as exc:
                rejected.append((record, f"{type(exc).__name__}: {exc}"))
            else:
                good.append(record)
        if not good:
            return b"", 0, rejected
        return self._encode(good), len(good), rejected

    def close(self) -> int:
        return self.flush()
