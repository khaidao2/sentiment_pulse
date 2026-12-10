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
from functools import lru_cache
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


@lru_cache(maxsize=16384)
def _name_pattern(alias_norm: str) -> re.Pattern[str]:
    body = r"\s+".join(re.escape(w) for w in alias_norm.split())
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


@lru_cache(maxsize=16384)
def _ticker_pattern(symbol: str) -> re.Pattern[str]:
    # Case-SENSITIVE: "giá gas" is never GAS. "VCBS" is never VCB.
    return re.compile(rf"(?<!\w){re.escape(symbol)}(?!\w)")


def _in_financial_syntax(folded: str, start: int, end: int, parens: bool = True) -> bool:
    before, after = folded[:start], folded[end:]
    if parens and re.search(r"\(\s*(?:(?:hose|hnx|upcom)\s*:\s*)?$", before, re.IGNORECASE) and \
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


_TICKER_TOKEN = re.compile(r"(?<!\w)[A-Z0-9]{3}(?!\w)")
_WORD = re.compile(r"\w+")

#: Tickers that are also everyday acronyms or currency and city codes in
#: Vietnamese news. Measured on the first 314 articles: USD 461 bare hits,
#: VND 54, HCM 54 ("TP.HCM"), CPI accepted 8 times from "(CPI)". For these,
#: "(XXX)" is how the acronym is introduced, so parentheses are not financial
#: syntax, and a bare hit is not worth a question to the model (CAR is the
#: capital adequacy ratio in bank news). "mã VND" or
#: "cổ phiếu VND" still counts.
ACRONYMS = frozenset({
    "USD", "VND", "EUR", "JPY", "CNY", "HCM", "CPI", "GDP", "FDI", "IPO", "ETF", "PMI",
    "OTC", "EPS", "ROE", "ROA", "NIM", "LDR", "IMF", "FED", "SBV", "EVN", "PVN", "TKV",
    "CEO", "CFO", "API", "ESG", "BOT", "BCT", "CAR",
})


@dataclass(frozen=True)
class _Index:
    tickers: dict[str, tuple[Alias, ...]]
    names: dict[str, tuple[tuple[re.Pattern[str], tuple[Alias, ...]], ...]]


@lru_cache(maxsize=4)
def _index(aliases: tuple[Alias, ...]) -> _Index:
    """Tickers by code; names by first word, longest first. Built once per alias set.

    Scanning the text once and looking candidates up is what keeps ~4,400
    aliases at milliseconds per article; one regex per alias was 0.3 s.
    """
    tickers: dict[str, list[Alias]] = {}
    by_norm: dict[str, list[Alias]] = {}
    for a in aliases:
        if a.alias_type == TICKER:
            tickers.setdefault(a.symbol, []).append(a)
        else:
            by_norm.setdefault(a.alias_norm, []).append(a)
    names: dict[str, list[tuple[re.Pattern[str], tuple[Alias, ...]]]] = {}
    for norm in sorted(by_norm, key=len, reverse=True):
        first = _WORD.match(norm)
        if first:
            names.setdefault(first.group(), []).append((_name_pattern(norm), tuple(by_norm[norm])))
    return _Index({k: tuple(v) for k, v in tickers.items()},
                  {k: tuple(v) for k, v in names.items()})


def resolve(text: str, aliases: Iterable[Alias], as_of: date) -> Resolution:
    """Find ticker and company mentions in `text` and apply the guard.

    `as_of` is the article's publication date: an alias outside its validity
    window (a renamed or delisted ticker) does not match, so a backtest over
    old news resolves names as they were then.
    """
    folded = fold(text)
    index = _index(tuple(aliases))

    names: list[Mention] = []
    tickers: list[tuple[Mention, bool]] = []  # (mention, requires_context)
    for m in _TICKER_TOKEN.finditer(folded):
        for a in index.tickers.get(m.group(), ()):
            if a.valid_on(as_of):
                tickers.append((Mention(a.symbol, a.sector_code, text[m.start():m.end()],
                                        m.start(), m.end(), TICKER, ""), a.requires_context))
    for w in _WORD.finditer(folded):
        for pattern, group in index.names.get(w.group().lower(), ()):
            m = pattern.match(folded, w.start())
            if not m:
                continue
            for a in group:
                if a.valid_on(as_of):
                    names.append(Mention(a.symbol, a.sector_code, text[m.start():m.end()],
                                         m.start(), m.end(), a.alias_type, "name"))

    named_symbols = {m.symbol for m in names}
    accepted: dict[int, Mention] = {}
    pending: dict[int, Mention] = {}
    for mention, needs_ctx in tickers:
        if not needs_ctx:
            reason = "unambiguous"
        elif _in_financial_syntax(folded, mention.start, mention.end,
                                  parens=mention.symbol not in ACRONYMS):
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
            or _in_financial_syntax(folded, k.start, k.end, parens=k.symbol not in ACRONYMS))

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
    unconfirmed = [_with_reason(m, "unconfirmed") for m in pending.values()
                   if m.symbol not in ACRONYMS]
    return Resolution(tuple(kept), tuple(sorted(unconfirmed, key=lambda m: m.start)))


def _with_reason(m: Mention, reason: str) -> Mention:
    return Mention(m.symbol, m.sector_code, m.span, m.start, m.end, m.alias_type, reason)


# --- SSI securities as alias rows ---------------------------------------------
#
# The seed is ~80 hand-checked rows; SSI lists ~1,500 equities. Rules for the
# generated rows, each a precision decision:
#
#   * the seed WINS: a (alias, symbol) pair already in the seed is not
#     regenerated, and a ticker the seed marks requires_context stays so;
#   * an SSI ticker requires context unless it is in the CURRENT VN30. Most of
#     the 1,500 codes are three upper-case letters nobody writes outside
#     financial syntax, and some are words (VND is VNDirect and the currency);
#   * the full legal name is a company_name alias; the name with its legal
#     form stripped ("Công ty Cổ phần Thép Nam Kim" -> "thép nam kim") is a
#     short_name only when at least three words remain, so "Công ty Cổ phần
#     32" never makes "32" an alias.

# (legal form, what is left in front of the name). A bank keeps "ngân hàng":
# without it "Ngân hàng TMCP Đông Nam Á" became "đông nam á" (Southeast Asia)
# and "Công Thương Việt Nam" matched the Ministry of Industry and Trade.
_LEGAL_FORMS = (
    ("ngân hàng thương mại cổ phần", "ngân hàng"), ("ngân hàng tmcp", "ngân hàng"),
    ("tổng công ty cổ phần", "tổng công ty"), ("công ty tnhh một thành viên", ""),
    ("công ty cổ phần", ""), ("công ty tnhh", ""), ("ctcp", ""),
)

# ICB subsector code (4 digits, as SSI reports it) -> our sector codes. First
# match on prefix wins, so the specific entries come first.
_ICB_SECTOR = (
    ("1757", "SECTOR:STEEL"), ("0", "SECTOR:OIL_GAS"), ("13", "SECTOR:CHEMICALS"),
    ("1", "SECTOR:INDUSTRIAL"), ("23", "SECTOR:INDUSTRIAL"), ("2", "SECTOR:INDUSTRIAL"),
    ("5751", "SECTOR:AVIATION"), ("575", "SECTOR:TOURISM"), ("53", "SECTOR:RETAIL"),
    ("3", "SECTOR:CONSUMER"), ("5", "SECTOR:CONSUMER"), ("7", "SECTOR:UTILITIES"),
    ("83", "SECTOR:BANKING"), ("85", "SECTOR:INSURANCE"), ("86", "SECTOR:REAL_ESTATE"),
    ("87", "SECTOR:SECURITIES"), ("9", "SECTOR:TECHNOLOGY"),
)


def icb_sector(icb_code: str) -> str:
    code = (icb_code or "").strip()
    for prefix, sector in _ICB_SECTOR:
        if code.startswith(prefix):
            return sector
    return "SECTOR:OTHER"


def strip_legal_form(name_norm: str) -> str:
    for form, keep in _LEGAL_FORMS:
        if name_norm.startswith(form + " "):
            return f"{keep} {name_norm[len(form) + 1:].strip()}".strip()
    return name_norm


def aliases_from_ssi(securities: Iterable[Mapping[str, object]], vn30: Iterable[str],
                     seed: list[Alias]) -> list[Alias]:
    """Seed rows plus generated rows for every SSI equity the seed does not cover."""
    vn30 = {s.upper() for s in vn30}
    have = {(a.alias_norm, a.symbol) for a in seed}
    ambiguous = {a.symbol for a in seed if a.alias_type == TICKER and a.requires_context}
    out = list(seed)
    for s in securities:
        symbol = str(s["symbol"]).upper()
        sector = icb_sector(str(s.get("icb_code") or ""))
        start = _as_date(s.get("first_trading_date") or "2000-01-01")
        end = _as_date(s.get("last_trading_date") or "2099-12-31")
        rows = [(symbol.lower(), TICKER,
                 symbol in ambiguous or symbol not in vn30)]
        full = normalize_alias(str(s.get("name_vi") or ""))
        if full:
            rows.append((full, "company_name", False))
            if full.startswith("ngân hàng thương mại cổ phần "):
                # how the press writes it: "Ngân hàng TMCP Ngoại thương Việt Nam"
                rows.append(("ngân hàng tmcp " + full[len("ngân hàng thương mại cổ phần "):],
                             "company_name", False))
            short = strip_legal_form(full)
            if short != full and len(short.split()) >= 3:
                rows.append((short, "short_name", False))
        for alias_norm, kind, needs_ctx in rows:
            if (alias_norm, symbol) in have:
                continue
            have.add((alias_norm, symbol))
            out.append(Alias(alias_norm, symbol, sector, kind, needs_ctx, start, end))
    return out
