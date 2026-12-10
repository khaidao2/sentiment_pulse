-- SILVER / news articles: exactly ONE row per content_hash.
--
-- Collapses re-crawls and exact syndicated copies across cafef, vietstock, and
-- vneconomy into one canonical article row:
--   * keeps the earliest first_seen_at (and attributes from that earliest observation)
--   * collects every canonical_url and source the article appeared under as arrays
--   * computes simhash64 via ClickHouse's wordShingleSimHashUTF8 for near-duplicate
--     clustering in downstream phases
{{ config(
    materialized="table",
    engine="MergeTree",
    order_by="content_hash",
    settings={"allow_nullable_key": 1}
) }}

-- CTE aliases carry an agg_ prefix ON PURPOSE: ClickHouse resolves a bare name to
-- a same-named SELECT alias before the source column, so `min(first_seen_at) as
-- first_seen_at` made every argMin(x, first_seen_at) a nested aggregate
-- (Code 184 ILLEGAL_AGGREGATION). Distinct names keep each argument a raw column.
with deduped as (
    select
        assumeNotNull(content_hash) as agg_content_hash,
        min(first_seen_at) as agg_first_seen_at,
        max(crawled_at) as agg_last_crawled_at,
        argMin(article_id, first_seen_at) as agg_article_id,
        argMin(source, first_seen_at) as agg_primary_source,
        argMin(canonical_url, first_seen_at) as agg_canonical_url,
        argMin(title, first_seen_at) as agg_title,
        argMin(summary, first_seen_at) as agg_summary,
        argMin(body_text, first_seen_at) as agg_body_text,
        argMin(author, first_seen_at) as agg_author,
        argMin(category, first_seen_at) as agg_category,
        argMin(published_at, first_seen_at) as agg_published_at,
        argMin(raw_html_sha256, first_seen_at) as agg_raw_html_sha256,
        arraySort(groupUniqArray(canonical_url)) as agg_urls,
        arraySort(groupUniqArray(source)) as agg_sources
    from {{ ref("bronze_vnnews") }}
    where content_hash is not null
    group by content_hash
)

select
    agg_content_hash as content_hash,
    agg_article_id as article_id,
    agg_primary_source as primary_source,
    agg_canonical_url as canonical_url,
    agg_urls as urls,
    agg_sources as sources,
    agg_title as title,
    agg_summary as summary,
    agg_body_text as body_text,
    agg_author as author,
    agg_category as category,
    agg_published_at as published_at,
    agg_first_seen_at as first_seen_at,
    agg_last_crawled_at as last_crawled_at,
    agg_raw_html_sha256 as raw_html_sha256,
    wordShingleSimHashUTF8(
        concat(coalesce(agg_title, ''), ' ', coalesce(agg_body_text, ''))
    ) as simhash64
from deduped
