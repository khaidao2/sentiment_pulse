# Hand-written DAG 4 (stock-getting-it design 7): rebuild the model features.
#
# `dbt build --select tag:features` rebuilds trading_calendar, symbol_sectors,
# ohlcv_technicals, news_features_sparse and features_daily, then runs their
# leakage tests (dbt/tests/features). A failed test fails the task, so a leaking
# feature table is never silently left for the scorer.
#
# Two runs per trading day, in Asia/Ho_Chi_Minh:
#   08:31  after the 08:30 pre-open cutoff; today is a projected session
#          (is_confirmed = 0) until DAG 2 lands today's bar.
#   15:40  after the 15:05 end-of-day cutoff and DAG 2 (ssi_ohlcv_sync, 15:10).
#          The design said 15:25; 15:40 leaves DAG 2 room to land today's bar,
#          which the end-of-day technicals read.
# Every run rebuilds the whole table (2.2M rows, ~10 s), so a run that missed
# a late bar or a late-labelled article is corrected by the next one.
#
# export_board then publishes the stock-tv trading board's JSON (market_data
# run.py export) to S3 with a PutObject-only key, only after the features and
# their leakage tests passed.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from airflow.timetables.trigger import MultipleCronTriggerTimetable
from kubernetes.client import models as k8s


def _secret(name: str, secret: str, key: str) -> k8s.V1EnvVar:
    return k8s.V1EnvVar(
        name=name,
        value_from=k8s.V1EnvVarSource(
            secret_key_ref=k8s.V1SecretKeySelector(name=secret, key=key)
        ),
    )


with DAG(
    dag_id="feature_materialize",
    description="dbt build tag:features - trading calendar, technicals, news features, leakage tests",
    schedule=MultipleCronTriggerTimetable(
        "31 8 * * 1-5", "40 15 * * 1-5", timezone="Asia/Ho_Chi_Minh"
    ),
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    default_args={"owner": "airflow", "retries": 1, "retry_delay": timedelta(minutes=5)},
    tags=["stock-tv", "features"],
) as dag:
    build = KubernetesPodOperator(
        task_id="dbt_build_features",
        name="feature-materialize",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-dbt:latest",
        image_pull_policy="Always",
        cmds=["dbt"],
        arguments=["build", "--select", "tag:features"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        execution_timeout=timedelta(minutes=20),
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "256Mi"},
            limits={"cpu": "1000m", "memory": "1Gi"},
        ),
        env_vars=[
            k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
            _secret("CLICKHOUSE_PASSWORD", "clickhouse-credentials", "password"),
            # dbt parses every model, and the bronze sources read these at parse time.
            _secret("MINIO_ACCESS_KEY", "minio-credentials", "accessKey"),
            _secret("MINIO_SECRET_KEY", "minio-credentials", "secretKey"),
        ],
    )

    export = KubernetesPodOperator(
        task_id="export_board",
        name="board-export",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-market-data:latest",
        image_pull_policy="Always",
        cmds=["python", "run.py", "export"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        execution_timeout=timedelta(minutes=15),
        # Measured: 1,490 documents built in ~450 MB of Python memory.
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "512Mi"},
            limits={"cpu": "1000m", "memory": "1Gi"},
        ),
        env_vars=[
            k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
            _secret("CLICKHOUSE_PASSWORD", "clickhouse-credentials", "password"),
            _secret("AWS_ACCESS_KEY_ID", "stock-tv-publisher-credentials", "access_key_id"),
            _secret("AWS_SECRET_ACCESS_KEY", "stock-tv-publisher-credentials", "secret_access_key"),
            _secret("STOCK_TV_BUCKET", "stock-tv-publisher-credentials", "bucket"),
            _secret("AWS_REGION", "stock-tv-publisher-credentials", "region"),
        ],
    )

    build >> export
