-- Quiet-day rule: a session with no eligible news scores 0.0, never a carried
-- value (design 5.3: no indefinite forward fill).
select cutoff_kind, symbol, session_date
from {{ ref('features_daily') }}
where (stock_news_count_lag0 = 0 and (stock_pos_score_lag0 != 0 or stock_neg_score_lag0 != 0 or has_news != 0))
   or (sector_news_count_lag0 = 0 and (sector_pos_score_lag0 != 0 or sector_neg_score_lag0 != 0))
   or (market_news_count_lag0 = 0 and (market_pos_score_lag0 != 0 or market_neg_score_lag0 != 0))
