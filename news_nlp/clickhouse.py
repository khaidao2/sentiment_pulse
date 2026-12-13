"""ClickHouse over its HTTP interface (port 8123), stdlib only.

Two tables are owned here because a Python job, not dbt, writes them:

  news_entity_sentiment  design doc section 4.2, plus content_hash and the
                         guard's `resolution` so every symbol is traceable to
                         the rule that admitted it.
  news_entity_runs       one row per (model_version, article): the watermark.
                         An article with zero entities is recorded too, or it
                         would be re-sent to the model every run for ever.

Both are ReplacingMergeTree, so a re-run after a crash rewrites the same keys
instead of duplicating them. Readers use FINAL.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping

DDL = (
    """
    CREATE TABLE IF NOT EXISTS news_entity_sentiment (
        content_hash     String,
        article_id       String,
        model_version    LowCardinality(String),
        scope            Enum8('stock' = 1, 'sector' = 2, 'market' = 3),
        symbol           LowCardinality(String),
        entity_span      String,
        span_start       UInt32,
        span_end         UInt32,
        evidence_text    String,
        polarity         Enum8('neg' = -1, 'neu' = 0, 'pos' = 1),
        pos_score        Float32,
        neg_score        Float32,
        neu_score        Float32,
        relevance        Float32,
        confidence       Float32,
        event_type       LowCardinality(String),
        severity         Enum8('low' = 1, 'medium' = 2, 'high' = 3, 'critical' = 4),
        resolution       LowCardinality(String),
        published_at     Nullable(DateTime64(3, 'Asia/Ho_Chi_Minh')),
        first_seen_at    DateTime64(3, 'Asia/Ho_Chi_Minh'),
        processed_at     DateTime64(3, 'Asia/Ho_Chi_Minh'),
        is_backfilled    UInt8,
        inserted_version UInt64
    )
    ENGINE = ReplacingMergeTree(inserted_version)
    PARTITION BY toYYYYMM(first_seen_at)
    ORDER BY (model_version, scope, symbol, first_seen_at, content_hash, span_start)
    """,
    """
    CREATE TABLE IF NOT EXISTS news_entity_runs (
        content_hash   String,
        model_version  LowCardinality(String),
        status         LowCardinality(String),
        attempts       UInt8,
        n_rows         UInt16,
        n_dropped      UInt16,
        n_accepted     UInt16,
        n_accepted_kept UInt16,
        error          String,
        seconds        Float32,
        processed_at   DateTime64(3, 'Asia/Ho_Chi_Minh')
    )
    ENGINE = ReplacingMergeTree(processed_at)
    ORDER BY (model_version, content_hash)
    """,
    # v2 recall counters, for a table created before them.
    "ALTER TABLE news_entity_runs ADD COLUMN IF NOT EXISTS n_accepted UInt16 AFTER n_dropped",
    "ALTER TABLE news_entity_runs ADD COLUMN IF NOT EXISTS n_accepted_kept UInt16 AFTER n_accepted",
)


class ClickHouseHttp:
    def __init__(self, host: str, user: str, password: str, database: str = "default",
                 port: int = 8123, timeout: float = 60.0) -> None:
        self.base = f"http://{host}:{port}/"
        self.auth = {"X-ClickHouse-User": user, "X-ClickHouse-Key": password}
        self.database = database
        self.timeout = timeout

    def _post(self, query: str, data: bytes = b"") -> bytes:
        params = urllib.parse.urlencode({
            "database": self.database,
            "query": query,
            "date_time_input_format": "best_effort",
            # The 2Gi pod has no server-side cap; never let this job be the OOM.
            "max_memory_usage": "400000000",
        })
        req = urllib.request.Request(self.base + "?" + params, data=data or None,
                                     headers=self.auth, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.read()

    def command(self, sql: str) -> None:
        self._post(sql)

    def rows(self, sql: str) -> list[dict]:
        out = self._post(sql.rstrip().rstrip(";") + " FORMAT JSONEachRow")
        return [json.loads(line) for line in out.decode().splitlines() if line]

    def insert(self, table: str, rows: Iterable[Mapping]) -> None:
        payload = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows)
        if payload:
            self._post(f"INSERT INTO {table} FORMAT JSONEachRow", payload.encode())

    def ensure_tables(self) -> None:
        for ddl in DDL:
            self.command(ddl)
