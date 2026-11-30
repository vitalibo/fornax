from datetime import UTC, datetime
from uuid import UUID

import pytest

from fornax.models import AsyncFormat, Compression, Report, RunStatus, SyncFormat
from fornax.reports import ReportRegistry
from fornax.service import ExportService, ReportNotFoundError

NOW = datetime(2026, 11, 30, 12, 0, 0, 123456, tzinfo=UTC)
RUN_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')


def report(path, **extra):
    return Report.model_validate({'path': path, 'snowflake': {'query': 'SELECT 1'}} | extra)


@pytest.fixture
def service():
    registry = ReportRegistry([
        report('a'),
        report('b', audience=['globex']),
        report('c', modes=['sync']),
        report('d', modes=['async']),
        report('e', audience=['acme', 'globex']),
    ])
    return ExportService(registry, clock=lambda: NOW)


@pytest.mark.parametrize(
    ('limit', 'after', 'paths', 'last_path'),
    [
        (50, None, ['a', 'c', 'd', 'e'], None),
        (2, None, ['a', 'c'], 'c'),
        (2, 'c', ['d', 'e'], None),
        (4, None, ['a', 'c', 'd', 'e'], None),
        (2, 'e', [], None),
        (2, 'b', ['c', 'd'], 'd'),
    ],
)
def test_list_reports_paginates_visible_reports(service, limit, after, paths, last_path):
    page = service.list_reports('acme', limit, after)

    assert [r.path for r in page.reports] == paths
    assert page.last_path == last_path


def test_get_report(service):
    assert service.get_report('acme', 'e').path == 'e'


@pytest.mark.parametrize('path', ['missing', 'b'])
def test_get_report_not_found(service, path):
    with pytest.raises(ReportNotFoundError):
        service.get_report('acme', path)


def test_run_sync_stub(service):
    assert service.run_sync('acme', 'c', SyncFormat.JSON, {}) == []


def test_run_sync_disabled_mode(service):
    with pytest.raises(ReportNotFoundError):
        service.run_sync('acme', 'd', SyncFormat.JSON, {})


def test_submit_async_stub(service):
    run = service.submit_async('acme', 'd', AsyncFormat.CSV, Compression.GZIP, {})

    assert run.run_id.version == 7
    assert run.status is RunStatus.SUBMITTED
    assert run.created_at == datetime(2026, 11, 30, 12, tzinfo=UTC)


def test_submit_async_disabled_mode(service):
    with pytest.raises(ReportNotFoundError):
        service.submit_async('acme', 'c', AsyncFormat.CSV, Compression.GZIP, {})


def test_get_run_stub(service):
    run = service.get_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'RUNNING',
        'createdAt': '2025-11-27T01:36:37Z',
        'updatedAt': '2026-11-30T12:00:00Z',
    }


def test_cancel_run_stub(service):
    run = service.cancel_run('acme', 'd', RUN_ID)

    assert run.status is RunStatus.CANCELLED
    assert run.finished_at == datetime(2026, 11, 30, 12, tzinfo=UTC)


@pytest.mark.parametrize('method', ['get_run', 'cancel_run'])
def test_run_of_hidden_report(service, method):
    with pytest.raises(ReportNotFoundError):
        getattr(service, method)('acme', 'b', RUN_ID)
