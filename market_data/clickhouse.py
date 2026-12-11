"""ClickHouse over HTTP (port 8123), stdlib only, plus the tables DAG 2 owns.

The client is a copy of news_nlp/clickhouse.py's, on purpose: each image ships
its own directory, and a shared module would need a build context above both.

  ssi_securities     one row per symbol, latest sync wins. Every board and
                     type, so the alias model and the universe filter decide
                     what they need.
  ssi_index_members  a dated snapshot per sync. Index membership changes
                     twice a year; keeping every snapshot lets a backtest ask
                     "was HPG in VN30 on that day" without survivorship bias.
  ohlcv_daily        one bar per (symbol, trading_date); a re-sync replaces.
                     Prices are VND for stocks and points for indices.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping

DDL = (
    """
    CREATE TABLE IF NOT EXISTS ssi_securities (
        symbol              String,
        board               LowCardinality(String),
        stock_type          LowCardinality(String),
        name_vi             String,
        name_en             String,
        icb_code            LowCardinality(String),
        icb_name            String,
        lot_size            Nullable(UInt32),
        listed_share        Nullable(UInt64),
        first_trading_date  Nullable(Date),
        last_trading_date   Nullable(Date),
        cw_underlying       String,
        synced_at           DateTime('Asia/Ho_Chi_Minh')
    )
    ENGINE = ReplacingMergeTree(synced_at)
    ORDER BY symbol
    """,
    """
    CREATE TABLE IF NOT EXISTS ssi_index_members (
        index_code  LowCardinality(String),
        symbol      String,
        as_of       Date,
        synced_at   DateTime('Asia/Ho_Chi_Minh')
    )
    ENGINE = ReplacingMergeTree(synced_at)
    ORDER BY (index_code, as_of, symbol)
    """,
    """
    CREATE TABLE IF NOT EXISTS ohlcv_daily (
        symbol        LowCardinality(String),
        trading_date  Date,
        open          Nullable(Float64),
        high          Nullable(Float64),
        low           Nullable(Float64),
        close         Float64,
        volume        UInt64,
        value         Float64,
        is_index      UInt8,
        source        LowCardinality(String),
        ingested_at   DateTime('Asia/Ho_Chi_Minh')
    )
    ENGINE = ReplacingMergeTree(ingested_at)
    PARTITION BY toYear(trading_date)
    ORDER BY (symbol, trading_date)
    """,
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
        payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        if payload:
            self._post(f"INSERT INTO {table} FORMAT JSONEachRow", payload.encode())

    def ensure_tables(self) -> None:
        for ddl in DDL:
            self.command(ddl)
