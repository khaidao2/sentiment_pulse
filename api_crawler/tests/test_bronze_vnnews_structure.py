"""bronze_vnnews declares its s3() structure; it must match the Avro schema.

The declaration exists because an inferring s3() inside dbt's INSERT INTO ...
SELECT takes the insertion table's columns (use_structure_from_insertion_table_
in_table_functions), and silver_news_articles has no `crawled_at` column, so the
silver build failed with Code 47. A declared structure is a second copy of the
schema; this test keeps it honest against data-contracts/schemas/raw/vnnews.avsc.
"""

import json
import re
from pathlib import Path

from sentpul.ddl import clickhouse_type

_ROOT = Path(__file__).resolve().parents[2]
_AVSC = _ROOT / "data-contracts" / "schemas" / "raw" / "vnnews.avsc"
_BRONZE = _ROOT / "dbt" / "models" / "bronze" / "bronze_vnnews.sql"


def _declared_columns() -> list[tuple[str, str]]:
    sql = _BRONZE.read_text(encoding="utf-8")
    match = re.search(r"'Parquet',\s*'(.*?)'\s*\)", sql, re.S)
    assert match, "bronze_vnnews must declare its structure as the 5th s3() argument"
    return [tuple(p.strip().split(None, 1)) for p in match.group(1).split(",")]


def test_bronze_structure_matches_the_avro_schema():
    schema = json.loads(_AVSC.read_text(encoding="utf-8"))
    expected = [(f["name"], clickhouse_type(f["type"])) for f in schema["fields"]]
    assert _declared_columns() == expected
