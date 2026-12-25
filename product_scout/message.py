"""The daily Telegram message. Pure: rows in, HTML out."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from html import escape

LIMIT = 4096   # Telegram's ceiling for one message


def _product(rank: int, p: Mapping) -> str:
    def text(key: str, size: int = 140) -> str:
        value = p[key] or "-"
        return escape(value if len(value) <= size else value[: size - 3] + "...")

    order = f"{p['moq']} {p['moq_unit'] or 'pcs'}" if p["moq"] else "not stated"
    miss = "" if p["passed"] else f"<b>Near miss: fails {escape(', '.join(p['failed']))}</b>\n"
    demand_source = "AI guess" if p["demand_index"] is None else "Google Trends"
    saturation_source = "AI guess" if p["crowding"] is None else "shop count"
    return (
        f'<b>{rank}. <a href="{escape(p["url"], quote=True)}">{text("title", 90)}</a></b>'
        f" ({p['score']:.0f}/100)\n{miss}"
        f"Cost ${p['cost_usd']:.2f}, landed ${p['landed_usd']:.2f}, "
        f"sells ~${p['retail_usd']:.2f}, margin ~{p['margin'] * 100:.0f}%\n"
        f"Weight ~{p['weight_g']} g | MOQ {escape(order)}\n"
        f"Demand {p['demand']}/10 ({demand_source}) | Saturation {p['saturation']}/10 ({saturation_source})\n"
        f"Evergreen {p['evergreen']}/10 | Upsell {p['upsell']}/10\n"
        f"Solves: {text('problem_solved')}\n"
        f"Upsell: {text('upsell_idea')}\n"
        f"Risk: {text('risk')}"
    )


def render(day: date, products: Sequence[Mapping], scored: int, passed: int) -> str:
    head = (f"<b>Product scout {day:%Y-%m-%d}</b>\n"
            f"AI-scored in the last 24 h: {scored}, passed all 7 criteria: {passed}")
    foot = ("<i>Cost and MOQ come from the listing. Demand is US search interest for the category, and "
            "saturation is online shops per unit of that demand. Selling price and margin are AI "
            "estimates: check them before you order.</i>")
    if not products:
        return f"{head}\n\nNo new product to report today.\n\n{foot}"
    blocks = [_product(i, p) for i, p in enumerate(products, start=1)]
    while len("\n\n".join([head, *blocks, foot])) > LIMIT:
        blocks.pop()   # whole products only: cutting HTML mid-tag is rejected
    return "\n\n".join([head, *blocks, foot])
