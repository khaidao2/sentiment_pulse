-- Generic ClickHouse data test verifying that every non-null timestamp string
-- parses cleanly with parseDateTimeBestEffortOrNull(). NULL values pass by design.

{% test timestamp_parses(model, column_name) %}
select
    {{ column_name }}
from {{ model }}
where {{ column_name }} is not null
  and parseDateTimeBestEffortOrNull({{ column_name }}) is null
{% endtest %}
