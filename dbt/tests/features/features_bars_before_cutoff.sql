-- Leakage: the pre-open model sees bars up to close(t-1) only; the end-of-day
-- model sees close(t0). A technical value from a later bar is a future price.
select cutoff_kind, symbol, session_date, bar_date
from {{ ref('features_daily') }}
where (cutoff_kind = 'preopen' and bar_date >= session_date)
   or (cutoff_kind = 'eod' and bar_date != session_date)
