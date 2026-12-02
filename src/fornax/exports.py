"""`/async` exports: where files go in S3, the `COPY INTO <location>` that unloads them, and links to download them."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any
from uuid import UUID

from fornax.models import AsyncFormat, Compression
from fornax.renderer import Statement
from fornax.runs import ExportFile
from fornax.snowflake import ResultSet, SnowflakeUnavailableError

EXPORTS_BUCKET_ENV = 'FORNAX_EXPORTS_BUCKET'
STORAGE_INTEGRATION_ENV = 'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION'
LINK_EXPIRY = timedelta(days=1)
"""Presigned URL lifetime; effectively also bounded by the Lambda's temporary credentials."""

_FILE_FORMATS = {
    # NULL -> empty field and empty string -> "" (as close to /sync CSV as Snowflake allows)
    AsyncFormat.CSV: "TYPE = CSV FIELD_OPTIONALLY_ENCLOSED_BY = '\"' NULL_IF = () EMPTY_FIELD_AS_NULL = FALSE",
    AsyncFormat.JSON: 'TYPE = JSON',
    AsyncFormat.PARQUET: 'TYPE = PARQUET',
}


class ExportsNotConfiguredError(Exception):
    """The Lambda has no exports bucket or Storage Integration configured."""


@dataclass(frozen=True)
class ExportTarget:
    """S3 bucket the Storage Integration unloads into; files go under `{tenant_id}/{report_path}/{run_id}/`.

    `s3` is a boto3 S3 client, used only to presign download links (no network calls).
    """

    bucket: str
    storage_integration: str
    s3: Any = field(default=None, compare=False, repr=False)

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> ExportTarget | None:
        env = os.environ if environ is None else environ
        bucket, integration = env.get(EXPORTS_BUCKET_ENV), env.get(STORAGE_INTEGRATION_ENV)
        if not bucket or not integration:
            return None
        import boto3  # ruff: ignore[import-outside-top-level] - provided by the Lambda runtime
        from botocore.config import Config  # ruff: ignore[import-outside-top-level]

        return cls(bucket, integration, boto3.client('s3', config=Config(signature_version='s3v4')))

    def prefix(self, tenant_id: str, report_path: str, run_id: UUID) -> str:
        return f'{tenant_id}/{report_path}/{run_id}/'

    def copy_into(
        self, statement: Statement, prefix: str, fmt: AsyncFormat, compression: Compression
    ) -> Statement:
        """Wrap the rendered query; bindings keep their positions since the query text is embedded as is.

        Only the query may carry bindings: Snowflake requires literal `FILE_FORMAT` (and other copy options).
        """

        query = statement.sql.strip().removesuffix(';').rstrip()
        if fmt is AsyncFormat.JSON:
            # JSON can only be unloaded from a single VARIANT column; KEEP_NULL keeps null fields as in /sync.
            # The query is the report's own rendered SQL (values travel as bindings), not user input.
            query = f'SELECT OBJECT_CONSTRUCT_KEEP_NULL(*) FROM (\n{query}\n)'  # ruff: ignore[hardcoded-sql-expression]
        options = [
            f'STORAGE_INTEGRATION = {self.storage_integration}',
            f'FILE_FORMAT = ({_FILE_FORMATS[fmt]} COMPRESSION = {compression.name})',
        ]
        if fmt is not AsyncFormat.JSON:
            options.append('HEADER = TRUE')
        options.append('DETAILED_OUTPUT = TRUE')
        location = f's3://{self.bucket}/{prefix}'
        sql = f"COPY INTO '{location}'\nFROM (\n{query}\n)\n" + '\n'.join(options)
        return replace(statement, sql=sql)

    def files(self, result: ResultSet, prefix: str) -> tuple[ExportFile, ...]:
        """Files from the `COPY INTO ... DETAILED_OUTPUT = TRUE` result: one row per file (none for 0 rows)."""

        columns = {column.name.upper(): column.name for column in result.columns}
        if not set(_OUTPUT_COLUMNS) <= set(columns):
            names = ', '.join(column.name for column in result.columns)
            raise SnowflakeUnavailableError(f'unexpected COPY INTO output columns: {names}')
        name, size, rows = (columns[c] for c in _OUTPUT_COLUMNS)
        return tuple(
            ExportFile(self._key(record[name], prefix), int(record[size] or 0), int(record[rows] or 0))
            for record in result.records()
            if record[name]
        )

    def link(self, file: ExportFile) -> str:
        return self.s3.generate_presigned_url(
            'get_object',
            Params={'Bucket': self.bucket, 'Key': file.name},
            ExpiresIn=int(LINK_EXPIRY.total_seconds()),
        )

    def _key(self, file_name: str, prefix: str) -> str:
        """Object key of an unloaded file; Snowflake may report it relative to the location or as a full URI."""

        location = f's3://{self.bucket}/'
        if file_name.startswith(location):
            return file_name.removeprefix(location)
        return file_name if file_name.startswith(prefix) else prefix + file_name.lstrip('/')


_OUTPUT_COLUMNS = ('FILE_NAME', 'FILE_SIZE', 'ROW_COUNT')
