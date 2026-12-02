import base64
import json
from http import HTTPStatus
from unittest import mock

import pytest

from fornax.exports import ExportTarget
from fornax.handler import create_app, handle
from fornax.models import Report
from fornax.reports import ReportRegistry
from fornax.service import ExportService
from fornax.snowflake import (
    Column,
    ResultSet,
    ResultTooLargeError,
    SnowflakeUnavailableError,
    StatementFailedError,
    StatementTimeoutError,
)
from tests.unit.fornax.fakes import FakeExecutor, FakeRunRepository, FakeS3

RUN_ID = '019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a'
EXPORTS = ExportTarget('fornax-exports', 'FORNAX_S3_INT', FakeS3())


def make_registry():
    return ReportRegistry(
        Report.model_validate({'path': path, 'snowflake': {'query': 'SELECT 1'}} | extra)
        for path, extra in [
            ('customers', {}),
            (
                'sales/summary',
                {'description': 'Sales', 'parameters': {'type': 'object', 'required': ['day']}, 'audience': ['acme']},
            ),
            ('sales/daily', {'modes': ['sync']}),
            ('inventory/snapshot', {'modes': ['async']}),
            ('secret', {'audience': ['globex']}),
        ]
    )


class Client:
    def __init__(self, tenant='acme', service=None, executor=None):
        registry = make_registry()
        self.executor = executor or FakeExecutor()
        self.runs = FakeRunRepository()
        service = service or ExportService(registry, self.executor, self.runs, EXPORTS)
        self.app = create_app(registry, service)
        self.tenant = tenant

    def request(self, method, path, query=None, body=None, headers=None):
        headers = ({'X-Tenant-Id': self.tenant} if self.tenant is not None else {}) | (headers or {})
        event = {
            'httpMethod': method,
            'path': path,
            'resource': path,
            'queryStringParameters': query,
            'multiValueQueryStringParameters': {k: [v] for k, v in query.items()} if query else None,
            'headers': headers or {},
            'multiValueHeaders': {k: [v] for k, v in (headers or {}).items()},
            'body': body,
            'isBase64Encoded': False,
            'requestContext': {'requestId': 'gw-request-id', 'stage': 'v1'},
        }
        response = handle(self.app, event, None)
        headers = {k: v[0] for k, v in response['multiValueHeaders'].items()}
        content = json.loads(response['body']) if headers['Content-Type'] == 'application/json' else response['body']
        return response['statusCode'], headers, content


@pytest.fixture
def invoke():
    return Client().request


def error_body(status, errors=None):
    return error(status, HTTPStatus(status).phrase, errors)


def error(status, message, errors=None, request_id='gw-request-id'):
    body = {'status': status, 'message': message}
    if errors:
        body['errors'] = errors
    return body | {'requestId': request_id}


def field(location, type_, msg, original):
    return {location: {'details': [{'type': type_, 'msg': msg}], 'original': original}}


def test_list_reports(invoke):
    status, headers, body = invoke('GET', '/reports')

    assert status == 200
    assert headers['X-Request-Id'] == 'gw-request-id'
    assert body == {
        'reports': [
            {'path': 'customers', 'description': '', 'modes': ['sync', 'async']},
            {'path': 'inventory/snapshot', 'description': '', 'modes': ['async']},
            {'path': 'sales/daily', 'description': '', 'modes': ['sync']},
            {'path': 'sales/summary', 'description': 'Sales', 'modes': ['sync', 'async']},
        ],
    }


def test_list_reports_pagination(invoke):
    _, _, first = invoke('GET', '/reports', {'limit': '3'})
    _, _, second = invoke('GET', '/reports', {'LIMIT': '3', 'nextToken': first['nextToken']})

    assert [r['path'] for r in first['reports']] == ['customers', 'inventory/snapshot', 'sales/daily']
    assert json.loads(base64.urlsafe_b64decode(first['nextToken'])) == {'lastPath': 'sales/daily'}
    assert [r['path'] for r in second['reports']] == ['sales/summary']
    assert 'nextToken' not in second


@pytest.mark.parametrize('limit', ['0', '101', 'ten', '-1', '1.5'])
def test_list_reports_invalid_limit(invoke, limit):
    status, _, body = invoke('GET', '/reports', {'limit': limit})

    assert status == 400
    msg = 'Limit must be an integer between 1 and 100'
    assert body == error(400, 'Bad Request', field('query.limit', 'range', msg, limit))


@pytest.mark.parametrize(
    'token', ['!!!', base64.urlsafe_b64encode(b'[1]').decode(), base64.urlsafe_b64encode(b'{"lastPath": 1}').decode()]
)
def test_list_reports_invalid_token(invoke, token):
    status, _, body = invoke('GET', '/reports', {'nextToken': token})

    assert status == 400
    assert body['errors'] == field('query.nextToken', 'invalid', 'Invalid nextToken', token)


def test_unknown_query_parameter(invoke):
    status, _, body = invoke('GET', '/reports', {'limit': '1', 'Sort': 'path'})

    assert status == 400
    assert body['errors'] == field('query.Sort', 'unknown', "Unknown query parameter 'Sort'", 'path')


def test_describe_report(invoke):
    status, _, body = invoke('GET', '/reports/sales/summary', headers={'x-request-id': 'client-id'})

    assert status == 200
    assert body == {
        'path': 'sales/summary',
        'description': 'Sales',
        'modes': ['sync', 'async'],
        'parameters': {'type': 'object', 'required': ['day']},
    }


@pytest.mark.parametrize(
    ('method', 'path'),
    [
        ('GET', '/reports/secret'),
        ('POST', '/reports/secret/sync'),
        ('GET', f'/reports/secret/async/{RUN_ID}'),
        ('GET', '/reports/unknown'),
        ('POST', '/reports/sales/daily/async'),
        ('POST', '/reports/inventory/snapshot/sync'),
        ('GET', '/reports/customers/async/not-a-uuid'),
        ('GET', '/reports/customers/async/6f1c3a52-0b8e-4c55-9d3e-2a6f9b7c1d40'),
    ],
)
def test_not_found(invoke, method, path):
    status, _, body = invoke(method, path, headers={'X-Request-Id': 'client-id'})

    assert status == 404
    assert body == error(404, 'Not Found', request_id='client-id')


@pytest.mark.parametrize('tenant', [None, '', 'acme corp', 'a' * 65])
def test_forbidden_without_valid_tenant(tenant):
    status, _, body = Client(tenant=tenant).request('GET', '/reports')

    assert status == 403
    assert body == error(403, 'Forbidden')


def test_tenant_header_is_case_insensitive():
    status, _, body = Client(tenant=None).request('GET', '/reports/secret', headers={'x-tenant-id': 'globex'})

    assert status == 200
    assert body['path'] == 'secret'


def test_tenant_controls_visibility():
    _, _, body = Client(tenant='globex').request('GET', '/reports')

    assert [r['path'] for r in body['reports']] == ['customers', 'inventory/snapshot', 'sales/daily', 'secret']


RESULT = ResultSet(
    (Column('ID', 'fixed', 0), Column('NAME', 'text'), Column('ACTIVE', 'boolean'), Column('TAGS', 'array')),
    [[1, 'Alice, "A"', True, ['x', 'y']], [2, None, False, None]],
)


def test_run_sync_json():
    status, headers, body = Client(executor=FakeExecutor(RESULT)).request(
        'POST', '/reports/sales/daily/sync', body='{"day": "2026-01-01"}'
    )

    assert status == 200
    assert headers['Content-Type'] == 'application/json'
    assert body == {
        'data': [
            {'ID': 1, 'NAME': 'Alice, "A"', 'ACTIVE': True, 'TAGS': ['x', 'y']},
            {'ID': 2, 'NAME': None, 'ACTIVE': False, 'TAGS': None},
        ],
    }


def test_run_sync_csv():
    status, headers, body = Client(executor=FakeExecutor(RESULT)).request(
        'POST', '/reports/sales/daily/sync', {'format': 'CSV'}
    )

    assert status == 200
    assert headers['Content-Type'] == 'text/csv'
    assert body == 'ID,NAME,ACTIVE,TAGS\n1,"Alice, ""A""",true,"[""x"",""y""]"\n2,,false,\n'


def test_run_sync_empty_csv_has_header():
    status, _, body = Client().request('POST', '/reports/sales/daily/sync', {'format': 'csv'})

    assert status == 200
    assert body == 'ID\n'


@pytest.mark.parametrize(
    ('error', 'status', 'errors'),
    [
        (
            StatementFailedError('002003', '42S02', 'Object does not exist', 'h'),
            400,
            {'runtime': {'details': [{'type': 'compilation', 'msg': 'Failed to compile query'}]}},
        ),
        (
            StatementFailedError('100051', '22012', 'Division by zero', 'h'),
            400,
            {'runtime': {'details': [{'type': 'execution', 'msg': 'Query execution failed'}]}},
        ),
        (ResultTooLargeError('too big'), 413, None),
        (SnowflakeUnavailableError('down'), 502, None),
        (StatementTimeoutError('slow'), 504, None),
    ],
)
def test_run_sync_errors(error, status, errors):
    code, _, body = Client(executor=FakeExecutor(error=error)).request('POST', '/reports/sales/daily/sync')

    assert code == status
    assert body == error_body(status, errors)


def test_run_sync_response_over_lambda_limit():
    rows = [[i, 'x' * 1000, True, None] for i in range(7000)]
    executor = FakeExecutor(ResultSet(RESULT.columns, rows))

    status, headers, body = Client(executor=executor).request('POST', '/reports/sales/daily/sync')

    assert status == 413
    assert headers['X-Request-Id'] == 'gw-request-id'
    assert body == error(413, 'Content Too Large')


def test_run_sync_invalid_format(invoke):
    status, _, body = invoke('POST', '/reports/sales/daily/sync', {'format': 'parquet'})

    assert status == 400
    assert body['errors'] == field('query.format', 'enum', "Format 'parquet' is not one of: json, csv", 'parquet')


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('{', field('body', 'json_invalid', 'Request body is not valid JSON', None)),
        ('[1, 2]', field('body', 'object', 'Request body must be a JSON object', [1, 2])),
    ],
)
def test_invalid_body(invoke, raw, expected):
    status, _, body = invoke('POST', '/reports/customers/async', body=raw)

    assert status == 400
    assert body['errors'] == expected


def test_submit_async(invoke):
    status, headers, body = invoke('POST', '/reports/customers/async', {'format': 'parquet'}, body='')

    assert status == 202
    assert headers['Location'] == f'/v1/reports/customers/async/{body["runId"]}'
    assert body['status'] == 'SUBMITTED'
    assert set(body) == {'runId', 'status', 'createdAt'}


def test_submit_async_failed_in_snowflake():
    executor = FakeExecutor(error=StatementFailedError('002003', '42S02', 'Object does not exist', 'h'))

    status, headers, body = Client(executor=executor).request('POST', '/reports/customers/async')

    assert status == 202
    assert headers['Location'] == f'/v1/reports/customers/async/{body["runId"]}'
    assert body['status'] == 'FAILED'
    assert body['errors'] == {'runtime': {'details': [{'type': 'compilation', 'msg': 'Failed to compile query'}]}}


def test_submit_async_snowflake_unavailable():
    executor = FakeExecutor(error=SnowflakeUnavailableError('down'))

    status, _, body = Client(executor=executor).request('POST', '/reports/customers/async')

    assert (status, body) == (502, error_body(502))


def test_submit_async_run_not_stored():
    client = Client()
    client.runs.create_error = RuntimeError('DynamoDB is down')

    status, _, body = client.request('POST', '/reports/customers/async')

    assert (status, body) == (502, error_body(502))
    assert client.executor.cancelled == ['01b2-handle']


def test_submit_async_without_exports():
    registry = make_registry()
    service = ExportService(registry, FakeExecutor(), FakeRunRepository(), None)

    status, _, body = Client(service=service).request('POST', '/reports/customers/async')

    assert (status, body) == (500, error_body(500))


@pytest.mark.parametrize(
    ('query', 'expected'),
    [
        ({}, ('csv', 'gzip')),
        ({'format': 'JSON'}, ('json', 'gzip')),
        ({'format': 'parquet'}, ('parquet', 'snappy')),
        ({'Format': 'csv', 'COMPRESSION': 'Zstd'}, ('csv', 'zstd')),
        ({'format': 'json', 'compression': 'none'}, ('json', 'none')),
        ({'format': 'parquet', 'compression': 'NONE'}, ('parquet', 'none')),
    ],
)
def test_submit_async_format_and_compression(query, expected):
    service = mock.Mock(wraps=ExportService(make_registry(), FakeExecutor(), FakeRunRepository(), EXPORTS))

    status, _, _ = Client(service=service).request('POST', '/reports/customers/async', query)

    assert status == 202
    _, _, fmt, compression, _ = service.submit_async.call_args.args
    assert (fmt.value, compression.value) == expected


@pytest.mark.parametrize('compression', ['lzo', 'bz2', 'auto'])
def test_submit_async_unknown_compression(invoke, compression):
    status, _, body = invoke('POST', '/reports/customers/async', {'compression': compression})

    assert status == 400
    msg = f"Compression {compression!r} is not supported for format 'csv'"
    assert body['errors'] == field('query.compression', 'enum', msg, compression)


def test_submit_async_unsupported_compression(invoke):
    status, _, body = invoke('POST', '/reports/customers/async', {'format': 'parquet', 'compression': 'gzip'})

    assert status == 400
    assert body == error(
        400,
        'Bad Request',
        field('query.compression', 'enum', "Compression 'gzip' is not supported for format 'parquet'", 'gzip'),
    )


def test_get_run(invoke):
    _, _, submitted = invoke('POST', '/reports/customers/async')

    status, headers, body = invoke('GET', f'/reports/customers/async/{submitted["runId"]}')

    assert status == 200
    assert headers['Retry-After'] == '10'
    assert body['status'] == 'RUNNING'
    assert set(body) == {'runId', 'status', 'createdAt', 'updatedAt'}


def test_get_completed_run():
    client = Client()
    _, _, submitted = client.request('POST', '/reports/customers/async')
    columns = (Column('FILE_NAME', 'text'), Column('FILE_SIZE', 'fixed', 0), Column('ROW_COUNT', 'fixed', 0))
    client.executor.poll_result = ResultSet(columns, [['data_0_0_0.csv.gz', 10, 1]])

    status, headers, body = client.request('GET', f'/reports/customers/async/{submitted["runId"]}')

    assert status == 200
    assert 'Retry-After' not in headers
    assert body['status'] == 'COMPLETED'
    key = f'acme/customers/{submitted["runId"]}/data_0_0_0.csv.gz'
    assert body['links'] == [f'https://fornax-exports.s3.example/{key}?op=get_object&expires=86400']
    assert set(body) == {'runId', 'status', 'createdAt', 'finishedAt', 'expiresAt', 'links'}


def test_get_run_snowflake_unavailable():
    client = Client()
    _, _, submitted = client.request('POST', '/reports/customers/async')
    client.executor.poll_result = SnowflakeUnavailableError('down')

    status, _, body = client.request('GET', f'/reports/customers/async/{submitted["runId"]}')

    assert (status, body) == (502, error_body(502))


def test_get_unknown_run(invoke):
    status, _, body = invoke('GET', f'/reports/customers/async/{RUN_ID}')

    assert (status, body) == (404, error_body(404))


def test_get_run_of_another_tenant():
    _, _, submitted = Client('acme').request('POST', '/reports/customers/async')

    status, _, _ = Client('globex').request('GET', f'/reports/customers/async/{submitted["runId"]}')

    assert status == 404


def test_cancel_run(invoke):
    _, _, submitted = invoke('POST', '/reports/inventory/snapshot/async')

    status, headers, body = invoke('DELETE', f'/reports/inventory/snapshot/async/{submitted["runId"]}')

    assert status == 200
    assert 'Retry-After' not in headers
    assert body['status'] == 'CANCELLED'
    assert set(body) == {'runId', 'status', 'createdAt', 'finishedAt'}


def test_cancel_terminal_run(invoke):
    _, _, submitted = invoke('POST', '/reports/inventory/snapshot/async')
    invoke('DELETE', f'/reports/inventory/snapshot/async/{submitted["runId"]}')

    status, _, body = invoke('DELETE', f'/reports/inventory/snapshot/async/{submitted["runId"]}')

    assert (status, body) == (409, error_body(409))


def test_cancel_run_that_completed_first():
    client = Client()
    _, _, submitted = client.request('POST', '/reports/inventory/snapshot/async')
    columns = (Column('FILE_NAME', 'text'), Column('FILE_SIZE', 'fixed', 0), Column('ROW_COUNT', 'fixed', 0))
    client.executor.poll_result = ResultSet(columns, [['data_0_0_0.csv.gz', 10, 1]])

    status, _, body = client.request('DELETE', f'/reports/inventory/snapshot/async/{submitted["runId"]}')

    assert (status, body) == (409, error_body(409))
    _, _, run = client.request('GET', f'/reports/inventory/snapshot/async/{submitted["runId"]}')
    assert run['status'] == 'COMPLETED'


def test_stage_prefix_is_stripped(invoke):
    status, _, _ = invoke('GET', '/v1/reports/customers')

    assert status == 200


def test_unexpected_error():
    service = mock.Mock()
    service.list_reports.side_effect = RuntimeError('boom')

    status, _, body = Client(service=service).request('GET', '/reports')

    assert status == 500
    assert body == error(500, 'Internal Server Error')


def test_invalid_parameters(invoke):
    status, _, body = invoke('POST', '/reports/sales/summary/sync', body='{"limit": 1}')

    assert status == 400
    assert body == error(
        400,
        'Bad Request',
        {'body.day': {'details': [{'type': 'required', 'msg': "'day' is a required property"}], 'original': None}},
    )
