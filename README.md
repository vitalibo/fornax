# Fornax

Serverless REST API for exporting Snowflake data. Describe a report as a YAML file with a SQL query, and Fornax deploys
it as API endpoints on AWS (API Gateway + Lambda):

- **`/sync`**: small results returned as JSON or CSV;
- **`/async`**: large exports unloaded by Snowflake to S3 (CSV, JSON, Parquet), downloaded via presigned URLs.

> **Early development.** The tenant comes from the unauthenticated `X-Tenant-Id` header until Cognito is added.

See [docs/design.md](docs/design.md) for the full specification.

## Report

`reports/sales/summary.yaml` becomes `/v1/reports/sales/summary`:

```yaml
description: Aggregated sales for a period
parameters:
  type: object
  required: [ start_date ]
  properties:
    start_date: { type: string, format: date }
snowflake:
  warehouse: EXPORT_WH
  query: |
    SELECT order_id, amount
    FROM dwh.sales
    WHERE tenant_id = {{ bind_context('tenant_id') }}
      AND sale_date >= {{ bind('start_date') }}
```

Values reach the query only as typed bindings via `bind()`, `bind_list()` and `bind_context()`. More in
[examples/reports](examples/reports).

## API

```shell
# sync
curl -X POST "$URL/reports/sales/summary/sync" -H 'X-Tenant-Id: acme' -d '{"start_date": "2026-01-01"}'

# async: start, then poll until COMPLETED and download the links
curl -X POST "$URL/reports/sales/summary/async?format=parquet" -H 'X-Tenant-Id: acme' -d '{"start_date": "2026-01-01"}'
curl "$URL/reports/sales/summary/async/<runId>" -H 'X-Tenant-Id: acme'
```

## Deploy

```python
from fornax.cdk import FornaxApi, SnowflakeConfig

FornaxApi(
    stack, 'Api',
    reports_dir='./reports',
    snowflake=SnowflakeConfig(account='myorg-myaccount', user='FORNAX_SVC', private_key_secret=secret),
)
```

A ready-to-deploy example is in [examples/](examples). Set up Snowflake with
[setup.sql](examples/snowflake/setup.sql), fill in [cdk.json](examples/cdk.json), and run `cdk deploy`.
