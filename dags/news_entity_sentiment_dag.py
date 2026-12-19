# Hand-written DAG (NOT sent-gen) -- DAG 3 of the stock-tv design:
# news_entity_sentiment. Labels new silver_news_articles with entity-level
# sentiment using Qwen on the lab AI gateway, the same endpoint, key and model
# reverse_etl_itviec's match_jobs_ai reads from `ai-gateway-credentials`.
# Code: news_nlp/. The model name comes from the secret and is recorded in
# model_version on every row, so a gateway model change starts a new,
# separately comparable series instead of mixing labels.
#
# Scheduled 10 minutes after transform_vnnews (15,45 -> 25,55). It does NOT need
# to wait for that run: the job reads whatever silver holds and keeps its own
# watermark in news_entity_runs, so an article that lands late is picked up by
# the next run, never skipped and never labelled twice.
#
# The job stops taking new articles after 25 minutes (RUN_BUDGET_SECONDS) and
# execution_timeout is 28, so a slow gateway ends a run green with partial
# coverage instead of overlapping the next one. max_active_runs=1 for the same
# reason.
#
# SHIPS PAUSED: unpause after the first manual `--dry-run` against the live
# model has been read by a human.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s

with DAG(
    dag_id="news_entity_sentiment",
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        # One quick retry, for runs whose worker pod never started: 2026-12-17
        # 23:55 and 2026-12-18 15:25 failed in seconds with an executor "state
        # mismatch" and no task log, so the job never ran and the next half-hour
        # slot was the only recovery. A run that did start and failed (an
        # outage, or the 28 min timeout) is retried once too; with
        # max_active_runs=1 that takes the slot the next run would have used,
        # and the watermark makes a repeat safe.
        "retries": 1,
        "retry_delay": timedelta(minutes=1),
    },
    description="Entity-level sentiment on new news articles (Qwen via the lab AI gateway)",
    schedule="25,55 0-15,23 * * *",  # 10m after transform_vnnews; 06:00-22:59 ICT
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    tags=["news", "nlp"],
) as dag:
    KubernetesPodOperator(
        task_id="extract_entities",
        name="news-entity-sentiment",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-news-nlp:latest",
        image_pull_policy="Always",
        cmds=["python"],
        arguments=["run.py"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        # khaibaai, not fedora: this task's work is internet calls (the AI gateway) and an image
        # pull from ghcr.io, and fedora's wifi drops DNS mid-run. Airflow itself and
        # the data-heavy tasks stay on fedora next to Kafka, MinIO and ClickHouse.
        node_selector={"kubernetes.io/hostname": "khaibaai"},
        execution_timeout=timedelta(minutes=28),
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "50m", "memory": "128Mi"},
            limits={"cpu": "500m", "memory": "512Mi"},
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
                name="LLM_ENDPOINT",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="ai-gateway-credentials", key="endpoint"
                    )
                ),
            ),
            k8s.V1EnvVar(
                name="LLM_API_KEY",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="ai-gateway-credentials", key="api_key"
                    )
                ),
            ),
            k8s.V1EnvVar(
                name="LLM_MODEL",
                value_from=k8s.V1EnvVarSource(
                    secret_key_ref=k8s.V1SecretKeySelector(
                        name="ai-gateway-credentials", key="model"
                    )
                ),
            ),
        ],
    )
