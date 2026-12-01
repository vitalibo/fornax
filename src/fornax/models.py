from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from pydantic.alias_generators import to_camel

from fornax.validator import check_schema

API_VERSION = 'v1'
TENANT_ID_PATTERN = r'^[a-zA-Z0-9_-]{1,64}$'
REPORT_PATH_SEGMENT_PATTERN = r'^[a-zA-Z0-9_-]+$'
RESERVED_PATH_SEGMENTS = frozenset({'sync', 'async'})

TenantId = Annotated[str, StringConstraints(pattern=TENANT_ID_PATTERN)]
SessionValue = str | int | float | bool


class Mode(StrEnum):
    SYNC = 'sync'
    ASYNC = 'async'


class _Model(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class SnowflakeSpec(_Model):
    """Internal Snowflake execution section of a report; never exposed via the API."""

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    warehouse: str | None = None
    role: str | None = None
    database_name: str | None = Field(default=None, alias='database')
    schema_name: str | None = Field(default=None, alias='schema')
    timeout: Annotated[int, Field(gt=0)] | None = None
    session: dict[str, SessionValue] = Field(default_factory=dict)


class Report(_Model):
    """Report definition loaded from a YAML file; `path` is derived from the file location."""

    path: str
    description: str = ''
    modes: tuple[Mode, ...] = (Mode.SYNC, Mode.ASYNC)
    audience: tuple[TenantId, ...] | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    snowflake: SnowflakeSpec

    @field_validator('path')
    @classmethod
    def _validate_path(cls, value: str) -> str:
        for segment in value.split('/'):
            if not re.fullmatch(REPORT_PATH_SEGMENT_PATTERN, segment):
                raise ValueError(f'invalid path segment {segment!r}, expected {REPORT_PATH_SEGMENT_PATTERN}')
            if segment in RESERVED_PATH_SEGMENTS:
                raise ValueError(f'path segment {segment!r} is reserved')
        return value

    @field_validator('parameters')
    @classmethod
    def _validate_parameters(cls, value: dict[str, Any]) -> dict[str, Any]:
        check_schema(value)
        return value

    @field_validator('modes', 'audience')
    @classmethod
    def _validate_non_empty_unique(cls, value: tuple[Any, ...] | None) -> tuple[Any, ...] | None:
        if value is None:
            return value
        if not value:
            raise ValueError('must not be empty')
        if len(set(value)) != len(value):
            raise ValueError('must not contain duplicates')
        return value

    def is_visible_to(self, tenant_id: str) -> bool:
        return self.audience is None or tenant_id in self.audience


class SyncFormat(StrEnum):
    JSON = 'json'
    CSV = 'csv'


class AsyncFormat(StrEnum):
    CSV = 'csv'
    JSON = 'json'
    PARQUET = 'parquet'

    @property
    def compressions(self) -> tuple[Compression, ...]:
        """Allowed `compression` values for this format; the first one is the default."""

        return _ASYNC_COMPRESSIONS[self]


class Compression(StrEnum):
    GZIP = 'gzip'
    ZSTD = 'zstd'
    SNAPPY = 'snappy'
    NONE = 'none'


_ASYNC_COMPRESSIONS: dict[AsyncFormat, tuple[Compression, ...]] = {
    AsyncFormat.CSV: (Compression.GZIP, Compression.ZSTD, Compression.NONE),
    AsyncFormat.JSON: (Compression.GZIP, Compression.ZSTD, Compression.NONE),
    AsyncFormat.PARQUET: (Compression.SNAPPY, Compression.NONE),
}


class RunStatus(StrEnum):
    SUBMITTED = 'SUBMITTED'
    RUNNING = 'RUNNING'
    COMPLETED = 'COMPLETED'
    FAILED = 'FAILED'
    CANCELLED = 'CANCELLED'
    EXPIRED = 'EXPIRED'

    @property
    def is_terminal(self) -> bool:
        return self not in {RunStatus.SUBMITTED, RunStatus.RUNNING}


class Run(_Model):
    """Public state of an async run; fields that do not apply to the status are left as `None`."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    run_id: UUID
    status: RunStatus
    created_at: datetime
    updated_at: datetime | None = None
    finished_at: datetime | None = None
    expires_at: datetime | None = None
    links: tuple[str, ...] | None = None
    errors: dict[str, Any] | None = None

    def to_response(self) -> dict[str, Any]:
        return self.model_dump(mode='json', by_alias=True, exclude_none=True)


class RuntimeErrorType(StrEnum):
    """Client-facing classes of SQL execution errors (`errors.runtime`); raw Snowflake details go to logs only."""

    TIMEOUT = 'timeout'
    COMPILATION = 'compilation'
    EXECUTION = 'execution'
    CANCELLED = 'cancelled'
    STORAGE = 'storage'

    @property
    def message(self) -> str:
        return _RUNTIME_ERROR_MESSAGES[self]

    def to_errors(self) -> dict[str, Any]:
        return {'runtime': {'details': [{'type': self.value, 'msg': self.message}]}}


_RUNTIME_ERROR_MESSAGES = {
    RuntimeErrorType.TIMEOUT: 'Query execution timed out',
    RuntimeErrorType.COMPILATION: 'Failed to compile query',
    RuntimeErrorType.EXECUTION: 'Query execution failed',
    RuntimeErrorType.CANCELLED: 'Query execution was cancelled',
    RuntimeErrorType.STORAGE: 'Failed to write export files to S3',
}
