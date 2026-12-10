# News entity-sentiment runner (DAG 3). Build context is this directory:
#   docker build -t ghcr.io/khaidao2/sentiment-pulse-news-nlp:latest ./news_nlp
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Explicit allowlist, as in reverse_etl/Dockerfile; tests/test_layering.py fails
# when a module is added to the package but not to this line.
COPY aliases.py schema.py extract.py llm.py clickhouse.py run.py ./

RUN useradd --create-home nlp && chown -R nlp /app
USER nlp

CMD ["python", "run.py"]
