# DAG 2 runner (SSI reference data + daily OHLCV -> ClickHouse). Build context:
#   docker build -t ghcr.io/khaidao2/sentiment-pulse-market-data:latest ./market_data
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Explicit allowlist; tests/test_market_data.py fails when a module is missing.
COPY ssi.py transform.py clickhouse.py run.py export.py live.py ./

RUN useradd --create-home md && chown -R md /app
USER md

CMD ["python", "run.py", "ohlcv"]
