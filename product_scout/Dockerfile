# Product scout runner (DAG product_scout). Build context is this directory:
#   docker build -t ghcr.io/khaidao2/sentiment-pulse-product-scout:latest ./product_scout
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Explicit allowlist; tests/test_scout.py fails when a module is missing here.
COPY criteria.py message.py clients.py trends.py run.py shops.json ./

RUN useradd --create-home scout && chown -R scout /app
USER scout

ENTRYPOINT ["python", "run.py"]
