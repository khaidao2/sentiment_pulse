-- Sessions are weekdays, numbered without gaps, and each one's previous session
-- is the row before it - so t-1 skips weekends and holidays by construction.
with c as (
    select *, row_number() over (order by session_date) as rn,
           lagInFrame(session_date) over (order by session_date rows between unbounded preceding and current row) as prev_row
    from {{ ref('trading_calendar') }}
)
select session_date, session_idx, prev_session_date
from c
where toDayOfWeek(session_date) > 5
   or session_idx != rn
   or (rn > 1 and prev_session_date != prev_row)
   -- a confirmed session never follows a projected one
   or (is_confirmed = 1 and session_date > (select min(session_date) from {{ ref('trading_calendar') }} where is_confirmed = 0))
