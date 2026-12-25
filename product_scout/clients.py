"""ClickHouse, DeepSeek and Telegram over HTTP, stdlib only.

ClickHouse and the chat client are cut-down copies of news_nlp's, on purpose:
each image ships on its own, as market_data/clickhouse.py explains.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping

DDL = (
    """
    CREATE TABLE IF NOT EXISTS product_scores (
        product_id     String,
        model_version  LowCardinality(String),
        cost_usd       Float64,
        landed_usd     Float64,
        retail_usd     Float64,
        margin         Float64,
        weight_g       UInt32,
        problem        UInt8,
        evergreen      UInt8,
        upsell         UInt8,
        demand         UInt8,
        saturation     UInt8,
        problem_solved String,
        upsell_idea    String,
        risk           String,
        score          Float64,
        passed         Bool,
        failed         Array(LowCardinality(String)),
        scored_at      DateTime('UTC') DEFAULT now()
    )
    ENGINE = ReplacingMergeTree(scored_at)
    ORDER BY (product_id, model_version)
    """,
    """
    CREATE TABLE IF NOT EXISTS product_reports (
        product_id  String,
        reported_at DateTime('UTC') DEFAULT now()
    )
    ENGINE = ReplacingMergeTree(reported_at)
    ORDER BY product_id
    """,
    "ALTER TABLE product_scores ADD COLUMN IF NOT EXISTS demand_index Nullable(Float64)",
    "ALTER TABLE product_scores ADD COLUMN IF NOT EXISTS crowding Nullable(Float64)",
    """
    CREATE TABLE IF NOT EXISTS product_trends (
        query        String,
        demand_index Float64,
        fetched_at   DateTime('UTC') DEFAULT now()
    )
    ENGINE = ReplacingMergeTree(fetched_at)
    ORDER BY query
    """,
)
RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class ClickHouse:
    def __init__(self, host: str, user: str, password: str, port: int = 8123) -> None:
        self._base = f"http://{host}:{port}/"
        self._auth = {"X-ClickHouse-User": user, "X-ClickHouse-Key": password}

    def _post(self, query: str, data: bytes | None = None, **params: str) -> str:
        args = {"query": query, "max_memory_usage": "400000000",
                "output_format_json_quote_64bit_integers": "0",
                **{f"param_{k}": v for k, v in params.items()}}
        req = urllib.request.Request(self._base + "?" + urllib.parse.urlencode(args), data=data,
                                     headers=self._auth, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"ClickHouse: {exc.read().decode()[:500]}") from exc

    def ensure_tables(self) -> None:
        for ddl in DDL:
            self._post(ddl)

    def rows(self, sql: str, **params: str) -> list[dict]:
        out = self._post(sql + " FORMAT JSONEachRow", **params)
        return [json.loads(line) for line in out.splitlines() if line]

    def insert(self, table: str, rows: Iterable[Mapping]) -> None:
        payload = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
        if payload:
            self._post(f"INSERT INTO {table} FORMAT JSONEachRow", payload.encode())


class DeepSeek:
    def __init__(self, api_key: str, model: str, endpoint: str = "https://api.deepseek.com",
                 attempts: int = 3, sleep=time.sleep) -> None:
        self.model = model
        self._url = endpoint.rstrip("/") + "/chat/completions"
        self._key = api_key
        self._attempts = attempts
        self._sleep = sleep

    def __call__(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            "max_tokens": 8192,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }).encode()
        req = urllib.request.Request(self._url, data=body, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self._key}"})
        for attempt in range(1, self._attempts + 1):
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    return json.load(resp)["choices"][0]["message"]["content"] or ""
            except urllib.error.HTTPError as exc:
                if exc.code not in RETRY_STATUS or attempt == self._attempts:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == self._attempts:
                    raise
            self._sleep(5 * 2 ** (attempt - 1))
        raise AssertionError("unreachable")


def send_telegram(token: str, chat_id: str, html: str) -> None:
    body = json.dumps({"chat_id": chat_id, "text": html, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": True}}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                 headers={"Content-Type": "application/json"})
    # The URL holds the token, so no exception that quotes it may escape.
    try:
        with urllib.request.urlopen(req, timeout=30):
            return
    except urllib.error.HTTPError as exc:
        reason = f"HTTP {exc.code}: {exc.read().decode()[:300]}"
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        reason = type(exc).__name__
    raise RuntimeError(f"Telegram refused the report: {reason}")
