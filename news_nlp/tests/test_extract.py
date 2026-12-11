"""Extraction with a scripted model: the guard and grounding, not the model, are under test."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from aliases import article_text, load_seed
from extract import extract, model_version, parse_reply, sentence_around, user_prompt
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
    p = user_prompt(text, [], [])
    assert len(p) < 4100
    assert "(none)" in p


def test_model_version_records_model_and_prompt():
    assert model_version("qwen2.5:7b-instruct") == "llm-qwen2.5-7b-instruct-v2"


def test_sentence_around():
    t = "Một. Hai ba bốn. Năm."
    assert sentence_around(t, t.index("ba"), t.index("ba") + 2) == "Hai ba bốn."


def test_prompt_lists_every_unconfirmed_candidate():
    from aliases import Mention
    pending = [Mention(f"A{i:02d}", "SECTOR:OTHER", f"A{i:02d}", i * 5, i * 5 + 3, "ticker", "unconfirmed")
               for i in range(40)]
    p = user_prompt("x", [], pending)
    assert p.count("UNCONFIRMED") == 40


# --- v2: long articles in parts, recall counted ---------------------------------

def test_split_parts_cuts_at_sentence_ends_and_covers_the_text():
    from extract import split_parts
    text = ("Câu một dài vừa phải. " * 400).strip()
    parts = split_parts(text)
    assert parts[0][0] == 0 and all(b == c for (_, b), (c, _) in zip(parts, parts[1:], strict=False))
    assert all(hi - lo <= 4000 for lo, hi in parts)
    assert all(text[hi - 1] in ". " for _, hi in parts[:-1])
    assert parts[-1][1] == len(text)


def test_split_parts_stops_at_max_parts():
    from extract import MAX_PARTS, split_parts
    assert len(split_parts("x. " * 20_000)) == MAX_PARTS


def test_split_parts_bounds_candidates_per_part():
    from aliases import Mention
    from extract import split_parts
    # 25 sentences, one ticker each, short enough that size alone is one part.
    text = " ".join(f"T{i:02d} tăng." for i in range(25))
    mentions = [Mention(f"T{i:02d}", "SECTOR:OTHER", f"T{i:02d}", text.index(f"T{i:02d}"),
                        text.index(f"T{i:02d}") + 3, "ticker", "unambiguous") for i in range(25)]
    parts = split_parts(text, mentions, most=10)
    assert [sum(lo <= m.start < hi for m in mentions) for lo, hi in parts] == [10, 10, 5]
    assert parts[-1][1] == len(text)


def test_split_parts_keeps_an_overfull_sentence_whole():
    from aliases import Mention
    from extract import split_parts
    text = ", ".join(f"T{i:02d}" for i in range(15)) + " đều tăng."
    mentions = [Mention(f"T{i:02d}", "SECTOR:OTHER", f"T{i:02d}", text.index(f"T{i:02d}"),
                        text.index(f"T{i:02d}") + 3, "ticker", "unambiguous") for i in range(15)]
    assert split_parts(text, mentions, most=10) == [(0, len(text))]


def test_stock_past_the_first_part_gets_its_own_call():
    filler = "Thị trường đi ngang trong phiên sáng nay. " * 120   # ~5,000 characters
    prompts: list[str] = []
    out = run("VCB tăng", filler + "Cuối phiên, HPG giảm mạnh.",
              scripted(ent(symbol="VCB"), ent(symbol="HPG", relevance=0.3), prompts=prompts))
    assert len(prompts) == 2
    assert "- VCB" in prompts[0] and "- HPG" not in prompts[0]
    assert "- HPG" in prompts[1] and "part 2 of 2" in prompts[1]
    assert {r.symbol for r in out.rows} == {"VCB", "HPG"}
    hpg = next(r for r in out.rows if r.symbol == "HPG")
    assert hpg.span_start > 4000
    assert out.n_accepted == out.n_accepted_kept == 2


def test_later_part_without_candidates_is_not_sent():
    filler = "Thị trường đi ngang trong phiên sáng nay. " * 120
    prompts: list[str] = []
    run("VCB tăng", filler, scripted(ent(symbol="VCB"), prompts=prompts))
    assert len(prompts) == 1


def test_recall_counts_accepted_stocks_without_a_row():
    out = run("VCB và HPG cùng tăng", "", scripted(ent(symbol="VCB")))
    assert (out.n_accepted, out.n_accepted_kept) == (2, 1)
