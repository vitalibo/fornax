"""`/async` exports: where files go in S3 and the `COPY INTO <location>` statement that unloads them."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from uuid import UUID

from fornax.models import AsyncFormat, Compression
from fornax.renderer import Statement

EXPORTS_BUCKET_ENV = 'FORNAX_EXPORTS_BUCKET'
STORAGE_INTEGRATION_ENV = 'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION'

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
    """S3 bucket the Storage Integration unloads into; files go under `{tenant_id}/{report_path}/{run_id}/`."""

    bucket: str
    storage_integration: str

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> ExportTarget | None:
        env = os.environ if environ is None else environ
        bucket, integration = env.get(EXPORTS_BUCKET_ENV), env.get(STORAGE_INTEGRATION_ENV)
        return cls(bucket, integration) if bucket and integration else None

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
