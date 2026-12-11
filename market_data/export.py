"""Trading-board export: ClickHouse -> one JSON per symbol for the stock-tv page.

    python run.py export --out-dir /tmp/board      # local files, for testing
    python run.py export                            # S3, bucket from STOCK_TV_BUCKET

Contract (read by stock-getting-it web/assets/app.js):

    ohlcv/1d/index.json  {updated, symbols: [{s, n, sec, b, c, d}]}
    ohlcv/1d/{SYM}.json  {s, n, sec, updated,
                          bars: [[date, open, high, low, close, volume], ...],
                          news: [[date, count, pos, neg], ...]}

`news` comes from features_daily at the end-of-day cutoff: stories per session
(syndicated copies merged), relevance x confidence weighted scores. Only
sessions that have a bar are kept, because the chart anchors markers to bars.

Every run writes every symbol: each one gains a bar per session, so there is
nothing to diff. ~1,500 PUTs a day cost about $0.01.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Protocol

from transform import INDICES

log = logging.getLogger("market_data.export")

PREFIX = "ohlcv/1d/"
SINCE = "2024-01-01"
# The page revalidates data within five minutes of a new export.
CACHE_CONTROL = "public, max-age=300"

BARS_SQL = f"""
select symbol,
       arraySort(x -> x.1, groupArray((toString(trading_date), open, high, low, close, volume))) as bars
from ohlcv_daily final
where trading_date >= '{SINCE}'
group by symbol
settings max_memory_usage = 400000000
"""

NEWS_SQL = f"""
select symbol,
       arraySort(x -> x.1, groupArray((toString(session_date), stock_news_count_lag0,
                                       round(stock_pos_score_lag0, 3), round(stock_neg_score_lag0, 3)))) as news
from features_daily
where cutoff_kind = 'eod' and stock_news_count_lag0 > 0 and session_date >= '{SINCE}'
group by symbol
"""

META_SQL = """
select s.symbol as symbol, s.name_vi as name, s.board as board, ifNull(x.sector_code, '') as sector
from (select symbol, any(name_vi) as name_vi, any(board) as board from ssi_securities final group by symbol) as s
left join symbol_sectors as x on x.symbol = s.symbol
settings join_use_nulls = 1
"""


class Store(Protocol):
    def rows(self, sql: str) -> list[dict]: ...


class Sink(Protocol):
    def put(self, key: str, body: bytes) -> None: ...


def _num(v):
    if v is None:
        return None
    f = float(v)
    return int(f) if f.is_integer() else f


def build(store: Store, updated: datetime) -> dict[str, dict]:
    """Every document to publish, keyed by object key."""
    bars = {r["symbol"]: r["bars"] for r in store.rows(BARS_SQL)}
    news = {r["symbol"]: r["news"] for r in store.rows(NEWS_SQL)}
    meta = {r["symbol"]: r for r in store.rows(META_SQL)}
    stamp = updated.strftime("%Y-%m-%d %H:%M")

    docs: dict[str, dict] = {}
    index = []
    for sym in sorted(bars):
        if sym not in meta and sym not in INDICES:
            continue  # bars for something SSI no longer lists
        rows = [[d, _num(o), _num(h), _num(lo), _num(c), int(v)] for d, o, h, lo, c, v in bars[sym]]
        if not rows:
            continue
        on_bar = {r[0] for r in rows}
        m = meta.get(sym, {})
        docs[f"{PREFIX}{sym}.json"] = {
            "s": sym,
            "n": m.get("name") or "",
            "sec": m.get("sector") or "",
            "updated": stamp,
            "bars": rows,
            "news": [[d, int(n), float(p), float(q)] for d, n, p, q in news.get(sym, []) if d in on_bar],
        }
        last, prev = rows[-1][4], rows[-2][4] if len(rows) > 1 else None
        index.append({
            "s": sym,
            "n": m.get("name") or "",
            "sec": m.get("sector") or "",
            "b": m.get("board") or ("INDEX" if sym in INDICES else ""),
            "c": last,
            "d": round((last / prev - 1) * 100, 2) if prev else None,
        })
    # Indices first in the picker, then tickers alphabetically.
    index.sort(key=lambda x: (x["s"] not in INDICES, x["s"]))
    docs[f"{PREFIX}index.json"] = {"updated": stamp, "symbols": index}
    return docs


def publish(docs: dict[str, dict], sink: Sink, workers: int = 8) -> int:
    def put(item):
        key, doc = item
        sink.put(key, json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode())

    # index.json last: the page never lists a symbol whose file is not there yet.
    items = sorted(docs.items(), key=lambda kv: kv[0].endswith("index.json"))
    body, index = items[:-1], items[-1:]
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(put, body))
    for item in index:
        put(item)
    return len(items)


class DirSink:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put(self, key: str, body: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


class S3Sink:
    """PutObject only: the publisher IAM user can do nothing else."""

    def __init__(self, bucket: str, region: str, client=None,
                 cache_control: str = CACHE_CONTROL):
        self.cache_control = cache_control
        if client is None:
            import boto3  # only the S3 path needs it

            client = boto3.client("s3", region_name=region)
        self.bucket, self.client = bucket, client

    def put(self, key: str, body: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body,
                               ContentType="application/json", CacheControl=self.cache_control)


def sink_from_env(out_dir: str | None, cache_control: str = CACHE_CONTROL) -> Sink:
    if out_dir:
        return DirSink(out_dir)
    bucket = os.environ.get("STOCK_TV_BUCKET")
    if not bucket:
        raise SystemExit("export: set --out-dir or STOCK_TV_BUCKET (plus AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY)")
    return S3Sink(bucket, os.environ.get("AWS_REGION", "ap-southeast-1"),
                  cache_control=cache_control)


def run(store: Store, sink: Sink, updated: datetime) -> dict[str, int]:
    docs = build(store, updated)
    n = publish(docs, sink)
    stats = {"objects": n, "symbols": n - 1}
    log.info("export %s", stats)
    return stats
