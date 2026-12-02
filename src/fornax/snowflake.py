"""Snowflake SQL API client: Key-Pair JWT authentication, synchronous statements and result conversion."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlencode
from uuid import UUID

import jwt
import urllib3
from aws_lambda_powertools import Logger
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from fornax.models import RuntimeErrorType
from fornax.renderer import Statement

logger = Logger(service='fornax', child=True)

JWT_LIFETIME = timedelta(minutes=59)
JWT_RENEW_BEFORE = timedelta(minutes=5)
CONNECT_TIMEOUT = 5.0
RETRIES = 2
RETRY_BACKOFF = 0.5
READ_TIMEOUT = 10.0
"""Seconds; for requests that do not wait for a statement (partitions, async submission, cancellation)."""
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
STATEMENT_NOT_FOUND_CODE = '000709'

ENV_PREFIX = 'FORNAX_SNOWFLAKE_'
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class SnowflakeError(Exception):
    """Base class for Snowflake SQL API errors."""


class SnowflakeUnavailableError(SnowflakeError):
    """Snowflake is unreachable or rejected the API request (auth, throttling, 5xx); maps to `502`."""


class StatementTimeoutError(SnowflakeError):
    """The statement exceeded its timeout and was cancelled by Snowflake; maps to `504` for `/sync`."""


class ResultTooLargeError(SnowflakeError):
    """The result set exceeds the allowed size; maps to `413` for `/sync`."""


class StatementNotFoundError(SnowflakeError):
    """Snowflake no longer knows the statement handle (its results were purged)."""


class StatementFailedError(SnowflakeError):
    """Snowflake accepted the request but the statement failed (`422`)."""

    def __init__(self, code: str, sql_state: str, message: str, handle: str | None) -> None:
        super().__init__(f'{code} ({sql_state}): {message}')
        self.code = code
        self.sql_state = sql_state
        self.handle = handle

    @property
    def error_type(self) -> RuntimeErrorType:
        return classify_failure(self.code, self.sql_state)


def classify_failure(code: str, sql_state: str) -> RuntimeErrorType:
    """Draft mapping of Snowflake error codes / SQLSTATE to client-facing error types (see design, section 7)."""

    if code == '000630':  # statement reached its statement or warehouse timeout
        return RuntimeErrorType.TIMEOUT
    if code == '000604':  # SQL execution cancelled
        return RuntimeErrorType.CANCELLED
    if sql_state == '57014':
        return RuntimeErrorType.TIMEOUT
    if sql_state.startswith('42'):  # syntax error or access rule violation (missing object/column)
        return RuntimeErrorType.COMPILATION
    return RuntimeErrorType.EXECUTION


@dataclass(frozen=True)
class SnowflakeSettings:
    """Global Snowflake connection settings; `Statement` fields override the execution context."""

    account: str
    user: str
    private_key_secret_arn: str
    warehouse: str | None = None
    role: str | None = None
    database: str | None = None
    schema: str | None = None

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> SnowflakeSettings:
        env = os.environ if environ is None else environ

        def get(name: str) -> str | None:
            return env.get(ENV_PREFIX + name) or None

        missing = [name for name in ('ACCOUNT', 'USER', 'PRIVATE_KEY_SECRET_ARN') if not get(name)]
        if missing:
            names = ', '.join(ENV_PREFIX + name for name in missing)
            raise SnowflakeUnavailableError(f'Snowflake is not configured, missing: {names}')
        return cls(
            account=get('ACCOUNT') or '',
            user=get('USER') or '',
            private_key_secret_arn=get('PRIVATE_KEY_SECRET_ARN') or '',
            warehouse=get('WAREHOUSE'),
            role=get('ROLE'),
            database=get('DATABASE'),
            schema=get('SCHEMA'),
        )

    def to_env(self) -> dict[str, str]:
        """Inverse of `from_env()`; unset optional settings are omitted."""

        values = {
            'ACCOUNT': self.account,
            'USER': self.user,
            'PRIVATE_KEY_SECRET_ARN': self.private_key_secret_arn,
            'WAREHOUSE': self.warehouse,
            'ROLE': self.role,
            'DATABASE': self.database,
            'SCHEMA': self.schema,
        }
        return {ENV_PREFIX + name: value for name, value in values.items() if value}

    @property
    def base_url(self) -> str:
        # Hostnames do not allow underscores: org_account -> org-account
        return f'https://{self.account.lower().replace("_", "-")}.snowflakecomputing.com'


def load_private_key(secret: str) -> RSAPrivateKey:
    """Load a PKCS#8 RSA key from a secret string.

    The secret is a PEM key, or JSON `{"private_key": "...", "private_key_passphrase": "..."}` where `private_key`
    is a PEM key or just its base64 body (no `-----BEGIN/END-----` lines), as many Snowflake tools store it.
    """

    passphrase = None
    if not _is_pem(secret):
        data = json.loads(secret)
        secret, passphrase = data['private_key'], data.get('private_key_passphrase')
    password = passphrase.encode() if passphrase else None
    if _is_pem(secret):
        key = serialization.load_pem_private_key(secret.encode(), password=password)
    else:
        key = serialization.load_der_private_key(base64.b64decode(''.join(secret.split())), password=password)
    if not isinstance(key, RSAPrivateKey):
        raise TypeError('Snowflake key-pair authentication requires an RSA private key')
    return key


def _is_pem(value: str) -> bool:
    return value.lstrip().startswith('-----BEGIN')


def secrets_manager_key_loader(secret_arn: str) -> Callable[[], RSAPrivateKey]:
    def load() -> RSAPrivateKey:
        import boto3  # ruff: ignore[import-outside-top-level] - provided by the Lambda runtime, not packaged

        try:
            secret = boto3.client('secretsmanager').get_secret_value(SecretId=secret_arn)['SecretString']
            return load_private_key(secret)
        except Exception as e:  # any failure means the key is unusable
            raise SnowflakeUnavailableError(f'cannot load the Snowflake private key from {secret_arn}: {e!r}') from e

    return load


class KeyPairAuth:
    """Issues Snowflake Key-Pair JWTs; the key is loaded lazily and the token is cached until close to expiry."""

    def __init__(
        self,
        account: str,
        user: str,
        load_key: Callable[[], RSAPrivateKey],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        # Account locator may contain a region suffix (xy12345.us-east-2); the JWT uses only the account part.
        self._qualified_user = f'{account.split(".", 1)[0].upper()}.{user.upper()}'
        self._load_key = load_key
        self._clock = clock
        self._key: RSAPrivateKey | None = None
        self._token: str | None = None
        self._expires_at = datetime.min.replace(tzinfo=UTC)

    def token(self) -> str:
        now = self._clock()
        if self._token is None or now >= self._expires_at - JWT_RENEW_BEFORE:
            if self._key is None:
                self._key = self._load_key()
            self._expires_at = now + JWT_LIFETIME
            payload = {
                'iss': f'{self._qualified_user}.{public_key_fingerprint(self._key)}',
                'sub': self._qualified_user,
                'iat': int(now.timestamp()),
                'exp': int(self._expires_at.timestamp()),
            }
            self._token = jwt.encode(payload, self._key, algorithm='RS256')
        return self._token


def public_key_fingerprint(key: RSAPrivateKey) -> str:
    der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return 'SHA256:' + base64.b64encode(hashlib.sha256(der).digest()).decode()


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    scale: int | None = None


@dataclass(frozen=True)
class ResultSet:
    columns: tuple[Column, ...]
    rows: list[list[Any]]

    def records(self) -> Iterator[dict[str, Any]]:
        names = [column.name for column in self.columns]
        return (dict(zip(names, row, strict=True)) for row in self.rows)


class StatementExecutor(Protocol):
    def execute(self, statement: Statement, timeout: int, request_id: UUID, max_result_bytes: int) -> ResultSet:
        """Run the statement and wait for its result."""
        ...

    def submit(self, statement: Statement, timeout: int, request_id: UUID) -> str:
        """Start the statement without waiting; returns its handle."""
        ...

    def poll(self, handle: str) -> ResultSet | None:
        """Result of a submitted statement, or `None` while it is still running."""
        ...

    def cancel(self, handle: str) -> None: ...


class HttpClient(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> Any: ...


class SnowflakeClient:
    """Statements via `POST /api/v2/statements`: synchronous with partitioned results, or asynchronous by handle."""

    def __init__(
        self,
        settings: SnowflakeSettings,
        auth: KeyPairAuth,
        http: HttpClient | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._auth = auth
        self._http = http or urllib3.PoolManager(retries=False)
        self._sleep = sleep

    @classmethod
    def from_env(cls) -> SnowflakeClient:
        settings = SnowflakeSettings.from_env()
        auth = KeyPairAuth(settings.account, settings.user, secrets_manager_key_loader(settings.private_key_secret_arn))
        return cls(settings, auth)

    def execute(self, statement: Statement, timeout: int, request_id: UUID, max_result_bytes: int) -> ResultSet:
        status, response = self._request(
            'POST',
            '/api/v2/statements',
            {'requestId': str(request_id), 'async': 'false'},
            self._body(statement, timeout),
            read_timeout=timeout + CONNECT_TIMEOUT,
        )
        if status == 202:
            # Still running after Snowflake's ~45 s wait; cannot happen with a timeout below that.
            raise StatementTimeoutError('statement is still running')
        return self._result_set(response, max_result_bytes)

    def poll(self, handle: str) -> ResultSet | None:
        status, response = self._request('GET', f'/api/v2/statements/{handle}', {})
        return None if status == 202 else self._result_set(response)

    def _result_set(self, response: dict[str, Any], max_result_bytes: int | None = None) -> ResultSet:
        handle = response.get('statementHandle')
        metadata = response.get('resultSetMetaData') or {}
        partitions = metadata.get('partitionInfo') or []
        size = sum(p.get('uncompressedSize', 0) for p in partitions)
        if max_result_bytes is not None and size > max_result_bytes:
            raise ResultTooLargeError(f'result set is {size} bytes, the limit is {max_result_bytes}')

        columns = tuple(Column(c['name'], c['type'].lower(), c.get('scale')) for c in metadata.get('rowType', []))
        raw_rows = list(response.get('data') or [])
        for partition in range(1, len(partitions)):
            _, data = self._request('GET', f'/api/v2/statements/{handle}', {'partition': str(partition)})
            raw_rows.extend(data.get('data') or [])

        return ResultSet(columns, [list(map(convert, row, columns, strict=True)) for row in raw_rows])

    def submit(self, statement: Statement, timeout: int, request_id: UUID) -> str:
        """`202` when accepted; `200` if a retry finds the statement already finished (same `requestId`)."""

        _, response = self._request(
            'POST',
            '/api/v2/statements',
            {'requestId': str(request_id), 'async': 'true'},
            self._body(statement, timeout),
        )
        handle = response.get('statementHandle')
        if not handle:
            raise SnowflakeUnavailableError('Snowflake accepted the statement without a handle')
        return handle

    def cancel(self, handle: str) -> None:
        self._request('POST', f'/api/v2/statements/{handle}/cancel', {})

    def _body(self, statement: Statement, timeout: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            'statement': statement.sql,
            'timeout': timeout,
            'parameters': statement.session,
        }
        context = {
            'warehouse': statement.warehouse or self._settings.warehouse,
            'role': statement.role or self._settings.role,
            'database': statement.database or self._settings.database,
            'schema': statement.schema or self._settings.schema,
        }
        body |= {name: value for name, value in context.items() if value}
        if statement.bindings:
            body['bindings'] = statement.bindings_to_api()
        return body

    def _request(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        body: dict[str, Any] | None = None,
        read_timeout: float = READ_TIMEOUT,
    ) -> tuple[int, dict[str, Any]]:
        """`(status, payload)` for `200` and `202` (statement accepted / still running); errors are raised."""

        for attempt in range(RETRIES + 1):
            params = query | ({'retry': 'true'} if attempt and 'requestId' in query else {})
            try:
                response = self._http.request(
                    method,
                    f'{self._settings.base_url}{path}?{urlencode(params)}',
                    body=json.dumps(body).encode() if body is not None else None,
                    headers=self._headers(),
                    timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT, read=read_timeout),
                )
            except urllib3.exceptions.HTTPError as e:
                logger.warning('Snowflake request failed', extra={'path': path, 'attempt': attempt, 'error': str(e)})
                status, payload = None, {}
            else:
                status, payload = response.status, _json(response.data)

            if status in {200, 202}:
                return status, payload
            if status in RETRYABLE_STATUSES or status is None:
                if attempt < RETRIES:
                    self._sleep(RETRY_BACKOFF * 2**attempt)
                    continue
                raise SnowflakeUnavailableError(f'Snowflake request failed after {attempt + 1} attempts: {status}')
            raise self._error(status, payload, path)
        raise AssertionError('unreachable')  # pragma: no cover

    def _error(self, status: int, payload: dict[str, Any], path: str) -> SnowflakeError:
        if status == 422 and str(payload.get('code', '')) == STATEMENT_NOT_FOUND_CODE:
            return StatementNotFoundError(payload.get('message', 'statement not found'))
        if status == 404 and path.startswith('/api/v2/statements/'):
            # Not documented for a purged handle, but the only sensible reading for a handle-scoped endpoint.
            return StatementNotFoundError(payload.get('message', 'statement not found'))
        if status == 408:
            return StatementTimeoutError(payload.get('message', 'statement timed out'))
        if status == 422:
            return StatementFailedError(
                str(payload.get('code', '')),
                str(payload.get('sqlState', '')),
                str(payload.get('message', '')),
                payload.get('statementHandle'),
            )
        logger.error('Snowflake rejected the request', extra={'status': status, 'response': payload})
        return SnowflakeUnavailableError(f'Snowflake rejected the request: {status}')

    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self._auth.token()}',
            'X-Snowflake-Authorization-Token-Type': 'KEYPAIR_JWT',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Accept-Encoding': 'gzip',
            'User-Agent': 'fornax',
        }


def _json(data: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(data) if data else {}
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def convert(value: str | None, column: Column) -> Any:
    """Convert a SQL API `jsonv2` value (always a string) into a JSON-friendly Python value."""

    if value is None:
        return None
    if column.type == 'fixed':
        return _number(value) if column.scale else int(value)
    converter = _CONVERTERS.get(column.type)
    return converter(value) if converter else value


def _time(value: str) -> str:
    """Seconds since midnight -> `HH:MM:SS[.ffffff]`."""

    return (_EPOCH + _seconds(value)).time().isoformat()


def _timestamp_tz(value: str) -> str:
    """`"<seconds since epoch> <offset in minutes + 1440>"` -> ISO 8601 with the original offset."""

    seconds, offset = value.split()
    tz = timezone(timedelta(minutes=int(offset) - 1440))
    return (_EPOCH + _seconds(seconds)).astimezone(tz).isoformat()


def _number(value: str) -> float | str:
    number = float(value)
    return number if math.isfinite(number) else value  # NaN/inf are not valid JSON numbers


def _seconds(value: str) -> timedelta:
    """`"1700000000.123456789"` -> timedelta, truncated to microseconds without float rounding."""

    decimal = Decimal(value)
    whole = int(decimal.to_integral_value(rounding='ROUND_FLOOR'))
    return timedelta(seconds=whole, microseconds=int((decimal - whole) * 1_000_000))


_CONVERTERS: dict[str, Callable[[str], Any]] = {
    'real': _number,
    'boolean': lambda value: value.lower() in {'true', '1'},
    'date': lambda value: (date(1970, 1, 1) + timedelta(days=int(value))).isoformat(),
    'time': _time,
    'timestamp_ntz': lambda value: (_EPOCH + _seconds(value)).replace(tzinfo=None).isoformat(),
    'timestamp_ltz': lambda value: (_EPOCH + _seconds(value)).isoformat(),
    'timestamp_tz': _timestamp_tz,
    'variant': json.loads,
    'object': json.loads,
    'array': json.loads,
}


class LazyExecutor:
    """Creates the real client on first use, so endpoints that never query Snowflake work without its settings."""

    def __init__(self, factory: Callable[[], StatementExecutor] = SnowflakeClient.from_env) -> None:
        self._factory = factory
        self._executor: StatementExecutor | None = None

    def execute(self, statement: Statement, timeout: int, request_id: UUID, max_result_bytes: int) -> ResultSet:
        return self._get().execute(statement, timeout, request_id, max_result_bytes)

    def submit(self, statement: Statement, timeout: int, request_id: UUID) -> str:
        return self._get().submit(statement, timeout, request_id)

    def poll(self, handle: str) -> ResultSet | None:
        return self._get().poll(handle)

    def cancel(self, handle: str) -> None:
        self._get().cancel(handle)

    def _get(self) -> StatementExecutor:
        if self._executor is None:
            self._executor = self._factory()
        return self._executor
