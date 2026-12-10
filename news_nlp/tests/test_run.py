"""The job loop against an in-memory store: watermark, budget, failure rate."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

from aliases import load_seed
from run import MAX_ATTEMPTS, failure_rate, pending_sql, process

ALIASES = load_seed(Path(__file__).resolve().parents[2] / "dbt" / "seeds" / "security_aliases.csv")


class FakeStore:
    def __init__(self, articles: list[dict]) -> None:
        self.articles = articles
        self.inserted: dict[str, list[dict]] = {}

    def rows(self, sql: str) -> list[dict]:
        return self.articles

    def insert(self, table: str, rows: list[dict]) -> None:
        self.inserted.setdefault(table, []).extend(rows)


def art(i: int, title: str = "VCB lãi lớn") -> dict:
    return {"content_hash": f"{i:064d}", "article_id": f"a{i}", "title": title,
            "body_text": "", "published_at": "2026-12-10 09:00:00.000",
            "first_seen_at": "2026-12-10 09:05:00.000", "attempts": 0}


def vcb(system: str, user: str) -> str:
    return json.dumps({"entities": [{
        "scope": "stock", "symbol": "VCB", "pos_score": 0.8, "neg_score": 0.1,
        "neu_score": 0.1, "relevance": 0.9, "confidence": 0.9}]})


def test_every_article_gets_a_run_marker_even_with_zero_entities():
    store = FakeStore([art(1), art(2, title="Thời tiết hôm nay")])
    stats = process(store, ALIASES, vcb, "m", clock=iter(range(100)).__next__)
    assert stats["ok"] == 2
    runs = {r["content_hash"][-1]: r for r in store.inserted["news_entity_runs"]}
    assert runs["1"]["n_rows"] == 1 and runs["2"]["n_rows"] == 0
    assert all(r["status"] == "ok" and r["attempts"] == 1 for r in runs.values())
    [row] = store.inserted["news_entity_sentiment"]
    assert row["symbol"] == "VCB" and row["first_seen_at"].startswith("2026-12-10")


def test_a_failed_article_is_recorded_and_the_run_continues():
    calls = iter([urllib.error.URLError("refused"), None])

    def flaky(system: str, user: str) -> str:
        exc = next(calls)
        if exc:
            raise exc
        return vcb(system, user)

    store = FakeStore([art(1), art(2)])
    stats = process(store, ALIASES, flaky, "m", clock=iter(range(100)).__next__)
    assert (stats["ok"], stats["failed"]) == (1, 1)
    failed = [r for r in store.inserted["news_entity_runs"] if r["status"] == "failed"]
    assert failed[0]["error"].startswith("URLError")
    assert failure_rate(stats) == 0.5


def test_budget_stops_early_and_leaves_the_rest_pending():
    store = FakeStore([art(i) for i in range(5)])
    ticks = iter([0, 0, 0, 10, 10, 10, 10, 999, 999])  # t0, then (check, start, end) per article
    stats = process(store, ALIASES, vcb, "m", budget=100, clock=ticks.__next__)
    assert stats["ok"] == 2 and stats["skipped_budget"] == 3


def test_dry_run_writes_nothing(capsys):
    store = FakeStore([art(1)])
    process(store, ALIASES, vcb, "m", write=False, clock=iter(range(100)).__next__)
    assert store.inserted == {}
    assert '"symbol": "VCB"' in capsys.readouterr().out


def test_pending_query_scopes_the_watermark_to_the_model_version():
    sql = pending_sql("llm-x-v1", 10)
    assert "model_version = 'llm-x-v1'" in sql
    assert f"< {MAX_ATTEMPTS}" in sql and "!= 'ok'" in sql
    assert "ORDER BY a.first_seen_at DESC" in sql
