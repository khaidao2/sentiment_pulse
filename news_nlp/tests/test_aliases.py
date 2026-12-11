"""The ticker guard, pinned on the real seed (dbt/seeds/security_aliases.csv).

Phase 2 acceptance is >=90% ticker-resolution precision with GAS/CEO/ONE in
the audit set. These cases are the ways that number is lost.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

import pytest
from aliases import (
    Alias,
    article_text,
    fold,
    load_seed,
    normalize_alias,
    resolve,
)

SEED = Path(__file__).resolve().parents[2] / "dbt" / "seeds" / "security_aliases.csv"
DAY = date(2026, 12, 10)


@pytest.fixture(scope="module")
def aliases() -> list[Alias]:
    return load_seed(SEED)


def _accepted(text: str, aliases: list[Alias]) -> dict[str, str]:
    return {m.symbol: m.reason for m in resolve(text, aliases, DAY).accepted}


def _pending(text: str, aliases: list[Alias]) -> set[str]:
    return {m.symbol for m in resolve(text, aliases, DAY).needs_confirmation}


# --- the seed itself ---------------------------------------------------------

def test_seed_rows_are_unique_and_normalised(aliases):
    keys = Counter((a.alias_norm, a.symbol) for a in aliases)
    assert [k for k, n in keys.items() if n > 1] == []
    raw = SEED.read_text(encoding="utf-8").splitlines()[1:]
    assert [r.split(",")[0] for r in raw] == [a.alias_norm for a in aliases], \
        "alias_norm in the CSV must already be normalize_alias() output"


def test_seed_covers_vn30_and_the_design_doc_ambiguous_list(aliases):
    tickers = {a.symbol for a in aliases if a.alias_type == "ticker"}
    assert len(tickers - {"CEO", "DIG", "FIT", "HOT", "NAV", "ONE", "SAV", "TNT"}) == 30
    ambiguous = {a.symbol for a in aliases if a.alias_type == "ticker" and a.requires_context}
    assert {"GAS", "CEO", "ONE", "HOT", "FIT", "NAV", "DIG", "SAV", "TNT"} <= ambiguous


def test_every_ticker_has_one_sector(aliases):
    sectors: dict[str, set[str]] = {}
    for a in aliases:
        sectors.setdefault(a.symbol, set()).add(a.sector_code)
    assert {s: v for s, v in sectors.items() if len(v) != 1} == {}


# --- the guard ---------------------------------------------------------------

def test_unambiguous_ticker_is_accepted_bare(aliases):
    assert _accepted("HPG tăng trần phiên sáng", aliases) == {"HPG": "unambiguous"}


def test_lowercase_word_is_never_a_ticker(aliases):
    text = "Giá gas bán lẻ tăng 20.000 đồng/bình"
    assert _accepted(text, aliases) == {}
    assert _pending(text, aliases) == set()


def test_bare_ambiguous_ticker_waits_for_confirmation(aliases):
    text = "Giá GAS hóa lỏng tăng mạnh"
    assert _accepted(text, aliases) == {}
    assert _pending(text, aliases) == {"GAS"}


def test_job_title_is_not_ceo_group(aliases):
    text = "CEO của Vingroup cho biết doanh thu quý 3 tăng"
    assert _accepted(text, aliases) == {"VIC": "name"}
    # Held for the model, not dropped: in the first 229 labelled articles the
    # model turned down every job-title CEO and confirmed the one real ticker
    # ("CEO, IDC và MBS ghi nhận giá trị mua ròng").
    assert _pending(text, aliases) == {"CEO"}
    assert _accepted("Cổ phiếu CEO tăng trần", aliases) == {"CEO": "financial_syntax"}


def test_acronym_in_parentheses_is_not_a_ticker():
    acronym = Alias("cpi", "CPI", "SECTOR:OTHER", "ticker", True, date(2000, 1, 1), date(2099, 12, 31))
    text = "Chỉ số giá tiêu dùng (CPI) tháng 11 tăng 0,3%"
    assert resolve(text, [acronym], DAY).accepted == ()
    assert resolve(text, [acronym], DAY).needs_confirmation == ()
    assert resolve("mã CPI tăng trần", [acronym], DAY).symbols == {"CPI"}


@pytest.mark.parametrize("text", [
    "Cổ phiếu GAS giảm sàn",
    "mã GAS bị bán mạnh",
    "PV Gas (GAS) báo lãi",
    "niêm yết trên HOSE: GAS",
    "(HOSE: GAS) công bố",
])
def test_financial_syntax_accepts_ambiguous_ticker(text, aliases):
    assert "GAS" in _accepted(text, aliases)


def test_company_name_cooccurrence_accepts_ambiguous_ticker(aliases):
    text = "Tổng Công ty Khí Việt Nam công bố kết quả. GAS dự kiến chia cổ tức."
    accepted = resolve(text, aliases, DAY).accepted
    reasons = {(m.span, m.reason) for m in accepted}
    assert ("GAS", "company_name") in reasons
    assert ("Tổng Công ty Khí Việt Nam", "name") in reasons


def test_ticker_list_inherits_financial_syntax(aliases):
    assert _accepted("Nhóm mã CEO, DIG và HPG dẫn dắt thị trường", aliases) == {
        "CEO": "financial_syntax", "DIG": "ticker_list", "HPG": "unambiguous",
    }


def test_list_after_an_unanchored_ticker_does_not_spread(aliases):
    assert _pending("Ông Nam, chủ tịch VCB, DIG cho biết", aliases) == {"DIG"}


@pytest.mark.parametrize("text", ["VCBS khuyến nghị mua", "HPGX", "mãGAS"])
def test_word_boundaries(text, aliases):
    assert _accepted(text, aliases) == {}


def test_name_match_ignores_case_and_tone_placement(aliases):
    for text in ["HÒA PHÁT lãi lớn", "Tập đoàn Hoà Phát lãi lớn"]:
        assert _accepted(text, aliases) == {"HPG": "name"}, text


def test_longest_name_wins_on_overlap(aliases):
    [m] = resolve("Tập đoàn Hòa Phát lãi lớn", aliases, DAY).accepted
    assert m.span == "Tập đoàn Hòa Phát"
    assert m.alias_type == "company_name"


def test_offsets_index_article_text(aliases):
    text = article_text("Hoà Phát (HPG) lãi kỷ lục", "Cổ phiếu GAS và VCB cùng tăng.")
    res = resolve(text, aliases, DAY)
    assert res.accepted
    for m in res.accepted + res.needs_confirmation:
        assert text[m.start:m.end] == m.span


def test_alias_outside_validity_window_does_not_match():
    old = Alias("xyz", "XYZ", "SECTOR:OTHER", "ticker", False,
                date(2010, 1, 1), date(2020, 12, 31))
    assert resolve("XYZ tăng", [old], date(2019, 6, 1)).symbols == {"XYZ"}
    assert resolve("XYZ tăng", [old], DAY).symbols == frozenset()


def test_fold_is_length_preserving():
    for s in ["Hoà Phát", "HOÀ PHÁT", "Thuỷ sản", "khoẻ"]:
        assert len(fold(s)) == len(s)
    assert normalize_alias("  Hoà   PHÁT ") == "hòa phát"


def test_fold_leaves_closed_syllables_alone():
    assert fold("Tập đoàn") == "Tập đoàn"
    assert fold("Hoà") == "Hòa"


# --- SSI-generated aliases ---------------------------------------------------

def _ssi(symbol, name, icb="8355"):
    return {"symbol": symbol, "name_vi": name, "icb_code": icb,
            "first_trading_date": None, "last_trading_date": None}


def test_ssi_rows_extend_the_seed_without_overriding_it(aliases):
    from aliases import aliases_from_ssi
    rows = aliases_from_ssi(
        [_ssi("GAS", "Tổng Công ty Khí Việt Nam - CTCP", "0573"),
         _ssi("SSB", "Ngân hàng Thương mại Cổ phần Đông Nam Á"),
         _ssi("NKG", "Công ty Cổ phần Thép Nam Kim", "1757"),
         _ssi("A32", "Công ty Cổ phần 32", "3765"),
         _ssi("BSR", "Công ty Cổ phần Lọc hóa dầu Bình Sơn", "0533")],
        vn30=["GAS", "SSB", "BSR"], seed=aliases)
    by = {(a.alias_norm, a.symbol): a for a in rows}
    assert by[("gas", "GAS")].requires_context, "the seed's ambiguity flag survives VN30 membership"
    assert not by[("bsr", "BSR")].requires_context, "a VN30 ticker the seed lacks is unambiguous"
    assert by[("nkg", "NKG")].requires_context, "outside VN30 a bare code needs context"
    assert by[("nkg", "NKG")].sector_code == "SECTOR:STEEL"
    assert ("thép nam kim", "NKG") in by
    assert ("ngân hàng đông nam á", "SSB") in by and ("đông nam á", "SSB") not in by
    assert ("ngân hàng tmcp đông nam á", "SSB") in by
    assert ("32", "A32") not in by, "fewer than three words left: no short name"
    assert sum(1 for k in by if k == ("gas", "GAS")) == 1


def test_southeast_asia_is_not_seabank(aliases):
    from aliases import aliases_from_ssi
    rows = aliases_from_ssi([_ssi("SSB", "Ngân hàng Thương mại Cổ phần Đông Nam Á")], ["SSB"], aliases)
    assert resolve("Kinh tế Đông Nam Á tăng trưởng 5%", rows, DAY).symbols == frozenset()
    assert resolve("Ngân hàng TMCP Đông Nam Á báo lãi", rows, DAY).symbols == {"SSB"}
