"""silver_news_articles must not alias an aggregate with a bronze column's name.

ClickHouse (old analyzer, 24.3) resolves a bare identifier to a same-named SELECT
alias before the source column. `min(first_seen_at) as first_seen_at` therefore
turned every `argMin(x, first_seen_at)` into a nested aggregate and the model
failed with Code 184 ILLEGAL_AGGREGATION on its first real build (2026-12-10).
Unit tests never hit ClickHouse, so this checks the SQL text instead: no alias
in the grouping CTE may equal a column of bronze_vnnews (the vnnews Avro fields,
since bronze is `select *` over the sink's Parquet).
"""

import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SILVER = _ROOT / "dbt" / "models" / "silver" / "silver_news_articles.sql"
_AVSC = _ROOT / "data-contracts" / "schemas" / "raw" / "vnnews.avsc"


def _cte_aliases() -> set[str]:
    sql = _SILVER.read_text(encoding="utf-8")
    cte = re.search(r"with\s+deduped\s+as\s*\((.*?)\n\)", sql, re.S | re.I).group(1)
    return {m.lower() for m in re.findall(r"\bas\s+([a-z_][a-z0-9_]*)", cte, re.I)}


def test_cte_aliases_do_not_shadow_bronze_columns():
    columns = {f["name"] for f in json.loads(_AVSC.read_text(encoding="utf-8"))["fields"]}
    aliases = _cte_aliases()
    assert aliases, "could not parse the deduped CTE"
    assert not aliases & columns, f"aliases shadow bronze columns: {sorted(aliases & columns)}"
