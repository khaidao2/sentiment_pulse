import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import criteria
import message
import pytest
import run
import trends

PKG = Path(__file__).resolve().parents[1]
PRODUCT = {"product_id": "p0", "title": "Drain <hair> catcher", "query": "drain hair catcher",
           "price_max_usd": 1.0, "weight_g": None, "query_supplier_count": 12, "demand_index": None,
           "crowding": None}
GOOD = {"id": 0, "retail_usd": 15.0, "weight_g": 100, "problem": 9, "evergreen": 9, "upsell": 7,
        "demand": 8, "saturation": 5, "problem_solved": "Clogged drains", "upsell_idea": "3-pack",
        "risk": "Easy to copy"}


def _assess(product=None, **changes):
    return criteria.assess({**PRODUCT, **(product or {})}, criteria.Estimate(**{**GOOD, **changes}))


def test_margin_counts_cost_shipping_and_fees():
    row = _assess()
    assert row["landed_usd"] == 2.2                              # 1.00 + 0.1 kg x 12
    assert row["margin"] == pytest.approx(1 - 0.03 - 2.2 / 15, abs=1e-3)
    assert row["passed"] and row["failed"] == []


@pytest.mark.parametrize("change,name", [
    ({"problem": 6}, "problem"), ({"retail_usd": 5.0}, "margin"), ({"evergreen": 6}, "evergreen"),
    ({"upsell": 5}, "upsell"), ({"demand": 5}, "demand"), ({"saturation": 7}, "saturation"),
    ({"weight_g": 501, "retail_usd": 100}, "lightweight"),
])
def test_each_criterion_can_reject_on_its_own(change, name):
    row = _assess(**change)
    assert row["failed"] == [name] and not row["passed"]


@pytest.mark.parametrize("index,rating", [(0, 0), (0.1, 0), (24.9, 5), (25, 6), (250, 9), (9999, 10)])
def test_demand_rating_is_logarithmic(index, rating):
    assert criteria.demand_rating(index) == rating


def test_measured_demand_overrides_the_models_guess():
    row = _assess({"demand_index": 6.8}, demand=9)
    assert row["failed"] == ["demand"] and row["demand"] == 4
    assert _assess({"demand_index": 100.0}, demand=1)["passed"]


@pytest.mark.parametrize("crowded,rating", [(0, 0), (0.1, 3), (1, 6), (2, 6), (2.01, 7), (24.6, 10)])
def test_saturation_rating_passes_up_to_the_limit(crowded, rating):
    assert criteria.saturation_rating(crowded) == rating


def test_crowding_is_shops_per_demand_relative_to_the_anchor():
    assert criteria.crowding(49, 49, 100.0) == 1.0
    assert criteria.crowding(98, 49, 200.0) == 1.0      # twice the shops, twice the demand
    assert criteria.crowding(None, 49, 100.0) is None and criteria.crowding(5, 49, None) is None
    assert criteria.crowding(5, 49, 0.0) is None


def test_measured_saturation_overrides_the_models_guess():
    assert _assess({"crowding": 1.0}, saturation=10)["passed"]
    row = _assess({"crowding": 5.0}, saturation=1)
    assert row["failed"] == ["saturation"] and row["saturation"] == 8


def test_shop_counts_cover_the_anchor():
    assert json.loads(run.SHOPS.read_text())["counts"][trends.ANCHOR] > 0


def test_score_uses_the_trend_of_the_products_category():
    db = FakeDb([PRODUCT], [{"query": PRODUCT["query"], "demand_index": 400.0}])
    run.score(db, FakeLlm(json.dumps({"products": [GOOD]})))
    assert db.inserted[0][1]["demand_index"] == 400.0
    assert db.inserted[0][1]["crowding"] == 0.01       # 1 shop against the anchor's 49


def test_trends_term_and_index():
    assert trends.term("hair-claws") == "hair claw + hair claws" == trends.term("hair claw")
    assert trends.term("jewelry-boxes") == "jewelry box + jewelry boxes"
    assert trends.term("garlic press") == "garlic press + garlic presses"
    assert trends.demand_index([{"value": [100, 0]}] + [{"value": [10, 5]}] * 52) == 50.0
    with pytest.raises(trends.TrendsUnavailable):
        trends.demand_index([{"value": [0, 5]}])


def test_a_refusal_keeps_what_was_fetched():
    def fetch(query):
        if query == "b":
            raise trends.TrendsUnavailable("HTTP 429")
        return 12.5

    db = FakeDb([{"query": "a"}, {"query": "b"}, {"query": "c"}])
    assert run.refresh_trends(db, fetch) == 1
    assert db.inserted == [("product_trends", {"query": "a", "demand_index": 12.5})]


@pytest.mark.parametrize("status,text", [(429, ""), (200, "<html>"), (200, ")]}'{}")])
def test_every_bad_response_is_unavailable(status, text):
    session = SimpleNamespace(get=lambda url, params, timeout: SimpleNamespace(status_code=status, text=text))
    with pytest.raises(trends.TrendsUnavailable):
        trends.GoogleTrends(session, sleep=lambda s: None)("knee brace")


def test_listed_weight_beats_the_estimate():
    assert _assess({"weight_g": 40})["weight_g"] == 40


def test_reply_keeps_valid_entries_only():
    reply = json.dumps({"products": [GOOD, {**GOOD, "id": 1, "demand": 99}, {**GOOD, "id": 7}, "x"]})
    assert list(criteria.parse_reply(reply, count=2)) == [0]
    assert criteria.parse_reply("not json", 2) == {} == criteria.parse_reply("[]", 2)


def _row(i=0, **kw):
    return {**_assess(), "product_id": f"p{i}", "title": "A <b> & co", "query": f"q{i}",
            "url": "https://x.test/a?b=1&c=2", "moq": 50, "moq_unit": "Pieces", **kw}


def test_pick_is_best_first_and_one_per_query():
    rows = [_row(1, score=50.0), _row(2, score=90.0), _row(3, score=80.0, query="q2")]
    assert [r["product_id"] for r in criteria.pick(rows, 5)] == ["p2", "p1"]


def test_near_misses_come_after_passes_and_are_labelled():
    miss = _row(1, score=99.0, passed=False, failed=["saturation"])
    picks = criteria.pick([miss, _row(2, score=10.0)], 5)
    assert [r["product_id"] for r in picks] == ["p2", "p1"]
    html = message.render(date(2026, 12, 25), picks, 9, 1)
    assert html.count("Near miss") == 1 and "fails saturation" in html
    assert html.count("(AI guess)") == 4 and "(shop count)" not in html and "(Google Trends)" not in html


def test_message_escapes_html_and_fits_telegram():
    long = dict.fromkeys(("title", "problem_solved", "upsell_idea", "risk"), "<&>" * 200)
    html = message.render(date(2026, 12, 25), [_row(i, **long) for i in range(5)], 9, 5)
    assert len(html) <= message.LIMIT
    assert set(re.findall(r"</?(\w+)", html)) <= {"b", "a", "i"}
    assert html.count("<b>") == html.count("</b>")
    assert "No new product" in message.render(date(2026, 12, 25), [], 9, 0)


class FakeDb:
    def __init__(self, *results):
        self.results, self.inserted = list(results), []

    def rows(self, sql, **params):
        return self.results.pop(0)

    def insert(self, table, rows):
        self.inserted += [(table, r) for r in rows]


class FakeLlm:
    model = "m"

    def __init__(self, reply):
        self.reply = reply

    def __call__(self, system, user):
        return self.reply


def test_score_writes_what_the_model_got_right():
    db = FakeDb([PRODUCT, {**PRODUCT, "product_id": "p1"}], [])
    assert run.score(db, FakeLlm(json.dumps({"products": [GOOD]}))) == 1
    table, row = db.inserted[0]
    assert (table, row["product_id"], row["model_version"]) == ("product_scores", "p0", run.version("m"))


def test_score_fails_loudly_when_nothing_is_usable():
    with pytest.raises(RuntimeError):
        run.score(FakeDb([PRODUCT], []), FakeLlm("{}"))


def test_failed_send_leaves_products_reportable():
    def refuse(html):
        raise RuntimeError("down")

    db = FakeDb([_row()], [{"scored": 1, "passed": 1}])
    with pytest.raises(RuntimeError):
        run.report(db, "m", refuse, date(2026, 12, 25))
    assert db.inserted == []


def test_report_is_sent_even_with_no_product():
    sent = []
    assert run.report(FakeDb([], [{"scored": 0, "passed": 0}]), "m", sent.append, date(2026, 12, 25)) == 0
    assert len(sent) == 1


def test_image_ships_every_module():
    copy = next(x for x in (PKG / "Dockerfile").read_text().splitlines() if x.startswith("COPY crit"))
    assert {p.name for ext in ("*.py", "*.json") for p in PKG.glob(ext)} == set(copy.split()[1:-1])
