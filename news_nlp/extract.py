"""One article in, N grounded entity rows out (design doc section 3.2, subtasks 1-5).

The guard (aliases.resolve) decides WHICH stocks may appear; the model decides
how each is talked about. So:

  * the model is handed the candidate tickers and may return only those;
  * a requires_context candidate the guard held back is accepted only if the
    model returns it (rule c), and is recorded as resolution='llm_confirmed';
  * offsets always come from the guard's mention, never from the model;
  * evidence_text is the model's quote when it is verbatim in the article,
    otherwise the sentence around the mention, so every row can be audited
    against the archived text.

Pure: the model is any `Complete` callable. No HTTP, no ClickHouse.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from aliases import Alias, Mention, article_text, resolve
from pydantic import ValidationError
from schema import (
    EVENT_TYPES,
    MARKET_SYMBOL,
    SECTORS,
    EntityRow,
    LlmEntity,
    LlmReply,
    normalise_scores,
)

Complete = Callable[[str, str], str]

#: Prompt contract version. Part of model_version, so a prompt change is a new
#: model_version and old rows stay comparable rather than silently mixed.
PROMPT_VERSION = "v1"

#: Bound on the text sent to a CPU model. Lead paragraphs carry the entities in
#: Vietnamese financial news; the tail is boilerplate and related-article lists.
MAX_CHARS = 4000

#: Bound on UNCONFIRMED candidates listed for one article.
MAX_UNCONFIRMED = 25

#: Candidates per model call. Each returned entity costs ~170 tokens, so a
#: market wrap with 33 candidates needs ~5.7k reply tokens: past MAX_TOKENS
#: and past the gateway's ~240s receive timeout at ~19 tok/s. Twelve keep a
#: reply near 2k tokens. An article at or under this bound sends the same
#: single prompt as before chunking, so PROMPT_VERSION stays v1.
CHUNK_SIZE = 12

#: Appended to every prompt after the first: sector and market entities come
#: from the first call only, so later calls cannot repeat or contradict them.
STOCKS_ONLY = ('Sector and market entities for this article are already handled: '
               'return only scope "stock" entities for the candidates above.')

SYSTEM = f"""Bạn là chuyên gia phân tích tin tức tài chính Việt Nam.
You read one Vietnamese financial news article and return JSON only:
{{"entities": [{{"scope": "stock|sector|market", "symbol": "...", "entity_span": "...",
  "evidence_text": "...", "pos_score": 0.0, "neg_score": 0.0, "neu_score": 0.0,
  "relevance": 0.0, "confidence": 0.0, "event_type": "...", "severity": "low|medium|high|critical"}}]}}

Rules:
- scope "stock": symbol MUST be copied from CANDIDATES. Include a candidate only if the
  article really talks about that listed company. A candidate marked UNCONFIRMED may be an
  ordinary word (CEO = job title, GAS = cooking gas): include it only if it is the company.
- scope "sector": symbol from {", ".join(SECTORS)}, only when the article discusses the
  whole industry.
- scope "market": symbol "{MARKET_SYMBOL}", only for market-wide or macro news (SBV rates,
  FX, VN-Index, foreign flows).
- Each entity gets its OWN sentiment: one article can be positive for one bank and negative
  for another. pos/neg/neu scores describe the news for that entity's share price.
- evidence_text: copy the sentence from the article, verbatim, that supports the sentiment.
- relevance: how central the entity is to the article (0-1).
- event_type, one of: {", ".join(EVENT_TYPES)}.
- severity "critical" only for fraud, insolvency, default, arrests, trading halts.
- No candidates and no sector or market news: return {{"entities": []}}.
"""


@dataclass
class Outcome:
    rows: list[EntityRow] = field(default_factory=list)
    dropped: Counter[str] = field(default_factory=Counter)


def model_version(model: str) -> str:
    return f"llm-{model.replace(':', '-')}-{PROMPT_VERSION}"


def candidate_lines(accepted: list[Mention], pending: list[Mention]) -> list[str]:
    lines = [f"- {m.symbol} (\"{m.span}\")" for m in _first_per_symbol(accepted)]
    unconfirmed = [m for m in _first_per_symbol(pending)
                   if m.symbol not in {a.symbol for a in accepted}]
    # With SSI's ~1,500 codes a market wrap can hold dozens of bare tickers;
    # the first MAX_UNCONFIRMED in reading order keep the prompt bounded.
    lines += [f"- {m.symbol} (\"{m.span}\") UNCONFIRMED" for m in unconfirmed[:MAX_UNCONFIRMED]]
    return lines


def user_prompts(text: str, accepted: list[Mention], pending: list[Mention]) -> list[str]:
    """One prompt per CHUNK_SIZE candidates; always at least one."""
    lines = candidate_lines(accepted, pending)
    chunks = [lines[i:i + CHUNK_SIZE] for i in range(0, len(lines), CHUNK_SIZE)] or [[]]
    prompts = []
    for i, chunk in enumerate(chunks):
        head = "CANDIDATES:\n" + ("\n".join(chunk) or "(none)")
        if i:
            head += "\n\n" + STOCKS_ONLY
        prompts.append(head + "\n\nARTICLE:\n" + text[:MAX_CHARS])
    return prompts


def parse_reply(content: str) -> list[dict]:
    """The entities array, recovered from fences or chatter; anything else is an error."""
    content = content.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", content, re.DOTALL)
    if fenced:
        content = fenced.group(1).strip()
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"no JSON object in reply: {content[:120]!r}")
    return LlmReply.model_validate(json.loads(content[start:end + 1])).entities


def _first_per_symbol(mentions: list[Mention]) -> list[Mention]:
    seen: dict[str, Mention] = {}
    for m in mentions:
        seen.setdefault(m.symbol, m)
    return list(seen.values())


_SENTENCE_END = re.compile(r"[.!?…\n]")


def sentence_around(text: str, start: int, end: int) -> str:
    left = max((m.end() for m in _SENTENCE_END.finditer(text, 0, start)), default=0)
    right_m = _SENTENCE_END.search(text, end)
    right = right_m.end() if right_m else len(text)
    return text[left:right].strip()


def _evidence(text: str, quoted: str, start: int, end: int) -> str:
    if len(quoted) >= 12 and quoted in text:
        return quoted
    return sentence_around(text, start, end)


def extract(*, content_hash: str, article_id: str, title: str | None, body: str | None,
            published: date, aliases: list[Alias], complete: Complete,
            model: str) -> Outcome:
    text = article_text(title, body)
    res = resolve(text, aliases, published)
    accepted, pending = list(res.accepted), list(res.needs_confirmation)
    # Every chunk is asked before any row is built: one failed call fails the
    # whole article, so an article is never written half-labelled.
    replies = [(i, raw)
               for i, prompt in enumerate(user_prompts(text, accepted, pending))
               for raw in parse_reply(complete(SYSTEM, prompt))]

    first_accepted = {m.symbol: m for m in reversed(accepted)}
    first_pending = {m.symbol: m for m in reversed(pending)}
    out = Outcome()
    seen: set[tuple[str, str]] = set()
    for chunk, raw in replies:
        try:
            e = LlmEntity.model_validate(raw)
        except ValidationError:
            out.dropped["invalid"] += 1
            continue
        if chunk and e.scope != "stock":
            out.dropped["not_a_candidate"] += 1
            continue
        if (e.scope, e.symbol) in seen:
            out.dropped["duplicate"] += 1
            continue

        if e.scope == "stock":
            if e.symbol in first_accepted:
                m = first_accepted[e.symbol]
                resolution = m.reason
            elif e.symbol in first_pending:
                m = first_pending[e.symbol]
                resolution = "llm_confirmed"
            else:
                out.dropped["not_a_candidate"] += 1
                continue
            span, start, end = m.span, m.start, m.end
        else:
            # Sector and market rows have no ticker mention: ground them on the
            # quoted evidence, and refuse them when the quote is not in the text.
            quote = e.evidence_text or e.entity_span
            start = text.find(quote) if quote else -1
            if start < 0:
                out.dropped["ungrounded"] += 1
                continue
            span, end, resolution = quote, start + len(quote), e.scope

        pos, neg, neu, polarity = normalise_scores(e)
        seen.add((e.scope, e.symbol))
        out.rows.append(EntityRow(
            content_hash=content_hash, article_id=article_id,
            model_version=model_version(model), scope=e.scope, symbol=e.symbol,
            entity_span=span, span_start=start, span_end=end,
            evidence_text=_evidence(text, e.evidence_text, start, end),
            polarity=polarity, pos_score=pos, neg_score=neg, neu_score=neu,
            relevance=e.relevance, confidence=e.confidence,
            event_type=e.event_type, severity=e.severity, resolution=resolution,
        ))
    return out
