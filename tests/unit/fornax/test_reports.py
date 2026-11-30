from pathlib import Path

import pytest

from fornax.models import Mode
from fornax.reports import ReportLoadError, ReportRegistry

MINIMAL = 'snowflake:\n  query: SELECT 1\n'


@pytest.fixture
def reports_dir(tmp_path):
    def write(relative: str, content: str = MINIMAL) -> Path:
        file = tmp_path / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding='utf-8')
        return file

    write.root = tmp_path
    return write


def test_from_directory_derives_paths_and_sorts(reports_dir):
    reports_dir('sales/summary.yaml')
    reports_dir('customers.yaml', 'modes: [sync]\nsnowflake:\n  query: SELECT 1\n')
    reports_dir('a/b/c.yaml')

    registry = ReportRegistry.from_directory(reports_dir.root)

    assert [r.path for r in registry] == ['a/b/c', 'customers', 'sales/summary']
    assert len(registry) == 3
    assert 'customers' in registry
    assert registry.get('customers').modes == (Mode.SYNC,)
    assert registry.get('unknown') is None


def test_from_directory_ignores_other_files(reports_dir):
    reports_dir('customers.yaml')
    reports_dir('README.md', '# not a report')
    reports_dir('legacy.yml', 'not: a report')

    assert [r.path for r in ReportRegistry.from_directory(reports_dir.root)] == ['customers']


def test_from_directory_empty(reports_dir):
    assert len(ReportRegistry.from_directory(reports_dir.root)) == 0


def test_from_directory_missing(tmp_path):
    with pytest.raises(ReportLoadError, match='does not exist'):
        ReportRegistry.from_directory(tmp_path / 'missing')


def test_from_directory_collects_all_errors(reports_dir):
    reports_dir('ok.yaml')
    reports_dir('broken.yaml', 'snowflake: [unclosed')
    reports_dir('scalar.yaml', 'just a string')
    reports_dir('no_query.yaml', 'description: x\n')
    reports_dir('sales/sync.yaml')
    reports_dir('with_path.yaml', 'path: other\nsnowflake:\n  query: SELECT 1\n')

    with pytest.raises(ReportLoadError) as e:
        ReportRegistry.from_directory(reports_dir.root)

    errors = e.value.errors
    assert len(errors) == 5
    assert errors[0].startswith('broken: invalid YAML')
    assert errors[1] == 'no_query: snowflake: Field required'
    assert errors[2].startswith("sales/sync: path: Value error, path segment 'sync' is reserved")
    assert errors[3] == 'scalar: report definition must be a mapping'
    assert errors[4].startswith('with_path: "path" is derived')
    assert 'Invalid report definitions:\n  - broken' in str(e.value)


def test_registry_rejects_duplicates(reports_dir):
    reports_dir('customers.yaml')
    report = ReportRegistry.from_directory(reports_dir.root).get('customers')

    with pytest.raises(ReportLoadError, match='duplicate report path'):
        ReportRegistry([report, report])


def test_example_reports_are_valid():
    registry = ReportRegistry.from_directory(Path(__file__).parents[3] / 'examples' / 'reports')

    assert [r.path for r in registry] == ['customers', 'inventory/snapshot', 'sales/daily', 'sales/summary']


def test_from_directory_rejects_invalid_templates(reports_dir):
    reports_dir('bad_query.yaml', 'snowflake:\n  query: "SELECT {% if %}"\n')
    reports_dir('bad_schema.yaml', 'snowflake:\n  query: SELECT 1\n  schema: "T_{{ tenant_id"\n')

    with pytest.raises(ReportLoadError) as e:
        ReportRegistry.from_directory(reports_dir.root)

    assert [error.split(': invalid template')[0] for error in e.value.errors] == [
        'bad_query: snowflake',
        'bad_schema: snowflake',
    ]
