-- SILVER / news near-duplicate clusters: one row per silver_news_articles row,
-- naming the cluster it belongs to. silver_news_articles collapses EXACT copies
-- (same content_hash); this collapses the near ones.
--
-- Two articles are the same story, within 48h of each other, when either:
--   * they share canonical_url — the publisher edited the article in place
--     (cafef rewrites its gold-price post morning -> afternoon under one URL), or
--   * simhash64 is within Hamming 3 AND both bodies have >= 200 chars AND the
--     4-gram body distance is <= 0.15 (cross-site syndication / PR rewrites).
-- SimHash alone is NOT enough: on 2026-12-10 data it paired a slope-engineering
-- advertorial with an HNX->HOSE listing story (body distance > 0.5), and 59-char
-- stub bodies collide trivially. The body check confirms each candidate.
--
-- cluster_id is the content_hash of the earliest article an article matches
-- (itself included). Assignment is one hop, not transitive closure: A~B and
-- B~C with A!~C can leave C in B's cluster. Fine for a <1% duplicate metric and
-- for downstream dedup; revisit if chains appear.
--
-- Memory: pairs are built from slim columns over day buckets (an equi-join, no
-- N^2 cross join), and bodies are joined only for the few simhash candidates.
-- A full cross join with bodies OOM-killed the 2Gi ClickHouse pod.
{{ config(
    materialized="table",
    engine="MergeTree",
    order_by="content_hash"
) }}

with slim as (
    select
        content_hash,
        canonical_url,
        simhash64,
        length(coalesce(body_text, '')) as body_len,
        parseDateTime64BestEffort(first_seen_at, 3, 'Asia/Ho_Chi_Minh') as seen_at,
        toDate(seen_at) as seen_day
    from {{ ref("silver_news_articles") }}
),

-- Each article probes its own day and the two on either side; |dt| <= 48h is
-- then enforced exactly.
probe as (
    select *, arrayJoin([seen_day - 2, seen_day - 1, seen_day, seen_day + 1, seen_day + 2]) as probe_day
    from slim
),

candidates as (
    select
        p.content_hash as a_hash,
        s.content_hash as b_hash,
        s.seen_at as b_seen_at,
        p.canonical_url = s.canonical_url as same_url
    from probe as p
    inner join slim as s on s.seen_day = p.probe_day
    where p.content_hash != s.content_hash
      and abs(dateDiff('second', p.seen_at, s.seen_at)) <= 48 * 3600
      and (
          p.canonical_url = s.canonical_url
          or (
              bitCount(bitXor(p.simhash64, s.simhash64)) <= 3
              and p.body_len >= 200
              and s.body_len >= 200
          )
      )
),

confirmed as (
    select c.a_hash, c.b_hash, c.b_seen_at, c.same_url
    from candidates as c
    inner join {{ ref("silver_news_articles") }} as a on a.content_hash = c.a_hash
    inner join {{ ref("silver_news_articles") }} as b on b.content_hash = c.b_hash
    where c.same_url
       or ngramDistanceUTF8(
              substring(coalesce(a.body_text, ''), 1, 3000),
              substring(coalesce(b.body_text, ''), 1, 3000)
          ) <= 0.15
),

-- Every article matches itself, so singletons get cluster_id = content_hash.
matches as (
    select content_hash as a_hash, content_hash as b_hash, seen_at as b_seen_at, 'self' as kind
    from slim
    union all
    select a_hash, b_hash, b_seen_at, if(same_url, 'url', 'simhash') as kind
    from confirmed
)

select
    a_hash as content_hash,
    argMin(b_hash, (b_seen_at, b_hash)) as cluster_id,
    argMin(kind, (b_seen_at, b_hash)) as match_kind,
    count() - 1 as near_duplicates
from matches
group by a_hash
