"""Request body validation against a report's JSON Schema (Draft 2020-12), with errors keyed by field path."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from jsonschema import Draft202012Validator, ValidationError
from jsonschema.exceptions import SchemaError

BODY = 'body'


class InvalidSchemaError(ValueError):
    """The report's `parameters` is not a valid JSON Schema."""


class JsonSchemaValidator:
    def __init__(self, schema: dict[str, Any]) -> None:
        check_schema(schema)
        self._validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)

    def validate(self, instance: Any) -> dict[str, Any]:
        """Return `{"body.<path>": {"details": [{"type", "msg"}], "original": ...}}`; empty when valid."""

        errors: dict[str, Any] = {}
        for error in sorted(self._validator.iter_errors(instance), key=lambda e: list(map(str, e.absolute_path))):
            for location, type_, msg, original in _flatten(error):
                entry = errors.setdefault(location, {'details': [], 'original': original})
                detail = {'type': type_, 'msg': msg}
                if detail not in entry['details']:
                    entry['details'].append(detail)
        return errors


def check_schema(schema: dict[str, Any]) -> None:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        location = '/'.join(map(str, e.absolute_path)) or '<root>'
        raise InvalidSchemaError(f'invalid JSON Schema at {location}: {e.message}') from e
    if schema.get('type', 'object') != 'object':
        raise InvalidSchemaError('the root type must be "object", parameters are passed as a JSON object')


def _flatten(error: ValidationError) -> Iterator[tuple[str, str, str, Any]]:
    """Point `required` / `additionalProperties` errors at the offending property instead of its parent object."""

    path = [str(part) for part in error.absolute_path]
    instance = error.instance
    if error.validator == 'required' and isinstance(instance, dict):
        for name in error.validator_value:
            if name not in instance:
                yield _location([*path, name]), 'required', f'{name!r} is a required property', None
    elif error.validator == 'additionalProperties' and isinstance(instance, dict):
        for name in _additional_properties(error.schema, instance):
            msg = f'Additional property {name!r} is not allowed'
            yield _location([*path, name]), 'additionalProperties', msg, instance[name]
    else:
        yield _location(path), str(error.validator), error.message, instance


def _additional_properties(schema: dict[str, Any], instance: dict[str, Any]) -> list[str]:
    properties = schema.get('properties', {})
    patterns = list(schema.get('patternProperties', {}))
    return [
        name
        for name in instance
        if name not in properties and not any(re.search(pattern, name) for pattern in patterns)
    ]


def _location(path: list[str]) -> str:
    return '.'.join([BODY, *path])
