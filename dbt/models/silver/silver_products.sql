-- SILVER / products: exactly ONE row per product_id, with its latest values.
--
-- argMax skips NULLs, so a nullable column keeps its last known value: an image
-- copy that failed today does not erase the s3:// link stored yesterday.
{{ config(materialized="table", engine="MergeTree", order_by="product_id") }}

-- agg_ prefix on purpose: see silver_news_articles.sql (ClickHouse Code 184).
with deduped as (
    select
        product_id as agg_product_id,
        argMax(source, crawled_at) as agg_source,
        argMax(query, crawled_at) as agg_query,
        argMax(url, crawled_at) as agg_url,
        argMax(title, crawled_at) as agg_title,
        argMax(price_min_usd, crawled_at) as agg_price_min_usd,
        argMax(price_max_usd, crawled_at) as agg_price_max_usd,
        argMax(moq, crawled_at) as agg_moq,
        argMax(moq_unit, crawled_at) as agg_moq_unit,
        argMax(supplier, crawled_at) as agg_supplier,
        argMax(weight_g, crawled_at) as agg_weight_g,
        argMax(available, crawled_at) as agg_available,
        argMax(image_url, crawled_at) as agg_image_url,
        argMax(image_s3_uri, crawled_at) as agg_image_s3_uri,
        min(parseDateTimeBestEffort(crawled_at)) as agg_first_seen_at,
        max(parseDateTimeBestEffort(crawled_at)) as agg_last_seen_at,
        uniqExact(toDate(parseDateTimeBestEffort(crawled_at))) as agg_days_seen
    from {{ ref("bronze_products") }}
    group by product_id
)

select
    agg_product_id as product_id,
    agg_source as source,
    agg_query as query,
    agg_url as url,
    agg_title as title,
    agg_price_min_usd as price_min_usd,
    agg_price_max_usd as price_max_usd,
    agg_moq as moq,
    agg_moq_unit as moq_unit,
    agg_supplier as supplier,
    agg_weight_g as weight_g,
    agg_available as available,
    agg_image_url as image_url,
    agg_image_s3_uri as image_s3_uri,
    agg_first_seen_at as first_seen_at,
    agg_last_seen_at as last_seen_at,
    agg_days_seen as days_seen
from deduped
