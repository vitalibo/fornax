"""Render a report's `snowflake` section into a statement with Snowflake SQL API `bindings`.

Jinja2 controls only the SQL structure. Values reach the SQL exclusively through `bind()`, `bind_list()` and
`bind_context()`, each of which emits `?` and a typed binding; any other `{{ ... }}` output is rejected.
Bindings are numbered when a placeholder is written to the output (not when `bind()` is called), so the order of
`bindings` always matches the order of `?` in the SQL, even with `{% set %}` or loops.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from jinja2 import StrictUndefined, Template, TemplateError, pass_context
from jinja2.runtime import Context
from jinja2.sandbox import SandboxedEnvironment

from fornax.models import SessionValue, SnowflakeSpec

QUERY_TAG = 'QUERY_TAG'
_BINDINGS_VAR = '_fornax_bindings'
_CONTEXT_FIELDS = ('warehouse', 'role', 'database_name', 'schema_name')


class RenderError(Exception):
    """The template cannot be rendered with the given parameters (a report definition bug)."""


@dataclass(frozen=True)
class Binding:
    type: str
    value: str | None

    def to_api(self) -> dict[str, str | None]:
        return {'type': self.type, 'value': self.value}


@dataclass(frozen=True)
class Statement:
    sql: str
    bindings: tuple[Binding, ...] = ()
    warehouse: str | None = None
    role: str | None = None
    database: str | None = None
    schema: str | None = None
    session: dict[str, SessionValue] = field(default_factory=dict)

    def bindings_to_api(self) -> dict[str, dict[str, str | None]]:
        """SQL API `bindings`: `{"1": {"type": ..., "value": ...}, "2": ...}`."""

        return {str(i): binding.to_api() for i, binding in enumerate(self.bindings, start=1)}


@dataclass(frozen=True)
class _Placeholder:
    bindings: tuple[Binding, ...]


@pass_context
def _finalize(context: Context, value: Any) -> str:
    if not isinstance(value, _Placeholder):
        raise RenderError(
            f'direct output of {value!r} is not allowed in a query; use bind(), bind_list() or bind_context()'
        )
    context[_BINDINGS_VAR].extend(value.bindings)
    return ', '.join('?' * len(value.bindings))


_QUERY_ENV = SandboxedEnvironment(
    undefined=StrictUndefined, finalize=_finalize, autoescape=False, trim_blocks=True, lstrip_blocks=True
)
_CONTEXT_ENV = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)


class QueryRenderer:
    """Compiles the templates of one report once; `render()` is called per request."""

    def __init__(self, spec: SnowflakeSpec) -> None:
        try:
            self._query = _QUERY_ENV.from_string(spec.query)
            self._context = {
                name: _CONTEXT_ENV.from_string(value)
                for name in _CONTEXT_FIELDS
                if (value := getattr(spec, name)) is not None
            }
            self._session = {
                name: _CONTEXT_ENV.from_string(value) if isinstance(value, str) else value
                for name, value in spec.session.items()
            }
        except TemplateError as e:
            raise RenderError(f'invalid template: {e}') from e

    def render(self, parameters: Mapping[str, Any], tenant_id: str, report_path: str) -> Statement:
        trusted = {'tenant_id': tenant_id}
        bindings: list[Binding] = []

        def bind(name: str) -> _Placeholder:
            return _Placeholder((_binding(name, _parameter(parameters, name)),))

        def bind_list(name: str) -> _Placeholder:
            values = _parameter(parameters, name)
            if not isinstance(values, list) or not values:
                raise RenderError(f'bind_list({name!r}) requires a non-empty array, got {values!r}')
            return _Placeholder(tuple(_binding(name, value) for value in values))

        def bind_context(name: str) -> _Placeholder:
            if name not in trusted:
                raise RenderError(f'unknown context value {name!r}, expected one of: {", ".join(trusted)}')
            return _Placeholder((_binding(name, trusted[name]),))

        try:
            sql = self._query.render(
                {**parameters, 'bind': bind, 'bind_list': bind_list, 'bind_context': bind_context},
                **{_BINDINGS_VAR: bindings},
            )
            context = {name: template.render(trusted) for name, template in self._context.items()}
            session = {
                name: value.render(trusted) if isinstance(value, Template) else value
                for name, value in self._session.items()
            }
        except TemplateError as e:
            raise RenderError(f'cannot render template: {e}') from e

        if not any(name.upper() == QUERY_TAG for name in session):
            session[QUERY_TAG] = f'fornax:{tenant_id}:{report_path}'

        return Statement(
            sql=sql.strip(),
            bindings=tuple(bindings),
            warehouse=context.get('warehouse'),
            role=context.get('role'),
            database=context.get('database_name'),
            schema=context.get('schema_name'),
            session=session,
        )


def _parameter(parameters: Mapping[str, Any], name: str) -> Any:
    if name not in parameters:
        raise RenderError(f'parameter {name!r} is not set; guard optional ones with {{% if {name} is defined %}}')
    return parameters[name]


def _binding(name: str, value: Any) -> Binding:
    match value:
        case None:
            return Binding('TEXT', None)
        case bool():
            return Binding('BOOLEAN', 'true' if value else 'false')
        case int():
            return Binding('FIXED', str(value))
        case float():
            return Binding('REAL', repr(value))
        case str():
            return Binding('TEXT', value)
        case _:
            raise RenderError(f'cannot bind {name!r}: {type(value).__name__} values are not supported')
