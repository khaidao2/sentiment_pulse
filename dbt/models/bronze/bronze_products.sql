-- BRONZE: wholesale products exactly as the sink landed them in MinIO. A VIEW
-- over the Parquet, duplicates kept (one row per product per crawl).
--
-- The structure is declared for the reasons given in bronze_vnnews.sql;
-- test_products.py keeps it in step with data-contracts/schemas/raw/products.avsc.
{{ config(materialized="view") }}

select *
from s3(
    '{{ env_var("BRONZE_S3_URL_PRODUCTS", "http://minio.database.svc.cluster.local:9000/sentiment-pulse-raw/products/*/*.parquet") }}',
    '{{ env_var("MINIO_ACCESS_KEY") }}',
    '{{ env_var("MINIO_SECRET_KEY") }}',
    'Parquet',
    'product_id String,
     source String,
     query String,
     url String,
     title String,
     price_min_usd Nullable(Float64),
     price_max_usd Nullable(Float64),
     moq Nullable(Int32),
     moq_unit Nullable(String),
     supplier Nullable(String),
     weight_g Nullable(Int32),
     available Nullable(Bool),
     image_url Nullable(String),
     image_s3_uri Nullable(String),
     crawled_at String'
)
