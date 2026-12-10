"""Every MinIO sink must load the same Avro schema its contract declares.

The sink image reads SCHEMA_PATH and falls back to itviec.avsc. A sink whose
contract names a different schema but does not override SCHEMA_PATH writes its
Parquet against the job schema; when the two differ, every flush fails and the
pod crash-loops (vnnews, 2026-12-10). This checks the effective schema, so the
job sinks that rely on the default stay valid as long as their schemas match.
"""

import json
from pathlib import Path

import pytest

from api_crawler.sink import config as sink_config
from sentpul.contract import iter_contracts

_ROOT = Path(__file__).resolve().parents[2]
_STREAMING = _ROOT / "data-contracts" / "contracts" / "streaming"
_IMAGE_ROOT = Path("/app")  # Dockerfile WORKDIR; schemas are copied under it


def _sink_contracts():
    # iter_contracts skips default.yaml, the copy-me template.
    for c in iter_contracts(_STREAMING):
        if "api_crawler.sink" in (c.workload or {}).get("command", []):
            yield pytest.param(c, id=c.name)


def _fields(path: Path) -> list[tuple[str, str]]:
    schema = json.loads(path.read_text(encoding="utf-8"))
    return [(f["name"], json.dumps(f["type"], sort_keys=True)) for f in schema["fields"]]


@pytest.mark.parametrize("contract", _sink_contracts())
def test_sink_loads_its_contract_schema(contract):
    override = ((contract.workload or {}).get("env") or {}).get("schema_path")
    if override:
        in_repo = _ROOT / Path(override).relative_to(_IMAGE_ROOT)
    else:
        in_repo = _ROOT / Path(sink_config.SCHEMA_PATH).relative_to(sink_config._REPO_ROOT)
    assert in_repo.is_file(), f"{contract.name}: SCHEMA_PATH {in_repo} does not exist"
    assert _fields(in_repo) == _fields(contract.schema_path), (
        f"{contract.name}: sink would write Parquet with {in_repo.name}, "
        f"but the topic carries {Path(contract.schema_file).name}; set workload.env.schema_path"
    )


def test_every_sink_dead_letter_topic_is_reconciled():
    """The sink derives DLT_TOPIC as `<topic>.dlt`; sent-gen must create that topic.

    Two places spell the suffix (api_crawler/sink/config.py and sentpul.config),
    so this pins them together and checks the rendered reconcile set.
    """
    from sentpul import config as gen_config

    assert f"{sink_config.KAFKA_TOPIC}{gen_config.DLT_SUFFIX}" == sink_config.DLT_TOPIC
    rendered = (
        _ROOT / "platform-gitops" / "manifests" / "kafka-topic-reconcile-topics.yaml"
    ).read_text()
    for param in _sink_contracts():
        contract = param.values[0]
        assert f"{contract.kafka['topic']}{gen_config.DLT_SUFFIX}:" in rendered, contract.name
