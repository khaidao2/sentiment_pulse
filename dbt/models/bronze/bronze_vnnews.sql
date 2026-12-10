-- BRONZE: raw Vietnamese financial news articles exactly as the sink landed them
-- in MinIO (date-partitioned Parquet). A VIEW — ClickHouse reads the Parquet in
-- place via s3() on every query, server-side.
--
-- Raw layer = as-is: keeps duplicates (at-least-once + 30-min re-crawls +
-- cross-source syndication). Dedup happens in silver_news_articles, not here.
--
-- The structure is DECLARED, not inferred (same as bronze_courses), for two
-- reasons:
--   * dbt builds silver as INSERT INTO ... SELECT, and ClickHouse's
--     use_structure_from_insertion_table_in_table_functions then gives an
--     inferring s3() the TARGET table's columns. silver has last_crawled_at, not
--     crawled_at, so the build failed with Code 47 UNKNOWN_IDENTIFIER.
--   * inference over a glob with no files fails the whole nightly dbt build;
--     a declared structure returns zero rows instead.
-- Types mirror data-contracts/schemas/raw/vnnews.avsc through the sink's Avro ->
-- Arrow mapping; test_bronze_vnnews_structure.py keeps the two in step.
{{ config(materialized="view") }}

select *
from s3(
    '{{ env_var("BRONZE_S3_URL_VNNEWS", "http://minio.database.svc.cluster.local:9000/sentiment-pulse-raw/vnnews/*/*.parquet") }}',
    '{{ env_var("MINIO_ACCESS_KEY") }}',
    '{{ env_var("MINIO_SECRET_KEY") }}',
    'Parquet',
    'source String,
     article_id String,
     url String,
     canonical_url String,
     title String,
     summary Nullable(String),
     body_text Nullable(String),
     author Nullable(String),
     category Nullable(String),
     published_at Nullable(String),
     first_seen_at String,
     crawled_at String,
     content_hash String,
     raw_html_sha256 Nullable(String)'
)
