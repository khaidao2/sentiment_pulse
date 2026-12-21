"""SSI replies -> ClickHouse rows. Pure: no I/O, so every parse rule is a unit test.

SSI v3 returns every number as a string ('20300', '1672.03') and dates as
'YYYY/MM/DD'. A field it leaves empty ('' or None) becomes NULL here rather
than 0: a zero close is a price, a missing close is not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime

# SSI's own index codes. The UPCoM index is HNXUPCOMINDEX: "UPCOMINDEX" and
# "UPINDEX" answer 204 No Content.
INDICES = ("VNINDEX", "VN30", "VN100", "HNXINDEX", "HNX30", "HNXUPCOMINDEX")
MEMBER_INDICES = ("VN30", "HNX30")
# Index ETFs, synced for the broker's ETF card. Stored with is_index = 1: the
# flag means "not a single stock", so every stock universe (is_index = 0) and
# the model's training rows leave them out.
FUNDS = ("E1VFVN30", "FUEVFVND")


def _num(v: object) -> float | None:
    if v is None or v == "":
        return None
    return float(str(v).replace(",", ""))


def _int(v: object) -> int | None:
    f = _num(v)
    return None if f is None else int(f)


def _date(v: object) -> str | None:
    if v is None or v == "":
        return None
    s = str(v).strip()[:10].replace("/", "-")
    return date.fromisoformat(s).isoformat()


def ssi_day(d: date, end: bool = False) -> str:
    """The only date format /data/ohlc accepts: 'YYYY/MM/DD HH:mm:ss'."""
    return d.strftime("%Y/%m/%d") + (" 23:59:59" if end else " 00:00:00")


def security_row(r: Mapping[str, object], synced_at: datetime) -> dict:
    symbol = str(r["symbol"]).strip().upper()
    return {
        "symbol": symbol,
        "board": str(r.get("board") or ""),
        "stock_type": str(r.get("stockType") or ""),
        "name_vi": str(r.get("symbolNameVi") or "").strip(),
        "name_en": str(r.get("symbolNameEn") or "").strip(),
        "icb_code": str(r.get("icbCode") or ""),
        "icb_name": str(r.get("icbName") or ""),
        "lot_size": _int(r.get("lotSize")),
        "listed_share": _int(r.get("listedShare")),
        "first_trading_date": _date(r.get("firstTradingDate")),
        "last_trading_date": _date(r.get("lastTradingDate")),
        "cw_underlying": str(r.get("cwUnderlyingSymbol") or ""),
        "synced_at": synced_at.strftime("%Y-%m-%d %H:%M:%S"),
    }


def is_equity(row: Mapping[str, object]) -> bool:
    """Ordinary shares: the OHLCV universe and the alias candidates.

    Covered warrants (478 on HOSE) and ETFs/funds are excluded: news does not
    discuss them by code, and a CW code is a 8-character string anyway.
    """
    return row["stock_type"] == "Stock" and len(str(row["symbol"])) == 3 \
        and not row["cw_underlying"]


def member_rows(index_code: str, symbols: Iterable[str], as_of: date,
                synced_at: datetime) -> list[dict]:
    return [{"index_code": index_code, "symbol": s.strip().upper(),
             "as_of": as_of.isoformat(),
             "synced_at": synced_at.strftime("%Y-%m-%d %H:%M:%S")}
            for s in sorted(set(symbols))]


def bar_row(r: Mapping[str, object], ingested_at: datetime) -> dict | None:
    """One daily bar, or None when SSI sent a bar without a close."""
    close = _num(r.get("close"))
    day = _date(r.get("tradingDate"))
    if close is None or day is None:
        return None
    return {
        "symbol": str(r["symbol"]).strip().upper(),
        "trading_date": day,
        "open": _num(r.get("open")),
        "high": _num(r.get("high")),
        "low": _num(r.get("low")),
        "close": close,
        "volume": _int(r.get("volume")) or 0,
        "value": _num(r.get("value")) or 0.0,
        "is_index": 1 if str(r["symbol"]).upper() in (*INDICES, *FUNDS) else 0,
        "source": "ssi_v3",
        "ingested_at": ingested_at.strftime("%Y-%m-%d %H:%M:%S"),
    }


def sane(bar: Mapping[str, object]) -> bool:
    """Reject bars that would poison features: low > high, close outside [low, high]."""
    lo, hi, c = bar["low"], bar["high"], bar["close"]
    if lo is None or hi is None:
        return True
    return lo <= hi and lo <= c <= hi  # type: ignore[operator]
