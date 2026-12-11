-- Decay is hard-zero past 3 half-lives: a 24h-decay weight never comes from a
-- story older than 72h at the cutoff, a 120h one never from one older than 360h.
-- Checked per story, against the same rules news_features_sparse applies.
with cal as (
    select kind, session_idx,
           toDateTime64(if(kind = 'preopen', cutoff_preopen_at, cutoff_eod_at), 3, 'Asia/Ho_Chi_Minh') as cutoff_at
    from {{ ref('trading_calendar') }}
    array join ['preopen', 'eod'] as kind
)
select s.kind, s.t0_idx, s.scope, s.entity
from {{ ref('news_features_sparse') }} as s
inner join cal as c on c.kind = s.kind and c.session_idx = s.t0_idx
where s.last_avail > c.cutoff_at
   or (s.w120 > 0 and s.n0 + s.n1 + s.n2 + s.n3 = 0 and s.n20 = 0
       and s.last_avail < c.cutoff_at - toIntervalHour(360))
