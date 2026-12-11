-- One row per listed equity with the sector its sector-scope news is keyed by.
--
-- The hand-curated alias seed wins (it knows e.g. industrial-park developers);
-- otherwise SSI's ICB code maps by prefix, mirroring news_nlp/aliases.py
-- icb_sector() in the same order, so sector news and sector features agree.
{{ config(materialized='table', engine='MergeTree()', order_by='symbol', tags=['features']) }}

with seeded as (
    select symbol, any(sector_code) as seed_sector
    from {{ ref('security_aliases') }}
    where alias_type = 'ticker' and sector_code != ''
    group by symbol
),
equities as (
    select symbol, any(icb_code) as icb
    from {{ source('market', 'ssi_securities') }} final
    where stock_type = 'Stock' and length(symbol) = 3 and cw_underlying = ''
    group by symbol
)
select
    e.symbol as symbol,
    if(s.seed_sector != '', s.seed_sector, multiIf(
        e.icb = '', 'SECTOR:OTHER',
        startsWith(e.icb, '1757'), 'SECTOR:STEEL',
        startsWith(e.icb, '0'), 'SECTOR:OIL_GAS',
        startsWith(e.icb, '13'), 'SECTOR:CHEMICALS',
        startsWith(e.icb, '1'), 'SECTOR:INDUSTRIAL',
        startsWith(e.icb, '23'), 'SECTOR:INDUSTRIAL',
        startsWith(e.icb, '2'), 'SECTOR:INDUSTRIAL',
        startsWith(e.icb, '5751'), 'SECTOR:AVIATION',
        startsWith(e.icb, '575'), 'SECTOR:TOURISM',
        startsWith(e.icb, '53'), 'SECTOR:RETAIL',
        startsWith(e.icb, '3'), 'SECTOR:CONSUMER',
        startsWith(e.icb, '5'), 'SECTOR:CONSUMER',
        startsWith(e.icb, '7'), 'SECTOR:UTILITIES',
        startsWith(e.icb, '83'), 'SECTOR:BANKING',
        startsWith(e.icb, '85'), 'SECTOR:INSURANCE',
        startsWith(e.icb, '86'), 'SECTOR:REAL_ESTATE',
        startsWith(e.icb, '87'), 'SECTOR:SECURITIES',
        startsWith(e.icb, '9'), 'SECTOR:TECHNOLOGY',
        'SECTOR:OTHER')) as sector_code
from equities e
left join seeded s on s.symbol = e.symbol
