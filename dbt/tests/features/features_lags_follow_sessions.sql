-- Lag k of session t0 is lag 0 of the session k trading sessions earlier, by
-- session_idx: Monday's t-1 is Friday, the first session after Tet is the last
-- one before it. Checked over the most recent 60 sessions.
with f as (
    select cutoff_kind, symbol, session_idx,
           stock_news_count_lag0, stock_news_count_lag1, stock_news_count_lag3,
           stock_pos_score_lag0, stock_pos_score_lag1
    from {{ ref('features_daily') }}
    where session_idx > (select max(session_idx) - 60 from {{ ref('trading_calendar') }})
)
select a.cutoff_kind, a.symbol, a.session_idx
from f as a
inner join f as b on b.cutoff_kind = a.cutoff_kind and b.symbol = a.symbol and b.session_idx = a.session_idx - 1
inner join f as d on d.cutoff_kind = a.cutoff_kind and d.symbol = a.symbol and d.session_idx = a.session_idx - 3
where a.stock_news_count_lag1 != b.stock_news_count_lag0
   or abs(a.stock_pos_score_lag1 - b.stock_pos_score_lag0) > 1e-9
   or a.stock_news_count_lag3 != d.stock_news_count_lag0
