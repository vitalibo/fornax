from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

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
