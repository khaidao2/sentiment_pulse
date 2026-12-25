# Hand-written DAG (NOT sent-gen) -- the daily product scout.
#
#   crawl_products (05:00 ICT, generated) -> Kafka -> products_sink -> MinIO
#   this DAG (06:30 ICT): dbt build -> Google Trends -> DeepSeek scoring -> Telegram
#
# 90 minutes after the crawl starts: the first crawl copies ~800 images and
# takes about 15 minutes, later ones a few. Code: product_scout/.
#
# The report task sends a message every day, also when no product passed, so a
# morning without one means this DAG failed.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s


def _env(name: str, selector: k8s.V1SecretKeySelector) -> k8s.V1EnvVar:
    return k8s.V1EnvVar(name=name, value_from=k8s.V1EnvVarSource(secret_key_ref=selector))


CLICKHOUSE = [
    k8s.V1EnvVar(name="CLICKHOUSE_HOST", value="clickhouse.database.svc.cluster.local"),
    _env("CLICKHOUSE_PASSWORD",
         k8s.V1SecretKeySelector(name="clickhouse-credentials", key="password")),
]
SCOUT = {
    "namespace": "airflow",
    "image": "ghcr.io/khaidao2/sentiment-pulse-product-scout:latest",
    "image_pull_policy": "Always",
    "in_cluster": True,
    "get_logs": True,
    "on_finish_action": "delete_pod",
    "startup_timeout_seconds": 600,
    # khaibaai: these tasks are internet calls, and fedora's wifi drops DNS.
    "node_selector": {"kubernetes.io/hostname": "khaibaai"},
    "container_resources": k8s.V1ResourceRequirements(
        requests={"cpu": "50m", "memory": "128Mi"},
        limits={"cpu": "500m", "memory": "512Mi"},
    ),
}

with DAG(
    dag_id="product_scout",
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
    description="Model wholesale products, score them with DeepSeek, report the best on Telegram",
    schedule="30 23 * * *",  # 06:30 Asia/Ho_Chi_Minh
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    tags=["products", "ai"],
) as dag:
    dbt_build = KubernetesPodOperator(
        task_id="dbt_build_products",
        name="products-dbt-build",
        namespace="airflow",
        image="ghcr.io/khaidao2/sentiment-pulse-dbt:latest",
        image_pull_policy="Always",
        cmds=["dbt"],
        arguments=["build", "--select", "bronze_products+"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "256Mi"},
            limits={"cpu": "1000m", "memory": "1Gi"},
        ),
        env_vars=[
            *CLICKHOUSE,
            _env("MINIO_ACCESS_KEY",
                 k8s.V1SecretKeySelector(name="minio-credentials", key="accessKey")),
            _env("MINIO_SECRET_KEY",
                 k8s.V1SecretKeySelector(name="minio-credentials", key="secretKey")),
        ],
    )
    # Succeeds also when Google refuses: scoring then uses the last known demand.
    trends = KubernetesPodOperator(
        task_id="refresh_trends",
        name="product-scout-trends",
        arguments=["trends"],
        execution_timeout=timedelta(minutes=15),
        env_vars=CLICKHOUSE,
        **SCOUT,
    )
    score = KubernetesPodOperator(
        task_id="score_products",
        name="product-scout-score",
        arguments=["score"],
        execution_timeout=timedelta(minutes=40),
        env_vars=[
            *CLICKHOUSE,
            k8s.V1EnvVar(name="LLM_MODEL", value="deepseek-flash"),
            # From Vault: manifests/product-scout-deepseek-external-secret.yaml
            _env("DEEPSEEK_API_KEY",
                 k8s.V1SecretKeySelector(name="product-scout-deepseek", key="api_key")),
        ],
        **SCOUT,
    )
    report = KubernetesPodOperator(
        task_id="report_to_telegram",
        name="product-scout-report",
        arguments=["report"],
        execution_timeout=timedelta(minutes=5),
        env_vars=[
            *CLICKHOUSE,
            k8s.V1EnvVar(name="LLM_MODEL", value="deepseek-flash"),
            _env("TELEGRAM_BOT_TOKEN",
                 k8s.V1SecretKeySelector(name="telegram-credentials", key="bot-token")),
            _env("TELEGRAM_CHAT_ID",
                 k8s.V1SecretKeySelector(name="telegram-credentials", key="chat-id")),
        ],
        **SCOUT,
    )
    dbt_build >> trends >> score >> report
