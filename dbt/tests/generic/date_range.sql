-- Generic ClickHouse data tests for guarding date ranges against crawl time
-- and an absolute floor. NULL values pass every test by design.

{% test date_not_after_crawl(model, column_name, crawled_at_column='crawled_at', max_future_days=1) %}
select
    {{ column_name }},
    {{ crawled_at_column }}
from {{ model }}
where {{ column_name }} is not null
  and {{ column_name }} > toDate(parseDateTimeBestEffort({{ crawled_at_column }})) + {{ max_future_days }}
{% endtest %}


{% test date_not_older_than_crawl(model, column_name, max_age_days=365, crawled_at_column='crawled_at', source=none) %}
select
    {{ column_name }},
    {{ crawled_at_column }}
from {{ model }}
where {{ column_name }} is not null
{%- if source is not none %}
  and source = '{{ source }}'
{%- endif %}
  and {{ column_name }} < toDate(parseDateTimeBestEffort({{ crawled_at_column }})) - {{ max_age_days }}
{% endtest %}


{% test date_not_before(model, column_name, min_date) %}
select
    {{ column_name }}
from {{ model }}
where {{ column_name }} is not null
  and {{ column_name }} < toDate('{{ min_date }}')
{% endtest %}
