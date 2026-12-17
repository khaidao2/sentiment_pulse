# Hand-written DAG (NOT sent-gen) -- DAG 5 of the stock-tv design (§8.1):
# mlflow_train_eval. Weekly walk-forward LightGBM over ablations A-G
# (stock-getting-it docs/system-design.md §6.2), each scored on the out-of-sample
# window by the backtest engine, everything logged to the stock-tv MLflow in the
# `mlops` namespace (its NetworkPolicy admits the airflow namespace on :5000).
#
# Code and image live in the PRIVATE stock-getting-it repo (services/ml-train,
# reusing services/backtest-engine), so the pod pulls with the `ghcr-pull`
# secret sealed into this namespace (adopted-airflow-ghcr-pull-sealed-secret.yaml).
#
# PROMOTION IS GATED, and today nothing is promoted on purpose: a sentiment
# config (B-G) becomes `vn-stock-lgbm@challenger` only if it beats price-only
# baseline A on OOS net Sharpe, does not worsen max drawdown, AND the test
# windows hold enough sessions with news. News starts 2026-12-10, so every run
# until months of news accumulate ends green with gate_reason=insufficient_news.
#
# Sunday 02:00 ICT = Saturday 19:00 UTC: after Friday's DAG 2/4 and far from
# market hours. khaibaai, not fedora: it has the free CPU and memory, and
# LightGBM over ~37k rows x 7 ablations x folds is CPU-bound, not I/O-bound.
#
# SHIPS PAUSED: unpause after a manual run has been read in MLflow by a human.
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s

with DAG(
    dag_id="mlflow_train_eval",
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 0,  # a weekly job: a failure is read, not retried blind
    },
    description="Weekly walk-forward LightGBM ablations A-G, backtested and logged to MLflow",
    schedule="0 19 * * 6",  # Sun 02:00 ICT
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    tags=["stock-tv", "ml"],
) as dag:
    KubernetesPodOperator(
        task_id="train_eval",
        name="mlflow-train-eval",
        namespace="airflow",
        image="ghcr.io/khaidao2/stock-tv-ml-train:latest",
        image_pull_policy="Always",
        image_pull_secrets=[k8s.V1LocalObjectReference(name="ghcr-pull")],
        arguments=["--feature-version", "v1"],
        in_cluster=True,
        get_logs=True,
        on_finish_action="delete_pod",
        startup_timeout_seconds=600,
        node_selector={"kubernetes.io/hostname": "khaibaai"},
        execution_timeout=timedelta(hours=2),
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
                name="MLFLOW_TRACKING_URI",
                value="http://mlflow.mlops.svc.cluster.local:5000",
            ),
        ],
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "500m", "memory": "1Gi"},
            limits={"cpu": "2", "memory": "3Gi"},
        ),
    )
