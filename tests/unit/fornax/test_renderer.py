import pytest

from fornax.models import SnowflakeSpec
from fornax.renderer import Binding, QueryRenderer, RenderError


def render(query, parameters=None, tenant_id='acme', **spec):
    renderer = QueryRenderer(SnowflakeSpec.model_validate({'query': query} | spec))
    return renderer.render(parameters or {}, tenant_id, 'sales/summary')


def test_bindings_and_placeholders():
    statement = render(
        'SELECT * FROM t WHERE tenant_id = {{ bind_context("tenant_id") }} AND d >= {{ bind("start") }}::date',
        {'start': '2026-01-01'},
    )

    assert statement.sql == 'SELECT * FROM t WHERE tenant_id = ? AND d >= ?::date'
    assert statement.bindings_to_api() == {
        '1': {'type': 'TEXT', 'value': 'acme'},
        '2': {'type': 'TEXT', 'value': '2026-01-01'},
    }


@pytest.mark.parametrize(
    ('value', 'binding'),
    [
        ('x', Binding('TEXT', 'x')),
        ("it's; DROP TABLE t", Binding('TEXT', "it's; DROP TABLE t")),
        (42, Binding('FIXED', '42')),
        (-1.5, Binding('REAL', '-1.5')),
        (True, Binding('BOOLEAN', 'true')),
        (False, Binding('BOOLEAN', 'false')),
        (None, Binding('TEXT', None)),
    ],
)
def test_binding_types(value, binding):
    assert render('{{ bind("v") }}', {'v': value}).bindings == (binding,)


def test_bind_list():
    statement = render('x IN ({{ bind_list("ids") }}) AND y = {{ bind("y") }}', {'ids': [1, 2, 3], 'y': 'a'})

    assert statement.sql == 'x IN (?, ?, ?) AND y = ?'
    assert [b.value for b in statement.bindings] == ['1', '2', '3', 'a']


def test_bindings_follow_output_order_not_call_order():
    statement = render('{% set a = bind("a") %}b = {{ bind("b") }}, a = {{ a }}, a again = {{ a }}', {'a': 1, 'b': 2})

    assert statement.sql == 'b = ?, a = ?, a again = ?'
    assert [b.value for b in statement.bindings] == ['2', '1', '1']


def test_unused_bind_is_not_emitted():
    statement = render('{% set unused = bind("a") %}SELECT 1', {'a': 1})

    assert statement.sql == 'SELECT 1'
    assert statement.bindings == ()


def test_structural_logic():
    query = """SELECT 1
WHERE 1 = 1
{% if region is defined %}
  AND region = {{ bind('region') }}
{% endif %}
{% for c in columns %}
  AND {{ bind('flag') }}
{% endfor %}"""

    assert render(query, {'columns': ['a', 'b'], 'flag': True}).sql == 'SELECT 1\nWHERE 1 = 1\n  AND ?\n  AND ?'
    assert render(query, {'region': 'EU', 'columns': []}).sql == 'SELECT 1\nWHERE 1 = 1\n  AND region = ?'


@pytest.mark.parametrize(
    ('query', 'parameters', 'message'),
    [
        ('{{ region }}', {'region': 'EU'}, "direct output of 'EU' is not allowed"),
        ('{{ "literal" }}', {}, "direct output of 'literal' is not allowed"),
        ('{{ bind("missing") }}', {}, "parameter 'missing' is not set"),
        ('{% if region %}x{% endif %}', {}, "'region' is undefined"),
        ('{{ bind_list("ids") }}', {'ids': []}, 'requires a non-empty array'),
        ('{{ bind_list("ids") }}', {'ids': 'a'}, 'requires a non-empty array'),
        ('{{ bind("v") }}', {'v': [1]}, 'list values are not supported'),
        ('{{ bind("v") }}', {'v': {'a': 1}}, 'dict values are not supported'),
        ('{{ bind_list("v") }}', {'v': [[1]]}, 'list values are not supported'),
        ('{{ bind_context("user") }}', {}, "unknown context value 'user'"),
        ('{{ bind.__globals__ }}', {}, 'direct output of Undefined is not allowed'),
        ('{{ bind.__globals__["os"] }}', {}, 'cannot render template'),
    ],
)
def test_render_errors(query, parameters, message):
    with pytest.raises(RenderError, match=message):
        render(query, parameters)


def test_client_cannot_spoof_tenant_id():
    statement = render('{{ bind_context("tenant_id") }}', {'tenant_id': 'globex'})

    assert statement.bindings == (Binding('TEXT', 'acme'),)


@pytest.mark.parametrize('query', ['{% if %}', '{{ bind( }}', '{% for x in y %}'])
def test_invalid_query_syntax(query):
    with pytest.raises(RenderError, match='invalid template'):
        QueryRenderer(SnowflakeSpec(query=query))


def test_invalid_context_syntax():
    with pytest.raises(RenderError, match='invalid template'):
        QueryRenderer(SnowflakeSpec.model_validate({'query': 'SELECT 1', 'schema': 'T_{{ tenant_id'}))


def test_context_fields_interpolate_tenant_id():
    statement = render(
        'SELECT 1',
        warehouse='WH_{{ tenant_id }}',
        role='ROLE_{{ tenant_id | upper }}',
        database='DB',
        schema='TENANT_{{ tenant_id }}',
        session={'TIMEZONE': 'UTC', 'TAG': 'x-{{ tenant_id }}', 'WEEK_START': 1, 'FLAG': True},
    )

    assert (statement.warehouse, statement.role, statement.database, statement.schema) == (
        'WH_acme',
        'ROLE_ACME',
        'DB',
        'TENANT_acme',
    )
    assert statement.session == {
        'TIMEZONE': 'UTC',
        'TAG': 'x-acme',
        'WEEK_START': 1,
        'FLAG': True,
        'QUERY_TAG': 'fornax:acme:sales/summary',
    }


def test_context_fields_default_to_none():
    statement = render('SELECT 1')

    assert (statement.warehouse, statement.role, statement.database, statement.schema) == (None, None, None, None)
    assert statement.session == {'QUERY_TAG': 'fornax:acme:sales/summary'}


@pytest.mark.parametrize('name', ['QUERY_TAG', 'query_tag'])
def test_query_tag_can_be_overridden(name):
    assert render('SELECT 1', session={name: 'custom'}).session == {name: 'custom'}


def test_context_field_undefined_variable():
    with pytest.raises(RenderError, match="'region' is undefined"):
        render('SELECT 1', schema='{{ region }}')
