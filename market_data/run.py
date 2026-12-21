"""DAG 2 `ssi_ohlcv_sync`: SSI reference data and daily bars into ClickHouse.

    python run.py securities                 # all boards + VN30/HNX30 membership
    python run.py ohlcv                      # last --days (default 10) for the universe
    python run.py ohlcv --since 2016-01-01   # backfill; one call per 1000 bars
    python run.py export [--out-dir DIR]     # trading-board JSON to S3 (see export.py)

The universe is every ordinary share in ssi_securities plus the indices in
transform.INDICES. A ten-day window on every run, not one day: a missed run,
a holiday or an SSI correction to yesterday's bar heals on the next run, and
ohlcv_daily (ReplacingMergeTree) keeps the newest copy of each bar.

SSI SERVES ADJUSTED PRICES. /data/ohlc returns bars back-adjusted for splits,
bonus shares and dividends as of the day of the call (FPT 2024-06-12, a 15%
bonus issue, shows no drop). Stored history therefore goes stale at every new
corporate action. Each daily run compares the bars it re-reads with the stored
copies of the same days; when SSI has rescaled them, the symbol's whole
history from OHLCV_HISTORY_START (default 2016-01-01) is reloaded.

FAILURE IS PER SYMBOL. One symbol's error is logged and counted; the task
fails only when more than MAX_FAILURE_RATE of symbols fail, which is an
outage (auth, network) rather than a delisted code.

Env: SSI_API_KEY / SSI_API_SECRET, CLICKHOUSE_HOST / _USER / _PASSWORD / _DB / _PORT
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from transform import (
    FUNDS,
    INDICES,
    MEMBER_INDICES,
    bar_row,
    is_equity,
    member_rows,
    sane,
    security_row,
    ssi_day,
)

log = logging.getLogger("market_data")
ICT = ZoneInfo("Asia/Ho_Chi_Minh")
BOARDS = ("HOSE", "HNX", "UPCOM")
MAX_FAILURE_RATE = 0.10
PAGE = 1000
HISTORY_START = date.fromisoformat(os.environ.get("OHLCV_HISTORY_START", "2016-01-01"))
READJUST_TOLERANCE = 0.002   # 0.2%: above any rounding of SSI's adjusted prices


class Api(Protocol):
    def get(self, path: str, **params): ...


class Store(Protocol):
    def rows(self, sql: str) -> list[dict]: ...
    def insert(self, table: str, rows: list[dict]) -> None: ...


def _now() -> datetime:
    return datetime.now(ICT).replace(tzinfo=None)


def sync_securities(api: Api, store: Store, today: date) -> dict[str, int]:
    now = _now()
    rows = [security_row(r, now) for b in BOARDS
            for r in api.get("data/securitiesByBoard", board=b)]
    if len(rows) < 1000:
        # A partial reply would shrink the universe silently; refuse it.
        raise RuntimeError(f"only {len(rows)} securities returned; expected ~2,200")
    store.insert("ssi_securities", rows)
    stats = {"securities": len(rows), "equities": sum(is_equity(r) for r in rows)}
    for idx in MEMBER_INDICES:
        members = [str(r["symbol"]) for r in api.get("data/securitiesByBoard", index=idx)]
        store.insert("ssi_index_members", member_rows(idx, members, today, now))
        stats[idx] = len(members)
    return stats


def universe(store: Store) -> list[str]:
    eq = store.rows(
        "SELECT symbol FROM ssi_securities FINAL "
        "WHERE stock_type = 'Stock' AND length(symbol) = 3 AND cw_underlying = '' "
        "ORDER BY symbol")
    return list(INDICES) + list(FUNDS) + [r["symbol"] for r in eq]


def _fetch(api: Api, sym: str, start: date, end: date) -> list:
    bars = []
    page = 1
    while True:
        data = api.get("data/ohlc", symbol=sym, timeFrame="1d", pageSize=PAGE,
                       pageIndex=page, **{"from": ssi_day(start), "to": ssi_day(end, end=True)})
        if not isinstance(data, list):
            raise TypeError(f"expected a list of bars, got {type(data).__name__}")
        bars.extend(data)
        if len(data) < PAGE:
            return bars
        page += 1


def stored_closes(store: Store, start: date, end: date) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for r in store.rows(
            "SELECT symbol, toString(trading_date) AS d, close FROM ohlcv_daily FINAL "
            f"WHERE trading_date >= '{start.isoformat()}' AND trading_date <= '{end.isoformat()}'"):
        out.setdefault(r["symbol"], {})[r["d"]] = float(r["close"])
    return out


def readjustment(fresh: list[dict], stored: dict[str, float]) -> float | None:
    """The factor SSI rescaled this symbol's stored bars by, or None.

    The newest overlapping day is left out (SSI may still correct it), and at
    least two days must agree, so one corrected bar is not read as a rescale.
    """
    days = sorted(d for d in (r["trading_date"] for r in fresh) if d in stored)[:-1]
    by_day = {r["trading_date"]: r["close"] for r in fresh}
    ratios = sorted(by_day[d] / stored[d] for d in days if stored[d] > 0)
    if len(ratios) < 2:
        return None
    mid = ratios[len(ratios) // 2]
    if abs(mid - 1) <= READJUST_TOLERANCE:
        return None
    if any(abs(r / mid - 1) > READJUST_TOLERANCE for r in ratios):
        return None
    return mid


def sync_ohlcv(api: Api, store: Store, symbols: list[str], start: date,
               end: date, readjust: bool = False) -> dict[str, int]:
    """readjust: compare with stored bars and reload a rescaled symbol's history."""
    now = _now()
    stats = {"symbols": len(symbols), "ok": 0, "failed": 0, "bars": 0, "rejected": 0,
             "readjusted": 0}
    stored = stored_closes(store, start, end) if readjust else {}
    for sym in symbols:
        try:
            bars = _fetch(api, sym, start, end)
            # Parsing is inside the isolation too: one malformed reply must cost
            # one symbol, not the run (UPCOMINDEX did, on the first backfill).
            rows = [r for r in (bar_row(b, now) for b in bars) if r is not None]
            factor = readjustment(rows, stored.get(sym, {})) if readjust else None
            if factor is not None:
                log.info("%s rescaled by SSI (x%.4f): reloading from %s", sym, factor,
                         HISTORY_START)
                bars = _fetch(api, sym, HISTORY_START, end)
                rows = [r for r in (bar_row(b, now) for b in bars) if r is not None]
                stats["readjusted"] += 1
        except Exception as exc:  # noqa: BLE001 - per-symbol isolation is the point
            stats["failed"] += 1
            log.warning("%s failed: %s", sym, exc)
            continue
        good = [r for r in rows if sane(r)]
        stats["rejected"] += len(bars) - len(good)
        store.insert("ohlcv_daily", good)
        stats["ok"] += 1
        stats["bars"] += len(good)
    return stats


def failure_rate(stats: dict[str, int]) -> float:
    return stats["failed"] / stats["symbols"] if stats.get("symbols") else 0.0


def main(argv: list[str] | None = None) -> int:
    from clickhouse import ClickHouseHttp
    from ssi import SsiClient

    p = argparse.ArgumentParser()
    p.add_argument("what", choices=["securities", "ohlcv", "export", "live"])
    p.add_argument("--out-dir", help="export/live: write files here instead of S3")
    p.add_argument("--days", type=int, default=10)
    p.add_argument("--since", type=date.fromisoformat)
    p.add_argument("--symbols", help="comma-separated; default: the whole universe")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.what == "live":
        # Needs SSI and S3 only: the official bar still comes from DAG 2.
        import asyncio

        import export
        import live

        api = SsiClient(os.environ["SSI_API_KEY"], os.environ["SSI_API_SECRET"])
        sink = export.sink_from_env(args.out_dir, cache_control=live.CACHE_CONTROL)
        stats = asyncio.run(live.run(sink, api.token, lambda: datetime.now(ICT)))
        log.info("live %s", stats)
        return 0

    store = ClickHouseHttp(os.environ["CLICKHOUSE_HOST"],
                           os.environ.get("CLICKHOUSE_USER", "clickhouse"),
                           os.environ.get("CLICKHOUSE_PASSWORD", ""),
                           os.environ.get("CLICKHOUSE_DB", "default"),
                           int(os.environ.get("CLICKHOUSE_PORT", "8123")))
    if args.what == "export":
        import export

        export.run(store, export.sink_from_env(args.out_dir), _now())
        return 0

    api = SsiClient(os.environ["SSI_API_KEY"], os.environ["SSI_API_SECRET"])
    store.ensure_tables()
    today = datetime.now(ICT).date()

    if args.what == "securities":
        log.info("securities %s", sync_securities(api, store, today))
        return 0

    symbols = args.symbols.split(",") if args.symbols else universe(store)
    start = args.since or today - timedelta(days=args.days)
    stats = sync_ohlcv(api, store, symbols, start, today, readjust=args.since is None)
    log.info("ohlcv %s..%s %s", start, today, stats)
    if failure_rate(stats) > MAX_FAILURE_RATE:
        log.error("%.0f%% of symbols failed: treating the run as an outage",
                  100 * failure_rate(stats))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
