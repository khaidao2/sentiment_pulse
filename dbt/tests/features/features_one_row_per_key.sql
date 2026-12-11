select cutoff_kind, symbol, session_date, count() as n
from {{ ref('features_daily') }}
group by cutoff_kind, symbol, session_date
having n > 1
