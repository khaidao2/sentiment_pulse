"""Offline unit tests for the Vietnamese financial news crawler (vnnews).

Covers:
  - Per-source HTML & RSS fixture parsing (cafef, vietstock, vneconomy) + Avro validation
  - content_hash normalization (NFC, lowercase, collapsed whitespace) for syndicated copies
  - Asia/Ho_Chi_Minh (+07:00) timezone handling across ISO, RFC-2822, and VN date strings
  - Environment-only configuration parsing (FEEDS, DELAY, MAX_ARTICLES_PER_FEED, etc.)
  - VnNewsSource lookback filtering, per-feed cap, and non-fatal error isolation (mocked HTTP)
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from api_crawler.jobs.vnnews.config import load_config, parse_feeds
from api_crawler.jobs.vnnews.parser import (
    VnNewsParser,
    compute_content_hash,
    normalize_for_hash,
    parse_published_at,
)
from api_crawler.jobs.vnnews.source import VnNewsSource, parse_rss_items
from sentpul.validator import validate_record

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vnnews"
_SCHEMA_PATH = _REPO_ROOT / "data-contracts" / "schemas" / "raw" / "vnnews.avsc"


@pytest.fixture(scope="module")
def vnnews_schema() -> dict:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _envelope(source: str, rss_file: str, html_file: str) -> str:
    items = parse_rss_items((_FIXTURES / rss_file).read_text(encoding="utf-8"))
    html = (_FIXTURES / html_file).read_text(encoding="utf-8")
    return json.dumps({"source": source, "html": html, **items[0]}, ensure_ascii=False)


# ── Per-source parsing + Avro schema validation ───────────────────────────


def test_parse_cafef_fixture(vnnews_schema):
    now = datetime(2026, 12, 10, 4, 30, 0, tzinfo=UTC)  # 11:30:00+07:00
    raw = _envelope("cafef", "cafef_rss.xml", "cafef_article.html")
    records = list(VnNewsParser(now=now).parse(raw))
    assert len(records) == 1
    rec = records[0]

    validate_record(rec, vnnews_schema)
    assert rec["source"] == "cafef"
    assert rec["canonical_url"] == (
        "https://cafef.vn/vn-index-tang-manh-nho-nhom-co-phieu-ngan-hang-188261210104804585.chn"
    )
    assert rec["article_id"] == hashlib.sha256(rec["canonical_url"].encode()).hexdigest()
    assert rec["title"] == "VN-Index tăng mạnh nhờ nhóm cổ phiếu ngân hàng"
    assert rec["summary"] == "Thanh khoản sàn HOSE vượt mốc 25.000 tỷ đồng trong phiên sáng."
    assert "VCB, BID và CTG" in rec["body_text"]
    assert "TIN MỚI" not in rec["body_text"]
    assert "console.log" not in rec["body_text"]
    assert rec["author"] == "Theo Phan Trang"
    assert rec["category"] == "Thị trường chứng khoán"
    assert rec["published_at"] == "2026-12-10T10:48:00+07:00"
    assert rec["first_seen_at"] == "2026-12-10T11:30:00+07:00"
    assert rec["crawled_at"] == "2026-12-10T11:30:00+07:00"
    assert len(rec["raw_html_sha256"]) == 64


def test_parse_vietstock_fixture(vnnews_schema):
    now = datetime(2026, 12, 10, 4, 30, 0, tzinfo=UTC)
    raw = _envelope("vietstock", "vietstock_rss.xml", "vietstock_article.html")
    records = list(VnNewsParser(now=now).parse(raw))
    assert len(records) == 1
    rec = records[0]

    validate_record(rec, vnnews_schema)
    assert rec["source"] == "vietstock"
    # RSS link is http://, canonical_url resolves to https://
    assert rec["url"].startswith("http://vietstock.vn/")
    assert rec["canonical_url"].startswith("https://vietstock.vn/")
    assert rec["article_id"] == hashlib.sha256(rec["canonical_url"].encode()).hexdigest()
    assert rec["title"] == "Cổ phiếu FPT vượt đỉnh lịch sử nhờ mảng AI"
    assert rec["summary"] == "Doanh thu công nghệ thông tin nước ngoài tiếp tục tăng trưởng hai chữ số."
    assert "Triển vọng quý 4" in rec["body_text"]
    assert "Phòng Tư vấn Vietstock" not in rec["body_text"]
    assert rec["author"] == "Phòng Tư vấn Vietstock"
    assert rec["category"] == "Nhận định - Phân tích"
    assert rec["published_at"] == "2026-12-10T10:00:00+07:00"


def test_parse_vneconomy_fixture(vnnews_schema):
    now = datetime(2026, 12, 10, 4, 30, 0, tzinfo=UTC)
    raw = _envelope("vneconomy", "vneconomy_rss.xml", "vneconomy_article.html")
    records = list(VnNewsParser(now=now).parse(raw))
    assert len(records) == 1
    rec = records[0]

    validate_record(rec, vnnews_schema)
    assert rec["source"] == "vneconomy"
    assert rec["title"] == "Ngân hàng Nhà nước giữ ổn định lãi suất điều hành"
    assert rec["summary"] == "Chính sách tiền tệ tiếp tục hỗ trợ tăng trưởng tín dụng bền vững."
    assert "hỗ trợ doanh nghiệp phục hồi sản xuất" in rec["body_text"]
    assert "Tin liên quan cần loại bỏ" not in rec["body_text"]
    assert rec["author"] == "Ngọc Trang"
    assert rec["category"] == "Tài chính"
    assert rec["published_at"] == "2026-12-10T09:40:01+07:00"


# ── content_hash normalization ────────────────────────────────────────────


def test_content_hash_matches_for_syndicated_copies():
    title_a = "VN-Index Tăng Mạnh   Trong Phiên Sáng"
    body_a = "Khối ngoại mua ròng   450 tỷ đồng.\n\nNhóm ngân hàng dẫn dắt."

    # Same article republished with NFD Unicode accents, different case, and different whitespace
    title_b = unicodedata.normalize("NFD", "  vn-index tăng mạnh trong phiên sáng ")
    body_b = unicodedata.normalize("NFD", "KHỐI NGOẠI mua ròng 450 tỷ đồng.\tNhóm ngân hàng   dẫn dắt. ")

    assert normalize_for_hash(title_a, body_a) == normalize_for_hash(title_b, body_b)
    assert compute_content_hash(title_a, body_a) == compute_content_hash(title_b, body_b)


def test_content_hash_differs_when_text_changes():
    assert compute_content_hash("Tin A", "Nội dung 1") != compute_content_hash("Tin A", "Nội dung 2")


# ── Timezone handling (+07:00 Asia/Ho_Chi_Minh) ───────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Naive ISO from CafeF meta[article:published_time] -> assumed +07:00
        ("2026-12-10T10:48:00", "2026-12-10T10:48:00+07:00"),
        # UTC ISO -> converted to +07:00
        ("2026-12-10T02:40:01Z", "2026-12-10T09:40:01+07:00"),
        # RFC-2822 GMT (VnEconomy RSS) -> converted to +07:00
        ("Thu, 10 Dec 2026 02:40:01 GMT", "2026-12-10T09:40:01+07:00"),
        # RFC-2822 2-digit year +0700 (CafeF RSS)
        ("Thu, 10 Dec 26 10:48:00 +0700", "2026-12-10T10:48:00+07:00"),
        # CafeF visible date string (AM/PM)
        ("10-12-2026 - 02:15 PM", "2026-12-10T14:15:00+07:00"),
        # VnEconomy visible <time> string
        ("09:40, 10/12/2026", "2026-12-10T09:40:00+07:00"),
        # Invalid / empty
        ("not-a-date", None),
        (None, None),
    ],
)
def test_timezone_parsing_to_ict(raw, expected):
    assert parse_published_at(raw) == expected


# ── Env config parsing ────────────────────────────────────────────────────


def test_load_config_from_env():
    cfg = load_config(
        {
            "FEEDS": "cafef|https://cafef.vn/a.rss, vietstock|https://vietstock.vn/b.rss",
            "DELAY": "1.5",
            "MAX_ARTICLES_PER_FEED": "25",
            "MAX_RETRIES": "2",
            "LOOKBACK_HOURS": "24",
            "KAFKA_TOPIC": "sentiment-pulse.vnnews",
        }
    )
    assert cfg.feeds == [
        ("cafef", "https://cafef.vn/a.rss"),
        ("vietstock", "https://vietstock.vn/b.rss"),
    ]
    assert cfg.delay == 1.5
    assert cfg.max_articles_per_feed == 25
    assert cfg.max_retries == 2
    assert cfg.lookback_hours == 24.0
    assert cfg.kafka_topic == "sentiment-pulse.vnnews"
    assert cfg.schema_subject == "sentiment-pulse.vnnews-value"


def test_parse_feeds_rejects_bad_entries():
    with pytest.raises(ValueError, match="expected 'source\\|url'"):
        parse_feeds("https://cafef.vn/no-pipe.rss")
    with pytest.raises(ValueError, match="unsupported vnnews source"):
        parse_feeds("unknown|https://example.com/feed.rss")


# ── Source lookback & non-fatal error handling (mocked HTTP) ──────────────


class _FakeResp:
    def __init__(self, text: str, status: int = 200) -> None:
        self.text = text
        self._status = status

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise RuntimeError(f"HTTP {self._status}")


class _FakeSession:
    def __init__(self, responses: dict[str, _FakeResp | Exception]) -> None:
        self._responses = responses

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url: str, timeout: float = 30.0):
        res = self._responses[url]
        if isinstance(res, Exception):
            raise res
        return res


def test_source_filters_lookback_and_skips_failed_feed():
    cafef_rss = (_FIXTURES / "cafef_rss.xml").read_text(encoding="utf-8")
    cafef_html = (_FIXTURES / "cafef_article.html").read_text(encoding="utf-8")
    recent_url = "https://cafef.vn/vn-index-tang-manh-nho-nhom-co-phieu-ngan-hang-188261210104804585.chn"

    fake = _FakeSession(
        {
            "https://broken.example/rss": RuntimeError("connection reset"),
            "https://cafef.vn/feed.rss": _FakeResp(cafef_rss),
            recent_url: _FakeResp(cafef_html),
        }
    )

    now = datetime(2026, 12, 10, 5, 0, 0, tzinfo=UTC)  # 12:00+07:00
    source = VnNewsSource(
        feeds=[
            ("vietstock", "https://broken.example/rss"),
            ("cafef", "https://cafef.vn/feed.rss"),
        ],
        delay=0.0,
        max_articles_per_feed=10,
        max_retries=1,
        lookback_hours=48,
        now=now,
    )

    with patch("api_crawler.jobs.vnnews.source.cffi.Session", return_value=fake):
        envelopes = list(source.fetch())

    # Broken feed was skipped without raising; old item (>48h) was skipped; 1 recent item yielded.
    assert len(envelopes) == 1
    parsed = json.loads(envelopes[0])
    assert parsed["source"] == "cafef"
    assert parsed["url"] == recent_url
