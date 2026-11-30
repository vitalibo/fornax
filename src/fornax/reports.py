from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path

import yaml
from pydantic import ValidationError

from fornax.models import Report
from fornax.renderer import QueryRenderer, RenderError

REPORT_FILE_SUFFIX = '.yaml'


class ReportLoadError(Exception):
    """Raised when one or more report definitions are invalid; lists every problem found."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__('Invalid report definitions:\n' + '\n'.join(f'  - {error}' for error in errors))


class ReportRegistry:
    """Immutable, path-ordered collection of report definitions."""

    def __init__(self, reports: Iterable[Report]) -> None:
        self._reports: dict[str, Report] = {}
        for report in sorted(reports, key=lambda r: r.path):
            if report.path in self._reports:
                raise ReportLoadError([f'{report.path}: duplicate report path'])
            self._reports[report.path] = report

    @classmethod
    def from_directory(cls, reports_dir: str | Path) -> ReportRegistry:
        root = Path(reports_dir)
        if not root.is_dir():
            raise ReportLoadError([f'{root}: reports directory does not exist'])

        reports, errors = [], []
        for file in sorted(root.rglob(f'*{REPORT_FILE_SUFFIX}')):
            try:
                reports.append(load_report(file, root))
            except ReportLoadError as e:
                errors.extend(e.errors)

        if errors:
            raise ReportLoadError(errors)
        return cls(reports)

    def get(self, path: str) -> Report | None:
        return self._reports.get(path)

    def __iter__(self) -> Iterator[Report]:
        return iter(self._reports.values())

    def __len__(self) -> int:
        return len(self._reports)

    def __contains__(self, path: object) -> bool:
        return path in self._reports


def load_report(file: Path, root: Path) -> Report:
    """Parse a single YAML report; `reportPath` is the path relative to `root` without the suffix."""

    path = file.relative_to(root).with_suffix('').as_posix()
    try:
        data = yaml.safe_load(file.read_text(encoding='utf-8'))
    except yaml.YAMLError as e:
        raise ReportLoadError([f'{path}: invalid YAML: {e}']) from e

    if not isinstance(data, dict):
        raise ReportLoadError([f'{path}: report definition must be a mapping'])
    if 'path' in data:
        raise ReportLoadError([f'{path}: "path" is derived from the file location and must not be set'])

    try:
        report = Report.model_validate({**data, 'path': path})
    except ValidationError as e:
        raise ReportLoadError([f'{path}: {_format_validation_error(e)}']) from e

    try:
        QueryRenderer(report.snowflake)
    except RenderError as e:
        raise ReportLoadError([f'{path}: snowflake: {e}']) from e
    return report


def _format_validation_error(error: ValidationError) -> str:
    return '; '.join(
        f'{".".join(str(loc) for loc in item["loc"]) or "<root>"}: {item["msg"]}' for item in error.errors()
    )
