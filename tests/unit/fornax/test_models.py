from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from fornax.models import AsyncFormat, Compression, Mode, Report, Run, RunStatus, SnowflakeSpec


def make_report(**overrides):
    return Report.model_validate({'path': 'sales/summary', 'snowflake': {'query': 'SELECT 1'}} | overrides)


def test_report_defaults():
    report = make_report()

    assert not report.description
    assert report.modes == (Mode.SYNC, Mode.ASYNC)
    assert report.audience is None
    assert report.parameters == {}
    assert report.snowflake == SnowflakeSpec(query='SELECT 1')


def test_snowflake_spec_full():
    spec = SnowflakeSpec.model_validate({
        'query': 'SELECT 1',
        'warehouse': 'WH',
        'role': 'ROLE',
        'database': 'DB',
        'schema': 'TENANT_{{ tenant_id }}',
        'timeout': 1800,
        'session': {'TIMEZONE': 'UTC', 'WEEK_START': 1, 'QUOTED_IDENTIFIERS_IGNORE_CASE': True},
    })

    assert spec.database_name == 'DB'
    assert spec.schema_name == 'TENANT_{{ tenant_id }}'
    assert spec.session == {'TIMEZONE': 'UTC', 'WEEK_START': 1, 'QUOTED_IDENTIFIERS_IGNORE_CASE': True}


@pytest.mark.parametrize('path', ['customers', 'sales/summary', 'a/b-c/d_e/F1'])
def test_report_valid_path(path):
    assert make_report(path=path).path == path


@pytest.mark.parametrize(
    ('path', 'message'),
    [
        ('sales/sync', 'reserved'),
        ('async', 'reserved'),
        ('sales//summary', 'invalid path segment'),
        ('sales/{id}', 'invalid path segment'),
        ('sales summary', 'invalid path segment'),
        ('', 'invalid path segment'),
    ],
)
def test_report_invalid_path(path, message):
    with pytest.raises(ValidationError, match=message):
        make_report(path=path)


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'modes': []}, 'must not be empty'),
        ({'modes': ['sync', 'sync']}, 'must not contain duplicates'),
        ({'modes': ['batch']}, "Input should be 'sync' or 'async'"),
        ({'audience': []}, 'must not be empty'),
        ({'audience': ['acme', 'acme']}, 'must not contain duplicates'),
        ({'audience': ['acme corp']}, 'should match pattern'),
        ({'unknown': 1}, 'Extra inputs are not permitted'),
        ({'snowflake': {'query': '  '}}, 'at least 1 character'),
        ({'snowflake': {'query': 'SELECT 1', 'timeout': 0}}, 'greater than 0'),
        ({'snowflake': {'query': 'SELECT 1', 'extra': 1}}, 'Extra inputs are not permitted'),
        ({'snowflake': None}, 'valid dictionary'),
        ({'parameters': {'type': 'objec'}}, 'invalid JSON Schema at type'),
        ({'parameters': {'type': 'array'}}, 'root type must be "object"'),
        ({'parameters': {'properties': {'a': {'minLength': -1}}}}, 'invalid JSON Schema at properties/a/minLength'),
    ],
)
def test_report_invalid(overrides, message):
    with pytest.raises(ValidationError, match=message):
        make_report(**overrides)


@pytest.mark.parametrize(
    ('audience', 'tenant_id', 'expected'),
    [
        (None, 'acme', True),
        (['acme', 'globex'], 'acme', True),
        (['globex'], 'acme', False),
    ],
)
def test_report_is_visible_to(audience, tenant_id, expected):
    assert make_report(audience=audience).is_visible_to(tenant_id) is expected


def test_report_is_immutable():
    report = make_report()

    with pytest.raises(ValidationError, match='frozen'):
        report.description = 'changed'


@pytest.mark.parametrize(
    ('status', 'terminal'),
    [
        (RunStatus.SUBMITTED, False),
        (RunStatus.RUNNING, False),
        (RunStatus.COMPLETED, True),
        (RunStatus.FAILED, True),
        (RunStatus.CANCELLED, True),
        (RunStatus.EXPIRED, True),
    ],
)
def test_run_status_is_terminal(status, terminal):
    assert status.is_terminal is terminal


def test_run_to_response_uses_camel_case_and_skips_missing_fields():
    run = Run(
        run_id=UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a'),
        status=RunStatus.COMPLETED,
        created_at=datetime(2026, 11, 26, 0, 15, tzinfo=UTC),
        finished_at=datetime(2026, 11, 26, 0, 16, 42, tzinfo=UTC),
        links=('https://a', 'https://b'),
    )

    assert run.to_response() == {
        'runId': '019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a',
        'status': 'COMPLETED',
        'createdAt': '2026-11-26T00:15:00Z',
        'finishedAt': '2026-11-26T00:16:42Z',
        'links': ['https://a', 'https://b'],
    }


def test_async_compressions_defaults():
    assert {fmt: fmt.compressions[0] for fmt in AsyncFormat} == {
        AsyncFormat.CSV: Compression.GZIP,
        AsyncFormat.JSON: Compression.GZIP,
        AsyncFormat.PARQUET: Compression.SNAPPY,
    }
    assert AsyncFormat.CSV.compressions == (Compression.GZIP, Compression.ZSTD, Compression.NONE)
    assert AsyncFormat.JSON.compressions == AsyncFormat.CSV.compressions
    assert AsyncFormat.PARQUET.compressions == (Compression.SNAPPY, Compression.NONE)
