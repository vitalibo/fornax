"""Business logic behind the API; `/sync` runs on Snowflake, async runs are still stubbed (no DynamoDB yet)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

from fornax.models import AsyncFormat, Compression, Mode, Report, Run, RunStatus
from fornax.renderer import QueryRenderer
from fornax.reports import ReportRegistry
from fornax.snowflake import ResultSet, StatementExecutor
from fornax.validator import JsonSchemaValidator

SYNC_TIMEOUT = 27
"""Seconds; keeps `/sync` statements under the 29 s API Gateway integration timeout."""
MAX_SYNC_RESULT_BYTES = 6 * 1024 * 1024
"""Lambda's synchronous response payload limit."""


class ReportNotFoundError(Exception):
    """The report or run does not exist, is not visible to the tenant, or the mode is disabled."""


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
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._executor = executor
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
        del fmt, compression  # stub: used once Snowflake is wired
        return Run(run_id=uuid7(), status=RunStatus.SUBMITTED, created_at=self._now())

    def get_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        self.get_report(tenant_id, path, Mode.ASYNC)
        # stub: no DynamoDB yet, every run is reported as RUNNING
        return Run(run_id=run_id, status=RunStatus.RUNNING, created_at=_created_at(run_id), updated_at=self._now())

    def cancel_run(self, tenant_id: str, path: str, run_id: UUID) -> Run:
        self.get_report(tenant_id, path, Mode.ASYNC)
        # stub: no Snowflake/DynamoDB yet, every run is cancelled successfully
        return Run(run_id=run_id, status=RunStatus.CANCELLED, created_at=_created_at(run_id), finished_at=self._now())

    def _validate(self, report: Report, parameters: dict[str, Any]) -> None:
        errors = self._validators[report.path].validate(parameters)
        if errors:
            raise InvalidParametersError(errors)

    def _now(self) -> datetime:
        return self._clock().replace(microsecond=0)


def _created_at(run_id: UUID) -> datetime:
    """UUID v7 embeds the creation time (ms since epoch in the top 48 bits)."""

    return datetime.fromtimestamp((run_id.int >> 80) / 1000, UTC).replace(microsecond=0)
