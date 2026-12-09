"""Parse a saved Indeed search page and assert the records are correct.

Offline only — the fixture is one real `vn.indeed.com/jobs` page reduced to the
job-card JSON the parser reads, so no test touches the network.

The three cards in it are the shapes Indeed actually serves, and the salary
logic is why they were chosen:
  * a card whose period Indeed mislabels (10–20M VND tagged YEARLY) -> the
    implausible monthly figure is refused, not published
  * a card with no salary at all                                    -> NEGOTIABLE
  * a card with a real monthly VND range                            -> RANGE

Fixture helpers live in THIS module (not the shared conftest.py) so the
per-source suites stay independent. conftest.py still puts the repo root and
data-contracts/src on sys.path.
"""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from api_crawler.jobs.indeed.parser import (
    DEFAULT_VND_PER_USD,
    MAX_POSTED_AGE_DAYS,
    IndeedParser,
)
from api_crawler.jobs.indeed.source import IndeedSource
from sentpul.validator import load_avro_schema, validate_record

_FIXTURES = Path(__file__).parent / "fixtures"
_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "data-contracts"
    / "schemas"
    / "raw"
    / "indeed.avsc"
)


_FIXTURE_NOW = datetime(2026, 10, 27, 1, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def records() -> list:
    html = (_FIXTURES / "indeed_search.html").read_text(encoding="utf-8")
    return list(IndeedParser(now=_FIXTURE_NOW).parse(html))


@pytest.fixture(scope="module")
def schema() -> dict:
    return load_avro_schema(str(_SCHEMA_PATH))


# ── contract ──────────────────────────────────────────────────────────────
def test_every_record_matches_the_avro_schema(records, schema):
    assert records
    for record in records:
        validate_record(record, schema)  # raises on invalid shape


def test_field_names_match_the_pipeline_contract(records, schema):
    """The records must carry exactly the fields dbt / reverse-ETL expect."""
    expected = {f["name"] for f in schema["fields"]}
    for record in records:
        assert set(record) == expected


# ── one page, many postings ───────────────────────────────────────────────
def test_a_search_page_yields_one_record_per_card(records):
    # Unlike every other source here, one fetched page is many postings --
    # there is no detail request to make.
    assert len(records) == 3
    assert {r["source"] for r in records} == {"indeed"}


def test_basic_fields(records):
    first = records[0]
    assert first["title"] == "Data Engineer (Junior/ Fresher)"
    assert first["company_name"] == "CMC Telecom"
    assert first["company_url"].startswith("https://vn.indeed.com/cmp/")
    assert first["location"] == "Hà Nội"
    assert first["work_arrangement"] == "AT_OFFICE"


def test_job_url_is_the_canonical_viewjob_link_and_the_id_hashes_it(records):
    for record in records:
        assert record["job_url"].startswith("https://vn.indeed.com/viewjob?jk=")
        assert record["job_id"] == hashlib.sha256(
            record["job_url"].encode("utf-8")
        ).hexdigest()
    # Distinct postings must not collide on the dedup key.
    assert len({r["job_id"] for r in records}) == len(records)


def test_the_detail_only_fields_are_empty_not_invented(records):
    # robots.txt Disallows /viewjob, so these have no source. A parser that
    # guessed them from the title would be inventing the product's data.
    for record in records:
        assert record["responsibilities"] == []
        assert record["skills"] == []
        assert record["nice_to_have"] == []
        assert record["tech_stack"] == []
        assert record["min_years_experience"] is None


def test_a_truncated_snippet_says_it_was_truncated(records):
    clipped = [r for r in records if "truncated by Indeed" in (r["description"] or "")]
    assert clipped, "Indeed clips its snippets; the record must not hide that"
    # The bare ellipsis is replaced by the marker, not left dangling.
    assert clipped[0]["description"].endswith("full text is on the posting]")
    assert "hỗ trợ…" not in clipped[0]["description"]
    assert "<" not in clipped[0]["description"]  # card markup stripped


def test_posted_days_ago_comes_from_the_epoch(records):
    # Fixture card 0 has pubDate 2025-10-06 (386 days before _FIXTURE_NOW > 365) -> nulled.
    assert [(r["posted_date"], r["posted_days_ago"]) for r in records] == [
        (None, None),
        ("2026-05-22", 158),
        ("2026-10-07", 20),
    ]


def test_posting_dates_old_pub_date_nulled_and_365_kept():
    assert MAX_POSTED_AGE_DAYS == 365
    now = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # 2026-12-09T09:00+07:00
    parser = IndeedParser(now=now)

    def _card(pub_ms: int) -> dict:
        return {"displayTitle": "Data Engineer", "jobkey": "abc123", "pubDate": pub_ms}

    # 3760-day-old re-listed ad (2016-08-23) -> both date fields None.
    old_ms = int(datetime(2016, 8, 23, 5, 0, tzinfo=UTC).timestamp() * 1000)
    old_rec = parser._record(_card(old_ms))
    assert old_rec is not None
    assert old_rec["posted_date"] is None
    assert old_rec["posted_days_ago"] is None

    # Exact 365-day boundary -> kept.
    kept_ms = int(datetime(2025, 12, 9, 5, 0, tzinfo=UTC).timestamp() * 1000)
    kept_rec = parser._record(_card(kept_ms))
    assert kept_rec is not None
    assert kept_rec["posted_date"] == "2025-12-09"
    assert kept_rec["posted_days_ago"] == 365

    # 366 days -> nulled.
    drop_ms = int(datetime(2025, 12, 8, 5, 0, tzinfo=UTC).timestamp() * 1000)
    drop_rec = parser._record(_card(drop_ms))
    assert drop_rec is not None
    assert drop_rec["posted_date"] is None
    assert drop_rec["posted_days_ago"] is None


def test_posting_dates_19d20h_is_20_calendar_days():
    # Fixture card 2 has pubDate 1791349200000 = 2026-10-07T05:00:00Z (12:00 ICT).
    # 19d20h later is 2026-10-27T01:00:00Z (08:00 ICT) -> 20 ICT calendar days.
    html = (_FIXTURES / "indeed_search.html").read_text(encoding="utf-8")
    now = datetime(2026, 10, 27, 1, 0, tzinfo=UTC)
    recs = list(IndeedParser(now=now).parse(html))
    assert recs[2]["posted_date"] == "2026-10-07"
    assert recs[2]["posted_days_ago"] == 20


@pytest.mark.parametrize("bad_pub_date", [0, -1, True, False, 10**20, None, "1791349200000"])
def test_posting_dates_rejects_invalid_pub_date(bad_pub_date):
    now = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    assert IndeedParser(now=now)._posting_dates({"pubDate": bad_pub_date}) == (None, None)


# ── salary ────────────────────────────────────────────────────────────────
def _salary_card(extracted: dict | None, currency: str | None = "VND") -> dict:
    card: dict = {"displayTitle": "Data Engineer", "jobkey": "sal123"}
    if extracted is not None:
        card["extractedSalary"] = extracted
    if currency is not None:
        card["salarySnippet"] = {"currency": currency}
    return card


def test_a_real_monthly_range_is_converted_to_usd(records):
    ranged = [r for r in records if r["salary_type"] == "RANGE"]
    assert len(ranged) == 1
    record = ranged[0]
    assert record["currency"] == "USD"
    assert record["salary_min_usd"] == 680     # 17_000_000 / 25_000
    assert record["salary_max_usd"] == 720     # 18_000_000 / 25_000


def test_every_record_reports_usd_currency(records):
    assert all(r["currency"] == "USD" for r in records)


def test_an_implausible_monthly_figure_is_refused(records):
    # The fixture's first card is "10.000.000 đ - 20.000.000 đ / năm" tagged
    # YEARLY, which converts to 833,333 VND/month -- below Vietnam's minimum
    # wage, so Indeed's period is wrong. Publishing it would feed a fiction
    # into every salary average downstream.
    assert records[0]["salary_type"] == "NEGOTIABLE"
    assert records[0]["salary_min_usd"] is None
    assert records[0]["salary_max_usd"] is None
    assert records[0]["currency"] == "USD"


def test_a_card_without_a_salary_is_negotiable(records):
    assert any(
        r["salary_type"] == "NEGOTIABLE"
        and r["salary_min_usd"] is None
        and r["salary_max_usd"] is None
        and r["currency"] == "USD"
        for r in records
    )


def test_vnd_salary_converts_to_exact_usd():
    assert DEFAULT_VND_PER_USD == 25_000.0
    parser = IndeedParser()
    card = _salary_card({"min": 30_000_000, "max": 50_000_000, "type": "MONTHLY"})
    assert parser._salary(card) == ("RANGE", 1200, 2000, "USD")

    fixed = _salary_card({"min": 30_000_000, "max": 30_000_000, "type": "MONTHLY"})
    assert parser._salary(fixed) == ("FIXED", 1200, 1200, "USD")

    from_card = _salary_card({"min": 30_000_000, "type": "MONTHLY"})
    assert parser._salary(from_card) == ("FROM", 1200, None, "USD")

    up_to = _salary_card({"max": 30_000_000, "type": "MONTHLY"})
    assert parser._salary(up_to) == ("UP_TO", None, 1200, "USD")


def test_vnd_plausibility_floor_runs_before_usd_conversion():
    # Below 2,000,000 VND/month is dropped even when a lower FX rate would
    # otherwise push the converted USD above the 80 USD floor (1_999_999/20_000=100).
    below = _salary_card({"min": 1_999_999, "max": 1_999_999, "type": "MONTHLY"})
    assert IndeedParser(vnd_per_usd=20_000)._salary(below) == ("NEGOTIABLE", None, None, "USD")

    at_floor = _salary_card({"min": 2_000_000, "max": 2_000_000, "type": "MONTHLY"})
    assert IndeedParser()._salary(at_floor) == ("FIXED", 80, 80, "USD")


def test_usd_salary_passes_through_unconverted():
    parser = IndeedParser(vnd_per_usd=25_000)
    usd = _salary_card({"min": 1500, "max": 2500, "type": "MONTHLY"}, currency="USD")
    assert parser._salary(usd) == ("RANGE", 1500, 2500, "USD")

    lower = _salary_card({"min": 1200, "max": 1200, "type": "MONTHLY"}, currency="usd")
    assert parser._salary(lower) == ("FIXED", 1200, 1200, "USD")

    # USD floor still applies.
    too_low = _salary_card({"min": 79, "max": 79, "type": "MONTHLY"}, currency="USD")
    assert parser._salary(too_low) == ("NEGOTIABLE", None, None, "USD")


def test_salary_conversion_uses_injected_rate():
    html = (_FIXTURES / "indeed_search.html").read_text(encoding="utf-8")
    recs = list(IndeedParser(vnd_per_usd=20_000, now=_FIXTURE_NOW).parse(html))
    ranged = [r for r in recs if r["salary_type"] == "RANGE"][0]
    assert ranged["salary_min_usd"] == 850     # 17_000_000 / 20_000
    assert ranged["salary_max_usd"] == 900     # 18_000_000 / 20_000
    assert ranged["currency"] == "USD"

    card = _salary_card({"min": 30_000_000, "type": "MONTHLY"})
    assert IndeedParser(vnd_per_usd=20_000)._salary(card) == ("FROM", 1500, None, "USD")


def test_a_page_with_no_cards_yields_nothing():
    assert list(IndeedParser().parse("<html><body>no cards here</body></html>")) == []


# ── the robots guard ──────────────────────────────────────────────────────
def test_the_source_refuses_a_disallowed_url():
    # The URL comes from a contract, so a typo there must fail loudly rather
    # than quietly crawl a path robots.txt forbids.
    for url in (
        "https://vn.indeed.com/viewjob",
        "https://vn.indeed.com/m/viewjob",
        "https://vn.indeed.com/jobs?q=data&rt=nc",
        "https://vn.indeed.com/jobs?q=data&serpstart=10",
    ):
        with pytest.raises(ValueError):
            IndeedSource(search_url=url)


def test_the_sign_in_page_is_recognised_as_the_end_of_pagination():
    # Indeed answers an anonymous request for page two with this, not results.
    # Read as HTML it would parse to zero jobs and look like an exhausted
    # query, which is a different fact about the world.
    from api_crawler.jobs.indeed.source import _is_sign_in_page

    assert _is_sign_in_page(
        "<html><head><title>\n Đăng nhập | Tài khoản Indeed</title></head></html>"
    )
    assert not _is_sign_in_page(
        '<html><head><title>500+ Backend Developer Việc làm</title></head>'
        '<body><script>"jobkey":"abc"</script></body></html>'
    )


def test_the_search_url_is_accepted():
    IndeedSource(search_url="https://vn.indeed.com/jobs", queries=["data engineer"])


# ── backoff ───────────────────────────────────────────────────────────────
class _Resp:
    def __init__(self, text: str, fail: bool = False):
        self.text = text
        self._fail = fail

    def raise_for_status(self):
        if self._fail:
            raise RuntimeError("HTTP Error 403: ")


class _Session:
    """Refuses `refusals` times, then serves the page."""

    def __init__(self, refusals: int, page: str):
        self.refusals = refusals
        self.page = page
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if self.calls <= self.refusals:
            return _Resp("", fail=True)
        return _Resp(self.page)


def test_a_refusal_is_waited_out_rather_than_losing_the_query(monkeypatch):
    # Indeed 403s a crawler that goes too fast. Abandoning the query on the
    # first refusal is how a crawl silently returns a fraction of the postings.
    slept = []
    monkeypatch.setattr("api_crawler.jobs.indeed.source.time.sleep", slept.append)
    source = IndeedSource(queries=["x"], backoff=60.0, attempts=3)
    session = _Session(refusals=2, page='{"jobkey":"ok"}')

    page = source._get(session, "https://vn.indeed.com/jobs")

    assert page == '{"jobkey":"ok"}'
    assert session.calls == 3
    assert slept == [60.0, 120.0]   # linear, and bounded by `attempts`


def test_a_persistent_refusal_gives_up_without_raising(monkeypatch):
    monkeypatch.setattr("api_crawler.jobs.indeed.source.time.sleep", lambda s: None)
    source = IndeedSource(queries=["x"], attempts=2)

    assert source._get(_Session(refusals=9, page="never"), "https://vn.indeed.com/jobs") is None


def test_a_challenge_page_is_not_mistaken_for_results(monkeypatch):
    # The edge serves its challenge with a 200, so status is not the test.
    monkeypatch.setattr("api_crawler.jobs.indeed.source.time.sleep", lambda s: None)
    source = IndeedSource(queries=["x"], attempts=1)
    session = _Session(refusals=0, page="<html><title>Security Check - Indeed.com</title>")

    assert source._get(session, "https://vn.indeed.com/jobs") is None
