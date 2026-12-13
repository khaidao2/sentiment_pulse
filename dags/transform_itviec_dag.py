# Hand-written DAG (NOT sent-gen) — runs the dbt medallion transform.
#
# Triggered by Airflow Assets once ALL FOUR job crawlers (crawl_itviec,
# crawl_topcv, crawl_indeed, crawl_careerviet) have emitted their bronze assets,
# with a daily 08:00 UTC cron fallback so a broken crawl does not block the rest
# of the day's sources. A 3-minute wait task runs before `dbt build` so the
# Kafka -> MinIO sinks (BATCH_MAX_SECONDS=60s) finish flushing trailing partial
# batches before ClickHouse s3() reads them.
#
# `dbt build` reads bronze Parquet via ClickHouse s3(), builds
# silver_history -> silver_current (and any gold_* models), and runs data tests.
# `build` = run + test, so a failing test stops the run and prevents emitting
# `sentpul://silver/jobs` to downstream `reverse_etl_itviec`.
#
# Runs in the `airflow` namespace (same as the crawler pods). MinIO credentials
# come from the `minio-credentials` secret, which must exist in THIS namespace
# (copy it from `database` once). The ClickHouse password comes from the
# `clickhouse-credentials` secret (key `password`), created once with:
#   kubectl -n airflow create secret generic clickhouse-credentials --from-literal=password=...
import time
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from airflow.sdk import Asset, task
from airflow.timetables.assets import AssetOrTimeSchedule
from airflow.timetables.trigger import CronTriggerTimetable
from kubernetes.client import models as k8s

JOB_BRONZE_ASSETS = (
    Asset("sentpul://bronze/jobs/itviec")
    & Asset("sentpul://bronze/jobs/topcv")
    & Asset("sentpul://bronze/jobs/indeed")
    & Asset("sentpul://bronze/jobs/careerviet")
)
SILVER_JOBS_ASSET = Asset("sentpul://silver/jobs")

# Sinks buffer trailing batches for up to BATCH_MAX_SECONDS=60s
# (api_crawler/sink/config.py). Sleeping 180s from task start gives 3x margin
# and avoids TimeDeltaSensor's data_interval_end anchor, which is None on
# asset-triggered runs.
SINK_FLUSH_WAIT_SECONDS = 180

default_args = {
    "owner": "airflow",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="transform_itviec",
    default_args=default_args,
    description="dbt build: bronze -> silver (-> gold) across all job sources",
    schedule=AssetOrTimeSchedule(
        timetable=CronTriggerTimetable("0 8 * * *", timezone="UTC"),
        assets=JOB_BRONZE_ASSETS,
    ),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
) as dag:
    @task
    def wait_for_sink_flush() -> None:
        time.sleep(SINK_FLUSH_WAIT_SECONDS)

    dbt_build = KubernetesPodOperator(
        task_id="dbt_build",
        name="itviec-dbt-build",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-dbt:latest",
        image_pull_policy="Always",
        cmds=["dbt"],
        arguments=["build"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        # A cold image pull on a node that has never seen this image routinely
        # exceeds KPO's 120s default and fails the task before the container
        # starts (seen four times on 2026-10-29/30: dbt_build, sync_jobs and two
        # crawls, each succeeding on the retry once the layers were local). The
        # pull is not the problem; the default budget is.
        startup_timeout_seconds=600,
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "256Mi"},
            limits={"cpu": "1000m", "memory": "1Gi"},
        ),
        env_vars=[
            k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
            k8s.V1EnvVar(
                name="CLICKHOUSE_PASSWORD",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(name="clickhouse-credentials", key="password")
                ),
            ),
            k8s.V1EnvVar(
                name="MINIO_ACCESS_KEY",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(name="minio-credentials", key="accessKey")
                ),
            ),
            k8s.V1EnvVar(
                name="MINIO_SECRET_KEY",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(name="minio-credentials", key="secretKey")
                ),
            ),
        ],
        outlets=[SILVER_JOBS_ASSET],
    )

    wait_for_sink_flush() >> dbt_build
