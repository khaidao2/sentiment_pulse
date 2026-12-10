-- BRONZE: raw Vietnamese financial news articles exactly as the sink landed them
-- in MinIO (date-partitioned Parquet). A VIEW — ClickHouse reads the Parquet in
-- place via s3() on every query, server-side.
--
-- Raw layer = as-is: keeps duplicates (at-least-once + 30-min re-crawls +
-- cross-source syndication). Dedup happens in silver_news_articles, not here.
{{ config(materialized="view") }}

select *
from s3(
    '{{ env_var("BRONZE_S3_URL_VNNEWS", "http://minio.database.svc.cluster.local:9000/sentiment-pulse-raw/vnnews/*/*.parquet") }}',
    '{{ env_var("MINIO_ACCESS_KEY") }}',
    '{{ env_var("MINIO_SECRET_KEY") }}',
    'Parquet'
)
settings schema_inference_mode = 'union'
