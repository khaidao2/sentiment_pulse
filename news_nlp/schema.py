"""The extraction contract: what the model may say, and what lands in ClickHouse.

Two models, on purpose:

  LlmEntity    what the model returns. Loose where small models are sloppy
               (scores need not sum to 1, an unknown event_type becomes
               'other'), strict where a mistake would poison features (scope,
               symbol shape, ranges).
  EntityRow    what is written to news_entity_sentiment. Offsets, evidence
               and polarity are computed by us, never taken from the model:
               a small model cannot count characters, and polarity is the argmax
               of the normalised scores so the two can never disagree.

Vocabularies are design doc section 3.4.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MATERIAL_RISK_EVENTS = (
    "investigation", "fraud", "default", "insolvency", "regulatory_halt",
    "delisting_warning", "major_lawsuit", "executive_arrest",
)
CORPORATE_EVENTS = (
    "earnings_beat", "earnings_miss", "guidance_change", "dividend_mna", "capital_raise",
    "insider_trade", "foreign_flow", "analyst_rating", "macro_policy", "sector_policy",
    "general_market", "other",
)
EVENT_TYPES = MATERIAL_RISK_EVENTS + CORPORATE_EVENTS
SEVERITIES = ("low", "medium", "high", "critical")
SECTORS = (
    "SECTOR:BANKING", "SECTOR:SECURITIES", "SECTOR:REAL_ESTATE", "SECTOR:INDUSTRIAL_PARK",
    "SECTOR:STEEL", "SECTOR:OIL_GAS", "SECTOR:CHEMICALS", "SECTOR:RUBBER",
    "SECTOR:CONSUMER", "SECTOR:RETAIL", "SECTOR:TECHNOLOGY", "SECTOR:AVIATION",
    "SECTOR:TOURISM", "SECTOR:INDUSTRIAL", "SECTOR:UTILITIES", "SECTOR:INSURANCE",
)
MARKET_SYMBOL = "VNINDEX"

Scope = Literal["stock", "sector", "market"]
Polarity = Literal["neg", "neu", "pos"]


def _unit(v: float) -> float:
    if not 0.0 <= v <= 1.0:
        raise ValueError(f"{v} is outside [0, 1]")
    return v


class LlmEntity(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    scope: Scope
    symbol: str = Field(min_length=2, max_length=40)
    entity_span: str = ""
    evidence_text: str = ""
    pos_score: float
    neg_score: float
    neu_score: float
    relevance: float
    confidence: float
    event_type: str = "other"
    severity: Literal["low", "medium", "high", "critical"] = "low"

    _units = field_validator(
        "pos_score", "neg_score", "neu_score", "relevance", "confidence")(_unit)

    @field_validator("symbol")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @field_validator("event_type")
    @classmethod
    def _known_event(cls, v: str) -> str:
        v = v.strip().lower()
        return v if v in EVENT_TYPES else "other"

    @model_validator(mode="after")
    def _scope_matches_symbol(self) -> LlmEntity:
        if self.scope == "market" and self.symbol != MARKET_SYMBOL:
            raise ValueError(f"market rows use symbol {MARKET_SYMBOL}, got {self.symbol}")
        if self.scope == "sector" and self.symbol not in SECTORS:
            raise ValueError(f"unknown sector {self.symbol}")
        if self.scope == "stock" and not self.symbol.isalnum():
            raise ValueError(f"stock symbol {self.symbol!r} is not a ticker")
        if self.pos_score + self.neg_score + self.neu_score <= 0:
            raise ValueError("all three scores are zero")
        if self.severity == "critical" and self.event_type not in MATERIAL_RISK_EVENTS:
            raise ValueError("critical is reserved for material risk events")
        return self


class LlmReply(BaseModel):
    model_config = ConfigDict(extra="ignore")
    entities: list[dict] = Field(default_factory=list)


class EntityRow(BaseModel):
    """One news_entity_sentiment row. Built by extract.ground(), never by the model."""

    model_config = ConfigDict(frozen=True)

    content_hash: str
    article_id: str
    model_version: str
    scope: Scope
    symbol: str
    entity_span: str
    span_start: int = Field(ge=0)
    span_end: int = Field(ge=0)
    evidence_text: str
    polarity: Polarity
    pos_score: float
    neg_score: float
    neu_score: float
    relevance: float
    confidence: float
    event_type: str
    severity: Literal["low", "medium", "high", "critical"]
    resolution: str  # how the symbol was accepted: guard reason, 'llm_confirmed', 'sector', 'market'

    @model_validator(mode="after")
    def _ordered(self) -> EntityRow:
        if self.span_end < self.span_start:
            raise ValueError("span_end before span_start")
        return self


def normalise_scores(e: LlmEntity) -> tuple[float, float, float, Polarity]:
    total = e.pos_score + e.neg_score + e.neu_score
    pos, neg, neu = e.pos_score / total, e.neg_score / total, e.neu_score / total
    # Ties go to neutral: an even split is not a signal.
    polarity: Polarity = "neu"
    if pos > max(neg, neu):
        polarity = "pos"
    elif neg > max(pos, neu):
        polarity = "neg"
    return pos, neg, neu, polarity
