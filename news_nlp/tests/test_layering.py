"""The decision logic stays pure: aliases, schema and extract never do I/O.

That is what lets the guard and grounding be tested with a scripted model, and
lets the Phase 4 PhoBERT benchmark reuse extract() with another `complete`.
"""

from __future__ import annotations

import ast
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
PURE = ["aliases.py", "schema.py", "extract.py"]
IO = {"urllib", "http", "socket", "requests", "clickhouse", "llm", "run", "subprocess"}


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_pure_modules_do_no_io():
    bad = {f: sorted(_imports(PKG / f) & IO) for f in PURE}
    assert {f: v for f, v in bad.items() if v} == {}


def test_image_ships_every_module():
    dockerfile = (PKG / "Dockerfile").read_text(encoding="utf-8")
    copy = next(line for line in dockerfile.splitlines() if line.startswith("COPY ") and ".py" in line)
    modules = {p.name for p in PKG.glob("*.py")}
    assert modules <= set(copy.split()[1:-1]), "add new modules to the Dockerfile COPY line"



def test_dag_reads_the_model_from_the_gateway_secret():
    """Endpoint, key and model all come from ai-gateway-credentials, which
    test_dag_secrets pins as sealed into the airflow namespace."""
    dag = (PKG.parent / "dags" / "news_entity_sentiment_dag.py").read_text(encoding="utf-8")
    for env in ("LLM_ENDPOINT", "LLM_API_KEY", "LLM_MODEL"):
        assert f'name="{env}"' in dag
    assert dag.count('name="ai-gateway-credentials"') == 3
    assert "ollama" not in dag.lower()
