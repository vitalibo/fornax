import pytest
from pydantic import ValidationError

from fornax.models import Mode, Report, SnowflakeSpec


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
