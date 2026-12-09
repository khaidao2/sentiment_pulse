"""Posting-date parsing and relative-age calculation in Asia/Ho_Chi_Minh (ICT).

Every job crawler records two fields:
  * ``posted_date``: absolute ISO calendar date (``YYYY-MM-DD``) in
    ``Asia/Ho_Chi_Minh``, nullable when the source carries no valid date.
  * ``posted_days_ago``: ICT calendar-day age ``(today_ict - posted_date).days``
    clamped at ``>= 0``.

Keeping the conversion here — and injecting ``now`` instead of calling
``date.today()`` — avoids the UTC-container off-by-one window between 00:00 and
07:00 ICT and makes parser tests deterministic.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    ICT = ZoneInfo("Asia/Ho_Chi_Minh")
except ZoneInfoNotFoundError:  # pragma: no cover - slim images without tzdata
    # Vietnam has observed fixed UTC+07:00 (no DST) since 1975.
    ICT = timezone(timedelta(hours=7), "Asia/Ho_Chi_Minh")


def _today_ict(now: datetime | None = None) -> date:
    """Calendar date of ``now`` (default: current UTC instant) in ICT."""
    ref = datetime.now(UTC) if now is None else now
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    return ref.astimezone(ICT).date()


def parse_iso_posted_date(raw: object) -> date | None:
    """Parse an ISO-8601 date or timestamp into an ICT calendar date.

    Aware timestamps (including a trailing ``Z``) are converted to ICT before
    taking ``.date()``. Naive date-only strings (``YYYY-MM-DD``) and naive
    timestamps are already treated as ICT calendar dates.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(ICT).date()
    return dt.date()


def parse_epoch_ms_posted_date(raw: object) -> date | None:
    """Parse a positive Unix epoch-millisecond timestamp into an ICT date.

    Rejects booleans, non-numbers, non-positive values, and out-of-range
    timestamps that raise ``OverflowError``, ``OSError``, or ``ValueError``.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(raw / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.astimezone(ICT).date()


def posted_days_ago(
    posted_date: date | None, *, now: datetime | None = None
) -> int | None:
    """Calendar days since ``posted_date`` in ICT, clamped at ``>= 0``."""
    if posted_date is None:
        return None
    return max((_today_ict(now) - posted_date).days, 0)


def _format_posting_dates(
    posted: date | None,
    *,
    now: datetime | None = None,
    max_age_days: int | None = None,
) -> tuple[str | None, int | None]:
    if posted is None:
        return None, None
    age = (_today_ict(now) - posted).days
    if max_age_days is not None and age > max_age_days:
        return None, None
    return posted.isoformat(), max(age, 0)


def posting_dates_from_iso(
    raw: object,
    *,
    now: datetime | None = None,
    max_age_days: int | None = None,
) -> tuple[str | None, int | None]:
    """Return ``(posted_date_iso, posted_days_ago)`` from an ISO datePosted.

    When ``max_age_days`` is set and ``(today_ict - posted_date).days > max_age_days``,
    both values are returned as ``None``.
    """
    return _format_posting_dates(
        parse_iso_posted_date(raw), now=now, max_age_days=max_age_days
    )


def posting_dates_from_epoch_ms(
    raw: object,
    *,
    now: datetime | None = None,
    max_age_days: int | None = None,
) -> tuple[str | None, int | None]:
    """Return ``(posted_date_iso, posted_days_ago)`` from an epoch-ms pubDate.

    When ``max_age_days`` is set and ``(today_ict - posted_date).days > max_age_days``,
    both values are returned as ``None``.
    """
    return _format_posting_dates(
        parse_epoch_ms_posted_date(raw), now=now, max_age_days=max_age_days
    )
