"""Today's candle for every symbol, near real time, for the stock-tv board.

    python run.py live          # stream until the session ends, publish to S3
    python run.py live --out-dir /tmp/board

SSI FastConnect v3 streams trades over a WebSocket. Measured 2026-12-11: the
data-only token (apiKey + apiSecret, no OTP) is accepted, so this keeps the
package's rule that nothing here sends an otp or a transactionId.

  trade.<EXCHANGE>@*   every trade on HOSE, HNX and UPCOM. A tick carries the
                       day's open/high/low (o/h/l), the last price (p) and the
                       day's cumulative volume (v), so one tick is the candle.
  trade.index.<CODE>   index ticks: the level (v) and the day's quantity (tq).
                       The open, high and low are kept from the ticks seen.

Every PUBLISH_SECONDS, if anything changed, the book is written to
ohlcv/1d/live.json ({date, updated, bars: {SYM: [o, h, l, c, v]}}) with a
short cache; the page merges it into the daily candles. DAG 2 still writes the
official bar at 15:10, so nothing here is stored for training: a lost tick
costs a few seconds of freshness, not data.

Runs as a CronJob from 08:50 ICT on weekdays and exits at SESSION_END. A
dropped socket reconnects with backoff and a fresh token; the book survives
the reconnect, so the day's open is not lost.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Any

from transform import INDICES

log = logging.getLogger("market_data.live")

STREAM_URL = "wss://stream.ssi.com.vn/ws/v3"
EXCHANGES = ("HOSE", "HNX", "UPCOM")
LIVE_KEY = "ohlcv/1d/live.json"
CACHE_CONTROL = "public, max-age=15"
PUBLISH_SECONDS = 15
SESSION_START = time(8, 45)
SESSION_END = time(15, 5)
MAX_BACKOFF = 60


def topics() -> list[str]:
    return ([f"trade.{x}@*" for x in EXCHANGES]
            + [f"trade.index.{code}" for code in INDICES])


def _num(x: Any) -> float | None:
    """A price; None for words such as ATO/ATC and for anything else unparsable."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _int(x: Any) -> int | None:
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


def _clean(v: float) -> int | float:
    return int(v) if float(v).is_integer() else round(v, 2)


class LiveBook:
    """The day's candle per symbol, built from stream frames."""

    def __init__(self, day: date):
        self.day = day
        self.bars: dict[str, list[float]] = {}
        self.dirty = False
        self.frames = 0

    def apply(self, frame: dict) -> bool:
        topic = str(frame.get("topic") or "").lower()
        data = frame.get("data")
        if not isinstance(data, dict):
            return False
        self.frames += 1
        if topic.startswith("trade.index."):
            return self._update(data.get("s"), None, None, None, _num(data.get("v")),
                                _int(data.get("tq")))
        if topic.startswith("trade."):
            return self._update(data.get("s"), _num(data.get("o")), _num(data.get("h")),
                                _num(data.get("l")), _num(data.get("p")), _int(data.get("v")))
        return False

    def _update(self, sym: Any, o: float | None, h: float | None, low: float | None,
                last: float | None, vol: int | None) -> bool:
        if not sym or last is None:
            return False
        sym = str(sym).upper()
        prev = self.bars.get(sym)
        o = o if o is not None else (prev[0] if prev else last)
        highs = [x for x in (h, last, prev[1] if prev else None) if x is not None]
        lows = [x for x in (low, last, prev[2] if prev else None) if x is not None]
        # Cumulative volume never falls; an out-of-order tick must not shrink it.
        vol = max(vol or 0, int(prev[4]) if prev else 0)
        bar = [o, max(highs), min(lows), last, vol]
        if bar != prev:
            self.bars[sym] = bar
            self.dirty = True
        return True

    def document(self, now: datetime) -> dict:
        return {
            "date": self.day.isoformat(),
            "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
            "bars": {s: [_clean(b[0]), _clean(b[1]), _clean(b[2]), _clean(b[3]), int(b[4])]
                     for s, b in sorted(self.bars.items())},
        }


def in_session(now: datetime) -> bool:
    return now.weekday() < 5 and SESSION_START <= now.time() < SESSION_END


async def consume(book: LiveBook, connect: Callable, token: Callable[[], str],
                  stop: asyncio.Event, url: str = STREAM_URL,
                  sleep: Callable = asyncio.sleep) -> None:
    """Keep one subscribed socket open until `stop`, reconnecting with backoff."""
    backoff = 1
    while not stop.is_set():
        try:
            async with connect(url, additional_headers={"Authorization": f"Bearer {token()}"},
                               open_timeout=20) as ws:
                await ws.send(json.dumps({"method": "subscribe", "channel": "DATA",
                                          "topics": topics()}))
                backoff = 1
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5)
                    except TimeoutError:
                        continue
                    frame = json.loads(raw)
                    if frame.get("method") and frame.get("status") not in (None, "ok"):
                        raise RuntimeError(f"stream refused: {str(frame)[:200]}")
                    if frame.get("method"):
                        log.info("stream: %s", frame.get("message"))
                        continue
                    book.apply(frame)
        except Exception as exc:  # noqa: BLE001 - any drop is a reconnect
            if stop.is_set():
                break
            log.warning("stream dropped (%s: %s); reconnecting in %ss",
                        type(exc).__name__, str(exc)[:200], backoff)
            await sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)


async def publish(book: LiveBook, sink, now: Callable[[], datetime], stop: asyncio.Event,
                  every: float = PUBLISH_SECONDS) -> int:
    """Write live.json whenever the book changed; once more when stopping."""
    written = 0
    while True:
        stopping = stop.is_set()
        if book.dirty:
            book.dirty = False
            body = json.dumps(book.document(now()), separators=(",", ":")).encode()
            try:
                sink.put(LIVE_KEY, body)
                written += 1
            except Exception as exc:  # noqa: BLE001 - next tick retries
                book.dirty = True
                log.warning("publish failed: %s", exc)
        if stopping:
            return written
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=every)


async def run(sink, token: Callable[[], str], now: Callable[[], datetime],
              connect: Callable | None = None) -> dict[str, int]:
    start = now()
    if not in_session(start):
        log.info("outside the trading session (%s); nothing to do", start)
        return {"symbols": 0, "frames": 0, "published": 0}
    if connect is None:
        import websockets

        connect = websockets.connect
    book = LiveBook(start.date())
    stop = asyncio.Event()
    end = datetime.combine(start.date(), SESSION_END, tzinfo=start.tzinfo)

    async def timer() -> None:
        await asyncio.sleep(max(0.0, (end - now()).total_seconds()))
        stop.set()

    tasks = [asyncio.create_task(consume(book, connect, token, stop)),
             asyncio.create_task(timer())]
    written = await publish(book, sink, now, stop)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return {"symbols": len(book.bars), "frames": book.frames, "published": written}
