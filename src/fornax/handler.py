"""HTTP layer: Powertools REST resolver with explicit routes per report, mirroring the generated OpenAPI."""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import os
import re
from collections.abc import Callable
from functools import cache
from http import HTTPStatus
from typing import Any
from uuid import UUID

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayRestResolver, Response
from aws_lambda_powertools.utilities.data_classes import APIGatewayProxyEvent

from fornax.exports import ExportsNotConfiguredError, ExportTarget
from fornax.models import API_VERSION, TENANT_ID_PATTERN, AsyncFormat, Compression, Report, Run, SyncFormat
from fornax.reports import ReportRegistry
from fornax.runs import DynamoDBRunRepository
from fornax.service import (
    MAX_SYNC_RESULT_BYTES,
    ExportService,
    InvalidParametersError,
    ReportNotFoundError,
    RunConflictError,
    RunNotStoredError,
)
from fornax.snowflake import (
    LazyExecutor,
    ResultSet,
    ResultTooLargeError,
    SnowflakeUnavailableError,
    StatementFailedError,
    StatementTimeoutError,
)

REQUEST_ID_HEADER = 'X-Request-Id'
RETRY_AFTER_SECONDS = 10
DEFAULT_LIMIT = 50
MAX_LIMIT = 100

REPORTS_DIR_ENV = 'FORNAX_REPORTS_DIR'
TENANT_ID_HEADER = 'X-Tenant-Id'

TenantResolver = Callable[[APIGatewayProxyEvent], str | None]

logger = Logger(service='fornax')


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, errors: dict[str, Any] | None = None) -> None:
        super().__init__(status.phrase)
        self.status = status
        self.errors = errors


def field_error(location: str, type_: str, msg: str, original: Any) -> dict[str, Any]:
    return {location: {'details': [{'type': type_, 'msg': msg}], 'original': original}}


def header_tenant_resolver(event: APIGatewayProxyEvent) -> str | None:
    """Temporary until Cognito: the tenant is taken from the `X-Tenant-Id` header and is NOT authenticated."""

    return event.headers.get(TENANT_ID_HEADER)


def create_app(
    registry: ReportRegistry, service: ExportService, resolve_tenant: TenantResolver = header_tenant_resolver
) -> Any:
    app = APIGatewayRestResolver(strip_prefixes=[f'/{API_VERSION}'])

    def tenant_id() -> str:
        tenant = resolve_tenant(app.current_event)
        if not tenant or not re.fullmatch(TENANT_ID_PATTERN, tenant):
            raise ApiError(HTTPStatus.FORBIDDEN)
        return tenant

    @app.get('/reports')
    def list_reports() -> Response:
        query = _query(app.current_event, {'limit', 'nexttoken'})
        page = service.list_reports(tenant_id(), _limit(query.get('limit')), _decode_token(query.get('nexttoken')))
        body: dict[str, Any] = {'reports': [_report_summary(r) for r in page.reports]}
        if page.last_path is not None:
            body['nextToken'] = _encode_token(page.last_path)
        return _json(HTTPStatus.OK, body)

    for report in registry:
        _register_report_routes(app, report.path, service, tenant_id)

    _register_error_handlers(app)
    return app


def _register_error_handlers(app: APIGatewayRestResolver) -> None:
    @app.not_found
    def not_found(_: Exception) -> Response:
        return _error(app, ApiError(HTTPStatus.NOT_FOUND))

    @app.exception_handler(ApiError)
    def api_error(exc: ApiError) -> Response:
        return _error(app, exc)

    @app.exception_handler(InvalidParametersError)
    def invalid_parameters(exc: InvalidParametersError) -> Response:
        return _error(app, ApiError(HTTPStatus.BAD_REQUEST, exc.errors))

    @app.exception_handler(ReportNotFoundError)
    def report_not_found(_: ReportNotFoundError) -> Response:
        return _error(app, ApiError(HTTPStatus.NOT_FOUND))

    @app.exception_handler(RunConflictError)
    def run_conflict(_: RunConflictError) -> Response:
        return _error(app, ApiError(HTTPStatus.CONFLICT))

    @app.exception_handler(RunNotStoredError)
    def run_not_stored(_: RunNotStoredError) -> Response:
        return _error(app, ApiError(HTTPStatus.BAD_GATEWAY))

    @app.exception_handler(ExportsNotConfiguredError)
    def exports_not_configured(exc: ExportsNotConfiguredError) -> Response:
        logger.error('Exports are not configured', exc_info=exc)
        return _error(app, ApiError(HTTPStatus.INTERNAL_SERVER_ERROR))

    @app.exception_handler(StatementFailedError)
    def statement_failed(exc: StatementFailedError) -> Response:
        logger.warning(
            'Statement failed',
            extra={'code': exc.code, 'sql_state': exc.sql_state, 'handle': exc.handle, 'error': str(exc)},
        )
        return _error(app, ApiError(HTTPStatus.BAD_REQUEST, exc.error_type.to_errors()))

    @app.exception_handler(StatementTimeoutError)
    def statement_timeout(exc: StatementTimeoutError) -> Response:
        logger.warning('Statement timed out', extra={'error': str(exc)})
        return _error(app, ApiError(HTTPStatus.GATEWAY_TIMEOUT))

    @app.exception_handler(ResultTooLargeError)
    def result_too_large(exc: ResultTooLargeError) -> Response:
        logger.warning('Result is too large', extra={'error': str(exc)})
        return _error(app, ApiError(HTTPStatus.CONTENT_TOO_LARGE))

    @app.exception_handler(SnowflakeUnavailableError)
    def snowflake_unavailable(exc: SnowflakeUnavailableError) -> Response:
        logger.error('Snowflake is unavailable', extra={'error': str(exc)})
        return _error(app, ApiError(HTTPStatus.BAD_GATEWAY))

    @app.exception_handler(Exception)
    def unexpected(exc: Exception) -> Response:
        logger.error('Unexpected error', exc_info=exc)
        return _error(app, ApiError(HTTPStatus.INTERNAL_SERVER_ERROR))


def _register_report_routes(
    app: APIGatewayRestResolver, path: str, service: ExportService, tenant_id: Callable[[], str]
) -> None:
    base = f'/reports/{path}'

    @app.get(base)
    def describe() -> Response:
        _query(app.current_event, set())
        return _json(HTTPStatus.OK, _report_details(service.get_report(tenant_id(), path)))

    @app.post(f'{base}/sync')
    def run_sync() -> Response:
        query = _query(app.current_event, {'format'})
        fmt = _enum(query, 'format', SyncFormat, SyncFormat.JSON)
        result = service.run_sync(tenant_id(), path, _body(app.current_event))
        if fmt is SyncFormat.CSV:
            return Response(HTTPStatus.OK, 'text/csv', _csv(result))
        return _json(HTTPStatus.OK, {'data': list(result.records())})

    @app.post(f'{base}/async')
    def submit_async() -> Response:
        query = _query(app.current_event, {'format', 'compression'})
        fmt = _enum(query, 'format', AsyncFormat, AsyncFormat.CSV)
        compression = _compression(query, fmt)
        run = service.submit_async(tenant_id(), path, fmt, compression, _body(app.current_event))
        location = f'/{API_VERSION}{base}/async/{run.run_id}'
        return _json(HTTPStatus.ACCEPTED, run.to_response(), {'Location': location})

    @app.get(f'{base}/async/<run_id>')
    def get_run(run_id: str) -> Response:
        _query(app.current_event, set())
        return _run_response(service.get_run(tenant_id(), path, _parse_run_id(run_id)))

    @app.delete(f'{base}/async/<run_id>')
    def cancel_run(run_id: str) -> Response:
        _query(app.current_event, set())
        return _run_response(service.cancel_run(tenant_id(), path, _parse_run_id(run_id)))


def _report_summary(report: Report) -> dict[str, Any]:
    return {'path': report.path, 'description': report.description, 'modes': [str(m) for m in report.modes]}


def _report_details(report: Report) -> dict[str, Any]:
    return {**_report_summary(report), 'parameters': report.parameters}


def _run_response(run: Run) -> Response:
    headers = {} if run.status.is_terminal else {'Retry-After': str(RETRY_AFTER_SECONDS)}
    return _json(HTTPStatus.OK, run.to_response(), headers)


def _query(event: APIGatewayProxyEvent, allowed: set[str]) -> dict[str, str]:
    """Case-insensitive query parameters; unknown names are rejected."""

    query = {name.lower(): (name, value) for name, value in (event.query_string_parameters or {}).items()}
    errors: dict[str, Any] = {}
    for key, (name, value) in query.items():
        if key not in allowed:
            errors |= field_error(f'query.{name}', 'unknown', f'Unknown query parameter {name!r}', value)
    if errors:
        raise ApiError(HTTPStatus.BAD_REQUEST, errors)
    return {key: value for key, (_, value) in query.items()}


def _enum[E: (SyncFormat, AsyncFormat)](query: dict[str, str], name: str, enum: type[E], default: E) -> E:
    value = query.get(name)
    if value is None:
        return default
    try:
        return enum(value.lower())
    except ValueError:
        allowed = ', '.join(e.value for e in enum)
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            field_error(f'query.{name}', 'enum', f'{name.capitalize()} {value!r} is not one of: {allowed}', value),
        ) from None


def _compression(query: dict[str, str], fmt: AsyncFormat) -> Compression:
    allowed = fmt.compressions
    value = query.get('compression')
    if value is None:
        return allowed[0]
    if value.lower() not in allowed:
        msg = f"Compression {value!r} is not supported for format '{fmt}'"
        raise ApiError(HTTPStatus.BAD_REQUEST, field_error('query.compression', 'enum', msg, value))
    return Compression(value.lower())


def _limit(value: str | None) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if not value.isdecimal() or not 1 <= int(value) <= MAX_LIMIT:
        msg = f'Limit must be an integer between 1 and {MAX_LIMIT}'
        raise ApiError(HTTPStatus.BAD_REQUEST, field_error('query.limit', 'range', msg, value))
    return int(value)


def _encode_token(last_path: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({'lastPath': last_path}).encode()).decode()


def _decode_token(token: str | None) -> str | None:
    if token is None:
        return None
    try:
        last_path = json.loads(base64.urlsafe_b64decode(token.encode()))['lastPath']
    except (binascii.Error, ValueError, TypeError, KeyError):
        last_path = None
    if not isinstance(last_path, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, field_error('query.nextToken', 'invalid', 'Invalid nextToken', token))
    return last_path


def _body(event: APIGatewayProxyEvent) -> dict[str, Any]:
    raw = event.decoded_body
    if raw is None or not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise ApiError(
            HTTPStatus.BAD_REQUEST, field_error('body', 'json_invalid', 'Request body is not valid JSON', None)
        ) from None
    if not isinstance(body, dict):
        msg = 'Request body must be a JSON object'
        raise ApiError(HTTPStatus.BAD_REQUEST, field_error('body', 'object', msg, body))
    return body


def _parse_run_id(value: str) -> UUID:
    try:
        run_id = UUID(value)
    except ValueError:
        raise ApiError(HTTPStatus.NOT_FOUND) from None
    if run_id.version != 7:
        raise ApiError(HTTPStatus.NOT_FOUND)
    return run_id


def _json(status: HTTPStatus, body: dict[str, Any], headers: dict[str, str] | None = None) -> Response:
    return Response(status, 'application/json', json.dumps(body, separators=(',', ':')), headers)


def _csv(result: ResultSet) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator='\n')
    writer.writerow(column.name for column in result.columns)
    writer.writerows([_csv_value(value) for value in row] for row in result.rows)
    return buffer.getvalue()


def _csv_value(value: Any) -> Any:
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(',', ':'))
    return value


def _error(app: APIGatewayRestResolver, exc: ApiError) -> Response:
    body: dict[str, Any] = {'status': exc.status.value, 'message': exc.status.phrase}
    if exc.errors:
        body['errors'] = exc.errors
    body['requestId'] = _request_id(app.current_event)
    return _json(exc.status, body)


def _request_id(event: APIGatewayProxyEvent) -> str:
    return event.headers.get(REQUEST_ID_HEADER) or event.request_context.request_id


@cache
def _default_app() -> Any:
    registry = ReportRegistry.from_directory(os.environ.get(REPORTS_DIR_ENV, 'reports'))
    service = ExportService(registry, LazyExecutor(), DynamoDBRunRepository.from_env(), ExportTarget.from_env())
    return create_app(registry, service)


def handle(app: APIGatewayRestResolver, event: dict[str, Any], context: Any) -> dict[str, Any]:
    response = app.resolve(event, context)
    request_id = _request_id(app.current_event)
    if len(json.dumps(response)) > MAX_SYNC_RESULT_BYTES:
        logger.warning('Response exceeds the Lambda payload limit')
        body = {'status': 413, 'message': HTTPStatus.CONTENT_TOO_LARGE.phrase, 'requestId': request_id}
        response = {
            'statusCode': 413,
            'multiValueHeaders': {'Content-Type': ['application/json']},
            'body': json.dumps(body),
            'isBase64Encoded': False,
        }
    response.setdefault('multiValueHeaders', {})[REQUEST_ID_HEADER] = [request_id]
    return response


@logger.inject_lambda_context
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return handle(_default_app(), event, context)
