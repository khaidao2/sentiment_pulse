"""The job loop against an in-memory store: watermark, budget, failure rate."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

from aliases import load_seed
from run import MAX_ATTEMPTS, failure_rate, is_outage, pending_sql, process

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


class SsiStore(FakeStore):
    """Answers the three alias queries the way ClickHouse would."""

    def __init__(self, ssi_ready: bool):
        super().__init__([])
        self.ssi_ready = ssi_ready

    def rows(self, sql: str) -> list[dict]:
        if "FROM security_aliases" in sql:
            seed = Path(__file__).resolve().parents[2] / "dbt" / "seeds" / "security_aliases.csv"
            import csv
            with seed.open(encoding="utf-8") as f:
                return list(csv.DictReader(f))
        if not self.ssi_ready:
            raise urllib.error.HTTPError("x", 404, "UNKNOWN_TABLE", {}, None)
        if "ssi_index_members" in sql:
            return [{"symbol": "BSR"}]
        return [{"symbol": "BSR", "name_vi": "Công ty Cổ phần Lọc hóa dầu Bình Sơn",
                 "icb_code": "0533", "first_trading_date": None, "last_trading_date": ""}]


def test_aliases_fall_back_to_the_seed_before_dag2_has_run():
    from run import load_aliases
    cold = load_aliases(SsiStore(ssi_ready=False))
    warm = load_aliases(SsiStore(ssi_ready=True))
    assert len(cold) == len(ALIASES)
    assert {a.symbol for a in warm} - {a.symbol for a in cold} == {"BSR"}
    assert any(a.alias_norm == "lọc hóa dầu bình sơn" for a in warm)


def test_processed_at_is_ict_wall_time():
    # news_entity_* columns are DateTime64(3, 'Asia/Ho_Chi_Minh'): a naive
    # string is read as ICT, so it must be ICT, not UTC.
    from datetime import UTC, datetime, timedelta

    import run as job
    stamped = datetime.strptime(job._now(), "%Y-%m-%d %H:%M:%S.%f")
    ict_now = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=7)
    assert abs((stamped - ict_now).total_seconds()) < 5


def test_a_truncated_reply_parks_the_article_and_is_not_an_outage():
    from llm import ReplyTruncated

    def oversized(system: str, user: str) -> str:
        raise ReplyTruncated("reply hit max_tokens=4096")

    calls = iter([oversized, vcb, vcb])

    def complete(system: str, user: str) -> str:
        return next(calls)(system, user)

    store = FakeStore([art(1), art(2), art(3)])
    stats = process(store, ALIASES, complete, "m", clock=iter(range(100)).__next__)
    assert (stats["ok"], stats["failed"], stats["parked"]) == (2, 0, 1)
    assert failure_rate(stats) == 0.0
    [parked] = [r for r in store.inserted["news_entity_runs"] if r["status"] == "failed"]
    assert parked["attempts"] == MAX_ATTEMPTS
    assert parked["error"].startswith("ReplyTruncated")


def test_budget_spent_mid_article_writes_nothing_and_stops_the_run():
    from llm import RunBudgetSpent

    calls = iter([vcb, None])

    def complete(system: str, user: str) -> str:
        fn = next(calls)
        if fn is None:
            raise RunBudgetSpent("10s left")
        return fn(system, user)

    store = FakeStore([art(1), art(2), art(3)])
    stats = process(store, ALIASES, complete, "m", clock=iter(range(100)).__next__)
    assert (stats["ok"], stats["failed"], stats["skipped_budget"]) == (1, 0, 2)
    assert [r["content_hash"] for r in store.inserted["news_entity_runs"]] == [art(1)["content_hash"]]
    assert failure_rate(stats) == 0.0


def _stats(ok: int, failed: int) -> dict[str, int]:
    return {"ok": ok, "failed": failed, "parked": 0, "skipped_budget": 0}


def test_one_failure_among_two_articles_is_not_an_outage():
    # The 2026-12-17 10:25 run: two chunked articles fit the budget, one 408.
    assert failure_rate(_stats(1, 1)) == 0.5
    assert not is_outage(_stats(1, 1))
    assert not is_outage(_stats(0, 1))


def test_a_real_outage_still_fails_the_run():
    assert is_outage(_stats(0, 2))
    assert is_outage(_stats(3, 2))
    assert is_outage(_stats(0, 10))


def test_a_low_rate_is_never_an_outage():
    assert not is_outage(_stats(30, 2))
