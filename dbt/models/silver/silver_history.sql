-- SILVER / history: cleaned, typed, ONE row per (job, distinct content version).
--
-- Keeps history but NOT every daily re-crawl: a content_hash collapses identical
-- snapshots so an unchanged posting re-crawled 100 times stays ~1 row, while a
-- real change (new salary, edited description, ...) lands as a new row.
--
-- RAM discipline (ClickHouse is capped at 2Gi):
--   * incremental  -> each run only reads/inserts rows newer than what we have,
--                     not the whole history.
--   * ReplacingMergeTree ORDER BY (job_id, content_hash) -> the engine dedups
--                     identical (job, content) at MERGE time, streaming, bounded.
{{ config(
    materialized="incremental",
    engine="ReplacingMergeTree",
    order_by="(job_id, content_hash)",
    incremental_strategy="append",
    on_schema_change="append_new_columns",
    settings={"allow_nullable_key": 1}
) }}

select
    -- job_id is Nullable(String) in bronze; we filter out nulls below, so make it
    -- a clean non-null String — a sorting key can't be Nullable without a flag.
    -- posted_date is carried as Nullable(Date); raw files predating the column
    -- arrive as NULL and fall back to crawled_at - posted_days_ago.
    -- Indeed pubDate keeps the original publish date of re-listed ads (and old
    -- raw Indeed files still carry large posted_days_ago), so Indeed dates more
    -- than 365 days before crawled_at are nulled; other sources are unchanged.
    * replace (
        assumeNotNull(job_id) as job_id,
        case
            when source = 'indeed'
                and dateDiff(
                    'day',
                    coalesce(
                        toDateOrNull(posted_date),
                        toDate(parseDateTimeBestEffortOrNull(crawled_at)) - posted_days_ago
                    ),
                    toDate(parseDateTimeBestEffortOrNull(crawled_at))
                ) > 365
            then null
            else coalesce(
                toDateOrNull(posted_date),
                toDate(parseDateTimeBestEffortOrNull(crawled_at)) - posted_days_ago
            )
        end as posted_date
    ),
    -- "did the posting change?" fingerprint over the meaningful content fields.
    -- Extend this list if you want more fields to count as a change.
    -- Keep posted_date out of content_hash so existing rows do not churn.
    cityHash64(
        title,
        salary_type,
        coalesce(salary_min_usd, 0),
        coalesce(salary_max_usd, 0),
        location,
        work_arrangement,
        coalesce(description, ''),
        arrayStringConcat(tech_stack, '|'),
        arrayStringConcat(skills, '|'),
        arrayStringConcat(responsibilities, '|'),
        arrayStringConcat(benefits, '|')
    ) as content_hash
from {{ ref("bronze_all_sources") }}
where job_id is not null

{% if is_incremental() %}
    -- only the new slice, with a 1-day look-back: a batch the sink flushes
    -- after this model last ran can carry crawled_at older than the current
    -- max, and a strict `>` would skip it forever. Re-read overlap rows have the
    -- same (job_id, content_hash) and ReplacingMergeTree collapses them.
    and parseDateTimeBestEffortOrNull(crawled_at) >
        (select parseDateTimeBestEffort(max(crawled_at)) - interval 1 day from {{ this }})
{% endif %}
