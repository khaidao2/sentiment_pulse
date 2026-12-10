"""Ticker resolution with a false-positive guard (design doc section 3.2, subtasks 1-2).

Vietnamese news is full of three-letter upper-case words that are also tickers:
GAS is cooking gas, CEO is a job title, ONE and HOT are English. A plain regex
over the ticker list turns every "CEO của Vingroup" into a CEO Group mention.
So a candidate is ACCEPTED here only when one of these holds:

  unambiguous      the ticker is not flagged requires_context (HPG, VCB, ...)
  financial_syntax "(GAS)", "mã GAS", "cổ phiếu GAS", "HOSE: GAS"
  ticker_list      it sits in a ", " / " và " run that starts at an accepted
                   ticker ("mã CEO, DIG và HPG")
  company_name     its company name or short name appears in the same text
  name             the mention IS the company name ("Hòa Phát", "PV GAS")

Anything else is returned as NEEDS CONFIRMATION, never dropped silently: the
LLM step (rule c in the design doc) may confirm it, and nothing else may.

Offsets are Python string indices into article_text(), the NFC-normalised
"title\\n\\nbody". Every matching step runs on a length-preserving folded copy
of that text, so an index found there is an index into the original.

Pure stdlib: no ClickHouse, no HTTP. The job loads the rows; this decides.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

# Old-style Vietnamese tone placement ("hoà") vs new-style ("hòa"). Both are in
# daily use, often within one publisher. They differ only in an open syllable
# (word-final pair): "đoàn", "quyết" are spelled the same in both styles. Each
# pair maps two characters to two characters, so folding never moves an offset.
_TONE_FOLD = {
    "oà": "òa", "oá": "óa", "oả": "ỏa", "oã": "õa", "oạ": "ọa",
    "oè": "òe", "oé": "óe", "oẻ": "ỏe", "oẽ": "õe", "oẹ": "ọe",
    "uỳ": "ùy", "uý": "úy", "uỷ": "ủy", "uỹ": "ũy", "uỵ": "ụy",
}
_TONE_RE = re.compile("(?:" + "|".join(map(re.escape, _TONE_FOLD)) + r")(?!\w)", re.IGNORECASE)

# Words that mark the next token as a security code. Case-insensitive.
_FIN_PREFIX = r"(?:mã\s+cổ\s+phiếu|mã\s+chứng\s+khoán|cổ\s+phiếu|mã|cp|hose|hnx|upcom)\s*:?\s*"
_LIST_SEP = re.compile(r"\s*(?:,|;|và|and|&)\s*", re.IGNORECASE)

TICKER = "ticker"
NAME_TYPES = frozenset({"company_name", "short_name", "manual"})


def _fold_pair(m: re.Match[str]) -> str:
    folded = _TONE_FOLD[m.group(0).lower()]
    return folded.upper() if m.group(0).isupper() else folded


def fold(text: str) -> str:
    """NFC + new-style tone placement. Same length as the NFC input."""
    return _TONE_RE.sub(_fold_pair, unicodedata.normalize("NFC", text))


def normalize_alias(alias: str) -> str:
    """The form stored in security_aliases.alias_norm."""
    return " ".join(fold(alias).lower().split())


def article_text(title: str | None, body: str | None) -> str:
    """The text every offset refers to. Shared by the guard, the LLM and storage."""
    return unicodedata.normalize("NFC", f"{title or ''}\n\n{body or ''}")


@dataclass(frozen=True)
class Alias:
    alias_norm: str
    symbol: str
    sector_code: str
    alias_type: str
    requires_context: bool
    valid_from: date
    valid_to: date

    def valid_on(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to


@dataclass(frozen=True)
class Mention:
    symbol: str
    sector_code: str
    span: str
    start: int
    end: int
    alias_type: str
    reason: str  # unambiguous | financial_syntax | ticker_list | company_name | name | unconfirmed


@dataclass(frozen=True)
class Resolution:
    accepted: tuple[Mention, ...]
    needs_confirmation: tuple[Mention, ...]

    @property
    def symbols(self) -> frozenset[str]:
        return frozenset(m.symbol for m in self.accepted)


def _as_date(v: object) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v))


def aliases_from_rows(rows: Iterable[Mapping[str, object]]) -> list[Alias]:
    """Build aliases from security_aliases rows (ClickHouse or the seed CSV)."""
    out = []
    for r in rows:
        alias_type = str(r["alias_type"])
        if alias_type != TICKER and alias_type not in NAME_TYPES:
            raise ValueError(f"unknown alias_type {alias_type!r} for {r['symbol']}")
        out.append(Alias(
            alias_norm=normalize_alias(str(r["alias_norm"])),
            symbol=str(r["symbol"]),
            sector_code=str(r["sector_code"]),
            alias_type=alias_type,
            requires_context=bool(int(str(r["requires_context"]))),
            valid_from=_as_date(r["valid_from"]),
            valid_to=_as_date(r["valid_to"]),
        ))
    return out


def load_seed(path: Path) -> list[Alias]:
    with path.open(encoding="utf-8", newline="") as f:
        return aliases_from_rows(csv.DictReader(f))


def _name_pattern(alias_norm: str) -> re.Pattern[str]:
    body = r"\s+".join(re.escape(w) for w in alias_norm.split())
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def _ticker_pattern(symbol: str) -> re.Pattern[str]:
    # Case-SENSITIVE: "giá gas" is never GAS. "VCBS" is never VCB.
    return re.compile(rf"(?<!\w){re.escape(symbol)}(?!\w)")


def _in_financial_syntax(folded: str, start: int, end: int) -> bool:
    before, after = folded[:start], folded[end:]
    if re.search(r"\(\s*(?:(?:hose|hnx|upcom)\s*:\s*)?$", before, re.IGNORECASE) and \
            re.match(r"\s*\)", after):
        return True
    return re.search(rf"(?<!\w){_FIN_PREFIX}$", before, re.IGNORECASE) is not None


def _drop_overlaps(mentions: list[Mention]) -> list[Mention]:
    """Keep the longest span where two mentions overlap ("Tập đoàn Hòa Phát" > "Hòa Phát")."""
    kept: list[Mention] = []
    for m in sorted(mentions, key=lambda m: (-(m.end - m.start), m.start)):
        if all(m.end <= k.start or m.start >= k.end for k in kept):
            kept.append(m)
    return sorted(kept, key=lambda m: m.start)


def resolve(text: str, aliases: Iterable[Alias], as_of: date) -> Resolution:
    """Find ticker and company mentions in `text` and apply the guard.

    `as_of` is the article's publication date: an alias outside its validity
    window (a renamed or delisted ticker) does not match, so a backtest over
    old news resolves names as they were then.
    """
    folded = fold(text)
    live = [a for a in aliases if a.valid_on(as_of)]

    names: list[Mention] = []
    tickers: list[tuple[Mention, bool]] = []  # (mention, requires_context)
    for a in live:
        if a.alias_type == TICKER:
            for m in _ticker_pattern(a.symbol).finditer(folded):
                tickers.append((Mention(a.symbol, a.sector_code, text[m.start():m.end()],
                                        m.start(), m.end(), TICKER, ""), a.requires_context))
        else:
            for m in _name_pattern(a.alias_norm).finditer(folded):
                names.append(Mention(a.symbol, a.sector_code, text[m.start():m.end()],
                                     m.start(), m.end(), a.alias_type, "name"))

    named_symbols = {m.symbol for m in names}
    accepted: dict[int, Mention] = {}
    pending: dict[int, Mention] = {}
    for mention, needs_ctx in tickers:
        if not needs_ctx:
            reason = "unambiguous"
        elif _in_financial_syntax(folded, mention.start, mention.end):
            reason = "financial_syntax"
        elif mention.symbol in named_symbols:
            reason = "company_name"
        else:
            pending[mention.start] = mention
            continue
        accepted[mention.start] = _with_reason(mention, reason)

    # "mã CEO, DIG và HPG": a pending ticker joined by a list separator to a
    # ticker that is itself in financial syntax inherits that context. Only
    # such anchors count: "VCB, CEO cho biết" must not make the job title a
    # ticker just because VCB is unambiguous. Repeat until nothing changes, so
    # a run is accepted from either end.
    def _anchor(k: Mention) -> bool:
        return k.alias_type == TICKER and (
            k.reason in ("financial_syntax", "ticker_list")
            or _in_financial_syntax(folded, k.start, k.end))

    changed = True
    while changed and pending:
        changed = False
        for start, mention in sorted(pending.items()):
            if any(_LIST_SEP.fullmatch(folded[min(k.end, mention.end):max(k.start, mention.start)])
                   for k in accepted.values()
                   if _anchor(k) and (k.end <= mention.start or mention.end <= k.start)):
                accepted[start] = _with_reason(mention, "ticker_list")
                del pending[start]
                changed = True

    kept = _drop_overlaps(list(accepted.values()) + names)
    unconfirmed = [_with_reason(m, "unconfirmed") for m in pending.values()]
    return Resolution(tuple(kept), tuple(sorted(unconfirmed, key=lambda m: m.start)))


def _with_reason(m: Mention, reason: str) -> Mention:
    return Mention(m.symbol, m.sector_code, m.span, m.start, m.end, m.alias_type, reason)
