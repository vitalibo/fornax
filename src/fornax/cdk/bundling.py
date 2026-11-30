"""Lambda package: the `fornax` runtime modules, YAML reports and arm64 wheels of the runtime dependencies."""

from __future__ import annotations

import importlib.metadata
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from pathlib import Path

import jsii
from aws_cdk import BundlingOptions, DockerImage, ILocalBundling
from aws_cdk import aws_lambda as lambda_

import fornax

DISTRIBUTION = 'fornax-api'
PACKAGED_REPORTS_DIR = 'reports'
REQUIREMENTS_FILE = 'requirements.txt'
PYTHON_VERSION = '3.14'
PLATFORM = 'aarch64-manylinux2014'

_REQUIREMENT_NAME = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?')


def runtime_requirements(distribution: str = DISTRIBUTION) -> list[str]:
    """Runtime (non-extra) dependencies of `distribution`, pinned to the versions installed for synth."""

    requirements = []
    for requirement in importlib.metadata.requires(distribution) or []:
        if re.search(r';.*\bextra\s*==', requirement):
            continue
        match = _REQUIREMENT_NAME.match(requirement)
        if match is None:
            raise ValueError(f'Cannot parse requirement {requirement!r}')
        name, extras = match.group(1), match.group(2) or ''
        requirements.append(f'{name}{extras}=={importlib.metadata.version(name)}')
    return sorted(requirements)


def lambda_code(reports_dir: Path) -> lambda_.Code:
    """Stage sources + reports + pinned requirements, then install arm64 wheels with uv (or Docker as a fallback).

    The asset hash is computed from the staged sources (requirements are pinned), so bundling runs only on change.
    """

    source = Path(tempfile.mkdtemp(prefix='fornax-lambda-'))
    shutil.copytree(
        Path(fornax.__file__).parent,
        source / 'fornax',
        ignore=shutil.ignore_patterns('cdk', '__pycache__', '*.pyc'),
    )
    shutil.copytree(reports_dir, source / PACKAGED_REPORTS_DIR, ignore=shutil.ignore_patterns('.*'))
    (source / REQUIREMENTS_FILE).write_text('\n'.join(runtime_requirements()) + '\n', encoding='utf-8')

    return lambda_.Code.from_asset(
        str(source),
        bundling=BundlingOptions(
            image=DockerImage.from_registry(f'public.ecr.aws/sam/build-python{PYTHON_VERSION}'),
            platform='linux/arm64',
            command=[
                'bash',
                '-c',
                (
                    f'pip install --no-compile --only-binary=:all: -r {REQUIREMENTS_FILE} -t /asset-output'
                    f' && cp -r fornax {PACKAGED_REPORTS_DIR} /asset-output'
                ),
            ],
            local=UvLocalBundling(source),
        ),
    )


@jsii.implements(ILocalBundling)
class UvLocalBundling:
    def __init__(self, source: Path) -> None:
        self._source = source

    def try_bundle(
        self,
        output_dir: str,
        *,
        image: DockerImage,  # ruff: ignore[unused-method-argument]
        **kwargs: object,
    ) -> bool:
        uv = shutil.which('uv')
        if uv is None:
            return False

        subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
            [
                uv,
                'pip',
                'install',
                '--quiet',
                '--no-compile',
                '--only-binary',
                ':all:',
                '--python-platform',
                PLATFORM,
                '--python-version',
                PYTHON_VERSION,
                '--target',
                output_dir,
                '--requirement',
                str(self._source / REQUIREMENTS_FILE),
            ],
            check=True,
        )
        output = Path(output_dir)
        (output / '.lock').unlink(missing_ok=True)  # uv's lock file for the target directory
        shutil.rmtree(output / 'bin', ignore_errors=True)  # console scripts are of no use in Lambda
        for name in ('fornax', PACKAGED_REPORTS_DIR):
            shutil.copytree(self._source / name, output / name)
        return True
