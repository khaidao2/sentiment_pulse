"""The live book and its stream loop, with a scripted socket: no network."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import live
from live import LiveBook

ICT = timezone(timedelta(hours=7))
DAY = date(2026, 12, 14)  # a Monday


def trade(sym, p, o=None, h=None, low=None, v=None):
    data = {"s": sym, "p": p, "v": v, "o": o, "h": h, "l": low}
    return {"topic": f"trade.{sym}", "data": {k: x for k, x in data.items() if x is not None}}


def index(code, value, tq=None):
    return {"topic": f"trade.index.{code}", "data": {"s": code, "v": value, "tq": tq}}


def test_a_trade_tick_is_the_days_candle():
    book = LiveBook(DAY)
    book.apply(trade("HPG", "20250", o="20000", h="20300", low="19950", v="1200000"))
    assert book.bars["HPG"] == [20000, 20300, 19950, 20250, 1200000]
    doc = book.document(datetime(2026, 12, 14, 10, 0, tzinfo=ICT))
    assert doc == {"date": "2026-12-14", "updated": "2026-12-14 10:00:00",
                   "bars": {"HPG": [20000, 20300, 19950, 20250, 1200000]}}
    assert all(isinstance(x, int) for x in doc["bars"]["HPG"])


def test_word_prices_are_ignored():
    book = LiveBook(DAY)
    assert not book.apply(trade("VCB", "ATO", v="500"))
    assert book.bars == {} and not book.dirty


def test_ticks_without_day_fields_keep_the_running_open_high_low():
    book = LiveBook(DAY)
    for p in ("100", "104", "98", "101"):
        book.apply(trade("ABC", p))
    assert book.bars["ABC"][:4] == [100, 104, 98, 101]


def test_cumulative_volume_never_falls_on_an_out_of_order_tick():
    book = LiveBook(DAY)
    book.apply(trade("FPT", "48300", v="900"))
    book.apply(trade("FPT", "48200", v="850"))
    assert book.bars["FPT"][3:] == [48200, 900]


def test_index_ticks_build_open_high_low_from_the_level():
    book = LiveBook(DAY)
    for v in (1672.03, 1680.5, 1665.1, 1675.25):
        book.apply(index("VNINDEX", v, tq=1000))
    assert book.bars["VNINDEX"] == [1672.03, 1680.5, 1665.1, 1675.25, 1000]
    assert book.document(datetime(2026, 12, 14, 10, tzinfo=ICT))["bars"]["VNINDEX"][0] == 1672.03


def test_acks_and_unknown_topics_change_nothing():
    book = LiveBook(DAY)
    assert not book.apply({"method": "subscribe", "status": "ok"})
    assert not book.apply({"topic": "quote.VCB", "data": {"s": "VCB"}})
    assert not book.dirty


def test_in_session():
    assert live.in_session(datetime(2026, 12, 14, 9, 0, tzinfo=ICT))
    assert not live.in_session(datetime(2026, 12, 14, 15, 5, tzinfo=ICT))
    assert not live.in_session(datetime(2026, 12, 13, 10, 0, tzinfo=ICT))  # Sunday


def test_topics_cover_every_exchange_and_index():
    t = live.topics()
    assert {"trade.HOSE@*", "trade.HNX@*", "trade.UPCOM@*", "trade.index.VNINDEX"} <= set(t)


# --- the stream loop ------------------------------------------------------------

class FakeSocket:
    def __init__(self, frames, stop, then):
        self.frames, self.stop, self.then, self.sent = list(frames), stop, then, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def recv(self):
        if self.frames:
            return json.dumps(self.frames.pop(0))
        if self.then == "drop":
            raise ConnectionError("socket closed")
        self.stop.set()
        await asyncio.sleep(0)
        raise TimeoutError


def test_consume_resubscribes_with_a_fresh_token_after_a_drop():
    async def go():
        book, stop = LiveBook(DAY), asyncio.Event()
        sockets, headers, tokens = [], [], iter(["t1", "t2"])
        scripts = [([{"method": "subscribe", "status": "ok", "message": "Subscribed"},
                     trade("HPG", "20000", v="10")], "drop"),
                   ([trade("HPG", "20100", v="20")], "stop")]

        def connect(url, additional_headers, open_timeout):
            headers.append(additional_headers["Authorization"])
            frames, then = scripts[len(sockets)]
            sockets.append(FakeSocket(frames, stop, then))
            return sockets[-1]

        async def no_sleep(_):
            return None

        await live.consume(book, connect, lambda: next(tokens), stop, sleep=no_sleep)
        return book, sockets, headers

    book, sockets, headers = asyncio.run(go())
    assert headers == ["Bearer t1", "Bearer t2"]
    assert all(s.sent[0]["topics"] == live.topics() for s in sockets)
    assert book.bars["HPG"][3:] == [20100, 20]


def test_consume_raises_on_a_refused_subscription_and_retries():
    async def go():
        book, stop = LiveBook(DAY), asyncio.Event()
        calls = []

        def connect(url, additional_headers, open_timeout):
            calls.append(1)
            frames = [{"method": "subscribe", "status": "error", "message": "Unauthorized"}]
            return FakeSocket(frames, stop, "stop" if len(calls) > 1 else "drop")

        async def no_sleep(_):
            stop.set() if len(calls) > 1 else None

        await live.consume(book, connect, lambda: "t", stop, sleep=no_sleep)
        return calls

    assert len(asyncio.run(go())) == 2


class ListSink:
    def __init__(self):
        self.puts = []

    def put(self, key, body):
        self.puts.append((key, json.loads(body)))


def test_publish_writes_only_changes_and_once_more_at_the_end():
    async def go():
        book, stop, sink = LiveBook(DAY), asyncio.Event(), ListSink()
        now = lambda: datetime(2026, 12, 14, 10, tzinfo=ICT)  # noqa: E731
        task = asyncio.create_task(live.publish(book, sink, now, stop, every=0.01))
        book.apply(trade("VCB", "60000", v="1"))
        await asyncio.sleep(0.05)
        n_after_first = len(sink.puts)
        await asyncio.sleep(0.05)              # nothing changed: no new write
        book.apply(trade("VCB", "60100", v="2"))
        stop.set()
        written = await task
        return sink, n_after_first, written

    sink, n_after_first, written = asyncio.run(go())
    assert n_after_first == 1 and written == 2
    key, doc = sink.puts[-1]
    assert key == "ohlcv/1d/live.json" and doc["bars"]["VCB"][3] == 60100


def test_run_outside_the_session_opens_no_socket():
    def connect(*a, **k):
        raise AssertionError("no socket outside the session")

    stats = asyncio.run(live.run(ListSink(), lambda: "t",
                                 lambda: datetime(2026, 12, 13, 10, tzinfo=ICT), connect))
    assert stats == {"symbols": 0, "frames": 0, "published": 0}
