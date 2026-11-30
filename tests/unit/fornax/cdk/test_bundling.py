import importlib.metadata
from pathlib import Path
from unittest import mock

import pytest

from fornax.cdk import bundling
from fornax.cdk.bundling import UvLocalBundling, runtime_requirements


def test_runtime_requirements_are_pinned_and_skip_extras():
    def requires(_):
        return ['pydantic>=2', 'pyjwt[crypto]>=2.8', "aws-cdk-lib>=2; extra == 'cdk'", 'jmespath; python_version>"3"']

    versions = {'pydantic': '2.14.4', 'pyjwt': '2.10.1', 'jmespath': '1.1.0'}
    with (
        mock.patch.object(importlib.metadata, 'requires', requires),
        mock.patch.object(importlib.metadata, 'version', versions.__getitem__),
    ):
        assert runtime_requirements() == ['jmespath==1.1.0', 'pydantic==2.14.4', 'pyjwt[crypto]==2.10.1']


def test_runtime_requirements_of_fornax():
    names = {r.split('==')[0] for r in runtime_requirements()}

    assert names == {'aws-lambda-powertools', 'jinja2', 'jsonschema', 'pydantic', 'pyjwt[crypto]', 'pyyaml', 'urllib3'}


@pytest.fixture
def source(tmp_path):
    source = tmp_path / 'source'
    (source / 'fornax').mkdir(parents=True)
    (source / 'fornax' / 'handler.py').write_text('')
    (source / 'reports').mkdir()
    (source / 'reports' / 'customers.yaml').write_text('')
    (source / 'requirements.txt').write_text('pydantic==2.14.4\n')
    return source


def test_uv_local_bundling(source, tmp_path):
    output = tmp_path / 'output'
    output.mkdir()

    def install(command, check):
        assert check
        (output / '.lock').write_text('')
        (output / 'bin').mkdir()
        (output / 'pydantic').mkdir()
        return mock.Mock(args=command)

    with (
        mock.patch.object(bundling.shutil, 'which', return_value='/bin/uv'),
        mock.patch.object(bundling.subprocess, 'run', side_effect=install) as run,
    ):
        assert UvLocalBundling(source).try_bundle(str(output), image=mock.Mock()) is True

    command = run.call_args.args[0]
    assert command[:3] == ['/bin/uv', 'pip', 'install']
    assert command[command.index('--python-platform') + 1] == 'aarch64-manylinux2014'
    assert command[command.index('--python-version') + 1] == '3.14'
    assert command[command.index('--target') + 1] == str(output)
    assert command[command.index('--requirement') + 1] == str(source / 'requirements.txt')
    assert sorted(p.relative_to(output).as_posix() for p in output.rglob('*')) == [
        'fornax',
        'fornax/handler.py',
        'pydantic',
        'reports',
        'reports/customers.yaml',
    ]


def test_uv_local_bundling_without_uv_falls_back_to_docker(source, tmp_path):
    with mock.patch.object(bundling.shutil, 'which', return_value=None):
        assert UvLocalBundling(source).try_bundle(str(tmp_path), image=mock.Mock()) is False


def test_lambda_code_stages_sources(tmp_path):
    reports = tmp_path / 'reports'
    (reports / 'sales').mkdir(parents=True)
    (reports / 'sales' / 'summary.yaml').write_text('')
    (reports / '.hidden').write_text('')

    with mock.patch.object(bundling.lambda_.Code, 'from_asset') as from_asset:
        bundling.lambda_code(reports)

    source = Path(from_asset.call_args.args[0])
    assert (source / 'fornax' / 'handler.py').is_file()
    assert not (source / 'fornax' / 'cdk').exists()
    assert (source / 'reports' / 'sales' / 'summary.yaml').is_file()
    assert not (source / 'reports' / '.hidden').exists()
    assert (source / 'requirements.txt').read_text().splitlines() == runtime_requirements()
