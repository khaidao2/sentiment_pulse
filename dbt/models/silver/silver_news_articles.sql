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

with deduped as (
    select
        assumeNotNull(content_hash) as content_hash,
        min(first_seen_at) as first_seen_at,
        max(crawled_at) as last_crawled_at,
        argMin(article_id, first_seen_at) as article_id,
        argMin(source, first_seen_at) as primary_source,
        argMin(canonical_url, first_seen_at) as canonical_url,
        argMin(title, first_seen_at) as title,
        argMin(summary, first_seen_at) as summary,
        argMin(body_text, first_seen_at) as body_text,
        argMin(author, first_seen_at) as author,
        argMin(category, first_seen_at) as category,
        argMin(published_at, first_seen_at) as published_at,
        argMin(raw_html_sha256, first_seen_at) as raw_html_sha256,
        arraySort(groupUniqArray(canonical_url)) as urls,
        arraySort(groupUniqArray(source)) as sources
    from {{ ref("bronze_vnnews") }}
    where content_hash is not null
    group by content_hash
)

select
    content_hash,
    article_id,
    primary_source,
    canonical_url,
    urls,
    sources,
    title,
    summary,
    body_text,
    author,
    category,
    published_at,
    first_seen_at,
    last_crawled_at,
    raw_html_sha256,
    wordShingleSimHashUTF8(
        concat(coalesce(title, ''), ' ', coalesce(body_text, ''))
    ) as simhash64
from deduped
