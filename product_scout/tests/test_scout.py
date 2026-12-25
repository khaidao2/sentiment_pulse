import json
import re
from datetime import date
from pathlib import Path

import criteria
import message
import pytest
import run

PKG = Path(__file__).resolve().parents[1]
PRODUCT = {"product_id": "p0", "title": "Drain <hair> catcher", "query": "drain hair catcher",
           "price_max_usd": 1.0, "weight_g": None, "query_supplier_count": 12}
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
    db = FakeDb([PRODUCT, {**PRODUCT, "product_id": "p1"}])
    assert run.score(db, FakeLlm(json.dumps({"products": [GOOD]}))) == 1
    table, row = db.inserted[0]
    assert (table, row["product_id"], row["model_version"]) == ("product_scores", "p0", "m")


def test_score_fails_loudly_when_nothing_is_usable():
    with pytest.raises(RuntimeError):
        run.score(FakeDb([PRODUCT]), FakeLlm("{}"))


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
    assert {p.name for p in PKG.glob("*.py")} == set(copy.split()[1:-1])
