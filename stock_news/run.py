"""Per-stock news headlines from cafef, labelled for their effect on the price.

Why a second news path: `news_entity_sentiment` (DAG 3) reads full articles from
three RSS feeds and only exists since 2026-11-29, too short to train on. cafef
keeps a per-stock headline list back to 2009-2013, so headlines can be
backfilled for ten years and labelled the same way every day after.

Two tables (ClickHouse, ReplacingMergeTree, read with FINAL):
  stock_headlines        symbol, published_at, title, url (one row per symbol+url)
  stock_headline_labels  symbol, url, model_version, score (-1/0/1), labelled_at

Labelling: the lab gateway's Qwen model, thinking disabled, 20 headlines per
call, reply {"s": {"<index>": -1|0|1}}. A batch whose reply misses an index is
split in half and retried, down to single headlines; a headline that still gets
no answer stays unlabelled (no row), never guessed.

    python -m stock_news.run crawl --symbols FPT,HPG [--since 2016-01-01]
    python -m stock_news.run label [--limit 5000] [--since 2019-01-01]
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

LIST_URL = ("https://cafef.vn/du-lieu/Ajax/Events_RelatedNews_New.aspx?symbol={sym}&floorID=0"
            "&configID=0&PageIndex={page}&PageSize=30&Type=2")
MODEL_VERSION = "headline-v1"
BATCH = 20
ITEM = re.compile(r'<span class="timeTitle">\s*(\d{2}/\d{2}/\d{4} \d{2}:\d{2})\s*</span>.*?'
                  r"class='docnhanhTitle'\s+href=\"([^\"]+)\"\s+title=\"([^\"]*)\"", re.S)

DDL = (
    """CREATE TABLE IF NOT EXISTS stock_headlines (
        symbol LowCardinality(String), published_at DateTime('Asia/Ho_Chi_Minh'),
        title String, url String, source LowCardinality(String) DEFAULT 'cafef',
        ingested_at DateTime64(3) DEFAULT now64(3))
       ENGINE = ReplacingMergeTree(ingested_at) ORDER BY (symbol, url)""",
    """CREATE TABLE IF NOT EXISTS stock_headline_labels (
        symbol LowCardinality(String), url String, model_version LowCardinality(String),
        score Int8, labelled_at DateTime64(3) DEFAULT now64(3))
       ENGINE = ReplacingMergeTree(labelled_at) ORDER BY (symbol, url, model_version)""",
)


def parse_page(text: str) -> list[dict]:
    out = []
    for ts, href, title in ITEM.findall(text):
        url = "https://cafef.vn" + href.split("?")[0] if href.startswith("/") else href.split("?")[0]
        out.append({"published_at": datetime.strptime(ts, "%d/%m/%Y %H:%M"),
                    "title": html.unescape(title).strip(), "url": url})
    return out


def _get(url: str, tries: int = 5) -> str:
    for a in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            return urllib.request.urlopen(req, timeout=40).read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(3 * (a + 1))
    raise RuntimeError(f"gave up on {url}")


def crawl_symbol(sym: str, since: datetime, get=_get, pause: float = 0.5,
                 max_pages: int = 200) -> list[dict]:
    """Newest first; stop at the first page older than `since` or an empty page."""
    rows: list[dict] = []
    for page in range(1, max_pages + 1):
        items = parse_page(get(LIST_URL.format(sym=urllib.parse.quote(sym), page=page)))
        if not items:
            break
        rows += [dict(r, symbol=sym) for r in items if r["published_at"] >= since]
        if items[-1]["published_at"] < since:
            break
        time.sleep(pause)
    return rows


# --- labelling ------------------------------------------------------------------------------
def prompt(sym: str, titles: list[str]) -> str:
    lines = "\n".join(f"{i}. {t}" for i, t in enumerate(titles))
    return ("/no_think\nEach line is a Vietnamese news headline about the listed stock "
            f"{sym}. Give each headline's likely effect on {sym}'s share price: -1 (negative), "
            "0 (neutral or routine filing) or 1 (positive). Reply JSON only, one entry per "
            'index: {"s": {"0": 1, "1": 0, ...}}\n' + lines)


def parse_reply(text: str, n: int) -> dict[int, int]:
    """Indices answered with a valid score; anything else is left out."""
    try:
        obj = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except ValueError:
        return {}
    s = obj.get("s") if isinstance(obj, dict) else None
    if isinstance(s, list):            # an unindexed list is ambiguous unless complete
        s = {str(i): v for i, v in enumerate(s)} if len(s) == n else {}
    out = {}
    for k, v in (s or {}).items():
        if str(k).isdigit() and int(k) < n and v in (-1, 0, 1):
            out[int(k)] = int(v)
    return out


class Gateway:
    def __init__(self, endpoint: str, model: str, key: str = "", timeout: float = 240.0):
        self.url, self.model, self.key, self.timeout = endpoint.rstrip("/") + "/chat/completions", model, key, timeout

    def __call__(self, text: str) -> str:
        body = {"model": self.model, "temperature": 0, "max_tokens": 1024,
                "messages": [{"role": "user", "content": text}],
                "chat_template_kwargs": {"enable_thinking": False}}
        for a in range(4):
            try:
                req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
                    "Content-Type": "application/json", "Authorization": "Bearer " + self.key})
                d = json.loads(urllib.request.urlopen(req, timeout=self.timeout).read())
                return d["choices"][0]["message"]["content"] or ""
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
            time.sleep(5 * (a + 1))
        return ""


def label_batch(sym: str, titles: list[str], ask) -> dict[int, int]:
    got = parse_reply(ask(prompt(sym, titles)), len(titles))
    if len(got) == len(titles) or len(titles) == 1:
        return got
    mid = len(titles) // 2
    left = label_batch(sym, titles[:mid], ask)
    right = label_batch(sym, titles[mid:], ask)
    return {**left, **{i + mid: v for i, v in right.items()}}


# --- jobs -----------------------------------------------------------------------------------
def _ch():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from news_nlp.clickhouse import ClickHouseHttp
    ch = ClickHouseHttp(host=os.environ["CLICKHOUSE_HOST"], user=os.environ.get("CLICKHOUSE_USER", "clickhouse"),
                        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
                        database=os.environ.get("CLICKHOUSE_DB", "default"))
    for ddl in DDL:
        ch.command(ddl)
    return ch


def run_crawl(symbols: list[str], since: datetime, workers: int = 3) -> None:
    ch = _ch()

    def one(sym):
        try:
            rows = crawl_symbol(sym, since)
        except Exception as exc:  # noqa: BLE001
            print(f"crawl {sym} failed: {exc}", file=sys.stderr, flush=True)
            return 0
        ch.insert("stock_headlines", [dict(r, published_at=r["published_at"].strftime("%Y-%m-%d %H:%M:%S"))
                                      for r in rows])
        return len(rows)

    with ThreadPoolExecutor(workers) as ex:
        for sym, n in zip(symbols, ex.map(one, symbols), strict=True):
            print(f"crawl {sym}: {n}", file=sys.stderr, flush=True)


def run_label(limit: int, workers: int = 4, since: str = "2016-01-01") -> None:
    ch = _ch()
    ask = Gateway(os.environ["LLM_ENDPOINT"], os.environ["LLM_MODEL"], os.environ.get("LLM_API_KEY", ""))
    todo = ch.rows(f"""SELECT h.symbol AS symbol, h.url AS url, any(h.title) AS title
        FROM stock_headlines AS h FINAL
        LEFT ANTI JOIN (SELECT symbol, url FROM stock_headline_labels FINAL
                        WHERE model_version = '{MODEL_VERSION}') AS l USING (symbol, url)
        WHERE h.published_at >= toDateTime('{datetime.fromisoformat(since):%Y-%m-%d %H:%M:%S}', 'Asia/Ho_Chi_Minh')
        GROUP BY symbol, url ORDER BY symbol, url LIMIT {int(limit)}""")
    batches, cur = [], []
    for r in todo:
        if cur and (len(cur) == BATCH or cur[0]["symbol"] != r["symbol"]):
            batches.append(cur)
            cur = []
        cur.append(r)
    if cur:
        batches.append(cur)
    t0, done = time.time(), 0

    def one(batch):
        got = label_batch(batch[0]["symbol"], [r["title"] for r in batch], ask)
        rows = [{"symbol": batch[i]["symbol"], "url": batch[i]["url"], "model_version": MODEL_VERSION,
                 "score": s} for i, s in got.items()]
        if rows:
            ch.insert("stock_headline_labels", rows)
        return len(batch), len(rows)

    with ThreadPoolExecutor(workers) as ex:
        for _n, k in ex.map(one, batches):
            done += k
            if done // 1000 != (done - k) // 1000:
                print(f"labelled {done}/{len(todo)} in {time.time() - t0:.0f}s", file=sys.stderr, flush=True)
    print(f"labelled {done}/{len(todo)} in {time.time() - t0:.0f}s", file=sys.stderr, flush=True)


def main(argv=None) -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crawl")
    c.add_argument("--symbols", required=True, help="comma list, or @file with one per line")
    c.add_argument("--since", default="2016-01-01")
    c.add_argument("--workers", type=int, default=3)
    lb = sub.add_parser("label")
    lb.add_argument("--limit", type=int, default=5000)
    lb.add_argument("--workers", type=int, default=4)
    lb.add_argument("--since", default="2016-01-01", help="label only headlines published on or after this date")
    a = p.parse_args(argv)
    if a.cmd == "crawl":
        if a.symbols.startswith("@"):
            with open(a.symbols[1:]) as fh:
                syms = fh.read().split()
        else:
            syms = a.symbols.split(",")
        run_crawl([s.strip().upper() for s in syms if s.strip()], datetime.fromisoformat(a.since), a.workers)
    else:
        run_label(a.limit, a.workers, a.since)


if __name__ == "__main__":
    main()
