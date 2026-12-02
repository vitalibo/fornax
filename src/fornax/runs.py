"""State of async runs: `RunRecord`, the `RunRepository` port and its DynamoDB adapter."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from fornax.models import Run, RunStatus

RUNS_TABLE_ENV = 'FORNAX_RUNS_TABLE'
RUN_RETENTION = timedelta(days=7)
"""How long a run stays available to clients; also the DynamoDB TTL."""

_TERMINAL_STATUSES = tuple(status for status in RunStatus if status.is_terminal)


class RunWriteConflictError(Exception):
    """A conditional write was rejected: the run already exists (create), or it changed,
    became terminal, or expired since it was read (update)."""


@dataclass(frozen=True)
class ExportFile:
    name: str
    """S3 object key."""
    size: int
    rows: int


@dataclass(frozen=True)
class RunRecord:
    """Stored state of an async run; `version` is the version this copy was read (or created) with."""

    tenant_id: str
    report_path: str
    run_id: UUID
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    version: int = 1
    statement_handle: str | None = None
    finished_at: datetime | None = None
    files: tuple[ExportFile, ...] = ()
    errors: dict[str, Any] | None = None

    def to_run(self, links: tuple[str, ...] = ()) -> Run:
        """Public view: only the fields that apply to the status (see the API spec)."""

        terminal = self.status.is_terminal
        completed = self.status is RunStatus.COMPLETED
        return Run(
            run_id=self.run_id,
            status=self.status,
            created_at=self.created_at,
            updated_at=None if terminal else self.updated_at,
            finished_at=self.finished_at if terminal else None,
            expires_at=self.expires_at if completed else None,
            links=links if completed else None,
            errors=self.errors if self.status is RunStatus.FAILED else None,
        )


class RunRepository(Protocol):
    def create(self, run: RunRecord) -> None:
        """Store a new run; raises `RunWriteConflictError` if it already exists."""
        ...

    def get(self, tenant_id: str, report_path: str, run_id: UUID) -> RunRecord | None:
        """Strongly consistent read; `None` if the run does not exist (expired items may still be returned)."""
        ...

    def update(self, run: RunRecord) -> RunRecord:
        """Write the run's mutable fields if the stored copy still has `run.version` and is not terminal.

        Returns the run with the incremented version; raises `RunWriteConflictError` otherwise.
        """
        ...


class DynamoDBRunRepository:
    """`Runs` table: `pk` = `{tenant_id}:{report_path}`, sort key `runId`, TTL `expiresAt` (epoch seconds)."""

    def __init__(self, table_name: str, client: Any) -> None:
        self._table = table_name
        self._client = client

    @classmethod
    def from_env(cls) -> DynamoDBRunRepository:
        import boto3  # ruff: ignore[import-outside-top-level] - provided by the Lambda runtime

        return cls(os.environ[RUNS_TABLE_ENV], boto3.client('dynamodb'))

    def create(self, run: RunRecord) -> None:
        item = _key(run.tenant_id, run.report_path, run.run_id) | _attributes(run) | {
            'createdAt': {'S': _iso(run.created_at)},
            'expiresAt': {'N': str(int(run.expires_at.timestamp()))},
            'version': {'N': str(run.version)},
        }
        try:
            self._client.put_item(
                TableName=self._table, Item=item, ConditionExpression='attribute_not_exists(runId)'
            )
        except self._client.exceptions.ConditionalCheckFailedException as e:
            raise RunWriteConflictError(f'run {run.run_id} already exists') from e

    def get(self, tenant_id: str, report_path: str, run_id: UUID) -> RunRecord | None:
        response = self._client.get_item(
            TableName=self._table, Key=_key(tenant_id, report_path, run_id), ConsistentRead=True
        )
        item = response.get('Item')
        return None if item is None else _from_item(tenant_id, report_path, item)

    def update(self, run: RunRecord) -> RunRecord:
        attributes = _attributes(run)
        terminal = {f':t{i}': {'S': status.value} for i, status in enumerate(_TERMINAL_STATUSES)}
        values = {f':{name}': value for name, value in attributes.items()} | terminal
        values |= {':version': {'N': str(run.version)}, ':next': {'N': str(run.version + 1)}}
        names = list(attributes)
        try:
            self._client.update_item(
                TableName=self._table,
                Key=_key(run.tenant_id, run.report_path, run.run_id),
                UpdateExpression='SET ' + ', '.join([f'#{n} = :{n}' for n in names] + ['#version = :next']),
                ConditionExpression=f'#version = :version AND NOT #status IN ({", ".join(terminal)})',
                ExpressionAttributeNames={f'#{n}': n for n in [*names, 'version']},
                ExpressionAttributeValues=values,
            )
        except self._client.exceptions.ConditionalCheckFailedException as e:
            raise RunWriteConflictError(f'run {run.run_id} changed since version {run.version}') from e
        return replace(run, version=run.version + 1)


def _key(tenant_id: str, report_path: str, run_id: UUID) -> dict[str, Any]:
    return {'pk': {'S': f'{tenant_id}:{report_path}'}, 'runId': {'S': str(run_id)}}


def _attributes(run: RunRecord) -> dict[str, Any]:
    """Mutable attributes; unset optional fields are omitted (an update never clears them)."""

    attributes: dict[str, Any] = {'status': {'S': run.status.value}, 'updatedAt': {'S': _iso(run.updated_at)}}
    if run.statement_handle is not None:
        attributes['statementHandle'] = {'S': run.statement_handle}
    if run.finished_at is not None:
        attributes['finishedAt'] = {'S': _iso(run.finished_at)}
    if run.files:
        attributes['files'] = {'L': [_file_item(file) for file in run.files]}
    if run.errors is not None:
        attributes['errors'] = {'S': json.dumps(run.errors, separators=(',', ':'))}
    return attributes


def _file_item(file: ExportFile) -> dict[str, Any]:
    return {'M': {'name': {'S': file.name}, 'size': {'N': str(file.size)}, 'rows': {'N': str(file.rows)}}}


def _from_item(tenant_id: str, report_path: str, item: dict[str, Any]) -> RunRecord:
    def optional(name: str) -> str | None:
        return item[name]['S'] if name in item else None

    finished_at, errors = optional('finishedAt'), optional('errors')
    return RunRecord(
        tenant_id=tenant_id,
        report_path=report_path,
        run_id=UUID(item['runId']['S']),
        status=RunStatus(item['status']['S']),
        created_at=datetime.fromisoformat(item['createdAt']['S']),
        updated_at=datetime.fromisoformat(item['updatedAt']['S']),
        expires_at=datetime.fromtimestamp(int(item['expiresAt']['N']), UTC),
        version=int(item['version']['N']),
        statement_handle=optional('statementHandle'),
        finished_at=None if finished_at is None else datetime.fromisoformat(finished_at),
        files=tuple(
            ExportFile(f['M']['name']['S'], int(f['M']['size']['N']), int(f['M']['rows']['N']))
            for f in item.get('files', {}).get('L', [])
        ),
        errors=None if errors is None else json.loads(errors),
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace('+00:00', 'Z')
