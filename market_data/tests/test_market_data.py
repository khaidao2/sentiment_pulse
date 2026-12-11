"""DAG 2 against scripted SSI replies and an in-memory store."""

from __future__ import annotations

import ast
import io
import json
import urllib.error
from datetime import date, datetime
from pathlib import Path

import pytest
import run
from ssi import SsiClient, SsiError
from transform import bar_row, is_equity, sane, security_row, ssi_day

NOW = datetime(2026, 12, 10, 15, 30)
PKG = Path(__file__).resolve().parents[1]


def sec(symbol, stock_type="Stock", cw=None, board="HOSE"):
    return {"symbol": symbol, "symbolNameVi": f"Công ty Cổ phần {symbol}", "board": board,
            "stockType": stock_type, "lotSize": "100", "listedShare": "6800000",
            "icbCode": "1757", "icbName": "Thép", "firstTradingDate": "",
            "lastTradingDate": "", "cwUnderlyingSymbol": cw}


def bar(sym="HPG", d="2026/12/10", o="19950", h="20250", lo="19800", c="20200"):
    return {"symbol": sym, "tradingDate": d, "open": o, "high": h, "low": lo, "close": c,
            "volume": "13361500", "value": "269902300000"}


# --- transform ----------------------------------------------------------------

def test_strings_become_numbers_and_dates():
    r = bar_row(bar(), NOW)
    assert (r["trading_date"], r["close"], r["volume"], r["is_index"]) == \
        ("2026-12-10", 20200.0, 13361500, 0)
    assert bar_row(bar("VNINDEX", c="1672.03"), NOW)["is_index"] == 1


def test_missing_close_is_no_bar_and_empty_fields_are_null():
    assert bar_row(bar(c=""), NOW) is None
    r = security_row(sec("HPG"), NOW)
    assert r["first_trading_date"] is None and r["lot_size"] == 100


def test_insane_bars_are_rejected():
    assert sane(bar_row(bar(), NOW))
    assert not sane(bar_row(bar(lo="21000"), NOW))      # low above high
    assert not sane(bar_row(bar(c="30000"), NOW))       # close above high


def test_equity_filter_drops_warrants_and_funds():
    rows = [security_row(s, NOW) for s in (
        sec("HPG"), sec("CHPG2501", "CoveredWarrant", "HPG"), sec("E1VFVN30", "ETF"),
        sec("FUEVFVND", "Fund"))]
    assert [r["symbol"] for r in rows if is_equity(r)] == ["HPG"]


def test_ohlc_date_format_is_the_one_ssi_accepts():
    assert ssi_day(date(2026, 12, 1)) == "2026/12/01 00:00:00"
    assert ssi_day(date(2026, 12, 10), end=True) == "2026/12/10 23:59:59"


# --- job ------------------------------------------------------------------------

class FakeApi:
    def __init__(self, boards=None, fail=(), pages=None):
        self.boards = boards or {}
        self.fail = set(fail)
        self.pages = pages or {}
        self.calls: list[tuple[str, dict]] = []

    def get(self, path, **q):
        self.calls.append((path, q))
        if path == "data/securitiesByBoard":
            return self.boards.get(q.get("board") or q.get("index"), [])
        if q["symbol"] in self.fail:
            raise SsiError("HTTP 500")
        return self.pages.get((q["symbol"], q["pageIndex"]), [bar(q["symbol"])])


class FakeStore:
    def __init__(self, universe=()):
        self.universe = universe
        self.inserted: dict[str, list] = {}

    def rows(self, sql):
        return [{"symbol": s} for s in self.universe]

    def insert(self, table, rows):
        self.inserted.setdefault(table, []).extend(rows)


def test_securities_sync_writes_every_board_and_index_snapshot():
    many = [sec(f"A{i:02d}") for i in range(600)]
    api = FakeApi({"HOSE": many, "HNX": many[:300], "UPCOM": many[:200],
                   "VN30": [{"symbol": "HPG"}, {"symbol": "VCB"}], "HNX30": [{"symbol": "SHS"}]})
    store = FakeStore()
    stats = run.sync_securities(api, store, date(2026, 12, 10))
    assert stats["securities"] == 1100 and stats["VN30"] == 2
    vn30 = [r for r in store.inserted["ssi_index_members"] if r["index_code"] == "VN30"]
    assert {r["as_of"] for r in vn30} == {"2026-12-10"}


def test_a_short_securities_reply_is_refused():
    with pytest.raises(RuntimeError, match="only 3 securities"):
        run.sync_securities(FakeApi({"HOSE": [sec("HPG"), sec("VCB"), sec("FPT")]}),
                            FakeStore(), date(2026, 12, 10))


def test_universe_puts_indices_first():
    assert run.universe(FakeStore(["HPG"]))[:2] == ["VNINDEX", "VN30"]
    assert run.universe(FakeStore(["HPG"]))[-1] == "HPG"


def test_ohlcv_isolates_failures_and_pages():
    full = [bar("HPG", d=f"2024/01/{1 + i % 28:02d}") for i in range(run.PAGE)]
    api = FakeApi(fail={"BAD"}, pages={("HPG", 1): full, ("HPG", 2): [bar("HPG")]})
    store = FakeStore()
    stats = run.sync_ohlcv(api, store, ["HPG", "BAD", "VCB"], date(2024, 1, 1), date(2026, 12, 10))
    assert (stats["ok"], stats["failed"], stats["bars"]) == (2, 1, run.PAGE + 2)
    assert [q["pageIndex"] for p, q in api.calls if q.get("symbol") == "HPG"] == [1, 2]
    assert run.failure_rate(stats) == pytest.approx(1 / 3)


# --- client -----------------------------------------------------------------------

class ScriptedClient(SsiClient):
    def __init__(self, replies):
        super().__init__("k", "s", sleep=lambda s: None, clock=lambda: 0.0)
        self.replies = list(replies)
        self.auths = 0

    def _open(self, req):
        if req.full_url.endswith("/auth/token"):
            self.auths += 1
            body = json.loads(req.data)
            assert set(body) == {"apiKey", "apiSecret"}, "never send otp: data-only token"
            return {"data": {"accessToken": f"t{self.auths}"}}
        r = self.replies.pop(0)
        if isinstance(r, int):
            raise urllib.error.HTTPError(req.full_url, r, "x", {}, io.BytesIO(b"{}"))
        return r


def test_client_unwraps_data_and_reauths_on_401():
    c = ScriptedClient([401, {"code": 200, "data": [1, 2]}])
    assert c.get("data/ohlc", symbol="HPG") == [1, 2]
    assert c.auths == 2


def test_client_retries_429_then_gives_up():
    assert ScriptedClient([429, [3]]).get("data/x") == [3]
    with pytest.raises(SsiError, match="HTTP 403"):
        ScriptedClient([403]).get("data/x")


def test_no_module_can_request_a_trading_token():
    # String constants only: the docstrings name these fields to forbid them.
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
                and n.body and isinstance(n.body[0], ast.Expr)}
        consts = {n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs}
        assert not consts & {"otp", "transactionId", "requestOtp"}, path.name


def test_pure_modules_do_no_io_and_image_ships_every_module():
    tree = ast.parse((PKG / "transform.py").read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
        {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not mods & {"urllib", "urllib.request", "clickhouse", "ssi", "socket"}
    copy = next(line for line in (PKG / "Dockerfile").read_text().splitlines()
                if line.startswith("COPY ") and ".py" in line)
    assert {p.name for p in PKG.glob("*.py")} <= set(copy.split()[1:-1])


def test_no_content_is_an_empty_list():
    assert ScriptedClient([{"code": 204, "msg": "No Content"}]).get("data/ohlc") == []


def test_a_malformed_reply_costs_one_symbol_not_the_run():
    class OddApi(FakeApi):
        def get(self, path, **q):
            if q.get("symbol") == "ODD":
                return {"code": 200, "msg": "unexpected"}
            if q.get("symbol") == "BAD":
                return [{"symbol": "BAD", "close": "1", "tradingDate": "not a date"}]
            return super().get(path, **q)

    stats = run.sync_ohlcv(OddApi(), FakeStore(), ["ODD", "BAD", "HPG"], date(2026, 12, 1),
                           date(2026, 12, 10))
    assert (stats["ok"], stats["failed"]) == (1, 2)


def test_index_codes_are_the_ones_ssi_serves():
    from transform import INDICES
    assert "HNXUPCOMINDEX" in INDICES and "UPCOMINDEX" not in INDICES


# --- trading-board export -----------------------------------------------------

class BoardStore:
    def rows(self, sql):
        if "from ohlcv_daily" in sql:
            return [
                {"symbol": "HPG", "bars": [["2026-12-09", "26000", 26500, 25900, 26200, "100"],
                                          ["2026-12-10", 26200, 26600, 26100, 26460.5, "200"]]},
                {"symbol": "VNINDEX", "bars": [["2026-12-10", 1670, 1675, 1660, 1672.03, "0"]]},
                {"symbol": "OLD", "bars": [["2026-12-10", 1, 1, 1, 1, "1"]]},
            ]
        if "from features_daily" in sql:
            # 2026-12-11 has no bar yet: the chart cannot anchor a marker to it.
            return [{"symbol": "HPG", "news": [["2026-12-10", "3", 0.6, 0.1], ["2026-12-11", "1", 0.2, 0.7]]}]
        if "from (select symbol" in sql:
            return [{"symbol": "HPG", "name": "Hòa Phát", "board": "HOSE", "sector": "SECTOR:STEEL"}]
        raise AssertionError(sql)


def test_export_documents_follow_the_page_contract():
    import export

    docs = export.build(BoardStore(), datetime(2026, 12, 11, 15, 45))
    assert set(docs) == {"ohlcv/1d/HPG.json", "ohlcv/1d/VNINDEX.json", "ohlcv/1d/index.json"}
    hpg = docs["ohlcv/1d/HPG.json"]
    assert hpg["bars"][0] == ["2026-12-09", 26000, 26500, 25900, 26200, 100]
    assert hpg["bars"][1][4] == 26460.5
    assert hpg["news"] == [["2026-12-10", 3, 0.6, 0.1]]
    idx = docs["ohlcv/1d/index.json"]["symbols"]
    assert [x["s"] for x in idx] == ["VNINDEX", "HPG"]  # indices first
    assert idx[1] == {"s": "HPG", "n": "Hòa Phát", "sec": "SECTOR:STEEL", "b": "HOSE",
                      "c": 26460.5, "d": 0.99}
    assert idx[0]["b"] == "INDEX" and idx[0]["d"] is None


def test_export_publishes_index_last():
    import export

    order = []

    class Sink:
        def put(self, key, body):
            order.append(key)
            json.loads(body)

    docs = export.build(BoardStore(), datetime(2026, 12, 11))
    assert export.publish(docs, Sink(), workers=4) == 3
    assert order[-1] == "ohlcv/1d/index.json"


def test_s3_sink_sets_type_and_cache():
    import export

    calls = []

    class Client:
        def put_object(self, **kw):
            calls.append(kw)

    export.S3Sink("b", "ap-southeast-1", client=Client()).put("ohlcv/1d/HPG.json", b"{}")
    assert calls == [{"Bucket": "b", "Key": "ohlcv/1d/HPG.json", "Body": b"{}",
                      "ContentType": "application/json", "CacheControl": "public, max-age=300"}]
