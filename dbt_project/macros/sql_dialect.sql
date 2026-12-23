{% macro kst_month_start(ts_col) -%}
  {%- if target.type == 'bigquery' -%}
    DATE_TRUNC(DATE({{ ts_col }}, 'Asia/Seoul'), MONTH)
  {%- else -%}
    CAST(DATE_TRUNC('month', (CAST({{ ts_col }} AS TIMESTAMPTZ) AT TIME ZONE 'UTC') + INTERVAL 9 HOUR) AS DATE)
  {%- endif -%}
{%- endmacro %}

{% macro month_start(date_col) -%}
  {%- if target.type == 'bigquery' -%}
    DATE_TRUNC({{ date_col }}, MONTH)
  {%- else -%}
    CAST(DATE_TRUNC('month', CAST({{ date_col }} AS DATE)) AS DATE)
  {%- endif -%}
{%- endmacro %}

{% macro round_vat_supply(amount_expr) -%}
  {%- if target.type == 'bigquery' -%}
    CAST(ROUND(CAST({{ amount_expr }} AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)
  {%- else -%}
    CAST(ROUND(CAST({{ amount_expr }} AS DECIMAL(18, 4)) / DECIMAL '1.1', 0) AS BIGINT)
  {%- endif -%}
{%- endmacro %}

{% macro int64_type() -%}
  {%- if target.type == 'bigquery' -%}
    INT64
  {%- else -%}
    BIGINT
  {%- endif -%}
{%- endmacro %}

{% macro generate_schema_name(custom_schema_name, node) -%}
  {%- if custom_schema_name is none -%}
    {{ target.schema }}
  {%- else -%}
    {{ custom_schema_name | trim }}
  {%- endif -%}
{%- endmacro %}
