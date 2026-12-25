"""Product scout: score new candidates with DeepSeek, then report the best.

    python run.py trends    # Google Trends -> product_trends, per search category
    python run.py score     # gold_product_candidates -> product_scores
    python run.py report    # product_scores -> Telegram, recorded in product_reports
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import criteria
import message
from clients import ClickHouse, DeepSeek, send_telegram
from trends import ANCHOR, GoogleTrends, TrendsUnavailable

log = logging.getLogger("product_scout")

BATCH = 10          # products per model call
MAX_PRODUCTS = 200  # per run: a ceiling on daily spend, not a target
REPORT_SIZE = 5
MAX_TRENDS = 10     # per run: Google answered 429 after 12 categories in a row

SHOPS = Path(__file__).with_name("shops.json")   # made by scripts/count_shops.py

STALE_TRENDS = """
select query, max(t.fetched_at) as last_fetch
from gold_product_candidates as c left join product_trends as t on t.query = c.query
group by c.query as query
having last_fetch < now() - interval 14 day
order by last_fetch, query
limit {limit:UInt32}
"""

# Categories with measured demand first: a verdict is final, so guess late.
# Then round-robin over the queries, so a capped run still covers every category.
UNSCORED = """
select c.product_id as product_id, title, query, price_max_usd, weight_g, query_supplier_count
from gold_product_candidates as c
where c.product_id not in (
    select product_id from product_scores where model_version = {model:String})
order by query in (select query from product_trends) desc,
         row_number() over (partition by query order by days_seen desc, product_id), query
limit {limit:UInt32}
"""

# Products that pass, plus near misses (one failed criterion), which fill the
# report on days when few pass. message.py labels them.
REPORTABLE = """
select c.product_id as product_id, c.title as title, c.query as query, c.url as url,
       c.moq as moq, c.moq_unit as moq_unit, s.* except (product_id)
from product_scores as s final
inner join gold_product_candidates as c on c.product_id = s.product_id
where length(s.failed) <= 1 and s.model_version = {model:String}
  and s.product_id not in (select product_id from product_reports)
"""

TOTALS = """
select count() as scored, countIf(passed) as passed from product_scores final
where scored_at >= now() - interval 1 day and model_version = {model:String}
"""


def version(model: str) -> str:
    return f"{model}/{criteria.VERSION}"


def refresh_trends(db, fetch) -> int:
    """Demand per category, a few categories per run. Never raises when Google refuses: the
    last known value stays, and a category without one falls back to the model."""
    queries = [r["query"] for r in db.rows(STALE_TRENDS, limit=str(MAX_TRENDS))]
    for done, query in enumerate(queries):
        try:
            index = fetch(query)
        except TrendsUnavailable as exc:
            log.error("Google Trends stopped at %d of %d categories: %s", done, len(queries), exc)
            return done
        db.insert("product_trends", [{"query": query, "demand_index": index}])
        log.info("demand index %.1f | %s", index, query)
    return len(queries)


def score(db, llm) -> int:
    products = db.rows(UNSCORED, model=version(llm.model), limit=str(MAX_PRODUCTS))
    trends = {r["query"]: r["demand_index"]
              for r in db.rows("select query, demand_index from product_trends final")}
    shops = json.loads(SHOPS.read_text())["counts"]
    products = [
        {**p, "demand_index": trends.get(p["query"]),
         "crowding": criteria.crowding(shops.get(p["query"]), shops[ANCHOR], trends.get(p["query"]))}
        for p in products
    ]
    done = 0
    for start in range(0, len(products), BATCH):
        batch = products[start:start + BATCH]
        estimates = criteria.parse_reply(llm(criteria.SYSTEM, criteria.prompt(batch)), len(batch))
        # Written per batch: a crash keeps what is paid for, and an entry the
        # model got wrong stays unscored and is retried by the next run.
        db.insert("product_scores", [
            {**criteria.assess(batch[i], e), "model_version": version(llm.model)}
            for i, e in estimates.items()
        ])
        done += len(estimates)
        log.info("scored %d of %d", done, len(products))
    if products and not done:
        raise RuntimeError("the model returned no usable estimate for any product")
    return done


def report(db, model: str, send, today) -> int:
    picks = criteria.pick(db.rows(REPORTABLE, model=version(model)), REPORT_SIZE)
    totals = db.rows(TOTALS, model=version(model))[0]
    send(message.render(today, picks, totals["scored"], totals["passed"]))
    # After the send: a failed message leaves the products reportable.
    db.insert("product_reports", [{"product_id": p["product_id"]} for p in picks])
    return len(picks)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    env = os.environ
    db = ClickHouse(env["CLICKHOUSE_HOST"], env.get("CLICKHOUSE_USER", "clickhouse"),
                    env["CLICKHOUSE_PASSWORD"])
    model = env.get("LLM_MODEL", "deepseek-flash")
    db.ensure_tables()
    if argv == ["trends"]:
        log.info("%d categories refreshed", refresh_trends(db, GoogleTrends()))
    elif argv == ["score"]:
        log.info("%d products scored", score(db, DeepSeek(env["DEEPSEEK_API_KEY"], model)))
    elif argv == ["report"]:
        today = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        sent = report(db, model, lambda html: send_telegram(
            env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], html), today)
        log.info("report sent with %d products", sent)
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
