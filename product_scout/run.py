"""Product scout: score new candidates with DeepSeek, then report the best.

    python run.py score     # gold_product_candidates -> product_scores
    python run.py report    # product_scores -> Telegram, recorded in product_reports
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import criteria
import message
from clients import ClickHouse, DeepSeek, send_telegram

log = logging.getLogger("product_scout")

BATCH = 10          # products per model call
MAX_PRODUCTS = 200  # per run: a ceiling on daily spend, not a target
REPORT_SIZE = 5

# Round-robin over the queries, so a capped run still covers every category.
UNSCORED = """
select c.product_id as product_id, title, query, price_max_usd, weight_g, query_supplier_count
from gold_product_candidates as c
where c.product_id not in (
    select product_id from product_scores where model_version = {model:String})
order by row_number() over (partition by query order by days_seen desc, product_id), query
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


def score(db, llm) -> int:
    products = db.rows(UNSCORED, model=llm.model, limit=str(MAX_PRODUCTS))
    done = 0
    for start in range(0, len(products), BATCH):
        batch = products[start:start + BATCH]
        estimates = criteria.parse_reply(llm(criteria.SYSTEM, criteria.prompt(batch)), len(batch))
        # Written per batch: a crash keeps what is paid for, and an entry the
        # model got wrong stays unscored and is retried by the next run.
        db.insert("product_scores", [
            {**criteria.assess(batch[i], e), "model_version": llm.model}
            for i, e in estimates.items()
        ])
        done += len(estimates)
        log.info("scored %d of %d", done, len(products))
    if products and not done:
        raise RuntimeError("the model returned no usable estimate for any product")
    return done


def report(db, model: str, send, today) -> int:
    picks = criteria.pick(db.rows(REPORTABLE, model=model), REPORT_SIZE)
    totals = db.rows(TOTALS, model=model)[0]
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
    if argv == ["score"]:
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
