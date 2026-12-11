-- Leakage: no feature row may use news that became available after its cutoff.
-- last_news_avail_at is the latest avail_at any lag, decay or attention window
-- on the row consumed (stock-getting-it design 6.1, "No Future Articles").
select cutoff_kind, symbol, session_date, cutoff_at, last_news_avail_at
from {{ ref('features_daily') }}
where last_news_avail_at > cutoff_at
