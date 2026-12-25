"""Tests for Airflow Asset scheduling across contracts, sent-gen, and dags/.

Covers:
  * Contract validation for `airflow.emits_asset` at load time.
  * Template rendering with and without `airflow.emits_asset` (unchanged when
    omitted; `Asset` import + `outlets=[Asset(...)]` when set).
  * Byte-for-byte parity between producer contracts and committed generated DAGs.
  * End-to-end URI wiring from the four job crawls -> transform_itviec ->
    reverse_etl_itviec, plus sink-flush margin above BATCH_MAX_SECONDS.
  * Compilation of every DAG file in `dags/` and, when Airflow is installed
    locally, a zero-error DagBag load.
"""

import ast
import importlib.util
import py_compile
from pathlib import Path

import pytest
import yaml

from api_crawler.sink import config as sink_config
from sentpul.cli import _producer_context
from sentpul.contract import ContractError, iter_contracts, load_contract
from sentpul.renderer import render_template

_ROOT = Path(__file__).resolve().parents[2]
_CONTRACTS = _ROOT / "data-contracts" / "contracts"
_DAGS = _ROOT / "dags"

_JOB_PRODUCERS = {"itviec", "topcv", "indeed", "careerviet"}
_NON_JOB_PRODUCERS = {"vnnews", "courses", "products"}


def _write_producer_contract(tmp_path: Path, *, emits_asset: object = ...) -> Path:
    data: dict = {
        "name": "sample_source",
        "kind": "producer",
        "schema_file": "data-contracts/schemas/raw/itviec.avsc",
        "apicurio": {
            "group_id": "sentiment-pulse",
            "artifact_id": "sample-schema",
            "type": "AVRO",
        },
        "kafka": {
            "topic": "sentiment-pulse.sample",
            "bootstrap_servers": "kafka.kafka.svc.cluster.local:9092",
        },
        "airflow": {
            "schedule": "0 2 * * *",
            "namespace": "airflow",
            "image": "ghcr.io/khaidao2/sentiment-pulse-crawler:latest",
            "command": "cd /app && python -m api_crawler.jobs.sample",
            "resources": {"cpu": "500m", "memory": "512Mi"},
        },
    }
    if emits_asset is not ...:
        data["airflow"]["emits_asset"] = emits_asset
    path = tmp_path / "sample_source.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _asset_uris_in_source(source: str) -> list[str]:
    """Return every string literal passed to `Asset(...)` in a Python module."""
    tree = ast.parse(source)
    uris: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Asset"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            uris.append(node.args[0].value)
    return uris


def test_template_renders_outlets_when_emits_asset_is_set(tmp_path):
    contract = load_contract(
        _write_producer_contract(tmp_path, emits_asset="sentpul://bronze/jobs/sample")
    )
    rendered = render_template("dag.py.jinja", **_producer_context(contract))

    assert contract.emits_asset == "sentpul://bronze/jobs/sample"
    assert "from airflow.sdk import Asset\n" in rendered
    assert 'outlets=[Asset("sentpul://bronze/jobs/sample")],' in rendered
    ast.parse(rendered)


def test_template_omits_asset_import_and_outlets_when_unset(tmp_path):
    contract = load_contract(_write_producer_contract(tmp_path))
    rendered = render_template("dag.py.jinja", **_producer_context(contract))

    assert contract.emits_asset is None
    assert "Asset" not in rendered
    assert "outlets=" not in rendered
    ast.parse(rendered)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "   ",
        123,
        ["sentpul://bronze/jobs/x"],
        "bronze/jobs/missing-scheme",
        "sentpul://bronze/jobs/has space",
        'sentpul://bronze/jobs/has"quote',
        "airflow://reserved/scheme",
    ],
)
def test_invalid_emits_asset_rejected_at_contract_load(tmp_path, bad_uri):
    path = _write_producer_contract(tmp_path, emits_asset=bad_uri)
    with pytest.raises(ContractError, match="emits_asset"):
        load_contract(path)


def test_committed_producer_dags_match_sent_gen_output():
    producers = [c for c in iter_contracts(_CONTRACTS) if c.kind == "producer"]
    assert producers, "no producer contracts found"

    for c in producers:
        expected = render_template("dag.py.jinja", **_producer_context(c))
        actual = c.dag_path.read_text(encoding="utf-8")
        assert actual == expected, (
            f"{c.dag_path} differs from `sent-gen render` output -- run `sent-gen render`"
        )


def test_only_job_producers_emit_bronze_assets():
    producers = {c.name: c for c in iter_contracts(_CONTRACTS) if c.kind == "producer"}
    assert set(producers) >= _JOB_PRODUCERS
    assert set(producers) >= _NON_JOB_PRODUCERS

    for name in _JOB_PRODUCERS:
        assert producers[name].emits_asset == f"sentpul://bronze/jobs/{name}"

    for name in _NON_JOB_PRODUCERS:
        c = producers[name]
        assert c.emits_asset is None
        dag_src = c.dag_path.read_text(encoding="utf-8")
        assert "Asset" not in dag_src
        assert "outlets=" not in dag_src


def test_job_asset_chain_wiring_and_sink_flush_margin():
    producers = {c.name: c for c in iter_contracts(_CONTRACTS) if c.kind == "producer"}
    expected_bronze = {producers[name].emits_asset for name in _JOB_PRODUCERS}

    transform_src = (_DAGS / "transform_itviec_dag.py").read_text(encoding="utf-8")
    transform_uris = set(_asset_uris_in_source(transform_src))
    assert expected_bronze <= transform_uris
    assert "AssetOrTimeSchedule" in transform_src
    assert "CronTriggerTimetable" in transform_src
    assert "wait_for_sink_flush() >> dbt_build" in transform_src
    assert "startup_timeout_seconds=600" in transform_src

    silver_uris = transform_uris - expected_bronze
    assert silver_uris == {"sentpul://silver/jobs"}

    wait_seconds = None
    for node in ast.walk(ast.parse(transform_src)):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "SINK_FLUSH_WAIT_SECONDS" for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, int | float)
        ):
            wait_seconds = node.value.value
    assert wait_seconds is not None
    assert wait_seconds > sink_config.BATCH_MAX_SECONDS

    reverse_etl_src = (_DAGS / "reverse_etl_itviec_dag.py").read_text(encoding="utf-8")
    assert set(_asset_uris_in_source(reverse_etl_src)) == silver_uris
    assert "MATCH_JOBS_AI_ENABLED = False" in reverse_etl_src
    assert "startup_timeout_seconds=600" in reverse_etl_src

    vnnews_transform_src = (_DAGS / "transform_vnnews_dag.py").read_text(encoding="utf-8")
    assert "Asset" not in vnnews_transform_src


@pytest.mark.parametrize("dag_file", sorted(_DAGS.glob("*.py")), ids=lambda p: p.name)
def test_every_dag_file_compiles(dag_file: Path, tmp_path: Path):
    py_compile.compile(str(dag_file), cfile=str(tmp_path / f"{dag_file.name}c"), doraise=True)


def test_airflow_dagbag_loads_without_import_errors():
    if importlib.util.find_spec("airflow") is None:
        pytest.skip("airflow is not installed in this environment")
    from airflow.models import DagBag

    bag = DagBag(dag_folder=str(_DAGS), include_examples=False)
    assert not bag.import_errors, f"DagBag import errors: {bag.import_errors}"
