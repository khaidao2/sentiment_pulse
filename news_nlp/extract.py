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

v2 (2026-12-11), after an audit of 100 articles found the model dropped most
tickers of a market wrap: the article goes to the model in parts of at most
MAX_CHARS and MAX_CANDIDATES, each part listing only its own candidates, so nothing past the first
4,000 characters is lost; the prompt asks for every candidate a part names,
price-move lists included; and the cap on unconfirmed candidates is gone, as a
part bounds them. Outcome counts the guard's certain candidates and how many
got a row, which the job gates on (run.py MIN_RECALL).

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
PROMPT_VERSION = "v2"

#: Bound on the text of one model call. A longer article is sent in parts.
MAX_CHARS = 4000

#: Bound on the distinct candidates of one model call. The reply costs about
#: 400 characters per entity, and the gateway cuts a call at about 240 s: a
#: live check on 6 market wraps took 214-249 s for 14-22 entities, 3 of them
#: timing out. 10 candidates keeps a reply near 4,000 characters, ~100 s.
MAX_CANDIDATES = 10

#: Bound on the parts of one article: a 60-ticker market wrap, or 32,000
#: characters. Past it is boilerplate and link lists.
MAX_PARTS = 8

SYSTEM = f"""Bạn là chuyên gia phân tích tin tức tài chính Việt Nam.
You read one Vietnamese financial news article and return JSON only:
{{"entities": [{{"scope": "stock|sector|market", "symbol": "...", "entity_span": "...",
  "evidence_text": "...", "pos_score": 0.0, "neg_score": 0.0, "neu_score": 0.0,
  "relevance": 0.0, "confidence": 0.0, "event_type": "...", "severity": "low|medium|high|critical"}}]}}

Rules:
- scope "stock": symbol MUST be copied from CANDIDATES. Return EVERY candidate that the
  text names as a listed company, one entity each, including stocks named only in a list
  of price moves ("GAS (+1.96%), QTP (+1%)"): give those a low relevance and the sentiment
  of their own move. A candidate marked UNCONFIRMED may be an ordinary word (CEO = job
  title, GAS = cooking gas): leave it out only when it is not the company.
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
    #: Distinct stocks the guard accepted on its own, and how many got a row:
    #: the model's recall on candidates it had no reason to refuse.
    n_accepted: int = 0
    n_accepted_kept: int = 0


def model_version(model: str) -> str:
    return f"llm-{model.replace(':', '-')}-{PROMPT_VERSION}"


def user_prompt(text: str, accepted: list[Mention], pending: list[Mention],
                part: int = 1, parts: int = 1) -> str:
    lines = [f"- {m.symbol} (\"{m.span}\")" for m in _first_per_symbol(accepted)]
    unconfirmed = [m for m in _first_per_symbol(pending)
                   if m.symbol not in {a.symbol for a in accepted}]
    lines += [f"- {m.symbol} (\"{m.span}\") UNCONFIRMED" for m in unconfirmed]
    head = "ARTICLE:" if parts == 1 else f"ARTICLE, part {part} of {parts}:"
    return ("CANDIDATES:\n" + ("\n".join(lines) or "(none)")
            + f"\n\n{head}\n" + text[:MAX_CHARS])


_BREAK = re.compile(r"\n|(?<=[.!?…])\s")


def split_parts(text: str, mentions: list[Mention] = (), size: int = MAX_CHARS,
                most: int = MAX_CANDIDATES, limit: int = MAX_PARTS) -> list[tuple[int, int]]:
    """(start, end) of consecutive parts, cut after a line or sentence end, each
    at most `size` characters and naming at most `most` distinct candidates.

    A single sentence over either bound is a part of its own (a 40-ticker list
    with no full stop): a mention is never split, and nothing is dropped below
    `limit` parts.
    """
    ends = sorted({m.end() for m in _BREAK.finditer(text)} | {len(text)})
    by_start = sorted((m.start, m.symbol) for m in mentions)
    parts: list[tuple[int, int]] = []
    start = 0
    while start < len(text) and len(parts) < limit:
        end = None
        for b in ends:
            if b <= start:
                continue
            names = {sym for pos, sym in by_start if start <= pos < b}
            if end is not None and (b - start > size or len(names) > most):
                break
            end = b
        parts.append((start, end))
        start = end
    return parts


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
    spans = split_parts(text, accepted + pending)
    out = Outcome()

    # (scope, symbol) -> (entity, the part's first accepted / pending mention)
    best: dict[tuple[str, str], tuple[LlmEntity, Mention | None, bool]] = {}
    for n, (lo, hi) in enumerate(spans, 1):
        part_acc = [m for m in accepted if lo <= m.start < hi]
        part_pend = [m for m in pending if lo <= m.start < hi]
        # Later parts are asked only about their own stocks; sector and market
        # news is judged from the lead, as in v1.
        if n > 1 and not part_acc and not part_pend:
            continue
        reply = complete(SYSTEM, user_prompt(text[lo:hi], part_acc, part_pend, n, len(spans)))
        first_acc = {m.symbol: m for m in reversed(part_acc)}
        first_pend = {m.symbol: m for m in reversed(part_pend)}
        seen: set[tuple[str, str]] = set()
        for raw in parse_reply(reply):
            try:
                e = LlmEntity.model_validate(raw)
            except ValidationError:
                out.dropped["invalid"] += 1
                continue
            key = (e.scope, e.symbol)
            if key in seen:
                out.dropped["duplicate"] += 1
                continue
            seen.add(key)
            m, is_accepted = None, False
            if e.scope == "stock":
                if e.symbol in first_acc:
                    m, is_accepted = first_acc[e.symbol], True
                elif e.symbol in first_pend:
                    m = first_pend[e.symbol]
                else:
                    out.dropped["not_a_candidate"] += 1
                    continue
            # One row per entity and article: the part that found it most
            # relevant speaks for it; on a tie, the earlier part.
            if key not in best or e.relevance > best[key][0].relevance:
                best[key] = (e, m, is_accepted)

    for e, m, is_accepted in best.values():
        if m is not None:
            span, start, end = m.span, m.start, m.end
            resolution = m.reason if is_accepted else "llm_confirmed"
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
        out.rows.append(EntityRow(
            content_hash=content_hash, article_id=article_id,
            model_version=model_version(model), scope=e.scope, symbol=e.symbol,
            entity_span=span, span_start=start, span_end=end,
            evidence_text=_evidence(text, e.evidence_text, start, end),
            polarity=polarity, pos_score=pos, neg_score=neg, neu_score=neu,
            relevance=e.relevance, confidence=e.confidence,
            event_type=e.event_type, severity=e.severity, resolution=resolution,
        ))

    covered = spans[-1][1] if spans else 0
    certain = {m.symbol for m in accepted if m.start < covered}
    out.n_accepted = len(certain)
    out.n_accepted_kept = len(certain & {r.symbol for r in out.rows if r.scope == "stock"})
    return out
