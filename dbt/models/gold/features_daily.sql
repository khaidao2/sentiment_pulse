-- Daily model features per (cutoff_kind, symbol, session), stock-getting-it design 5.
--
-- cutoff_kind 'preopen': news with avail_at <= session 08:30, bars up to close(t-1).
-- cutoff_kind 'eod':     news with avail_at <= session 15:05, bars up to close(t0).
--
-- A dense symbol x session grid looked up into news_features_sparse (three
-- scopes) and ohlcv_technicals (bar_date). A missing news row is a quiet
-- session: count 0, scores 0.0, nothing carried forward.
{{ config(
    materialized='table',
    engine='MergeTree()',
    order_by='(cutoff_kind, symbol, session_date)',
    tags=['features'],
    settings={
        'min_bytes_for_wide_part': 10000000000,
        'min_rows_for_wide_part': 1000000000,
    },
    query_settings={
        'max_memory_usage': 800000000,
        'max_threads': 2,
        'min_insert_block_size_rows': 200000,
        'min_insert_block_size_bytes': 100000000,
    },
) }}
-- Memory, measured on sentpul (2Gi pod; ClickHouse sizes itself from the 22 GB
-- host, so an over-limit query is OOM-killed, not refused - this model's first
-- builds killed the pod twice):
--   * the select peaks at ~370 MB (the ohlcv_technicals hash join is ~200 MB);
--   * a Wide part keeps a ~4 MB write buffer per column stream, and ~95 columns
--     (Nullable ones twice) cost ~650 MB more. Compact parts write all columns
--     through one stream: the full build peaks at 585 MB under the 800 MB cap.

{% set eps = '1e-6' %}
{% set scopes = [('stock', 'st'), ('sector', 'se'), ('market', 'mk')] %}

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
    where session_date >= toDate('2024-01-02')
)

select
    c.kind as cutoff_kind,
    u.symbol as symbol,
    u.sector_code as sector_code,
    c.session_date as session_date,
    c.session_idx as session_idx,
    c.cutoff_at as cutoff_at,
    c.is_confirmed as is_confirmed,
    c.bar_date as bar_date,
    'v1' as feature_version,
    {%- for scope, a in scopes %}
    {%- for k in [0, 1, 2, 3] %}
    {{ a }}.n{{ k }} as {{ scope }}_news_count_lag{{ k }},
    if({{ a }}.n{{ k }} > 0, {{ a }}.srp{{ k }} / ({{ a }}.sr{{ k }} + {{ eps }}), 0.) as {{ scope }}_pos_score_lag{{ k }},
    if({{ a }}.n{{ k }} > 0, {{ a }}.srn{{ k }} / ({{ a }}.sr{{ k }} + {{ eps }}), 0.) as {{ scope }}_neg_score_lag{{ k }},
    {%- endfor %}
    if({{ a }}.w24 > 0, {{ a }}.wp24 / ({{ a }}.w24 + {{ eps }}), 0.) as {{ scope }}_pos_decay_24h,
    if({{ a }}.w24 > 0, {{ a }}.wn24 / ({{ a }}.w24 + {{ eps }}), 0.) as {{ scope }}_neg_decay_24h,
    if({{ a }}.w120 > 0, {{ a }}.wp120 / ({{ a }}.w120 + {{ eps }}), 0.) as {{ scope }}_pos_decay_120h,
    if({{ a }}.w120 > 0, {{ a }}.wn120 / ({{ a }}.w120 + {{ eps }}), 0.) as {{ scope }}_neg_decay_120h,
    {%- endfor %}
    toUInt8(st.n0 > 0) as has_news,
    (st.n0 + 1) / (st.n20 / 20 + 1) as news_intensity_ratio_20d,
    st.sev24 as event_max_severity_24h,
    -- 1970-01-01 when the row used no news.
    greatest(st.last_avail, se.last_avail, mk.last_avail) as last_news_avail_at,
    t.ret_1d as ret_1d, t.ret_5d as ret_5d, t.ret_20d as ret_20d,
    t.close_to_ma5 as close_to_ma5, t.close_to_ma20 as close_to_ma20, t.close_to_ma50 as close_to_ma50,
    t.macd as macd, t.macd_signal as macd_signal, t.rsi_14 as rsi_14, t.bb_pos_20 as bb_pos_20,
    t.atr_14_pct as atr_14_pct, t.realized_vol_20d as realized_vol_20d,
    t.vol_ratio_20d as vol_ratio_20d, t.rel_ret_vnindex_5d as rel_ret_vnindex_5d
from {{ ref('symbol_sectors') }} as u
cross join cal as c
left join (select * from {{ ref('news_features_sparse') }} where scope = 'stock') as st
    on st.kind = c.kind and st.t0_idx = c.session_idx and st.entity = u.symbol
left join (select * from {{ ref('news_features_sparse') }} where scope = 'sector') as se
    on se.kind = c.kind and se.t0_idx = c.session_idx and se.entity = u.sector_code
left join (select * from {{ ref('news_features_sparse') }} where scope = 'market' and entity = 'VNINDEX') as mk
    on mk.kind = c.kind and mk.t0_idx = c.session_idx
-- Only the columns used, and only bars the grid can reach: ohlcv_technicals holds
-- 2016 onwards since the adjusted-price reload (2.28M rows), and joining all of
-- it pushed this model past the 800 MB cap on 2026-12-19.
left join (
    select
        symbol, trading_date,
        ret_1d, ret_5d, ret_20d, close_to_ma5, close_to_ma20, close_to_ma50,
        macd, macd_signal, rsi_14, bb_pos_20, atr_14_pct, realized_vol_20d,
        vol_ratio_20d, rel_ret_vnindex_5d
    from {{ ref('ohlcv_technicals') }}
    where trading_date >= toDate('2023-12-01')  -- prev session of the grid's 2024-01-02 start
) as t
    on t.symbol = u.symbol and t.trading_date = c.bar_date
