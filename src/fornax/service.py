"""Business logic behind the API; `/sync` runs on Snowflake, async runs are stored but not yet submitted."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

from fornax.models import AsyncFormat, Compression, Mode, Report, Run, RunStatus
from fornax.renderer import QueryRenderer
from fornax.reports import ReportRegistry
from fornax.runs import RUN_RETENTION, RunRecord, RunRepository, RunWriteConflictError
from fornax.snowflake import ResultSet, StatementExecutor
from fornax.validator import JsonSchemaValidator

SYNC_TIMEOUT = 27
"""Seconds; keeps `/sync` statements under the 29 s API Gateway integration timeout."""
MAX_SYNC_RESULT_BYTES = 6 * 1024 * 1024
"""Lambda's synchronous response payload limit."""
CANCEL_ATTEMPTS = 3
"""Optimistic-locking attempts for `DELETE` before giving up with a conflict."""


class ReportNotFoundError(Exception):
    """The report or run does not exist, is not visible to the tenant, or the mode is disabled."""


class RunConflictError(Exception):
    """The run is already terminal (or keeps changing concurrently) and cannot be cancelled."""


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
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._executor = executor
        self._runs = runs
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
        self._validate(self.get_report(tenant_id, path, Mode.ASYNC), parameters)
        del fmt, compression  # stub: used once COPY INTO is submitted to Snowflake
        now = self._now()
        run = RunRecord(
            tenant_id=tenant_id,
            report_path=path,
            run_id=uuid7(),
            status=RunStatus.SUBMITTED,
            created_at=now,
            updated_at=now,
            expires_at=now + RUN_RETENTION,
        )
        self._runs.create(run)
        return run.to_run().model_copy(update={'updated_at': None})  # the submission response has no updatedAt

    def get_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        # stub: the status is not refreshed from Snowflake yet
        return self._find_run(tenant_id, path, run_id).to_run()

    def cancel_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        for _ in range(CANCEL_ATTEMPTS):
            run = self._find_run(tenant_id, path, run_id)
            if run.status.is_terminal:
                raise RunConflictError(run_id)
            now = self._now()
            # stub: the statement is not cancelled in Snowflake yet
            try:
                return self._runs.update(
                    replace(run, status=RunStatus.CANCELLED, updated_at=now, finished_at=now)
                ).to_run()
            except RunWriteConflictError:
                continue
        raise RunConflictError(run_id)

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
