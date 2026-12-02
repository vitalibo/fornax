"""Business logic behind the API: `/sync` statements and `/async` exports (Snowflake + DynamoDB run state)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

from aws_lambda_powertools import Logger

from fornax.exports import ExportsNotConfiguredError, ExportTarget
from fornax.models import AsyncFormat, Compression, Mode, Report, Run, RunStatus, RuntimeErrorType
from fornax.renderer import QueryRenderer
from fornax.reports import ReportRegistry
from fornax.runs import RUN_RETENTION, RunRecord, RunRepository, RunWriteConflictError
from fornax.snowflake import ResultSet, StatementExecutor, StatementFailedError, StatementNotFoundError
from fornax.validator import JsonSchemaValidator

SYNC_TIMEOUT = 27
"""Seconds; keeps `/sync` statements under the 29 s API Gateway integration timeout."""
MAX_SYNC_RESULT_BYTES = 6 * 1024 * 1024
"""Lambda's synchronous response payload limit."""
ASYNC_TIMEOUT = 3600
"""Seconds; default `/async` statement timeout when the report sets none."""
CANCEL_ATTEMPTS = 3
"""Optimistic-locking attempts for `DELETE` before giving up with a conflict."""

logger = Logger(service='fornax')


class ReportNotFoundError(Exception):
    """The report or run does not exist, is not visible to the tenant, or the mode is disabled."""


class RunConflictError(Exception):
    """The run is already terminal (or keeps changing concurrently) and cannot be cancelled."""


class RunNotStoredError(Exception):
    """Snowflake accepted the statement but the run could not be stored; the statement was cancelled (best effort)."""


class InvalidParametersError(Exception):
    """The request body does not match the report's `parameters` schema; `errors` are keyed by `body.<path>`."""

    def __init__(self, errors: dict[str, Any]) -> None:
        super().__init__('Invalid report parameters')
        self.errors = errors


@dataclass(frozen=True)
class ReportPage:
    reports: list[Report]
    last_path: str | None
    """Path of the last report on the page when more reports follow; `None` on the last page."""


class ExportService:
    def __init__(
        self,
        registry: ReportRegistry,
        executor: StatementExecutor,
        runs: RunRepository,
        exports: ExportTarget | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._executor = executor
        self._runs = runs
        self._exports = exports
        self._clock = clock
        self._validators = {report.path: JsonSchemaValidator(report.parameters) for report in registry}
        self._renderers = {report.path: QueryRenderer(report.snowflake) for report in registry}

    def list_reports(self, tenant_id: str, limit: int, after: str | None = None) -> ReportPage:
        visible = [r for r in self._registry if r.is_visible_to(tenant_id) and (after is None or r.path > after)]
        page = visible[:limit]
        return ReportPage(page, page[-1].path if len(visible) > limit else None)

    def get_report(self, tenant_id: str, path: str, mode: Mode | None = None) -> Report:
        report = self._registry.get(path)
        if report is None or not report.is_visible_to(tenant_id) or (mode is not None and mode not in report.modes):
            raise ReportNotFoundError(path)
        return report

    def run_sync(self, tenant_id: str, path: str, parameters: dict[str, Any]) -> ResultSet:
        report = self.get_report(tenant_id, path, Mode.SYNC)
        self._validate(report, parameters)
        statement = self._renderers[path].render(parameters, tenant_id, path)
        timeout = min(report.snowflake.timeout or SYNC_TIMEOUT, SYNC_TIMEOUT)
        return self._executor.execute(statement, timeout, uuid7(), MAX_SYNC_RESULT_BYTES)

    def submit_async(
        self, tenant_id: str, path: str, fmt: AsyncFormat, compression: Compression, parameters: dict[str, Any]
    ) -> Run:
        report = self.get_report(tenant_id, path, Mode.ASYNC)
        self._validate(report, parameters)
        target = self._target()
        run_id = uuid7()
        query = self._renderers[path].render(parameters, tenant_id, path)
        statement = target.copy_into(query, target.prefix(tenant_id, path, run_id), fmt, compression)
        now = self._now()
        run = RunRecord(
            tenant_id=tenant_id,
            report_path=path,
            run_id=run_id,
            status=RunStatus.SUBMITTED,
            created_at=now,
            updated_at=now,
            expires_at=now + RUN_RETENTION,
        )
        timeout = report.snowflake.timeout or ASYNC_TIMEOUT
        try:
            run = replace(run, statement_handle=self._executor.submit(statement, timeout, run_id))
        except StatementFailedError as e:
            details = {'code': e.code, 'sql_state': e.sql_state, 'handle': e.handle, 'error': str(e)}
            logger.warning('Export statement failed on submission', extra={'run_id': str(run_id), **details})
            run = replace(
                run,
                status=RunStatus.FAILED,
                statement_handle=e.handle,
                finished_at=now,
                errors=e.error_type.to_errors(),
            )
        self._store_submitted(run)
        return run.to_run().model_copy(update={'updated_at': None})  # the submission response has no updatedAt

    def get_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        """Lazy refresh: a non-terminal run is checked in Snowflake, and stored only if its status changed."""

        run = self._find_run(tenant_id, path, run_id)
        if not run.status.is_terminal and run.statement_handle is not None:
            refreshed = self._refresh(run, run.statement_handle)
            if refreshed.status is not run.status:
                try:
                    run = self._runs.update(refreshed)
                except RunWriteConflictError:
                    run = self._find_run(tenant_id, path, run_id)  # someone else got there first
        return self._to_run(run)

    def _refresh(self, run: RunRecord, handle: str) -> RunRecord:
        """The run as Snowflake currently sees it (not stored)."""

        now = self._now()
        try:
            result = self._executor.poll(handle)
        except StatementNotFoundError:
            return replace(run, status=RunStatus.EXPIRED, updated_at=now, finished_at=now)
        except StatementFailedError as e:
            details = {'code': e.code, 'sql_state': e.sql_state, 'handle': e.handle, 'error': str(e)}
            logger.warning('Export statement failed', extra={'run_id': str(run.run_id), **details})
            errors = e.error_type.to_errors()
            return replace(run, status=RunStatus.FAILED, updated_at=now, finished_at=now, errors=errors)
        if result is None:
            return replace(run, status=RunStatus.RUNNING, updated_at=now)
        prefix = self._target().prefix(run.tenant_id, run.report_path, run.run_id)
        files = self._target().files(result, prefix)
        return replace(run, status=RunStatus.COMPLETED, updated_at=now, finished_at=now, files=files)

    def _to_run(self, run: RunRecord) -> Run:
        if run.status is not RunStatus.COMPLETED:
            return run.to_run()
        return run.to_run(tuple(self._target().link(file) for file in run.files))

    def _target(self) -> ExportTarget:
        if self._exports is None:
            raise ExportsNotConfiguredError
        return self._exports

    def cancel_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        """Cancel in Snowflake; a statement that finished first keeps its actual status and is a conflict."""

        for _ in range(CANCEL_ATTEMPTS):
            run = self._find_run(tenant_id, path, run_id)
            if run.status.is_terminal:
                raise RunConflictError(run_id)
            outcome = self._cancel_statement(run)
            try:
                stored = self._runs.update(outcome)
            except RunWriteConflictError:
                continue  # re-read: conflict if it became terminal, otherwise retry with the new version
            if stored.status is not RunStatus.CANCELLED:
                raise RunConflictError(run_id)
            return stored.to_run()
        raise RunConflictError(run_id)

    def _cancel_statement(self, run: RunRecord) -> RunRecord:
        """The run after asking Snowflake to cancel its statement (not stored)."""

        now = self._now()
        cancelled = replace(run, status=RunStatus.CANCELLED, updated_at=now, finished_at=now)
        if run.statement_handle is None:
            return cancelled
        try:
            self._executor.cancel(run.statement_handle)
        except StatementNotFoundError:
            return replace(run, status=RunStatus.EXPIRED, updated_at=now, finished_at=now)
        except StatementFailedError as e:
            # Not documented for a finished statement; its actual status is read below.
            logger.info('Statement was not cancelled', extra={'run_id': str(run.run_id), 'error': str(e)})
        observed = self._refresh(run, run.statement_handle)
        # Still running right after the request: cancellation is in progress.
        if observed.status is RunStatus.RUNNING or observed.errors == RuntimeErrorType.CANCELLED.to_errors():
            return cancelled
        return observed

    def _store_submitted(self, run: RunRecord) -> None:
        try:
            self._runs.create(run)
        except Exception as e:
            logger.exception('Cannot store the submitted run', extra={'run_id': str(run.run_id)})
            if run.statement_handle is not None and not run.status.is_terminal:
                try:
                    self._executor.cancel(run.statement_handle)
                except Exception:
                    logger.exception('Cannot cancel the untracked statement', extra={'handle': run.statement_handle})
            raise RunNotStoredError(run.run_id) from e

    def _find_run(self, tenant_id: str, path: str, run_id: UUID) -> RunRecord:
        """The run of a visible async report; DynamoDB TTL deletion lags, so expiry is checked here too."""

        self.get_report(tenant_id, path, Mode.ASYNC)
        run = self._runs.get(tenant_id, path, run_id)
        if run is None or run.expires_at <= self._now():
            raise ReportNotFoundError(path)
        return run

    def _validate(self, report: Report, parameters: dict[str, Any]) -> None:
        errors = self._validators[report.path].validate(parameters)
        if errors:
            raise InvalidParametersError(errors)

    def _now(self) -> datetime:
        return self._clock().replace(microsecond=0)
