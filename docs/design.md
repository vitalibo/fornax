# Fornax API — Specification

> Serverless data export from Snowflake via REST API in synchronous (JSON/CSV) and asynchronous (S3) modes.

## Contents

1. [Overview](#1-overview)
2. [Architecture and Data Model](#2-architecture-and-data-model)
3. [Reports, Parameters, and SQL Templates](#3-reports-parameters-and-sql-templates)
4. [Execution Flow](#4-execution-flow)
5. [Async Run Statuses and Results](#5-async-run-statuses-and-results)
6. [API](#6-api)
7. [Errors](#7-errors)
8. [Limits and Lifetimes](#8-limits-and-lifetimes)
9. [Infrastructure](#9-infrastructure)

---

## 1. Overview

Fornax exposes a single REST API on top of declarative YAML report definitions, in two modes:

- **Synchronous (`/sync`)** — a direct `SELECT` for fast, small queries (up to 27 s and ~6 MB); data is returned in the response body (`JSON` or `CSV`).
- **Asynchronous (`/async`)** — export of large datasets via `COPY INTO` directly from Snowflake to S3 (`CSV`, `JSON`, `PARQUET`). Submission returns a `runId`; the client fetches the status and presigned URLs to the files on demand.

Key principles:

- **GitOps.** Reports (JSON Schema + Jinja2 SQL) are stored in Git, validated on `cdk synth`, packaged into the Lambda, and updated by redeploying.
- **Multi-tenancy.** Every request runs in the context of the `tenant_id` from the Cognito JWT; report visibility, Snowflake context, DynamoDB, and S3 are isolated per tenant.
- **Direct export to S3.** In `/async`, Snowflake writes the files itself; the Lambda only submits the statement, tracks state, and signs presigned URLs.
- **Lazy status refresh.** The status of an async run is fetched from Snowflake and updated in DynamoDB only on client `GET`/`DELETE` requests.
- **Safe parameterization.** Jinja2 controls only the SQL structure; in `query`, all parameter values and `tenant_id` are passed via Snowflake SQL API `bindings`. In context fields (`warehouse`, `role`, `database`, `schema`, `session`), `tenant_id` is interpolated directly — it is already validated against `^[a-zA-Z0-9_-]{1,64}$`.

## 2. Architecture and Data Model

```text
                  request / response                SELECT / COPY INTO    export (async)
  +----------+       +-------------+       +----------+       +-------------+       +-------------+
  |  Client  |<----->| API Gateway |<----->|  Lambda  |<----->|  Snowflake  |------>|     S3      |
  |  (JWT)   |       | SpecRestApi |       |(+reports)|       |  SQL API    |       |    files    |
  +----------+       +-------------+       +----+-----+       +-------------+       +------+------+
       ^                                        |                                          |
       |                            +-----------+-----------+                              |
       |                            |                       |                              |
       |                            v                       v                              |
       |                      +----------+          +---------------+                      |
       |                      | DynamoDB |          |Secrets Manager|                      |
       |                      | (async)  |          | (SF key-pair) |                      |
       |                      +----------+          +---------------+                      |
       |                                                                                   |
       +-------------------- file download via presigned URL (async) ----------------------+
```

| Component                       | Role                                                                                                                                                                                                                     |
|---------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **API Gateway** (`SpecRestApi`) | Regional REST API with an OpenAPI 3.0 definition generated from the reports on `cdk synth` (explicit routes per report and mode), Cognito JWT, throttling, Gateway Responses.                                            |
| **Lambda** (Python 3.14, arm64) | AWS Lambda Powertools (`APIGatewayRestResolver`). Loads YAML reports on cold start, checks `tenant_id` and access, validates parameters, renders SQL, works with the Snowflake SQL API, DynamoDB, and S3 presigned URLs. |
| **Snowflake SQL API**           | Executes synchronous `SELECT` and asynchronous `COPY INTO`. Authentication — Key-Pair JWT.                                                                                                                               |
| **Secrets Manager**             | Private key (key-pair) for Lambda authentication to Snowflake.                                                                                                                                                           |
| **DynamoDB**                    | State of async runs (isolated per tenant).                                                                                                                                                                               |
| **S3**                          | Export files under `{tenant_id}/{reportPath}/{runId}/`. Written by Snowflake via a Storage Integration; read by clients only via presigned URLs.                                                                         |
| **Cognito**                     | Authentication of API clients (JWT with `tenant_claim`).                                                                                                                                                                 |

### Run State (DynamoDB)

DynamoDB is required for `/async` for two reasons: the export path `.../{runId}/` is built before submission, while Snowflake returns the `statement handle` only afterwards (the table stores the `runId` → handle mapping bound to the tenant); and Snowflake keeps the `COPY INTO` file list for only ~24 h, while `COMPLETED` runs remain available for 7 days.

`Runs` table (on-demand):

| Attribute   | Type         | Purpose                                                                  |
|-------------|--------------|--------------------------------------------------------------------------|
| `pk`        | String (PK)  | `{tenant_id}:{report_path}` (e.g. `acme:sales/summary`)                  |
| `runId`     | String (SK)  | UUID v7 of the run (chronological ordering within a tenant and report)   |
| `expiresAt` | Number (TTL) | Auto-deletion after 7 days                                               |
| `version`   | Number       | Optimistic locking ([section 5](#concurrent-updates-optimistic-locking)) |

Other item attributes: `status`, `statementHandle`, `files` (list of `{name, size, rows}` maps, `name` is the S3 object key), `createdAt`, `updatedAt`, `finishedAt` (ISO 8601 UTC strings), `errors` (JSON string). Optional attributes are only ever added, never cleared. Reads are strongly consistent; since TTL deletion lags, the Lambda also treats items with `expiresAt` in the past as missing.

### Package Structure

Python package `fornax-api` (module `fornax`) with a CDK module and a built-in Lambda handler:

```text
fornax/
├── models.py          # Report, SnowflakeSpec, TenantContext, Run, RunStatus, ErrorResponse
├── reports.py         # ReportRegistry: scanning, validating, and loading YAML reports
├── renderer.py        # QueryRenderer: Jinja2 + bind() / bind_list() / bind_context() -> (sql, bindings)
├── validator.py       # JsonSchemaValidator -> structured validation errors
├── snowflake.py       # SnowflakeClient (Key-Pair JWT + SQL API: sync, async, status, cancel)
├── exports.py         # ExportTarget: S3 prefix of a run and the COPY INTO <location> statement
├── runs.py            # RunRepository (Protocol), DynamoDBRunRepository
├── service.py         # ExportService (business logic for /sync and /async)
├── handler.py         # Powertools APIGatewayRestResolver + default lambda_handler
└── cdk/
    ├── openapi.py     # OpenAPI 3.0 spec generator from ReportRegistry
    ├── snowflake.py   # SnowflakeConfig
    └── api.py         # FornaxApi Construct
```

## 3. Reports, Parameters, and SQL Templates

Each report is a YAML file in `reports_dir`. The **`reportPath`** identifier is derived from the relative path without `.yaml` (`reports/sales/summary.yaml` → `sales/summary`). The segments `sync` and `async` are forbidden in paths (checked on `cdk synth` together with YAML, JSON Schema, Jinja2 syntax, and `audience`).

Example (`reports/sales/summary.yaml`):

```yaml
description: Aggregated sales for a period
modes:
  - sync
  - async
audience:
  - acme
  - globex
parameters:
  type: object
  required:
    - start_date
    - end_date
  additionalProperties: false
  properties:
    start_date:
      type: string
      format: date
      description: Start of the period, inclusive
    end_date:
      type: string
      format: date
      description: End of the period, exclusive
    region:
      type: string
      enum: [ US, EU, APAC ]
      description: Optional region filter
snowflake:
  warehouse: EXPORT_LARGE_WH
  timeout: 1800
  session:
    TIMEZONE: UTC
  query: |
    SELECT
      order_id,
      amount,
      sale_date
    FROM dwh.sales
    WHERE tenant_id = {{ bind_context('tenant_id') }}
      AND sale_date >= {{ bind('start_date') }}
      AND sale_date < {{ bind('end_date') }}
    {% if region is defined %}
      AND region = {{ bind('region') }}
    {% endif %}
```

### YAML Definition Fields

| Field         | Required | Default         | Purpose                                                                                                                                                  |
|---------------|----------|-----------------|----------------------------------------------------------------------------------------------------------------------------------------------------------|
| `description` | no       | `""`            | Report description                                                                                                                                       |
| `modes`       | no       | `[sync, async]` | Allowed modes; disabled ones are not generated in `SpecRestApi`                                                                                          |
| `audience`    | no       | all tenants     | Non-empty list of allowed `tenant_id`s. Internal field (not exposed via the API); for other tenants the report is hidden from the list and returns `404` |
| `parameters`  | no       | empty object    | JSON Schema (Draft 2020-12) for request body validation                                                                                                  |
| `snowflake`   | yes      | —               | Internal Snowflake execution section (never returned by the API)                                                                                         |

### The `snowflake` Section

Overrides the global `SnowflakeConfig`. The `warehouse`, `role`, `database`, `schema` fields and string values in `session` support `{{ tenant_id }}` interpolation (e.g. `schema: "TENANT_{{ tenant_id | upper }}"`). The SQL API treats these context values as case-sensitive, while unquoted Snowflake identifiers are stored upper-case, hence `| upper`:

| Field                                        | Required | Default                                      | Purpose                                                                                                                             |
|----------------------------------------------|----------|----------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------|
| `query`                                      | yes      | —                                            | Jinja2 SQL template                                                                                                                 |
| `warehouse` / `role` / `database` / `schema` | no       | from `SnowflakeConfig`                       | Execution context (dedicated WH, RLS/access isolation, etc.)                                                                        |
| `timeout`                                    | no       | `27` (`/sync`), `3600` (`/async`)            | Statement timeout in seconds (`/sync` uses `min(timeout, 27)`)                                                                      |
| `session`                                    | no       | `QUERY_TAG: fornax:<tenant_id>:<reportPath>` | Snowflake SQL API session parameters (`TIMEZONE`, `DATE_OUTPUT_FORMAT`, etc.); `QUERY_TAG` is added automatically unless overridden |

### SQL Safety (Jinja2 + `bindings`)

- Jinja2 is used only for structural logic (`{% if ... %}`, `{% for ... %}`).
- Parameter values from the request body are inserted via `{{ bind('name') }}` or `{{ bind_list('name') }}` (for `IN (...)`), and trusted context from the JWT via `{{ bind_context('tenant_id') }}` (isolated from `body`; the client cannot spoof it).
- Each call emits `?` into the SQL and adds a typed value to the Snowflake SQL API `bindings` (`"1"`, `"2"`, …) — no conflicts with type casts (`::date`) and no risk of SQL injection.
- Any other `{{ ... }}` output in `query` (e.g. `{{ region }}` or a literal) is rejected at render time, so values cannot bypass `bindings`. Templates run in a Jinja2 sandbox with strict undefined variables.
- Bindings are numbered when a placeholder is written to the SQL, not when `bind()` is called, so the order of `bindings` always matches the order of `?` (including `{% set %}` and loops).
- Types: strings → `TEXT`, integers → `FIXED`, floats → `REAL`, booleans → `BOOLEAN`, `null` → `TEXT` with a `null` value; arrays only via `bind_list()` (non-empty), objects are not supported.
- The data isolation approach in Snowflake (filter by `tenant_id`, separate schemas/roles, or RLS) is chosen by the report author.

### Formats and Compression

Data parameters are passed in the JSON request body (if there are no required parameters, `{}` or an empty body is allowed), and output parameters in case-insensitive query parameters (unknown parameters → `400`):

- **`/sync`**: only `format` — `JSON` (default) or `CSV`.
- **`/async`**: `format` and `compression` (`CSV` and `PARQUET` are exported with `HEADER = TRUE`):

| Format (`/async`) | Allowed `compression`  | Default  |
|-------------------|------------------------|----------|
| `CSV` (default)   | `GZIP`, `ZSTD`, `NONE` | `GZIP`   |
| `JSON`            | same as CSV            | `GZIP`   |
| `PARQUET`         | `SNAPPY`, `NONE`       | `SNAPPY` |

The list is a deliberate subset of what Snowflake can unload: only codecs that common readers (pandas, polars, DuckDB, Spark, pyarrow) handle out of the box. `AUTO` is omitted (it is GZIP for CSV/JSON and SNAPPY for Parquet), as are `BZ2`/`BROTLI`/`DEFLATE`/`RAW_DEFLATE` (rarely used for data exchange) and `LZO` (limited reader support). Snowflake does not unload Parquet with ZSTD or GZIP.

Format specifics:

- **Column names** are not normalized and match what Snowflake returns (unquoted identifiers are uppercase, e.g. `ORDER_ID`).
- **Value types in `/sync`:** `NUMBER` with scale 0 → integer, other numbers → float (`NaN`/`inf` as strings); `BOOLEAN` → boolean; `DATE`/`TIME`/`TIMESTAMP_*` → ISO 8601 strings with microsecond precision (`TIMESTAMP_NTZ` without an offset, `TIMESTAMP_LTZ` in UTC, `TIMESTAMP_TZ` with its own offset); `VARIANT`/`OBJECT`/`ARRAY` → JSON values; everything else → string. CSV uses the same values: `null` → empty, booleans → `true`/`false`, semi-structured values as compact JSON.
- **`JSON` in `/async`:** Snowflake can unload `JSON` via `COPY INTO` only from a `VARIANT` column, so Fornax wraps the query in `SELECT OBJECT_CONSTRUCT_KEEP_NULL(*) FROM (<rendered_sql>)` (keeps `NULL` fields, as in `/sync`). The file format is NDJSON (one JSON object per line).
- **`PARQUET`:** Snowflake does not unload `TIMESTAMP_TZ` / `TIMESTAMP_LTZ` columns to Parquet (the run ends up `FAILED`). The report must cast them to `TIMESTAMP_NTZ` or a string.

## 4. Execution Flow

**Common checks for all endpoints:** API Gateway validates the route (unknown report or disabled mode → `404` without invoking the Lambda) and the Cognito JWT (`401`), and forwards `X-Request-Id`. The Lambda validates `tenant_id` (`403`) and checks the tenant's access to the report via `audience` (`404`).

### Synchronous Request (`POST /v1/reports/{reportPath}/sync`)

1. Validate `format` and the JSON body against the report schema (`400`).
2. Render `snowflake.query` (`bindings` + `{{ tenant_id }}` in `snowflake` fields).
3. Call `POST /api/v2/statements` (`timeout = min(snowflake.timeout, 27)`, `client_result_chunk_size=16`).
4. Handle limits and errors:
    - **Timeout:** exceeding `timeout` → Snowflake cancels the statement and returns `408` → the Lambda returns `504`. If API Gateway cuts the request at 29 s (e.g. on a cold start), the `INTEGRATION_TIMEOUT` Gateway Response returns the same `504`.
    - **Response size:** the Lambda sums `uncompressedSize` across all partitions (`resultSetMetaData.partitionInfo`). If the sum is > ~6 MB → immediate `413` without fetching partitions. If the final Lambda response exceeds the 6 MB limit after serialization → also `413`.
    - **SQL error (`422` from Snowflake):** `400 Bad Request` with `errors.runtime` (via the same mapper as for `FAILED` in `/async`, see [section 7](#run-execution-errors-failed-draft)).
5. Success — `200 OK`: `application/json` (`{"data": [...]}`) or `text/csv` (with a header row).

### Async Submission (`POST /v1/reports/{reportPath}/async`)

1. Validate `format`, `compression`, and the JSON body (`400`).
2. Generate a `runId` (UUID v7) — used in the S3 prefix and as the Snowflake `requestId`.
3. Render `snowflake.query` (wrapped in `OBJECT_CONSTRUCT_KEEP_NULL(*)` for `format=JSON`).
4. Submit `COPY INTO <s3_prefix>/{tenant_id}/{reportPath}/{runId}/ FROM (...) DETAILED_OUTPUT = TRUE` to Snowflake (`async=true`, `requestId=runId`, `timeout=3600` or `snowflake.timeout`). The statement looks like this (a trailing `;` of the report query is dropped; the report's `bindings`, context and `QUERY_TAG` are kept):

    ```sql
    COPY INTO 's3://<exports-bucket>/acme/sales/summary/019ac2f4-.../'
    FROM (
    SELECT ... WHERE tenant_id = ?
    )
    STORAGE_INTEGRATION = FORNAX_S3_INT
    FILE_FORMAT = (TYPE = CSV FIELD_OPTIONALLY_ENCLOSED_BY = '"' NULL_IF = () EMPTY_FIELD_AS_NULL = FALSE COMPRESSION = GZIP)
    HEADER = TRUE
    DETAILED_OUTPUT = TRUE
    ```

    CSV writes `NULL` as an empty field and an empty string as `""`; `JSON` has no `HEADER`; `FILE_FORMAT` and the other copy options are always literals (Snowflake does not accept bindings there). Bindings inside the `FROM (...)` query are not excluded by the Snowflake docs but not explicitly documented either — to be verified on a real account.
5. Write the run to DynamoDB (`version=1`, `status=SUBMITTED`, `statementHandle`, `expiresAt` +7 days) — only after Snowflake has accepted the statement.
6. Respond `202 Accepted` with the header `Location: /v1/reports/{reportPath}/async/{runId}`.

Submission failures:

- **`422` from Snowflake (`QueryFailureStatus`)** — the run is written to DynamoDB directly in `FAILED` status (`finishedAt`, `errors`); the client receives `202 Accepted` (+ `Location`) with a `FAILED` body.
- **Other `4xx` (`400`/`401`/`403`/`429`)** — no statement is created, nothing is written to DynamoDB, details go to the logs, the client gets `502 Bad Gateway`.
- **`5xx` or network error** — retry with the same `requestId` and `retry=true` (Snowflake deduplicates execution; a retry may get `200` for a statement that already finished, which is accepted like `202`). If retries are exhausted → `502`, nothing written to DynamoDB.
- **Exports not configured** (`FORNAX_EXPORTS_BUCKET` / `FORNAX_SNOWFLAKE_STORAGE_INTEGRATION` missing) — `500` before anything is submitted.
- **DynamoDB write failure after submission** — best-effort cancellation of the statement by handle, the client gets `502`.
- **Ambiguous outcome** (the Lambda did not receive a handle or crashed before writing to DynamoDB) — the run is not tracked; any files in S3 are removed by the lifecycle rule ([section 8](#8-limits-and-lifetimes)).

### Async Status (`GET /v1/reports/{reportPath}/async/{runId}`)

1. Read the run from DynamoDB (`404` if missing, owned by another tenant, or expired by TTL).
2. If the status is non-terminal — query Snowflake (`GET /api/v2/statements/{handle}`):
    - If Snowflake no longer returns the statement (persisted results are purged ~24 h after it finishes) → conditional transition to `EXPIRED` (`finishedAt`).
    - Otherwise, if the status changed — conditional write to DynamoDB (`COMPLETED` stores the file list, `FAILED` stores `errors`, all terminal statuses store `finishedAt`).
    - On a write conflict, the re-read state is returned.
3. For `COMPLETED`, fresh presigned URLs are signed into `links`; for non-terminal statuses, `Retry-After: 10` is added.

Snowflake status mapping: `202` → `RUNNING`; `200` → `COMPLETED` (the result set, all partitions, is the `COPY INTO` output); `422` → `FAILED` (same classification as `/sync`), except code `000709` ("Statement … not found") → `EXPIRED`; `404` on the handle → `EXPIRED` (not documented for purged handles, assumed); other errors → `502` without changing the run. The `COPY INTO` output is expected to have the columns `FILE_NAME`, `FILE_SIZE`, `ROW_COUNT` (case-insensitive; the exact names are not documented — to be verified on a real account): rows without a file name are skipped, and other columns fail the request with `502` and the actual column names in the logs. `FILE_NAME` may be relative to the run prefix or a full `s3://` URI; it is stored as the object key.

### Async Cancellation (`DELETE /v1/reports/{reportPath}/async/{runId}`)

1. Read the run from DynamoDB (`404` if missing; `409 Conflict` if already terminal).
2. Call `POST /api/v2/statements/{handle}/cancel` + re-read the status from Snowflake. If the statement finished before cancellation, the actual status (`COMPLETED` or `FAILED`) is stored; if Snowflake no longer returns it — `EXPIRED`; in both cases `409 Conflict` is returned. Otherwise — `CANCELLED` (`finishedAt`).
3. The write is conditional: on conflict the run is re-read — `409` for a terminal run, otherwise retry with the new `version` (up to 3 attempts). The item stays in DynamoDB until TTL.

Details of step 2: the follow-up status read uses the same mapping as `GET`. A statement that is still running right after the cancel request, or that reports `000604` (cancelled), becomes `CANCELLED`. A `422` from the cancel endpoint itself (behavior for finished statements is not documented) is logged and the status read decides; `000709` from it means `EXPIRED`. Snowflake being unavailable → `502`, and the run is left unchanged. The cancel request is repeated on every optimistic-locking retry (cancelling twice is harmless).

## 5. Async Run Statuses and Results

```text
  (submit) ──> SUBMITTED ──> RUNNING ──> COMPLETED
     │             │            │
     └─────────────┼────────────┼──────> FAILED      (422 on submit or execution error)
                   │            │
                   ├────────────┼──────> CANCELLED   (DELETE by the client)
                   │            │
                   └────────────┴──────> EXPIRED     (statement already purged in Snowflake)
```

Because of lazy polling, intermediate statuses may be skipped (e.g. `SUBMITTED` → `COMPLETED`). Terminal statuses never change.

| Status      | Term. | Description and transition trigger                                                                           |
|-------------|-------|--------------------------------------------------------------------------------------------------------------|
| `SUBMITTED` | no    | Created on `POST` after the statement handle is received                                                     |
| `RUNNING`   | no    | Updated on `GET` from the Snowflake status                                                                   |
| `COMPLETED` | yes   | Files in S3, metadata in DynamoDB (`GET`, or `DELETE` if it finished first)                                  |
| `FAILED`    | yes   | Error or timeout, details in `errors` (`POST` on `422`, `GET`, or `DELETE` if it failed before cancellation) |
| `CANCELLED` | yes   | Cancelled by the client via `DELETE`                                                                         |
| `EXPIRED`   | yes   | On `GET` or `DELETE` if Snowflake no longer returns the statement (persisted results ~24 h after completion) |

### Concurrent Updates (Optimistic Locking)

- `POST` creates the item with `version = 1` under the condition `attribute_not_exists(runId)`.
- All updates are `UpdateItem` with the condition `version = :read_version AND NOT #status IN (COMPLETED, FAILED, CANCELLED, EXPIRED)`, incrementing `version` and updating `updatedAt`.
- `GET` writes to DynamoDB only when the status changes (`updatedAt` is the time of the last change, not of the last poll).
- On `ConditionalCheckFailedException` the item is re-read: `GET` returns the current state; `DELETE` returns `409` if the status has become terminal, or retries with the new `version` (up to 3 times).

### Result Files and Presigned URLs

- The file list is taken from the `COPY INTO ... DETAILED_OUTPUT = TRUE` result (`FILE_NAME` column). Snowflake splits large exports into multiple files (`data_0_0_0.csv.gz`, …); with 0 rows the run becomes `COMPLETED` with `links: []`.
- Presigned URLs are signed by the Lambda execution role on every `GET` with an expiry of up to 1 day (effectively bounded by the lifetime of the Lambda's temporary credentials). If needed, the client calls `GET` again to get fresh URLs.

## 6. API

Base URL: `https://{api-id}.execute-api.{region}.amazonaws.com`. The API Gateway stage is always `v1` (routes in OpenAPI are `/reports/...`), so the relative `Location: /v1/reports/...` works both on `execute-api` and on a custom domain with base path `v1`. Environments (`dev`, `prod`) are separate stacks.

General rules:

- Request bodies are `application/json`; responses are `application/json` (except `POST .../sync?format=csv` → `text/csv`).
- **Authentication:** `Authorization: Bearer <jwt>` (Cognito).
- **Tenancy:** `tenant_id` comes from the `tenant_claim` claim (default `custom:tenant_id`), format `^[a-zA-Z0-9_-]{1,64}$`; missing or invalid → `403`.
- **Tracing:** the incoming `X-Request-Id` (or a generated UUID) is returned in the `X-Request-Id` header and in the `requestId` field of errors. For errors returned by API Gateway without invoking the Lambda (Gateway Responses), `requestId` is taken from `$context.requestId`.

| Method   | Path                                     | Purpose                                             | Success |
|----------|------------------------------------------|-----------------------------------------------------|---------|
| `GET`    | `/v1/reports`                            | List of reports available to the tenant (paginated) | `200`   |
| `GET`    | `/v1/reports/{reportPath}`               | Report description and parameters JSON Schema       | `200`   |
| `POST`   | `/v1/reports/{reportPath}/sync`          | Synchronous execution (`JSON` or `CSV`)             | `200`   |
| `POST`   | `/v1/reports/{reportPath}/async`         | Start an async export                               | `202`   |
| `GET`    | `/v1/reports/{reportPath}/async/{runId}` | Run status and presigned URLs                       | `200`   |
| `DELETE` | `/v1/reports/{reportPath}/async/{runId}` | Cancel a run                                        | `200`   |

### `GET /v1/reports`

Query: `limit` (integer, default `50`, max `100`), `nextToken` (cursor). `nextToken` is absent on the last page. Errors: `400`, `401`, `403`.

```json
{
  "reports": [
    {
      "path": "sales/summary",
      "description": "Aggregated sales for a period",
      "modes": [
        "sync",
        "async"
      ]
    }
  ],
  "nextToken": "eyJsYXN0UGF0aCI6InNhbGVzL3N1bW1hcnkifQ=="
}
```

### `GET /v1/reports/{reportPath}`

Public report description (`snowflake` and `audience` are not returned). Errors: `401`, `403`, `404`.

```json
{
  "path": "sales/summary",
  "description": "Aggregated sales for a period",
  "modes": [
    "sync",
    "async"
  ],
  "parameters": {
    "type": "object",
    "required": [
      "start_date",
      "end_date"
    ],
    "additionalProperties": false,
    "properties": {
      "start_date": {
        "type": "string",
        "format": "date",
        "description": "Start of the period, inclusive"
      },
      "end_date": {
        "type": "string",
        "format": "date",
        "description": "End of the period, exclusive"
      },
      "region": {
        "type": "string",
        "enum": [
          "US",
          "EU",
          "APAC"
        ],
        "description": "Optional region filter"
      }
    }
  }
}
```

### `POST /v1/reports/{reportPath}/sync`

Query: `format` (`json` default | `csv`). Body: JSON parameters per the report schema. Errors: `400` (validation, or `422` from Snowflake → `errors.runtime`), `401`, `403`, `404`, `413`, `502`, `504`.

```http
POST /v1/reports/sales/summary/sync?format=json
Content-Type: application/json
```

```json
{
  "start_date": "2026-01-01",
  "end_date": "2026-01-02"
}
```

`200 OK` (`application/json`):

```json
{
  "data": [
    {
      "ORDER_ID": 1001,
      "AMOUNT": 49.9,
      "SALE_DATE": "2026-01-01"
    }
  ]
}
```

`200 OK` (`format=csv`, `text/csv`):

```csv
ORDER_ID,AMOUNT,SALE_DATE
1001,49.9,2026-01-01
```

### `POST /v1/reports/{reportPath}/async`

Query: `format` (`csv` default | `json` | `parquet`), `compression` ([section 3](#formats-and-compression)). Body: JSON report parameters. Errors: `400`, `401`, `403`, `404`, `502`.

`202 Accepted` with the header `Location: /v1/reports/{reportPath}/async/{runId}` (on a `422` from Snowflake at submission, the body is already in `FAILED` form with `finishedAt` and `errors`):

```json
{
  "runId": "019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a",
  "status": "SUBMITTED",
  "createdAt": "2026-11-26T00:15:00Z"
}
```

### `GET /v1/reports/{reportPath}/async/{runId}`

Errors: `401`, `403`, `404`, `502`.

Field rules: `updatedAt` + the `Retry-After: 10` header — in non-terminal statuses (`SUBMITTED`, `RUNNING`); `finishedAt` — in all terminal statuses; `expiresAt` and `links` — only in `COMPLETED`; `errors` — only in `FAILED`.

Non-terminal (`SUBMITTED`, `RUNNING`):

```json
{
  "runId": "019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a",
  "status": "RUNNING",
  "createdAt": "2026-11-26T00:15:00Z",
  "updatedAt": "2026-11-26T00:16:00Z"
}
```

`COMPLETED`:

```json
{
  "runId": "019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a",
  "status": "COMPLETED",
  "createdAt": "2026-11-26T00:15:00Z",
  "finishedAt": "2026-11-26T00:16:42Z",
  "expiresAt": "2026-12-03T00:15:00Z",
  "links": [
    "https://...",
    "https://..."
  ]
}
```

`FAILED` (key `errors.runtime`, list of `type` values in [section 7](#run-execution-errors-failed-draft); raw Snowflake details are written to logs only):

```json
{
  "runId": "019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a",
  "status": "FAILED",
  "createdAt": "2026-11-26T00:15:00Z",
  "finishedAt": "2026-11-26T01:15:00Z",
  "errors": {
    "runtime": {
      "details": [
        {
          "type": "timeout",
          "msg": "Query execution timed out"
        }
      ]
    }
  }
}
```

`CANCELLED` / `EXPIRED` contain `runId`, `status`, `createdAt`, `finishedAt`.

### `DELETE /v1/reports/{reportPath}/async/{runId}`

Errors: `401`, `403`, `404`, `409`, `502`.

`200 OK`:

```json
{
  "runId": "019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a",
  "status": "CANCELLED",
  "createdAt": "2026-11-26T00:15:00Z",
  "finishedAt": "2026-11-26T01:15:00Z"
}
```

## 7. Errors

All HTTP errors (from both the Lambda and API Gateway) share a single format. Among them, the `errors` field is present only in `400`. An `errors` key is either a field path (`body.<name>`, `query.<name>`) with `original` (the received value or `null`), or `runtime` for an SQL execution error (without `original`):

```json
{
  "status": 400,
  "message": "Bad Request",
  "errors": {
    "body.start_date": {
      "details": [
        {
          "type": "required",
          "msg": "'start_date' is a required property"
        }
      ],
      "original": null
    },
    "query.compression": {
      "details": [
        {
          "type": "enum",
          "msg": "Compression 'gzip' is not supported for format 'parquet'"
        }
      ],
      "original": "gzip"
    }
  },
  "requestId": "e37a362f-75af-4031-ba99-c922206b0f2b"
}
```

Other statuses return `{"status": 404, "message": "Not Found", "requestId": "..."}`.

| HTTP  | `message`               | When                                                                                                                    |
|-------|-------------------------|-------------------------------------------------------------------------------------------------------------------------|
| `400` | `Bad Request`           | Invalid body or query parameters; SQL error in `/sync` (`422` from Snowflake → `errors.runtime`)                        |
| `401` | `Unauthorized`          | Missing or invalid JWT (Cognito)                                                                                        |
| `403` | `Forbidden`             | Missing or invalid `tenant_claim` in the JWT, or insufficient permissions                                               |
| `404` | `Not Found`             | Unknown route/report, report not available to the tenant, disabled mode, another tenant's or expired (> 7 days) `runId` |
| `409` | `Conflict`              | Cancelling a terminal run, or a statement that already finished in Snowflake                                            |
| `413` | `Content Too Large`     | `/sync` result > ~6 MB                                                                                                  |
| `429` | `Too Many Requests`     | API Gateway rate limit exceeded                                                                                         |
| `500` | `Internal Server Error` | Unexpected service error                                                                                                |
| `502` | `Bad Gateway`           | Snowflake is unavailable or rejected the API request (`400`/`401`/`403`/`429`/`5xx`)                                    |
| `504` | `Gateway Timeout`       | `/sync` timeout (27 s Snowflake or 29 s API Gateway)                                                                    |

### Run Execution Errors (`FAILED`, draft)

> The final list and the exact mapping to Snowflake `code`/`sqlState` require research. Clients receive fixed messages; raw Snowflake details are logged to CloudWatch with `runId` and `requestId`.

| Key       | `type`        | `msg`                                | When (preliminary)                                                |
|-----------|---------------|--------------------------------------|-------------------------------------------------------------------|
| `runtime` | `timeout`     | `Query execution timed out`          | `snowflake.timeout` exceeded / SQLState `57014`                   |
| `runtime` | `compilation` | `Failed to compile query`            | Syntax error or missing object/column (`42xxx`)                   |
| `runtime` | `execution`   | `Query execution failed`             | Data-level execution error (cast, overflow, division by zero)     |
| `runtime` | `cancelled`   | `Query execution was cancelled`      | Cancelled externally (DBA / Resource Monitor, not via `DELETE`)   |
| `runtime` | `storage`     | `Failed to write export files to S3` | Problem with the Storage Integration, IAM role, or S3 permissions |

## 8. Limits and Lifetimes

| Parameter                       | Value                                                                                       |
|---------------------------------|---------------------------------------------------------------------------------------------|
| Reports per API                 | ~70 (API Gateway quota — 300 resources, soft limit)                                         |
| `/sync` execution in Snowflake  | up to 27 s (`min(snowflake.timeout, 27)` under the 29 s API GW limit) → `504`               |
| `/sync` response size           | up to ~6 MB (partition `uncompressedSize` and the final Lambda response) → `413`            |
| `/async` execution in Snowflake | 1 h (or `snowflake.timeout`) → `FAILED`                                                     |
| Persisted results in Snowflake  | ~24 h after the statement finishes → `EXPIRED` if the run was not polled earlier            |
| Presigned URL (from `GET`)      | up to 1 day (bounded by Lambda credentials)                                                 |
| DynamoDB item (TTL)             | 7 days → `404` (actual TTL deletion may lag by up to ~48 h)                                 |
| S3 files (lifecycle)            | 10 days (covers the DynamoDB TTL with margin, so `COMPLETED` never points to deleted files) |

## 9. Infrastructure

Stack `Fornax-{stage}` (`-c stage=...`, default `dev`) or the reusable CDK Construct `FornaxApi`:

```python
from fornax.cdk import FornaxApi, SnowflakeConfig

FornaxApi(
    self,
    "SalesExports",
    reports_dir="./reports",
    snowflake=SnowflakeConfig(
        account="org-account",
        user="export_svc",
        warehouse="EXPORT_WH",
        role="EXPORT_ROLE",
        database="ANALYTICS",           # optional, as is schema
        private_key_secret=snowflake_secret,
        storage_integration="FORNAX_S3_INT",  # default
        # filled in after the Storage Integration is created in Snowflake:
        aws_iam_user_arn="arn:aws:iam::...:user/...",
        external_id="...",
    ),
    removal_policy=RemovalPolicy.RETAIN,  # Runs table and Exports bucket; default DESTROY
    cognito_user_pool=user_pool,
    tenant_claim="custom:tenant_id",
)
```

| Resource        | Configuration                                                                                                                                                                                                 |
|-----------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| DynamoDB `Runs` | On-demand, `pk` / `runId` / TTL `expiresAt`, deleted with the stack (state lives 7 days)                                                                                                                      |
| S3 `Exports`    | Block public access, SSE-S3, TLS-only, 10-day lifecycle, incomplete multipart uploads — 1 day                                                                                                                 |
| IAM / Snowflake | IAM role for the Snowflake Storage Integration: `s3:PutObject`/`s3:DeleteObject` on objects and `s3:ListBucket`/`s3:GetBucketLocation` on `Exports`; trusts the AWS account itself until `aws_iam_user_arn`/`external_id` are set                                                                                                                                 |
| Secrets Manager | Secret with the private key (key-pair) for the Snowflake SQL API: a PEM string, or JSON `{"private_key": "<PEM or its base64 body>", "private_key_passphrase": "..."}`. Read lazily on the first `/sync` request                  |
| Lambda `Api`    | Python 3.14, arm64, 512 MB, 30 s timeout, 1-month log retention, YAML reports packaged with the code; permissions: `GetItem`/`PutItem`/`UpdateItem` on `Runs`, `s3:GetObject` on `Exports` (presigned URLs), Read secret                                                    |
| API Gateway     | `SpecRestApi` (regional, OpenAPI 3.0 on `cdk synth`, 1 CFN resource, 1 wildcard invoke permission `/*/*/*`), Cognito JWT, throttling 10 rps / burst 20, Gateway Responses `401`/`403`/`404`/`429`/`504`/`5xx` |

`removal_policy` (default `DESTROY`) applies to the `Runs` table and the `Exports` bucket; with `DESTROY` the bucket is emptied on stack deletion (`Custom::S3AutoDeleteObjects`). The example app uses `RETAIN` for `prod`.

`SnowflakeConfig` is passed to the Lambda as `FORNAX_SNOWFLAKE_*` environment variables (the secret by ARN). `account` is the identifier used in `https://<account>.snowflakecomputing.com` (`org-account`, or an account locator such as `xy12345.us-east-2`); `user`, `warehouse`, `role`, `database` and `schema` must be unquoted identifiers. A ready-to-run setup for the example reports (warehouses, roles, tables, service user with `RSA_PUBLIC_KEY`) is in `examples/snowflake/setup.sql`.

**Snowflake Storage Integration setup:** `cdk deploy` emits `CfnOutput`s with `RestApiEndpoint`, `ExportsBucketUri`, `SnowflakeRoleArn`, and ready-to-run SQL `StorageIntegrationSql` (`CREATE STORAGE INTEGRATION IF NOT EXISTS`, `GRANT USAGE ON INTEGRATION` to `SnowflakeConfig.role`, `DESC STORAGE INTEGRATION`). The resulting `STORAGE_AWS_IAM_USER_ARN` and `STORAGE_AWS_EXTERNAL_ID` are passed to `SnowflakeConfig`, after which a second `cdk deploy` finalizes the Trust Policy (if they are known in advance, a single deploy is enough). The integration is created with `IF NOT EXISTS` because recreating it generates a new external ID. Every role a report runs `COPY INTO` with (e.g. a per-tenant `role`) needs `USAGE` on the integration; the integration name reaches the Lambda as `FORNAX_SNOWFLAKE_STORAGE_INTEGRATION`, the bucket as `FORNAX_EXPORTS_BUCKET`.
