-- GOLD / product candidates: silver products worth an AI call.
--
-- Only rules that need no judgement live here, so the model is never paid to
-- reject a product a WHERE clause can. product_scout/ scores what is left.
--   * priced, and cheap enough to test: first order (price x MOQ) <= 500 USD
--   * light when the weight is known: <= 500 g (unknown is estimated later)
--   * seen in the last 7 days and not marked out of stock
{{ config(materialized="table", engine="MergeTree", order_by="product_id") }}

select
    p.*,
    p.price_max_usd * coalesce(p.moq, 1) as first_order_usd,
    -- How crowded the search is among the suppliers we can see. A floor, not a
    -- market size: one listing page per query is crawled.
    s.supplier_count as query_supplier_count
from {{ ref("silver_products") }} as p
inner join (
    select query as supplier_query, uniqExact(supplier) as supplier_count
    from {{ ref("silver_products") }}
    group by query
) as s on s.supplier_query = p.query
where p.price_max_usd between 0.2 and 40
  and p.price_max_usd * coalesce(p.moq, 1) <= 500
  and coalesce(p.weight_g, 0) <= 500
  and coalesce(p.available, true)
  and p.last_seen_at >= now() - interval 7 day
