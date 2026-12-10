"""MinioSink dead-letters records that do not fit the schema, and only those.

The vnnews sink crash-looped 28 times on one schema mismatch (2026-12-10): a
record the Arrow schema rejects failed every flush, so nothing behind it landed.
With a dead letter wired, a poison pill costs one record. An unreachable store
must still stop the sink, because a dead-letter topic must never swallow outages.
"""

from __future__ import annotations

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from api_crawler.shared.adapters import minio_sink as minio_sink_mod
from api_crawler.shared.adapters.minio_sink import MinioSink
from api_crawler.shared.ports.dead_letter import IDeadLetter

SCHEMA = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=True),
    ]
)


class FakeMinio:
    def __init__(self, *_, **__) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put = False

    def bucket_exists(self, _bucket: str) -> bool:
        return True

    def put_object(self, _bucket, key, data, length, content_type):  # noqa: ARG002
        if self.fail_put:
            raise ConnectionError("minio unreachable")
        self.objects[key] = data.read()


class FakeDeadLetter(IDeadLetter):
    def __init__(self, fail: bool = False) -> None:
        self.queued: list[tuple[dict, str]] = []
        self.stored: list[tuple[dict, str]] = []
        self.fail = fail

    def send(self, record: dict, reason: str) -> None:
        self.queued.append((record, reason))

    def flush(self) -> None:
        if self.fail:
            raise RuntimeError("dlt down")
        self.stored += self.queued
        self.queued = []


@pytest.fixture
def make_sink(monkeypatch):
    monkeypatch.setattr(minio_sink_mod, "Minio", FakeMinio)

    def _make(dead_letter: IDeadLetter | None = None) -> MinioSink:
        return MinioSink(
            "http://minio:9000", "k", "s", "raw", "vnnews", schema=SCHEMA, dead_letter=dead_letter
        )

    return _make


def _rows(sink: MinioSink) -> list[dict]:
    rows: list[dict] = []
    for payload in sink._client.objects.values():
        rows += pq.read_table(pa.BufferReader(payload)).to_pylist()
    return rows


GOOD = [{"id": "a", "title": "x"}, {"id": "b", "title": None}]
POISON = {"id": None, "title": "no id"}  # id is non-nullable


def _fill(sink: MinioSink, records: list[dict]) -> None:
    for r in records:
        sink.add(r)


def test_clean_batch_writes_everything_and_dead_letters_nothing(make_sink):
    dlt = FakeDeadLetter()
    sink = make_sink(dlt)
    _fill(sink, GOOD)
    assert sink.flush() == 2
    assert _rows(sink) == GOOD
    assert dlt.stored == []


def test_poison_pill_is_dead_lettered_and_the_rest_lands(make_sink):
    dlt = FakeDeadLetter()
    sink = make_sink(dlt)
    _fill(sink, [GOOD[0], POISON, GOOD[1]])
    # The count covers every record, so SinkService commits the offsets.
    assert sink.flush() == 3
    assert _rows(sink) == GOOD
    assert [r for r, _ in dlt.stored] == [POISON]
    assert dlt.stored[0][1].startswith("ArrowInvalid")


def test_all_poison_writes_no_object_but_still_counts(make_sink):
    dlt = FakeDeadLetter()
    sink = make_sink(dlt)
    _fill(sink, [POISON, POISON])
    assert sink.flush() == 2
    assert sink._client.objects == {}
    assert len(dlt.stored) == 2


def test_without_a_dead_letter_a_poison_pill_still_raises(make_sink):
    sink = make_sink(None)
    _fill(sink, [GOOD[0], POISON])
    with pytest.raises(pa.ArrowInvalid):
        sink.flush()


def test_dead_letter_failure_raises_before_anything_is_written(make_sink):
    sink = make_sink(FakeDeadLetter(fail=True))
    _fill(sink, [GOOD[0], POISON])
    with pytest.raises(RuntimeError, match="dlt down"):
        sink.flush()
    assert sink._client.objects == {}


def test_store_outage_is_not_dead_lettered(make_sink):
    dlt = FakeDeadLetter()
    sink = make_sink(dlt)
    sink._client.fail_put = True
    _fill(sink, GOOD)
    with pytest.raises(ConnectionError):
        sink.flush()
    assert dlt.stored == [] and dlt.queued == []
