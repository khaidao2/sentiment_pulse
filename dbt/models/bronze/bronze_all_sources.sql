-- BRONZE: every source in ONE s3() read, via a brace glob over the sink prefixes.
--
-- Why one read instead of `union all` over the per-source views: ClickHouse
-- matches UNION ALL columns BY POSITION. The four Avro schemas are field-for-
-- field identical, but per-source views inferring their own column order from
-- whatever Parquet files a prefix happens to hold can order columns differently
-- once one source has files predating a column the others already have. A
-- positional union would then line up same-typed columns that mean different
-- things -- silent corruption, exactly what the salary_*_usd unit mismatch
-- would have caused.
--
-- The structure is declared explicitly (mirroring data-contracts/schemas/raw/
-- and bronze_courses.sql) with `input_format_parquet_allow_missing_columns = 1`:
-- ClickHouse reads Parquet columns BY NAME, not position, and fills columns
-- missing from older files (such as `posted_date` before the first post-fix
-- crawl) with NULL/default so downstream silver models can reference them
-- immediately.
--
-- Add a source by adding its prefix to the brace list.
{{ config(materialized="view") }}

select *
from s3(
    '{{ env_var("BRONZE_S3_URL_ALL", "http://minio.database.svc.cluster.local:9000/sentiment-pulse-raw/{itviec,topcv,careerviet,indeed}/*/*.parquet") }}',
    '{{ env_var("MINIO_ACCESS_KEY") }}',
    '{{ env_var("MINIO_SECRET_KEY") }}',
    'Parquet',
    'title String,
     company_name String,
     company_url Nullable(String),
     salary_type String,
     salary_min_usd Nullable(Int32),
     salary_max_usd Nullable(Int32),
     currency String,
     location String,
     work_arrangement String,
     posted_days_ago Nullable(Int32),
     company_type Nullable(String),
     company_industry Nullable(String),
     company_size Nullable(String),
     country Nullable(String),
     working_days Nullable(String),
     overtime_policy Nullable(String),
     min_years_experience Nullable(Int32),
     job_domain Nullable(String),
     tech_stack Array(String),
     description Nullable(String),
     responsibilities Array(String),
     skills Array(String),
     nice_to_have Array(String),
     benefits Array(String),
     job_url Nullable(String),
     job_id Nullable(String),
     crawled_at String,
     source String,
     posted_date Nullable(String)'
)
settings input_format_parquet_allow_missing_columns = 1
