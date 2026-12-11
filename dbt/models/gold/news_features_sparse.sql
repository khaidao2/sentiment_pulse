-- News features in sparse form: one row per (cutoff_kind, t0 session, scope,
-- entity) that has any news in its lag, decay or attention window. Sessions with
-- no row here are quiet: features_daily reads them as 0, never forward-filled.
--
-- Rules (stock-getting-it design 5.1-5.3, 6.1):
--   * Each article is read under the model_version that last labelled it
--     successfully, so a new extractor takes over article by article while the
--     old one still covers the backlog, and the two are never averaged.
--   * avail_at = max(published_at, first_seen_at); a backfilled row uses
--     published_at + 15 min. confidence >= var feature_confidence_min (0.5).
--   * A syndicated story counts once: rows group by silver_news_clusters cluster
--     (mentions within one article collapse too), keeping the earliest avail_at.
--   * A story belongs to the first session whose cutoff is at or after its
--     avail_at (ASOF join), so session t0 covers (cutoff(t-1), cutoff(t0)].
--   * Lag k of session i is session i - k by trading_calendar.session_idx.
--   * Decay weights r * exp(-ln2 * h / H) for H = 24h and 120h, hard-zero past
--     3H (72h and 360h). event severity looks back 24h.
{{ config(materialized='table', engine='MergeTree()', order_by='(kind, scope, entity, t0_idx)', tags=['features']) }}

{% set conf_min = var('feature_confidence_min', 0.5) %}

with cal as (
    select
        kind,
        session_date,
        session_idx,
        is_confirmed,
        toDateTime64(if(kind = 'preopen', cutoff_preopen_at, cutoff_eod_at), 3, 'Asia/Ho_Chi_Minh') as cutoff_at,
        if(kind = 'preopen', prev_session_date, session_date) as bar_date
    from {{ ref('trading_calendar') }}
    array join ['preopen', 'eod'] as kind
),

eligible as (
    select
        if(c.cluster_id != '', c.cluster_id, s.content_hash) as story,
        toString(s.scope) as scope,
        s.symbol as entity,
        s.pos_score as pos,
        s.neg_score as neg,
        s.relevance * s.confidence as r,
        toUInt8(s.severity) as sev,
        if(s.is_backfilled = 1,
           coalesce(s.published_at, s.first_seen_at) + toIntervalMinute(15),
           greatest(coalesce(s.published_at, s.first_seen_at), s.first_seen_at)) as avail_at
    from {{ source('nlp', 'news_entity_sentiment') }} as s final
    inner join (
        select content_hash, argMax(model_version, processed_at) as model_version
        from {{ source('nlp', 'news_entity_runs') }} final
        where status = 'ok'
        group by content_hash
    ) as v on v.content_hash = s.content_hash and v.model_version = s.model_version
    left join {{ ref('silver_news_clusters') }} as c on c.content_hash = s.content_hash
    where s.confidence >= {{ conf_min }}
),

-- One row per (story, scope, entity): mentions inside an article and copies
-- across publishers collapse here, so neither inflates a count.
stories as (
    select
        story, scope, entity,
        min(avail_at) as avail_at,
        avg(pos) as pos,
        avg(neg) as neg,
        max(r) as r,
        max(sev) as sev
    from eligible
    group by story, scope, entity
),

bucketed as (
    select st.scope as scope, st.entity as entity, st.r as r, st.pos as pos, st.neg as neg,
           st.avail_at as avail_at, c.kind as kind, c.session_idx as session_idx
    from (select *, k as kind from stories array join ['preopen', 'eod'] as k) as st
    asof inner join (select kind, cutoff_at, session_idx from cal) as c
        on st.kind = c.kind and st.avail_at <= c.cutoff_at
),

parts as (
    -- lags 0-3
    select kind, session_idx + k as t0_idx, scope, entity,
           {%- for k in [0, 1, 2, 3] %}
           toUInt32(k = {{ k }}) as n{{ k }}, if(k = {{ k }}, r, 0.) as sr{{ k }},
           if(k = {{ k }}, r * pos, 0.) as srp{{ k }}, if(k = {{ k }}, r * neg, 0.) as srn{{ k }},
           {%- endfor %}
           0. as w24, 0. as wp24, 0. as wn24, 0. as w120, 0. as wp120, 0. as wn120,
           toUInt8(0) as sev24, toUInt32(0) as n20, avail_at as last_avail
    from bucketed
    array join [0, 1, 2, 3] as k

    union all

    -- decay: each story against every session cutoff within 3 half-lives after it
    select c.kind, c.session_idx, st.scope, st.entity,
           {%- for k in [0, 1, 2, 3] %}
           toUInt32(0), 0., 0., 0.,
           {%- endfor %}
           if(h < 72, st.r * exp(-ln(2) / 24 * h), 0.),
           if(h < 72, st.r * exp(-ln(2) / 24 * h) * st.pos, 0.),
           if(h < 72, st.r * exp(-ln(2) / 24 * h) * st.neg, 0.),
           st.r * exp(-ln(2) / 120 * h),
           st.r * exp(-ln(2) / 120 * h) * st.pos,
           st.r * exp(-ln(2) / 120 * h) * st.neg,
           if(h < 24, st.sev, toUInt8(0)),
           toUInt32(0),
           st.avail_at
    from stories as st
    cross join cal as c
    where c.cutoff_at >= st.avail_at
      and c.cutoff_at < st.avail_at + toIntervalHour(360)
      and (dateDiff('second', st.avail_at, c.cutoff_at) / 3600. as h) >= 0

    union all

    -- attention: stock stories in the 20 sessions ending at t0
    select kind, session_idx + k, scope, entity,
           {%- for k in [0, 1, 2, 3] %}
           toUInt32(0), 0., 0., 0.,
           {%- endfor %}
           0., 0., 0., 0., 0., 0., toUInt8(0), toUInt32(1), avail_at
    from bucketed
    array join range(20) as k
    where scope = 'stock'
)

select
    kind, t0_idx, scope, entity,
    {%- for k in [0, 1, 2, 3] %}
    sum(n{{ k }}) as n{{ k }}, sum(sr{{ k }}) as sr{{ k }}, sum(srp{{ k }}) as srp{{ k }}, sum(srn{{ k }}) as srn{{ k }},
    {%- endfor %}
    sum(w24) as w24, sum(wp24) as wp24, sum(wn24) as wn24,
    sum(w120) as w120, sum(wp120) as wp120, sum(wn120) as wn120,
    max(sev24) as sev24,
    sum(n20) as n20,
    -- The latest news this row used, in any window: the leakage test's handle.
    max(last_avail) as last_avail
from parts
group by kind, t0_idx, scope, entity
