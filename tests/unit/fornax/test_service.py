from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from fornax.exports import ExportsNotConfiguredError, ExportTarget
from fornax.models import AsyncFormat, Compression, Report, RunStatus
from fornax.renderer import Binding
from fornax.reports import ReportRegistry
from fornax.runs import RunRecord
from fornax.service import (
    ExportService,
    InvalidParametersError,
    ReportNotFoundError,
    RunConflictError,
    RunNotStoredError,
)
from fornax.snowflake import SnowflakeUnavailableError, StatementFailedError
from tests.unit.fornax.fakes import FakeExecutor, FakeRunRepository

NOW = datetime(2026, 11, 30, 12, 0, 0, 123456, tzinfo=UTC)
RUN_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')
EXPORTS = ExportTarget('fornax-exports', 'FORNAX_S3_INT')


def report(path, **extra):
    return Report.model_validate({'path': path, 'snowflake': {'query': 'SELECT 1'}} | extra)


@pytest.fixture
def executor():
    return FakeExecutor()


@pytest.fixture
def runs():
    return FakeRunRepository()


@pytest.fixture
def service(executor, runs):
    registry = ReportRegistry([
        report('a'),
        report('b', audience=['globex']),
        report('c', modes=['sync'], snowflake={'query': 'SELECT {{ bind_context("tenant_id") }}', 'timeout': 600}),
        report('d', modes=['async'], snowflake={'query': 'SELECT {{ bind("day") }};', 'role': 'R', 'timeout': 600}),
        report('s', parameters={'type': 'object', 'required': ['day'], 'properties': {'day': {'type': 'string'}}}),
        report('e', audience=['acme', 'globex']),
    ])
    return ExportService(registry, executor, runs, EXPORTS, clock=lambda: NOW)


@pytest.mark.parametrize(
    ('limit', 'after', 'paths', 'last_path'),
    [
        (50, None, ['a', 'c', 'd', 'e', 's'], None),
        (2, None, ['a', 'c'], 'c'),
        (2, 'c', ['d', 'e'], 'e'),
        (5, None, ['a', 'c', 'd', 'e', 's'], None),
        (2, 'e', ['s'], None),
        (2, 's', [], None),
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


def test_run_sync(service, executor):
    assert service.run_sync('acme', 'c', {}) is executor.result

    ((statement, timeout, request_id, max_result_bytes),) = executor.calls
    assert statement.sql == 'SELECT ?'
    assert statement.bindings == (Binding('TEXT', 'acme'),)
    assert statement.session == {'QUERY_TAG': 'fornax:acme:c'}
    assert timeout == 27
    assert request_id.version == 7
    assert max_result_bytes == 6 * 1024 * 1024


def test_run_sync_uses_shorter_report_timeout(executor):
    registry = ReportRegistry([report('a', snowflake={'query': 'SELECT 1', 'timeout': 5})])

    ExportService(registry, executor, FakeRunRepository(), EXPORTS).run_sync('acme', 'a', {})

    assert executor.calls[0][1] == 5


def test_run_sync_disabled_mode(service, executor):
    with pytest.raises(ReportNotFoundError):
        service.run_sync('acme', 'd', {})
    assert not executor.calls


def stored_run(status=RunStatus.SUBMITTED, **changes):
    created = datetime(2026, 11, 30, 11, tzinfo=UTC)
    defaults = {'updated_at': created, 'expires_at': created + timedelta(days=7)}
    return RunRecord('acme', 'd', RUN_ID, status, created_at=created, **defaults | changes)


def test_submit_async(service, runs, executor):
    run = service.submit_async('acme', 'd', AsyncFormat.JSON, Compression.ZSTD, {'day': '2026-01-01'})

    assert run.run_id.version == 7
    assert run.to_response() == {
        'runId': str(run.run_id),
        'status': 'SUBMITTED',
        'createdAt': '2026-11-30T12:00:00Z',
    }
    ((statement, timeout, request_id),) = executor.submitted
    assert statement.sql.startswith(f"COPY INTO 's3://fornax-exports/acme/d/{run.run_id}/'\nFROM (\nSELECT OBJECT_")
    assert 'FILE_FORMAT = (TYPE = JSON COMPRESSION = ZSTD)' in statement.sql
    assert (statement.bindings, statement.role) == ((Binding('TEXT', '2026-01-01'),), 'R')
    assert statement.session == {'QUERY_TAG': 'fornax:acme:d'}
    assert (timeout, request_id) == (600, run.run_id)
    assert runs.get('acme', 'd', run.run_id) == RunRecord(
        tenant_id='acme',
        report_path='d',
        run_id=run.run_id,
        status=RunStatus.SUBMITTED,
        created_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        updated_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        expires_at=datetime(2026, 12, 7, 12, tzinfo=UTC),
        statement_handle='01b2-handle',
    )


def test_submit_async_default_timeout(service, executor):
    service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})

    assert executor.submitted[0][1] == 3600


def test_submit_async_failed_in_snowflake(service, runs, executor):
    executor.error = StatementFailedError('002003', '42S02', 'Object does not exist', '01b2-failed')

    run = service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})

    errors = {'runtime': {'details': [{'type': 'compilation', 'msg': 'Failed to compile query'}]}}
    assert run.to_response() == {
        'runId': str(run.run_id),
        'status': 'FAILED',
        'createdAt': '2026-11-30T12:00:00Z',
        'finishedAt': '2026-11-30T12:00:00Z',
        'errors': errors,
    }
    stored = runs.get('acme', 'a', run.run_id)
    assert (stored.status, stored.statement_handle, stored.errors) == (RunStatus.FAILED, '01b2-failed', errors)


def test_submit_async_snowflake_unavailable(service, runs, executor):
    executor.error = SnowflakeUnavailableError('down')

    with pytest.raises(SnowflakeUnavailableError):
        service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})
    assert not runs.runs


def test_submit_async_cancels_untracked_statement(service, runs, executor):
    runs.create_error = RuntimeError('DynamoDB is down')

    with pytest.raises(RunNotStoredError):
        service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})
    assert executor.cancelled == ['01b2-handle']


def test_submit_async_store_failure_survives_cancel_failure(service, runs, executor):
    runs.create_error = RuntimeError('DynamoDB is down')
    executor.cancel = lambda handle: (_ for _ in ()).throw(SnowflakeUnavailableError(handle))

    with pytest.raises(RunNotStoredError):
        service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})


def test_submit_async_failed_run_not_stored(service, runs, executor):
    executor.error = StatementFailedError('100038', '22018', 'Numeric value is not recognized', 'h')
    runs.create_error = RuntimeError('DynamoDB is down')

    with pytest.raises(RunNotStoredError):
        service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})
    assert not executor.cancelled


def test_submit_async_without_exports(executor, runs):
    service = ExportService(ReportRegistry([report('a')]), executor, runs, None)

    with pytest.raises(ExportsNotConfiguredError):
        service.submit_async('acme', 'a', AsyncFormat.CSV, Compression.GZIP, {})
    assert not executor.submitted


def test_submit_async_disabled_mode(service, runs):
    with pytest.raises(ReportNotFoundError):
        service.submit_async('acme', 'c', AsyncFormat.CSV, Compression.GZIP, {})
    assert not runs.runs


def test_get_run(service, runs):
    runs.create(stored_run(RunStatus.RUNNING))

    assert service.get_run('acme', 'd', RUN_ID).to_response() == {
        'runId': str(RUN_ID),
        'status': 'RUNNING',
        'createdAt': '2026-11-30T11:00:00Z',
        'updatedAt': '2026-11-30T11:00:00Z',
    }


@pytest.mark.parametrize(
    ('lookup', 'run'),
    [
        (('acme', 'd'), None),
        (('globex', 'd'), stored_run()),
        (('acme', 'a'), stored_run()),
        (('acme', 'd'), stored_run(expires_at=NOW.replace(microsecond=0))),
        (('acme', 'c'), replace(stored_run(), report_path='c')),
    ],
)
@pytest.mark.parametrize('method', ['get_run', 'cancel_run'])
def test_run_not_found(service, runs, method, lookup, run):
    if run is not None:
        runs.create(run)

    with pytest.raises(ReportNotFoundError):
        getattr(service, method)(*lookup, RUN_ID)


@pytest.mark.parametrize('status', [RunStatus.SUBMITTED, RunStatus.RUNNING])
def test_cancel_run(service, runs, status):
    runs.create(stored_run(status))

    run = service.cancel_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'CANCELLED',
        'createdAt': '2026-11-30T11:00:00Z',
        'finishedAt': '2026-11-30T12:00:00Z',
    }
    assert runs.get('acme', 'd', RUN_ID) == stored_run(
        RunStatus.CANCELLED,
        updated_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        finished_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        version=2,
    )


@pytest.mark.parametrize('status', [s for s in RunStatus if s.is_terminal])
def test_cancel_terminal_run(service, runs, status):
    runs.create(stored_run(status, finished_at=NOW))

    with pytest.raises(RunConflictError):
        service.cancel_run('acme', 'd', RUN_ID)
    assert runs.get('acme', 'd', RUN_ID).status is status


def test_cancel_run_retries_concurrent_update(service, runs):
    runs.create(stored_run())
    runs.conflicts = 2

    assert service.cancel_run('acme', 'd', RUN_ID).status is RunStatus.CANCELLED


def test_cancel_run_gives_up_after_three_attempts(service, runs):
    runs.create(stored_run())
    runs.conflicts = 3

    with pytest.raises(RunConflictError):
        service.cancel_run('acme', 'd', RUN_ID)
    assert runs.get('acme', 'd', RUN_ID).status is RunStatus.SUBMITTED


@pytest.mark.parametrize('method', ['run_sync', 'submit_async'])
def test_invalid_parameters(service, method):
    output = () if method == 'run_sync' else (AsyncFormat.CSV, Compression.GZIP)

    with pytest.raises(InvalidParametersError) as e:
        getattr(service, method)('acme', 's', *output, {'day': 1})

    assert e.value.errors == {
        'body.day': {'details': [{'type': 'type', 'msg': "1 is not of type 'string'"}], 'original': 1},
    }


def test_valid_parameters(service, executor):
    service.run_sync('acme', 's', {'day': '2026-01-01'})

    assert len(executor.calls) == 1
