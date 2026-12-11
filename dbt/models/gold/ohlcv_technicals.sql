-- OHLCV baseline features per (symbol, trading_date), design 5.4.
--
-- Every value on a row uses bars up to and including that row's trading_date.
-- features_daily decides which bar a session may see: the pre-open model joins
-- the previous session's row (close(t-1)), the end-of-day model the same day's.
-- A window shorter than its lookback yields NULL, never a value from fewer bars.
--
-- EMAs use exponentialTimeDecayedAvg over the bar index: a weight of
-- exp(-j / x) on the bar j steps back equals EMA's (1 - alpha)^j when
-- x = -1 / ln(1 - alpha), alpha = 2 / (N + 1). So x = 5.987 (N=12),
-- 12.994 (N=26) and 4.481 (N=9, the MACD signal).
-- RSI is Cutler's (simple 14-bar means of gains and losses), not Wilder's.
{{ config(materialized='table', engine='MergeTree()', order_by='(symbol, trading_date)', tags=['features']) }}

with bars as (
    select symbol, trading_date, high, low, close, toFloat64(volume) as volume
    from {{ source('market', 'ohlcv_daily') }} final
    where close > 0
),
s1 as (
    select
        *,
        row_number() over w as rn,
        lagInFrame(close, 1) over w as c1,
        lagInFrame(close, 5) over w as c5,
        lagInFrame(close, 20) over w as c20
    from bars
    window w as (partition by symbol order by trading_date rows between unbounded preceding and current row)
),
s2 as (
    select
        *,
        if(rn > 1, log(close / c1), null) as ret_1d,
        if(rn > 5, log(close / c5), null) as ret_5d,
        if(rn > 20, log(close / c20), null) as ret_20d,
        if(rn > 1, greatest(ifNull(high, close) - ifNull(low, close),
                            abs(ifNull(high, close) - c1), abs(ifNull(low, close) - c1)), null) as tr,
        if(rn > 1, greatest(close - c1, 0), null) as gain,
        if(rn > 1, greatest(c1 - close, 0), null) as loss
    from s1
),
s3 as (
    select
        *,
        avg(close) over (partition by symbol order by trading_date rows between 4 preceding and current row) as ma5,
        avg(close) over (partition by symbol order by trading_date rows between 19 preceding and current row) as ma20,
        avg(close) over (partition by symbol order by trading_date rows between 49 preceding and current row) as ma50,
        stddevPop(close) over (partition by symbol order by trading_date rows between 19 preceding and current row) as sd20,
        avg(volume) over (partition by symbol order by trading_date rows between 19 preceding and current row) as vma20,
        avg(gain) over (partition by symbol order by trading_date rows between 13 preceding and current row) as avg_gain14,
        avg(loss) over (partition by symbol order by trading_date rows between 13 preceding and current row) as avg_loss14,
        avg(tr) over (partition by symbol order by trading_date rows between 13 preceding and current row) as atr14,
        stddevSamp(ret_1d) over (partition by symbol order by trading_date rows between 19 preceding and current row) as vol20,
        exponentialTimeDecayedAvg(5.987)(close, rn) over (partition by symbol order by trading_date rows between unbounded preceding and current row) as ema12,
        exponentialTimeDecayedAvg(12.994)(close, rn) over (partition by symbol order by trading_date rows between unbounded preceding and current row) as ema26
    from s2
),
s4 as (
    select
        *,
        ema12 - ema26 as macd_raw,
        exponentialTimeDecayedAvg(4.481)(ema12 - ema26, rn) over (partition by symbol order by trading_date rows between unbounded preceding and current row) as macd_signal_raw
    from s3
),
vnindex as (
    select trading_date, ret_5d as vnindex_ret_5d from s2 where symbol = 'VNINDEX'
)
select
    s.symbol as symbol,
    s.trading_date as trading_date,
    s.close as close,
    s.ret_1d as ret_1d,
    s.ret_5d as ret_5d,
    s.ret_20d as ret_20d,
    if(s.rn >= 5, s.close / s.ma5 - 1, null) as close_to_ma5,
    if(s.rn >= 20, s.close / s.ma20 - 1, null) as close_to_ma20,
    if(s.rn >= 50, s.close / s.ma50 - 1, null) as close_to_ma50,
    -- MACD scaled by price so it compares across tickers.
    if(s.rn >= 26, s.macd_raw / s.close, null) as macd,
    if(s.rn >= 35, s.macd_signal_raw / s.close, null) as macd_signal,
    if(s.rn > 14, if(s.avg_loss14 = 0, 100., 100. - 100. / (1 + s.avg_gain14 / s.avg_loss14)), null) as rsi_14,
    if(s.rn >= 20 and s.sd20 > 0, (s.close - (s.ma20 - 2 * s.sd20)) / (4 * s.sd20), null) as bb_pos_20,
    if(s.rn > 14, s.atr14 / s.close, null) as atr_14_pct,
    if(s.rn > 20, s.vol20, null) as realized_vol_20d,
    if(s.rn >= 20 and s.vma20 > 0, s.volume / s.vma20, null) as vol_ratio_20d,
    s.ret_5d - v.vnindex_ret_5d as rel_ret_vnindex_5d
from s4 s
left join vnindex v on v.trading_date = s.trading_date
settings join_use_nulls = 1
