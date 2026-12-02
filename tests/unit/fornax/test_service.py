from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from fornax.exports import ExportsNotConfiguredError, ExportTarget
from fornax.models import AsyncFormat, Compression, Report, RunStatus
from fornax.renderer import Binding
from fornax.reports import ReportRegistry
from fornax.runs import ExportFile, RunRecord
from fornax.service import (
    ExportService,
    InvalidParametersError,
    ReportNotFoundError,
    RunConflictError,
    RunNotStoredError,
)
from fornax.snowflake import Column, ResultSet, SnowflakeUnavailableError, StatementFailedError, StatementNotFoundError
from tests.unit.fornax.fakes import FakeExecutor, FakeRunRepository, FakeS3

NOW = datetime(2026, 11, 30, 12, 0, 0, 123456, tzinfo=UTC)
RUN_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')
EXPORTS = ExportTarget('fornax-exports', 'FORNAX_S3_INT', FakeS3())
PREFIX = f'acme/d/{RUN_ID}/'
SIGNED = 'https://fornax-exports.s3.example/{}?op=get_object&expires=86400'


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


def copy_output(*files):
    columns = (Column('FILE_NAME', 'text'), Column('FILE_SIZE', 'fixed', 0), Column('ROW_COUNT', 'fixed', 0))
    return ResultSet(columns, [list(f) for f in files])


def test_get_run_still_running(service, runs, executor):
    runs.create(stored_run(RunStatus.SUBMITTED, statement_handle='h'))

    run = service.get_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'RUNNING',
        'createdAt': '2026-11-30T11:00:00Z',
        'updatedAt': '2026-11-30T12:00:00Z',
    }
    assert executor.polled == ['h']
    assert runs.get('acme', 'd', RUN_ID).version == 2


def test_get_run_unchanged_status_is_not_stored(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))

    run = service.get_run('acme', 'd', RUN_ID)

    assert run.updated_at == datetime(2026, 11, 30, 11, tzinfo=UTC)
    assert runs.get('acme', 'd', RUN_ID).version == 1
    assert executor.polled == ['h']


def test_get_run_completed(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = copy_output(['data_0_0_0.csv.gz', 1024, 10], ['data_0_1_0.csv.gz', 512, 5])

    run = service.get_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'COMPLETED',
        'createdAt': '2026-11-30T11:00:00Z',
        'finishedAt': '2026-11-30T12:00:00Z',
        'expiresAt': '2026-12-07T11:00:00Z',
        'links': [SIGNED.format(f'{PREFIX}data_0_0_0.csv.gz'), SIGNED.format(f'{PREFIX}data_0_1_0.csv.gz')],
    }
    stored = runs.get('acme', 'd', RUN_ID)
    assert stored.files == (
        ExportFile(f'{PREFIX}data_0_0_0.csv.gz', 1024, 10),
        ExportFile(f'{PREFIX}data_0_1_0.csv.gz', 512, 5),
    )
    assert (stored.status, stored.finished_at, stored.version) == (RunStatus.COMPLETED, NOW.replace(microsecond=0), 2)


def test_get_run_completed_without_rows(service, runs, executor):
    runs.create(stored_run(RunStatus.SUBMITTED, statement_handle='h'))
    executor.poll_result = copy_output()

    assert service.get_run('acme', 'd', RUN_ID).links == ()


def test_get_completed_run_signs_links_without_polling(service, runs, executor):
    files = (ExportFile(f'{PREFIX}data_0_0_0.parquet', 1, 1),)
    runs.create(stored_run(RunStatus.COMPLETED, statement_handle='h', finished_at=NOW, files=files))

    assert service.get_run('acme', 'd', RUN_ID).links == (SIGNED.format(f'{PREFIX}data_0_0_0.parquet'),)
    assert not executor.polled


def test_get_run_failed(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = StatementFailedError('000630', '57014', 'Statement reached its statement timeout', 'h')

    run = service.get_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'FAILED',
        'createdAt': '2026-11-30T11:00:00Z',
        'finishedAt': '2026-11-30T12:00:00Z',
        'errors': {'runtime': {'details': [{'type': 'timeout', 'msg': 'Query execution timed out'}]}},
    }
    assert runs.get('acme', 'd', RUN_ID).status is RunStatus.FAILED


def test_get_run_expired_in_snowflake(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = StatementNotFoundError('Statement h not found')

    run = service.get_run('acme', 'd', RUN_ID)

    assert (run.status, run.finished_at) == (RunStatus.EXPIRED, NOW.replace(microsecond=0))
    assert runs.get('acme', 'd', RUN_ID).status is RunStatus.EXPIRED


def test_get_run_returns_concurrently_stored_state(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = copy_output(['data_0_0_0.csv.gz', 1, 1])
    runs.conflicts = 1

    run = service.get_run('acme', 'd', RUN_ID)

    assert run.status is RunStatus.RUNNING
    assert runs.get('acme', 'd', RUN_ID).version == 1


def test_get_run_snowflake_unavailable(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = SnowflakeUnavailableError('down')

    with pytest.raises(SnowflakeUnavailableError):
        service.get_run('acme', 'd', RUN_ID)
    assert runs.get('acme', 'd', RUN_ID).version == 1


@pytest.mark.parametrize(
    'run',
    [
        stored_run(RunStatus.SUBMITTED),
        stored_run(RunStatus.CANCELLED, statement_handle='h', finished_at=NOW),
        stored_run(RunStatus.FAILED, statement_handle='h', finished_at=NOW),
    ],
)
def test_get_run_without_polling(service, runs, executor, run):
    runs.create(run)

    assert service.get_run('acme', 'd', RUN_ID).status is run.status
    assert not executor.polled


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


CANCELLED_IN_SNOWFLAKE = StatementFailedError('000604', '57014', 'SQL execution canceled', 'h')


@pytest.mark.parametrize('poll_result', [None, CANCELLED_IN_SNOWFLAKE])
def test_cancel_run_in_snowflake(service, runs, executor, poll_result):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.poll_result = poll_result

    run = service.cancel_run('acme', 'd', RUN_ID)

    assert run.to_response() == {
        'runId': str(RUN_ID),
        'status': 'CANCELLED',
        'createdAt': '2026-11-30T11:00:00Z',
        'finishedAt': '2026-11-30T12:00:00Z',
    }
    assert (executor.cancelled, executor.polled) == (['h'], ['h'])
    stored = runs.get('acme', 'd', RUN_ID)
    assert (stored.status, stored.errors, stored.version) == (RunStatus.CANCELLED, None, 2)


@pytest.mark.parametrize(
    ('snowflake', 'status'),
    [
        ((None, 'completed'), RunStatus.COMPLETED),
        ((StatementFailedError('000000', '', 'already finished', 'h'), 'completed'), RunStatus.COMPLETED),
        ((None, StatementFailedError('100038', '22018', 'Numeric value is not recognized', 'h')), RunStatus.FAILED),
        ((None, StatementNotFoundError('gone')), RunStatus.EXPIRED),
        ((StatementNotFoundError('Statement h not found'), None), RunStatus.EXPIRED),
    ],
)
def test_cancel_run_that_finished_first(service, runs, executor, snowflake, status):
    """`snowflake` is what cancel raises and what the follow-up poll returns."""

    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.cancel_error, poll_result = snowflake
    executor.poll_result = copy_output(['data_0_0_0.csv.gz', 1, 1]) if poll_result == 'completed' else poll_result

    with pytest.raises(RunConflictError):
        service.cancel_run('acme', 'd', RUN_ID)

    stored = runs.get('acme', 'd', RUN_ID)
    assert (stored.status, stored.finished_at, stored.version) == (status, NOW.replace(microsecond=0), 2)


def test_cancel_run_completed_first_keeps_files(service, runs, executor):
    runs.create(stored_run(RunStatus.SUBMITTED, statement_handle='h'))
    executor.poll_result = copy_output(['data_0_0_0.csv.gz', 1024, 10])

    with pytest.raises(RunConflictError):
        service.cancel_run('acme', 'd', RUN_ID)

    assert runs.get('acme', 'd', RUN_ID).files == (ExportFile(f'{PREFIX}data_0_0_0.csv.gz', 1024, 10),)
    assert service.get_run('acme', 'd', RUN_ID).links == (SIGNED.format(f'{PREFIX}data_0_0_0.csv.gz'),)


def test_cancel_run_snowflake_unavailable(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    executor.cancel_error = SnowflakeUnavailableError('down')

    with pytest.raises(SnowflakeUnavailableError):
        service.cancel_run('acme', 'd', RUN_ID)
    assert runs.get('acme', 'd', RUN_ID).version == 1


def test_cancel_run_retries_cancel_after_conflict(service, runs, executor):
    runs.create(stored_run(RunStatus.RUNNING, statement_handle='h'))
    runs.conflicts = 1

    assert service.cancel_run('acme', 'd', RUN_ID).status is RunStatus.CANCELLED
    assert executor.cancelled == ['h', 'h']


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
