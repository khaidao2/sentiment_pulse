"""DAG 3 `news_entity_sentiment`: label new articles with entity-level sentiment.

    python run.py              # process pending articles, write results
    python run.py --dry-run    # process up to --limit, print rows, write nothing

Lessons carried over from reverse_etl/match_jobs_ai.py, which hit each one:

  * WATERMARK IN THE TARGET. news_entity_runs records every article processed
    under a model_version, including ones with zero entities, so a re-run
    never re-asks the model and a new model_version reprocesses everything
    side by side without touching old rows.
  * COMMIT PER ARTICLE. Rows and the run marker are written after each
    article, so a pod killed mid-run keeps its progress.
  * RUN BUDGET under the DAG's execution_timeout, so a slow CPU model ends
    the run green with partial coverage instead of being killed red.
  * FAILURE IS PER ARTICLE; the run fails only above MAX_FAILURE_RATE. An
    article that fails MAX_ATTEMPTS times is parked, not retried for ever.
  * RECALL IS GATED. Of the stocks the guard accepted on its own, the run fails
    if the model wrote rows for fewer than MIN_RECALL (once MIN_RECALL_BASE
    are counted): v1 kept about one in three tickers of a market wrap.

Newest articles first: features read the last sessions, so a backlog is
worked from the end that matters.

Env:
  CLICKHOUSE_HOST / CLICKHOUSE_USER / CLICKHOUSE_PASSWORD / CLICKHOUSE_DB
  LLM_ENDPOINT / LLM_MODEL / LLM_API_KEY  (any OpenAI-compatible endpoint; the
  DAG feeds the lab AI gateway's Qwen from ai-gateway-credentials)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

from aliases import Alias, aliases_from_rows, aliases_from_ssi
from extract import Complete, extract, model_version
from pydantic import ValidationError

log = logging.getLogger("news_nlp")

MAX_ARTICLES_PER_RUN = 60
RUN_BUDGET_SECONDS = 25 * 60   # the DAG runs every 30 min with a 28 min timeout
MAX_FAILURE_RATE = 0.25
MAX_ATTEMPTS = 3
MIN_RECALL = 0.8
MIN_RECALL_BASE = 50

_RETRYABLE = (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError,
              ValidationError)


class Store(Protocol):
    def rows(self, sql: str) -> list[dict]: ...
    def insert(self, table: str, rows: list[dict]) -> None: ...


def pending_sql(version: str, limit: int) -> str:
    v = version.replace("'", "")
    return f"""
        SELECT a.content_hash AS content_hash, a.article_id AS article_id,
               a.title AS title, a.body_text AS body_text,
               toString(a.published_at) AS published_at,
               toString(a.first_seen_at) AS first_seen_at,
               coalesce(r.attempts, 0) AS attempts
        FROM silver_news_articles AS a
        LEFT JOIN (
            SELECT content_hash, status, attempts
            FROM news_entity_runs FINAL WHERE model_version = '{v}'
        ) AS r ON r.content_hash = a.content_hash
        WHERE coalesce(r.status, '') != 'ok' AND coalesce(r.attempts, 0) < {MAX_ATTEMPTS}
        ORDER BY a.first_seen_at DESC
        LIMIT {int(limit)}
        SETTINGS join_use_nulls = 1
    """


def _day(article: dict) -> date:
    stamp = article.get("published_at") or article["first_seen_at"]
    return date.fromisoformat(str(stamp)[:10])


#: The columns are DateTime64(3, 'Asia/Ho_Chi_Minh') and a naive string is read in
#: the column's zone, so the stamp is ICT wall time (UTC+7, no DST); a UTC
#: string here stored every processed_at 7 hours early.
ICT = timezone(timedelta(hours=7))


def _now() -> str:
    return datetime.now(ICT).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def process(store: Store, aliases: list[Alias], complete: Complete, model: str, *,
            limit: int = MAX_ARTICLES_PER_RUN, budget: float = RUN_BUDGET_SECONDS,
            write: bool = True, clock=time.monotonic) -> dict[str, int]:
    version = model_version(model)
    articles = store.rows(pending_sql(version, limit))
    stats = {"pending": len(articles), "ok": 0, "failed": 0, "rows": 0, "dropped": 0,
             "accepted": 0, "accepted_kept": 0, "skipped_budget": 0}
    t0 = clock()
    for i, a in enumerate(articles):
        if clock() - t0 > budget:
            stats["skipped_budget"] = len(articles) - i
            log.info("run budget spent; %d articles left for the next run", len(articles) - i)
            break
        started = clock()
        run = {"content_hash": a["content_hash"], "model_version": version,
               "attempts": int(a.get("attempts") or 0) + 1, "n_rows": 0, "n_dropped": 0,
               "n_accepted": 0, "n_accepted_kept": 0, "error": "", "status": "ok"}
        try:
            out = extract(content_hash=a["content_hash"], article_id=a["article_id"],
                          title=a.get("title"), body=a.get("body_text"), published=_day(a),
                          aliases=aliases, complete=complete, model=model)
        except _RETRYABLE as exc:
            run.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
            stats["failed"] += 1
            log.warning("article %s failed: %s", a["content_hash"][:12], run["error"])
        else:
            rows = [_row(r.model_dump(), a) for r in out.rows]
            run.update(n_rows=len(rows), n_dropped=sum(out.dropped.values()),
                       n_accepted=out.n_accepted, n_accepted_kept=out.n_accepted_kept)
            stats["accepted"] += out.n_accepted
            stats["accepted_kept"] += out.n_accepted_kept
            stats["ok"] += 1
            stats["rows"] += len(rows)
            stats["dropped"] += run["n_dropped"]
            if write:
                store.insert("news_entity_sentiment", rows)
            else:
                for r in rows:
                    print(json.dumps(r, ensure_ascii=False))
        run.update(seconds=round(clock() - started, 2), processed_at=_now())
        if write:
            store.insert("news_entity_runs", [run])
    return stats


def _row(entity: dict, article: dict) -> dict:
    return {
        **entity,
        "published_at": article.get("published_at") or None,
        "first_seen_at": article["first_seen_at"],
        "processed_at": _now(),
        "is_backfilled": 0,
        "inserted_version": time.time_ns() // 1_000_000,
    }


SSI_EQUITIES_SQL = """
    SELECT symbol, name_vi, icb_code,
           toString(first_trading_date) AS first_trading_date,
           toString(last_trading_date) AS last_trading_date
    FROM ssi_securities FINAL
    WHERE stock_type = 'Stock' AND length(symbol) = 3 AND cw_underlying = ''
"""
VN30_SQL = """
    SELECT symbol FROM ssi_index_members FINAL
    WHERE index_code = 'VN30'
      AND as_of = (SELECT max(as_of) FROM ssi_index_members WHERE index_code = 'VN30')
"""


def load_aliases(store: Store) -> list[Alias]:
    """The curated seed, plus SSI's equity list when DAG 2 has synced it.

    Before the first ssi_ohlcv_sync run the SSI tables do not exist; the guard
    then runs on the seed alone rather than failing the DAG.
    """
    seed = aliases_from_rows(store.rows("SELECT * FROM security_aliases"))
    try:
        securities = store.rows(SSI_EQUITIES_SQL)
        vn30 = [r["symbol"] for r in store.rows(VN30_SQL)]
    except Exception as exc:  # noqa: BLE001 - a missing table is the expected cold start
        log.warning("SSI securities unavailable (%s); using the seed aliases only", exc)
        return seed
    for r in securities:  # ClickHouse renders a NULL Date as an empty string or \N
        for k in ("first_trading_date", "last_trading_date"):
            if r.get(k) in ("", "\\N", None):
                r[k] = None
    return aliases_from_ssi(securities, vn30, seed)


def failure_rate(stats: dict[str, int]) -> float:
    done = stats["ok"] + stats["failed"]
    return stats["failed"] / done if done else 0.0


def recall(stats: dict[str, int]) -> float | None:
    """Share of guard-accepted stocks that got a row; None below MIN_RECALL_BASE."""
    if stats["accepted"] < MIN_RECALL_BASE:
        return None
    return stats["accepted_kept"] / stats["accepted"]


def main(argv: list[str] | None = None) -> int:
    from clickhouse import ClickHouseHttp
    from llm import OpenAICompatible

    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int, default=MAX_ARTICLES_PER_RUN)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    store = ClickHouseHttp(
        host=os.environ["CLICKHOUSE_HOST"],
        user=os.environ.get("CLICKHOUSE_USER", "clickhouse"),
        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
        database=os.environ.get("CLICKHOUSE_DB", "default"),
    )
    model = os.environ["LLM_MODEL"]
    complete = OpenAICompatible(os.environ["LLM_ENDPOINT"], model,
                                os.environ.get("LLM_API_KEY", ""))
    store.ensure_tables()
    aliases = load_aliases(store)
    stats = process(store, aliases, complete, model, limit=args.limit,
                    write=not args.dry_run)
    log.info("model_version=%s %s", model_version(model), stats)
    if failure_rate(stats) > MAX_FAILURE_RATE:
        log.error("failure rate %.0f%% is above %.0f%%: treating the run as an outage",
                  100 * failure_rate(stats), 100 * MAX_FAILURE_RATE)
        return 1
    r = recall(stats)
    if r is not None and r < MIN_RECALL:
        log.error("recall %.0f%% of %d guard-accepted stocks is below %.0f%%: the model is "
                  "dropping candidates", 100 * r, stats["accepted"], 100 * MIN_RECALL)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
