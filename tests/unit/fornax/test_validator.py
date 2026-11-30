import pytest

from fornax.validator import InvalidSchemaError, JsonSchemaValidator, check_schema

SCHEMA = {
    'type': 'object',
    'required': ['start_date', 'end_date'],
    'additionalProperties': False,
    'properties': {
        'start_date': {'type': 'string', 'format': 'date'},
        'end_date': {'type': 'string', 'format': 'date'},
        'region': {'type': 'string', 'enum': ['US', 'EU', 'APAC']},
        'regions': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
        'filter': {
            'type': 'object',
            'required': ['name'],
            'properties': {'name': {'type': 'string'}},
            'patternProperties': {'^x-': {}},
            'additionalProperties': False,
        },
    },
}


def entry(type_, msg, original):
    return {'details': [{'type': type_, 'msg': msg}], 'original': original}


@pytest.fixture
def validator():
    return JsonSchemaValidator(SCHEMA)


def test_valid(validator):
    assert validator.validate({'start_date': '2026-01-01', 'end_date': '2026-01-02', 'region': 'EU'}) == {}


def test_required_points_at_missing_property(validator):
    assert validator.validate({'end_date': '2026-01-02'}) == {
        'body.start_date': entry('required', "'start_date' is a required property", None),
    }


def test_multiple_errors(validator):
    errors = validator.validate({'start_date': '2026-13-01', 'region': 'MARS', 'regions': [], 'extra': 1})

    assert errors == {
        'body.end_date': entry('required', "'end_date' is a required property", None),
        'body.extra': entry('additionalProperties', "Additional property 'extra' is not allowed", 1),
        'body.region': entry('enum', "'MARS' is not one of ['US', 'EU', 'APAC']", 'MARS'),
        'body.regions': entry('minItems', '[] should be non-empty', []),
        'body.start_date': entry('format', "'2026-13-01' is not a 'date'", '2026-13-01'),
    }


def test_nested_paths(validator):
    errors = validator.validate({
        'start_date': '2026-01-01',
        'end_date': '2026-01-02',
        'regions': ['US', 1],
        'filter': {'x-trace': 1, 'other': True},
    })

    assert errors == {
        'body.filter.name': entry('required', "'name' is a required property", None),
        'body.filter.other': entry('additionalProperties', "Additional property 'other' is not allowed", True),
        'body.regions.1': entry('type', "1 is not of type 'string'", 1),
    }


def test_empty_schema_accepts_any_object():
    assert JsonSchemaValidator({}).validate({'anything': [1, 2]}) == {}


@pytest.mark.parametrize(
    ('schema', 'message'),
    [
        ({'type': 'objec'}, 'invalid JSON Schema at type'),
        ({'type': 'string'}, 'root type must be "object"'),
        ({'required': 'start_date'}, 'invalid JSON Schema at required'),
    ],
)
def test_check_schema(schema, message):
    with pytest.raises(InvalidSchemaError, match=message):
        check_schema(schema)
