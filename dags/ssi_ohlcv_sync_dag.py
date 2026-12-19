# Hand-written DAG (NOT sent-gen) -- DAG 2 of the stock-tv design: ssi_ohlcv_sync.
# SSI FastConnect API v3 -> ClickHouse (ssi_securities, ssi_index_members,
# ohlcv_daily). Code: market_data/.
#
# 15:10 ICT Mon-Fri: HOSE closes at 14:45 and the day's bar is final by then.
# securities runs first because the OHLCV universe is read from it.
#
# Each run re-reads the last 10 days, so a missed run, a holiday or an SSI
# correction heals on the next one. SSI serves prices adjusted as of the call,
# so a symbol whose re-read bars were rescaled (a dividend or bonus issue went
# ex) has its whole history reloaded from 2016-01-01 in the same run.
# History before the window is a one-off backfill:
#   python run.py ohlcv --since 2016-01-01      (~1,500 symbols, ~40 minutes)
#
# Credentials: ssi-api-credentials (sealed into airflow), a DATA-ONLY token --
# market_data never sends an OTP, so the token cannot trade.
#
# SHIPS PAUSED: unpause after the backfill has been run once by hand.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s

IMAGE = "ghcr.io/khaidao2/sentiment-pulse-market-data:latest"


def _secret(env: str, name: str, key: str) -> k8s.V1EnvVar:
    return k8s.V1EnvVar(
        name=env,
        value_from=k8s.V1EnvVarSource(
            secret_key_ref=k8s.V1SecretKeySelector(name=name, key=key)
        ),
    )


ENV = [
    k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
    _secret("CLICKHOUSE_PASSWORD", "clickhouse-credentials", "password"),
    _secret("SSI_API_KEY", "ssi-api-credentials", "api_key"),
    _secret("SSI_API_SECRET", "ssi-api-credentials", "api_secret"),
]


def _task(task_id: str, arguments: list[str]) -> KubernetesPodOperator:
    return KubernetesPodOperator(
        task_id=task_id,
        name=f"ssi-{task_id.replace('_', '-')}",
        namespace="airflow",
        image=IMAGE,
        image_pull_policy="Always",
        cmds=["python"],
        arguments=["run.py", *arguments],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        # khaibaai, not fedora: this task's work is internet calls (SSI API) and an image
        # pull from ghcr.io, and fedora's wifi drops DNS mid-run. Airflow itself and
        # the data-heavy tasks stay on fedora next to Kafka, MinIO and ClickHouse.
        node_selector={"kubernetes.io/hostname": "khaibaai"},
        # 90 min, not 30: the fedora node is on wifi, and a slow link stretches the
        # per-ticker loop past 30 min (12-11 run took 27 min; 12-14 timed out x3).
        execution_timeout=timedelta(minutes=90),
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "50m", "memory": "128Mi"},
            limits={"cpu": "500m", "memory": "512Mi"},
        ),
        env_vars=ENV,
    )


with DAG(
    dag_id="ssi_ohlcv_sync",
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 2,
        "retry_delay": timedelta(minutes=10),
    },
    description="SSI v3 securities, index membership and daily OHLCV -> ClickHouse",
    schedule="10 8 * * 1-5",  # 15:10 ICT, Mon-Fri
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    tags=["market-data", "ssi"],
) as dag:
    _task("sync_securities", ["securities"]) >> _task("sync_ohlcv", ["ohlcv", "--days", "10"])
