-- Generic ClickHouse data tests for guarding salary currency and upper bounds.
-- NULL salary values pass the upper-bound test by design (NEGOTIABLE / FROM postings).

{% test currency_equals(model, column_name, expected='USD') %}
select
    {{ column_name }}
from {{ model }}
where {{ column_name }} is null
   or {{ column_name }} != '{{ expected }}'
{% endtest %}


{% test salary_not_above(model, column_name, max_usd=20000) %}
select
    {{ column_name }}
from {{ model }}
where {{ column_name }} is not null
  and {{ column_name }} > {{ max_usd }}
{% endtest %}
