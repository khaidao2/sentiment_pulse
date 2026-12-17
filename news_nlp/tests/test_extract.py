"""Extraction with a scripted model: the guard and grounding, not the model, are under test."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import extract as extract_mod
import pytest
from aliases import article_text, load_seed
from extract import extract, model_version, parse_reply, sentence_around, user_prompts
from pydantic import ValidationError
from schema import LlmEntity, normalise_scores

SEED = Path(__file__).resolve().parents[2] / "dbt" / "seeds" / "security_aliases.csv"
ALIASES = load_seed(SEED)
DAY = date(2026, 12, 10)


def ent(scope="stock", symbol="VCB", **kw) -> dict:
    base = {"scope": scope, "symbol": symbol, "entity_span": symbol, "evidence_text": "",
            "pos_score": 0.1, "neg_score": 0.1, "neu_score": 0.8, "relevance": 0.5,
            "confidence": 0.8, "event_type": "other", "severity": "low"}
    return base | kw


def scripted(*entities: dict, prompts: list | None = None):
    def complete(system: str, user: str) -> str:
        if prompts is not None:
            prompts.append(user)
        return json.dumps({"entities": list(entities)}, ensure_ascii=False)
    return complete


def run(title: str, body: str, complete):
    return extract(content_hash="h" * 64, article_id="a1", title=title, body=body,
                   published=DAY, aliases=ALIASES, complete=complete, model="qwen2.5:7b-instruct")


# --- design doc acceptance: multi-stock contrasting polarity ------------------

def test_one_article_two_stocks_opposite_polarity():
    title = "VCB lãi kỷ lục, HPG lỗ quý thứ hai liên tiếp"
    body = "Vietcombank báo lãi tăng 30%. Trong khi đó Hòa Phát lỗ do giá thép giảm."
    out = run(title, body, scripted(
        ent(symbol="VCB", pos_score=0.85, neg_score=0.05, neu_score=0.10,
            event_type="earnings_beat", evidence_text="Vietcombank báo lãi tăng 30%."),
        ent(symbol="HPG", pos_score=0.08, neg_score=0.72, neu_score=0.20,
            event_type="earnings_miss", evidence_text="Hòa Phát lỗ do giá thép giảm."),
    ))
    by = {r.symbol: r for r in out.rows}
    assert by["VCB"].polarity == "pos" and by["HPG"].polarity == "neg"
    assert by["VCB"].evidence_text == "Vietcombank báo lãi tăng 30%."
    assert by["HPG"].event_type == "earnings_miss"


# --- the guard decides which stocks may appear --------------------------------

def test_model_cannot_add_a_stock_the_guard_did_not_find():
    out = run("VCB lãi lớn", "", scripted(ent(symbol="VCB"), ent(symbol="ACB")))
    assert [r.symbol for r in out.rows] == ["VCB"]
    assert out.dropped["not_a_candidate"] == 1


def test_unconfirmed_candidate_is_offered_and_confirmed_only_by_the_model():
    prompts: list[str] = []
    out = run("Cổ đông CEO Group lo ngại", "Giá GAS tăng mạnh.",
              scripted(prompts=prompts))
    assert "GAS (\"GAS\") UNCONFIRMED" in prompts[0]
    assert out.rows == []

    out = run("Giá GAS tăng mạnh", "", scripted(ent(symbol="GAS", pos_score=0.7, neu_score=0.2)))
    [row] = out.rows
    assert row.resolution == "llm_confirmed"


def test_ceo_job_title_left_out_by_the_model_writes_nothing():
    out = run("CEO của Vingroup cho biết", "Doanh thu tăng.",
              scripted(ent(symbol="VIC", pos_score=0.6, neu_score=0.3)))
    assert [(r.symbol, r.resolution) for r in out.rows] == [("VIC", "name")]


# --- grounding ----------------------------------------------------------------

def test_offsets_come_from_the_guard_not_the_model():
    title, body = "Tin chứng khoán", "Hôm nay cổ phiếu HPG tăng trần."
    out = run(title, body, scripted(ent(symbol="HPG", entity_span="Hoa Phat Group")))
    [row] = out.rows
    text = article_text(title, body)
    assert text[row.span_start:row.span_end] == row.entity_span == "HPG"
    assert row.resolution == "unambiguous"


def test_paraphrased_evidence_falls_back_to_the_sentence():
    title, body = "Tin ngân hàng", "Mở đầu. Vietcombank báo lãi tăng mạnh. Kết thúc."
    out = run(title, body, scripted(ent(symbol="VCB", evidence_text="VCB làm ăn tốt")))
    assert out.rows[0].evidence_text == "Vietcombank báo lãi tăng mạnh."


def test_market_row_needs_a_verbatim_quote():
    body = "Ngân hàng Nhà nước giữ nguyên lãi suất điều hành."
    ok = run("Vĩ mô", body, scripted(ent("market", "VNINDEX", evidence_text=body)))
    assert [(r.scope, r.symbol, r.resolution) for r in ok.rows] == [("market", "VNINDEX", "market")]
    bad = run("Vĩ mô", body, scripted(ent("market", "VNINDEX", evidence_text="lãi suất giữ")))
    assert bad.rows == [] or bad.rows[0].entity_span in body
    gone = run("Vĩ mô", body, scripted(ent("market", "VNINDEX", evidence_text="không có")))
    assert gone.rows == [] and gone.dropped["ungrounded"] == 1


def test_duplicates_and_invalid_entities_are_counted_not_written():
    out = run("VCB lãi", "", scripted(
        ent(symbol="VCB"), ent(symbol="VCB"), ent(symbol="VCB", pos_score=7),
        ent("sector", "SECTOR:SPACE")))
    assert len(out.rows) == 1
    assert out.dropped == {"duplicate": 1, "invalid": 2}


# --- schema -------------------------------------------------------------------

def test_scores_are_normalised_and_polarity_is_their_argmax():
    e = LlmEntity.model_validate(ent(pos_score=0.6, neg_score=0.2, neu_score=0.4))
    pos, neg, neu, pol = normalise_scores(e)
    assert pol == "pos" and abs(pos + neg + neu - 1) < 1e-9
    tie = LlmEntity.model_validate(ent(pos_score=0.5, neg_score=0.5, neu_score=0.0))
    assert normalise_scores(tie)[3] == "neu"


@pytest.mark.parametrize("bad", [
    ent("market", "VCB"),
    ent("sector", "BANKING"),
    ent(symbol="VC B"),
    ent(relevance=1.5),
    ent(pos_score=0, neg_score=0, neu_score=0),
    ent(severity="critical", event_type="earnings_beat"),
])
def test_schema_refuses(bad):
    with pytest.raises(ValidationError):
        LlmEntity.model_validate(bad)


def test_unknown_event_type_becomes_other():
    assert LlmEntity.model_validate(ent(event_type="Rumour")).event_type == "other"


# --- reply parsing and prompt -------------------------------------------------

def test_parse_reply_recovers_fenced_json():
    assert parse_reply('Đây:\n```json\n{"entities": [{"a": 1}]}\n```') == [{"a": 1}]


def test_parse_reply_refuses_non_json():
    with pytest.raises(ValueError):
        parse_reply("Tôi không biết")


def test_prompt_lists_each_symbol_once_and_truncates():
    text = article_text("VCB và Vietcombank", "x" * 10_000)
    [p] = user_prompts(text, [], [])
    assert len(p) < 4100
    assert "(none)" in p


def test_model_version_records_model_and_prompt():
    assert model_version("qwen2.5:7b-instruct") == "llm-qwen2.5-7b-instruct-v1"


def test_sentence_around():
    t = "Một. Hai ba bốn. Năm."
    assert sentence_around(t, t.index("ba"), t.index("ba") + 2) == "Hai ba bốn."


def test_prompt_caps_unconfirmed_candidates():
    from aliases import Mention
    from extract import MAX_UNCONFIRMED
    pending = [Mention(f"A{i:02d}", "SECTOR:OTHER", f"A{i:02d}", i * 5, i * 5 + 3, "ticker", "unconfirmed")
               for i in range(40)]
    p = "".join(user_prompts("x", [], pending))
    assert p.count("UNCONFIRMED") == MAX_UNCONFIRMED
    assert "A00" in p and "A39" not in p


# --- chunking: a market wrap's candidates are split across calls ---------------

def _mentions(n: int):
    from aliases import Mention
    return [Mention(f"B{i:02d}", "SECTOR:OTHER", f"B{i:02d}", i * 5, i * 5 + 3, "ticker", "unambiguous")
            for i in range(n)]


def test_a_short_candidate_list_is_one_prompt_without_the_stocks_only_line():
    [p] = user_prompts("x", _mentions(extract_mod.CHUNK_SIZE), [])
    assert extract_mod.STOCKS_ONLY not in p
    assert p.count("\n- B") == extract_mod.CHUNK_SIZE


def test_a_long_candidate_list_is_split_and_later_calls_ask_for_stocks_only():
    from aliases import Mention
    pending = [Mention(f"C{i:02d}", "SECTOR:OTHER", f"C{i:02d}", 500 + i * 5, 503 + i * 5,
                       "ticker", "unconfirmed") for i in range(19)]
    prompts = user_prompts("x", _mentions(14), pending)   # the 2c2540d35206 shape: 14 + 19
    assert [p.count("\n- ") for p in prompts] == [12, 12, 9]
    assert [extract_mod.STOCKS_ONLY in p for p in prompts] == [False, True, True]
    assert all(p.endswith("ARTICLE:\nx") for p in prompts)


def test_rows_from_every_chunk_are_merged_and_later_market_rows_dropped(monkeypatch):
    monkeypatch.setattr(extract_mod, "CHUNK_SIZE", 1)
    body = "Vietcombank báo lãi. Hòa Phát lỗ. VN-Index giảm nhẹ."
    replies = iter([
        [ent(symbol="VCB"), ent("market", "VNINDEX", evidence_text="VN-Index giảm nhẹ.")],
        [ent(symbol="HPG"), ent("market", "VNINDEX", evidence_text="VN-Index giảm nhẹ.")],
    ])
    prompts: list[str] = []

    def complete(system: str, user: str) -> str:
        prompts.append(user)
        return json.dumps({"entities": next(replies)}, ensure_ascii=False)

    out = run("VCB và HPG", body, complete)
    assert len(prompts) == 2
    assert sorted((r.scope, r.symbol) for r in out.rows) == [
        ("market", "VNINDEX"), ("stock", "HPG"), ("stock", "VCB")]
    assert out.dropped["not_a_candidate"] == 1


def test_one_failed_chunk_fails_the_whole_article(monkeypatch):
    monkeypatch.setattr(extract_mod, "CHUNK_SIZE", 1)
    calls = iter([json.dumps({"entities": [ent(symbol="VCB")]}), "not json"])
    with pytest.raises(ValueError):
        run("VCB và HPG", "", lambda system, user: next(calls))
