"""Deterministic unit tests for api_crawler.shared.dates (ICT posting dates)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from api_crawler.shared.dates import (
    parse_epoch_ms_posted_date,
    parse_iso_posted_date,
    posted_days_ago,
    posting_dates_from_epoch_ms,
    posting_dates_from_iso,
)


def test_ict_midnight_boundary_date_only_is_zero_not_negative():
    # 2026-12-08T17:30Z is 2026-12-09T00:30+07:00 (already Dec 9 in ICT).
    now = datetime(2026, 12, 8, 17, 30, tzinfo=UTC)
    assert posting_dates_from_iso("2026-12-09", now=now) == ("2026-12-09", 0)
    assert posting_dates_from_iso("2026-12-08", now=now) == ("2026-12-08", 1)


def test_before_ict_midnight_future_date_is_clamped_to_zero():
    # 2026-12-08T16:59Z is 2026-12-08T23:59+07:00 (still Dec 8 in ICT).
    now = datetime(2026, 12, 8, 16, 59, tzinfo=UTC)
    assert posting_dates_from_iso("2026-12-08", now=now) == ("2026-12-08", 0)
    assert posting_dates_from_iso("2026-12-09", now=now) == ("2026-12-09", 0)


def test_iso_with_ict_offset_time_part():
    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)  # 2026-12-11T09:00+07:00
    assert posting_dates_from_iso("2026-12-09T09:00:00+07:00", now=now) == (
        "2026-12-09",
        2,
    )


def test_iso_utc_z_late_in_day_advances_to_next_ict_calendar_date():
    # 2026-10-29T18:30:00Z is 2026-10-30T01:30:00+07:00 in ICT.
    now = datetime(2026, 10, 31, 0, 0, tzinfo=UTC)  # 2026-10-31T07:00+07:00
    assert posting_dates_from_iso("2026-10-29T18:30:00.000Z", now=now) == (
        "2026-10-30",
        1,
    )
    # Earlier in the same UTC day stays on 2026-10-29 ICT.
    assert posting_dates_from_iso("2026-10-29T09:09:18.141Z", now=now) == (
        "2026-10-29",
        2,
    )


def test_iso_negative_offset_converts_to_ict():
    # 2026-12-08T18:00:00-05:00 = 2026-12-08T23:00:00Z = 2026-12-09T06:00:00+07:00
    assert parse_iso_posted_date("2026-12-08T18:00:00-05:00") == date(2026, 12, 9)


def test_iso_naive_datetime_and_naive_now():
    # Naive date/time is already ICT; naive `now` is treated as UTC.
    assert posting_dates_from_iso(
        "2026-12-09T09:00:00", now=datetime(2026, 12, 8, 17, 30)
    ) == ("2026-12-09", 0)


@pytest.mark.parametrize(
    "raw",
    [None, "", "   ", 20261209, True, "2026-1-1", "not-a-date!", "2026-13-40"],
)
def test_iso_invalid_inputs_return_none(raw):
    assert parse_iso_posted_date(raw) is None
    assert posting_dates_from_iso(
        raw, now=datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    ) == (None, None)


def test_epoch_ms_19d20h_counts_20_calendar_days():
    # pubDate = 2026-10-07T05:00:00Z (midnight CDT -> 2026-10-07 12:00 ICT)
    pub_ms = int(datetime(2026, 10, 7, 5, 0, tzinfo=UTC).timestamp() * 1000)
    # 19 days 20 hours later: 2026-10-27T01:00:00Z (2026-10-27 08:00 ICT)
    now = datetime(2026, 10, 27, 1, 0, tzinfo=UTC)
    assert posting_dates_from_epoch_ms(pub_ms, now=now) == ("2026-10-07", 20)


def test_epoch_ms_late_utc_converts_to_next_ict_date():
    pub_ms = int(datetime(2026, 12, 8, 17, 0, tzinfo=UTC).timestamp() * 1000)
    now = datetime(2026, 12, 8, 17, 30, tzinfo=UTC)
    assert posting_dates_from_epoch_ms(pub_ms, now=now) == ("2026-12-09", 0)


def test_epoch_ms_future_clamps_to_zero():
    pub_ms = int(datetime(2026, 12, 12, 5, 0, tzinfo=UTC).timestamp() * 1000)
    now = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    assert posting_dates_from_epoch_ms(pub_ms, now=now) == ("2026-12-12", 0)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        0,
        -1,
        -1_759_726_800_000,
        True,
        False,
        "1759726800000",
        10**20,
        10**400,
        float("inf"),
        float("-inf"),
        float("nan"),
    ],
)
def test_epoch_ms_rejects_invalid_and_out_of_range_values(raw):
    assert parse_epoch_ms_posted_date(raw) is None
    assert posting_dates_from_epoch_ms(
        raw, now=datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    ) == (None, None)


def test_posted_days_ago_none_returns_none():
    assert posted_days_ago(None, now=datetime(2026, 12, 9, 0, 0, tzinfo=UTC)) is None


def test_epoch_ms_max_age_days_boundary_365_kept_366_nulled():
    now = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # 2026-12-09T09:00+07:00
    # Exactly 365 ICT calendar days old -> kept.
    pub_365 = int(datetime(2025, 12, 9, 5, 0, tzinfo=UTC).timestamp() * 1000)
    assert posting_dates_from_epoch_ms(pub_365, now=now, max_age_days=365) == (
        "2025-12-09",
        365,
    )
    # 366 ICT calendar days old -> both fields None.
    pub_366 = int(datetime(2025, 12, 8, 5, 0, tzinfo=UTC).timestamp() * 1000)
    assert posting_dates_from_epoch_ms(pub_366, now=now, max_age_days=365) == (
        None,
        None,
    )
    # ICT midnight boundary: 2025-12-08T17:00Z == 2025-12-09T00:00+07:00 (age 365 -> kept),
    # 1 second earlier is 2025-12-08T23:59:59+07:00 (age 366 -> nulled).
    pub_ict_365 = int(datetime(2025, 12, 8, 17, 0, 0, tzinfo=UTC).timestamp() * 1000)
    pub_ict_366 = int(datetime(2025, 12, 8, 16, 59, 59, tzinfo=UTC).timestamp() * 1000)
    assert posting_dates_from_epoch_ms(pub_ict_365, now=now, max_age_days=365) == (
        "2025-12-09",
        365,
    )
    assert posting_dates_from_epoch_ms(pub_ict_366, now=now, max_age_days=365) == (
        None,
        None,
    )


def test_default_max_age_days_none_keeps_3760_day_old_date():
    now = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # 2026-12-09T09:00+07:00
    # 2016-08-23 is exactly 3760 calendar days before 2026-12-09.
    pub_old = int(datetime(2016, 8, 23, 5, 0, tzinfo=UTC).timestamp() * 1000)
    assert posting_dates_from_epoch_ms(pub_old, now=now) == ("2016-08-23", 3760)
    assert posting_dates_from_iso("2016-08-23", now=now) == ("2016-08-23", 3760)
    assert posting_dates_from_iso("2025-12-09", now=now, max_age_days=365) == (
        "2025-12-09",
        365,
    )
    assert posting_dates_from_iso("2025-12-08", now=now, max_age_days=365) == (
        None,
        None,
    )
