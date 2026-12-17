# Hand-written DAG (NOT sent-gen) -- DAG 6 of the stock-tv design (§8.1):
# model_score_signals, in PAPER mode. Each weekday evening it trains baseline A
# on the latest data, scores the next session, rebuilds the paper book from the
# signal history in MinIO, and posts the next open's plan to Telegram.
#
# PAPER ONLY: nothing here places an order. The code is stock_ml.signals in the
# private stock-getting-it repo (same image as DAG 5, other entrypoint).
#
# 19:00 ICT Mon-Fri: after DAG 2 (15:10) and DAG 4 (15:40) have the day's bar and
# the next session's pre-open features. A Friday run plans Monday's open.
#
# Telegram is optional: until the sealed `telegram-credentials` secret exists
# (keys bot-token, chat-id), the run logs the message and sends nothing.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s


def _secret_env(name: str, secret: str, key: str, optional: bool = False) -> k8s.V1EnvVar:
    return k8s.V1EnvVar(
        name=name,
        value_from=k8s.V1EnvVarSource(
            secret_key_ref=k8s.V1SecretKeySelector(name=secret, key=key, optional=optional)
        ),
    )


with DAG(
    dag_id="model_score_signals",
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=10),
    },
    description="Nightly paper signals for the next session, posted to Telegram",
    schedule="0 12 * * 1-5",  # 19:00 ICT Mon-Fri
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    tags=["stock-tv", "ml", "paper"],
) as dag:
    KubernetesPodOperator(
        task_id="score_and_notify",
        name="model-score-signals",
        namespace="airflow",
        image="ghcr.io/khaidao2/stock-tv-ml-train:latest",
        image_pull_policy="Always",
        image_pull_secrets=[k8s.V1LocalObjectReference(name="ghcr-pull")],
        cmds=["python", "-m", "stock_ml.signals"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        node_selector={"kubernetes.io/hostname": "khaibaai"},
        execution_timeout=timedelta(minutes=30),
        env_vars=[
            k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
            _secret_env("CLICKHOUSE_PASSWORD", "clickhouse-credentials", "password"),
            k8s.V1EnvVar(
                name="PAPER_S3_ENDPOINT", value="http://minio.database.svc.cluster.local:9000"
            ),
            _secret_env("AWS_ACCESS_KEY_ID", "minio-credentials", "accessKey"),
            _secret_env("AWS_SECRET_ACCESS_KEY", "minio-credentials", "secretKey"),
            _secret_env("TELEGRAM_BOT_TOKEN", "telegram-credentials", "bot-token", optional=True),
            _secret_env("TELEGRAM_CHAT_ID", "telegram-credentials", "chat-id", optional=True),
        ],
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "500m", "memory": "1Gi"},
            limits={"cpu": "2", "memory": "3Gi"},
        ),
    )
