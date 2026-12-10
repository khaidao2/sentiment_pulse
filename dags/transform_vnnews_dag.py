# Hand-written DAG (NOT sent-gen) — runs the dbt medallion transform for vnnews.
#
# Scheduled 15 minutes after each crawl_vnnews run (*/30 0-15,23 * * * UTC =
# 06:00-22:59 Asia/Ho_Chi_Minh) so the vnnews_sink has flushed fresh Parquet
# batches to MinIO. Runs `dbt build --select bronze_vnnews+`: the news bronze view
# and EVERY model downstream of it (silver_news_articles, silver_news_clusters, ...)
# with their data tests. A graph selector, not a list: the explicit list missed
# silver_news_clusters when it was added, so its relationship tests (selected via
# silver_news_articles) ran against a table that was never built.
# security_aliases+ is the same idea for the hand-curated alias seed: an edited
# CSV reloads on the next run, and any model built on it is rebuilt with it.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s

default_args = {
    "owner": "airflow",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="transform_vnnews",
    default_args=default_args,
    description="dbt build: bronze_vnnews and everything downstream",
    schedule="15,45 0-15,23 * * *",  # 15m after crawl_vnnews (*/30 0-15,23 * * * UTC)
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
) as dag:
    dbt_build = KubernetesPodOperator(
        task_id="dbt_build_vnnews",
        name="vnnews-dbt-build",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-dbt:latest",
        image_pull_policy="Always",
        cmds=["dbt"],
        arguments=["build", "--select", "bronze_vnnews+", "security_aliases+"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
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
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="clickhouse-credentials", key="password"
                    )
                ),
            ),
            k8s.V1EnvVar(
                name="MINIO_ACCESS_KEY",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="minio-credentials", key="accessKey"
                    )
                ),
            ),
            k8s.V1EnvVar(
                name="MINIO_SECRET_KEY",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="minio-credentials", key="secretKey"
                    )
                ),
            ),
        ],
    )
