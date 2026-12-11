-- HOSE trading sessions, one row per session (design 4.4).
--
-- History comes from the market itself: a day is a session if VNINDEX printed a
-- bar. That skips weekends, Tet and every ad-hoc closure without a holiday list.
-- Days after the last bar are projected as weekdays (is_confirmed = 0) so the
-- 08:31 run can build features for today before today's bar exists. A projected
-- weekday that turns out to be a holiday never gets a bar and drops out of the
-- table on a later run; confirmed history only ever appends, so session_idx of
-- a past session never changes.
{{ config(materialized='table', engine='MergeTree()', order_by='session_date', tags=['features']) }}

with bars as (
    select distinct trading_date as d
    from {{ source('market', 'ohlcv_daily') }}
    where symbol = 'VNINDEX'
),
projected as (
    select addDays((select max(d) from bars), toInt32(number) + 1) as d
    from numbers(10)
    where toDayOfWeek(d) <= 5
),
days as (
    select d, toUInt8(1) as is_confirmed from bars
    union all
    select d, toUInt8(0) from projected
)
select
    d as session_date,
    toUInt32(row_number() over (order by d)) as session_idx,
    lagInFrame(d) over (order by d rows between unbounded preceding and current row) as prev_session_date,
    toDateTime(concat(toString(d), ' 09:00:00'), 'Asia/Ho_Chi_Minh') as open_at,
    toDateTime(concat(toString(d), ' 15:00:00'), 'Asia/Ho_Chi_Minh') as close_at,
    -- Pre-open cutoff: 30 minutes before the ATO auction (design 5.1).
    toDateTime(concat(toString(d), ' 08:30:00'), 'Asia/Ho_Chi_Minh') as cutoff_preopen_at,
    -- End-of-day cutoff: after the ATC close prints.
    toDateTime(concat(toString(d), ' 15:05:00'), 'Asia/Ho_Chi_Minh') as cutoff_eod_at,
    toUInt8(1) as is_trading_day,
    is_confirmed
from days
