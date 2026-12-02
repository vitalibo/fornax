import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import jwt
import pytest
import urllib3
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from fornax.models import RuntimeErrorType
from fornax.renderer import Binding, Statement
from fornax.snowflake import (
    Column,
    KeyPairAuth,
    LazyExecutor,
    ResultSet,
    ResultTooLargeError,
    SnowflakeClient,
    SnowflakeSettings,
    SnowflakeUnavailableError,
    StatementFailedError,
    StatementNotFoundError,
    StatementTimeoutError,
    classify_failure,
    convert,
    load_private_key,
    public_key_fingerprint,
    secrets_manager_key_loader,
)

REQUEST_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')
NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
SETTINGS = SnowflakeSettings(
    account='myorg-myaccount',
    user='fornax_svc',
    private_key_secret_arn='arn:aws:secretsmanager:us-east-1:0:secret:key',  # ruff: ignore[hardcoded-password-func-arg]
    warehouse='DEFAULT_WH',
    role='DEFAULT_ROLE',
    database='DB',
    schema='PUBLIC',
)


@pytest.fixture(scope='module')
def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem(key, password=None):
    encryption = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption).decode()


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append(SimpleNamespace(method=method, url=url, **kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, payload = response
        return SimpleNamespace(status=status, data=json.dumps(payload).encode())

    def query(self, index):
        return {k: v[0] for k, v in parse_qs(urlsplit(self.calls[index].url).query).items()}


def make_client(http, private_key, sleeps=None):
    auth = KeyPairAuth(SETTINGS.account, SETTINGS.user, lambda: private_key, clock=lambda: NOW)
    return SnowflakeClient(SETTINGS, auth, http, sleep=(sleeps if sleeps is not None else []).append)


def result(rows, row_type=None, partitions=None, handle='01b0-handle'):
    return {
        'statementHandle': handle,
        'resultSetMetaData': {
            'rowType': row_type or [
                {'name': 'ID', 'type': 'FIXED', 'scale': 0},
                {'name': 'NAME', 'type': 'TEXT'},
            ],
            'partitionInfo': partitions or [{'rowCount': len(rows), 'uncompressedSize': 100}],
        },
        'data': rows,
    }


STATEMENT = Statement(
    sql='SELECT id, name FROM t WHERE tenant_id = ?',
    bindings=(Binding('TEXT', 'acme'),),
    warehouse='REPORT_WH',
    session={'QUERY_TAG': 'fornax:acme:sales/summary'},
)


def test_settings_from_env():
    settings = SnowflakeSettings.from_env({
        'FORNAX_SNOWFLAKE_ACCOUNT': 'org_acc',
        'FORNAX_SNOWFLAKE_USER': 'svc',
        'FORNAX_SNOWFLAKE_PRIVATE_KEY_SECRET_ARN': 'arn',
        'FORNAX_SNOWFLAKE_WAREHOUSE': 'WH',
        'FORNAX_SNOWFLAKE_ROLE': '',
    })

    assert settings == SnowflakeSettings(
        account='org_acc',
        user='svc',
        private_key_secret_arn='arn',  # ruff: ignore[hardcoded-password-func-arg]
        warehouse='WH',
    )
    assert settings.base_url == 'https://org-acc.snowflakecomputing.com'


def test_settings_from_env_missing():
    with pytest.raises(SnowflakeUnavailableError, match='FORNAX_SNOWFLAKE_ACCOUNT, FORNAX_SNOWFLAKE_PRIVATE_KEY'):
        SnowflakeSettings.from_env({'FORNAX_SNOWFLAKE_USER': 'svc'})


def test_load_private_key_pem(private_key):
    assert load_private_key(pem(private_key)).private_numbers() == private_key.private_numbers()


def test_load_private_key_json_with_passphrase(private_key):
    secret = json.dumps({'private_key': pem(private_key, b'secret'), 'private_key_passphrase': 'secret'})

    assert load_private_key(secret).private_numbers() == private_key.private_numbers()


def base64_body(key, password=None):
    return ''.join(line for line in pem(key, password).splitlines() if not line.startswith('-----'))


@pytest.mark.parametrize('wrap', [str, lambda body: '\n'.join(body[i : i + 64] for i in range(0, len(body), 64))])
def test_load_private_key_json_with_base64_body(private_key, wrap):
    secret = json.dumps({'private_key': wrap(base64_body(private_key))})

    assert load_private_key(secret).private_numbers() == private_key.private_numbers()


def test_load_private_key_json_with_encrypted_base64_body(private_key):
    secret = json.dumps({'private_key': base64_body(private_key, b'secret'), 'private_key_passphrase': 'secret'})

    assert load_private_key(secret).private_numbers() == private_key.private_numbers()


def test_load_private_key_rejects_non_rsa():
    with pytest.raises(TypeError, match='RSA'):
        load_private_key(pem(ec.generate_private_key(ec.SECP256R1())))


def test_key_pair_jwt(private_key):
    token = KeyPairAuth('xy12345.us-east-2', 'fornax_svc', lambda: private_key, clock=lambda: NOW).token()

    options = {'verify_exp': False, 'verify_iat': False}
    claims = jwt.decode(token, private_key.public_key(), algorithms=['RS256'], options=options)
    fingerprint = public_key_fingerprint(private_key)
    assert fingerprint.startswith('SHA256:')
    assert claims == {
        'iss': f'XY12345.FORNAX_SVC.{fingerprint}',
        'sub': 'XY12345.FORNAX_SVC',
        'iat': int(NOW.timestamp()),
        'exp': int((NOW + timedelta(minutes=59)).timestamp()),
    }


def test_key_pair_jwt_is_cached_and_renewed(private_key):
    now = [NOW]
    loads = []

    def load():
        loads.append(1)
        return private_key

    auth = KeyPairAuth('acc', 'user', load, clock=lambda: now[0])
    first = auth.token()
    now[0] = NOW + timedelta(minutes=50)
    assert auth.token() == first
    now[0] = NOW + timedelta(minutes=55)
    assert auth.token() != first
    assert len(loads) == 1


def test_execute(private_key):
    http = FakeHttp((200, result([['1', 'Alice'], ['2', None]])))

    rs = make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)

    assert rs == ResultSet(
        (Column('ID', 'fixed', 0), Column('NAME', 'text', None)),
        [[1, 'Alice'], [2, None]],
    )
    assert list(rs.records()) == [{'ID': 1, 'NAME': 'Alice'}, {'ID': 2, 'NAME': None}]

    call = http.calls[0]
    assert call.method == 'POST'
    assert call.url.startswith('https://myorg-myaccount.snowflakecomputing.com/api/v2/statements?')
    assert http.query(0) == {'requestId': str(REQUEST_ID), 'async': 'false'}
    assert json.loads(call.body) == {
        'statement': 'SELECT id, name FROM t WHERE tenant_id = ?',
        'timeout': 27,
        'parameters': {'QUERY_TAG': 'fornax:acme:sales/summary'},
        'warehouse': 'REPORT_WH',
        'role': 'DEFAULT_ROLE',
        'database': 'DB',
        'schema': 'PUBLIC',
        'bindings': {'1': {'type': 'TEXT', 'value': 'acme'}},
    }
    assert call.headers['X-Snowflake-Authorization-Token-Type'] == 'KEYPAIR_JWT'
    assert call.headers['Authorization'].startswith('Bearer ey')
    assert call.timeout.read_timeout == 32


def test_execute_without_bindings(private_key):
    http = FakeHttp((200, result([])))

    make_client(http, private_key).execute(Statement(sql='SELECT 1'), 10, REQUEST_ID, 1000)

    assert 'bindings' not in json.loads(http.calls[0].body)


def test_execute_fetches_partitions(private_key):
    partitions = [{'rowCount': 1, 'uncompressedSize': 300}] * 3
    http = FakeHttp(
        (200, result([['1', 'a']], partitions=partitions)),
        (200, {'data': [['2', 'b']]}),
        (200, {'data': [['3', 'c']]}),
    )

    rs = make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)

    assert rs.rows == [[1, 'a'], [2, 'b'], [3, 'c']]
    assert [(c.method, urlsplit(c.url).path) for c in http.calls[1:]] == [('GET', '/api/v2/statements/01b0-handle')] * 2
    assert [http.query(i) for i in (1, 2)] == [{'partition': '1'}, {'partition': '2'}]


def test_execute_rejects_large_results_before_fetching(private_key):
    partitions = [{'rowCount': 1, 'uncompressedSize': 600}, {'rowCount': 1, 'uncompressedSize': 600}]
    http = FakeHttp((200, result([['1', 'a']], partitions=partitions)))

    with pytest.raises(ResultTooLargeError, match='1200 bytes'):
        make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)
    assert len(http.calls) == 1


def test_execute_timeout(private_key):
    with pytest.raises(StatementTimeoutError):
        make_client(FakeHttp((408, {'message': 'timeout'})), private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)


def test_execute_failed(private_key):
    error = {'code': '002003', 'sqlState': '42S02', 'message': 'Object does not exist', 'statementHandle': 'h'}
    http = FakeHttp((422, error))

    with pytest.raises(StatementFailedError) as e:
        make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)

    assert (e.value.code, e.value.sql_state, e.value.handle) == ('002003', '42S02', 'h')
    assert e.value.error_type is RuntimeErrorType.COMPILATION


def test_execute_retries_with_same_request_id(private_key):
    sleeps = []
    http = FakeHttp((503, {}), urllib3.exceptions.ProtocolError('reset'), (200, result([])))

    make_client(http, private_key, sleeps).execute(STATEMENT, 27, REQUEST_ID, 1000)

    assert [http.query(i) for i in range(3)] == [
        {'requestId': str(REQUEST_ID), 'async': 'false'},
        {'requestId': str(REQUEST_ID), 'async': 'false', 'retry': 'true'},
        {'requestId': str(REQUEST_ID), 'async': 'false', 'retry': 'true'},
    ]
    assert sleeps == [0.5, 1.0]


def test_execute_retries_exhausted(private_key):
    http = FakeHttp((429, {}), (500, {}), (502, {}))

    with pytest.raises(SnowflakeUnavailableError, match='after 3 attempts'):
        make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)


@pytest.mark.parametrize('status', [400, 401, 403, 404])
def test_execute_rejected(private_key, status):
    http = FakeHttp((status, {'message': 'nope'}))

    with pytest.raises(SnowflakeUnavailableError, match=f'rejected the request: {status}'):
        make_client(http, private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)
    assert len(http.calls) == 1


@pytest.mark.parametrize('status', [202, 200])
def test_submit(private_key, status):
    http = FakeHttp((status, {'statementHandle': '01b2-handle', 'message': 'Asynchronous execution in progress.'}))

    handle = make_client(http, private_key).submit(STATEMENT, 3600, REQUEST_ID)

    assert handle == '01b2-handle'
    (call,) = http.calls
    assert (call.method, urlsplit(call.url).path) == ('POST', '/api/v2/statements')
    assert http.query(0) == {'requestId': str(REQUEST_ID), 'async': 'true'}
    assert json.loads(call.body) == {
        'statement': STATEMENT.sql,
        'timeout': 3600,
        'parameters': {'QUERY_TAG': 'fornax:acme:sales/summary'},
        'warehouse': 'REPORT_WH',
        'role': 'DEFAULT_ROLE',
        'database': 'DB',
        'schema': 'PUBLIC',
        'bindings': {'1': {'type': 'TEXT', 'value': 'acme'}},
    }
    assert call.timeout.read_timeout == pytest.approx(10)


def test_submit_retries_with_same_request_id(private_key):
    http = FakeHttp((503, {}), (202, {'statementHandle': 'h'}))

    assert make_client(http, private_key).submit(STATEMENT, 3600, REQUEST_ID) == 'h'
    assert http.query(1) == {'requestId': str(REQUEST_ID), 'async': 'true', 'retry': 'true'}


def test_submit_failed(private_key):
    error = {'code': '002003', 'sqlState': '42S02', 'message': 'Object does not exist', 'statementHandle': 'h'}

    with pytest.raises(StatementFailedError) as e:
        make_client(FakeHttp((422, error)), private_key).submit(STATEMENT, 3600, REQUEST_ID)

    assert e.value.error_type is RuntimeErrorType.COMPILATION


def test_submit_without_handle(private_key):
    with pytest.raises(SnowflakeUnavailableError, match='without a handle'):
        make_client(FakeHttp((202, {})), private_key).submit(STATEMENT, 3600, REQUEST_ID)


def test_poll_running(private_key):
    http = FakeHttp((202, {'code': '333334', 'statementHandle': '01b2-handle'}))

    assert make_client(http, private_key).poll('01b2-handle') is None
    (call,) = http.calls
    assert (call.method, urlsplit(call.url).path, call.body) == ('GET', '/api/v2/statements/01b2-handle', None)


def test_poll_completed_with_partitions(private_key):
    row_type = [
        {'name': 'FILE_NAME', 'type': 'TEXT'},
        {'name': 'FILE_SIZE', 'type': 'FIXED', 'scale': 0},
        {'name': 'ROW_COUNT', 'type': 'FIXED', 'scale': 0},
    ]
    partitions = [{'rowCount': 1, 'uncompressedSize': 10**9}, {'rowCount': 1, 'uncompressedSize': 10**9}]
    http = FakeHttp(
        (200, result([['data_0_0_0.csv.gz', '100', '3']], row_type, partitions, '01b2-handle')),
        (200, {'data': [['data_0_1_0.csv.gz', '50', '2']]}),
    )

    rs = make_client(http, private_key).poll('01b2-handle')

    assert list(rs.records()) == [
        {'FILE_NAME': 'data_0_0_0.csv.gz', 'FILE_SIZE': 100, 'ROW_COUNT': 3},
        {'FILE_NAME': 'data_0_1_0.csv.gz', 'FILE_SIZE': 50, 'ROW_COUNT': 2},
    ]
    assert http.query(1) == {'partition': '1'}


def test_poll_failed(private_key):
    error = {'code': '000630', 'sqlState': '57014', 'message': 'Statement reached its timeout', 'statementHandle': 'h'}

    with pytest.raises(StatementFailedError) as e:
        make_client(FakeHttp((422, error)), private_key).poll('h')

    assert e.value.error_type is RuntimeErrorType.TIMEOUT


@pytest.mark.parametrize(
    'response',
    [
        (422, {'code': '000709', 'sqlState': '02000', 'message': 'Statement h not found'}),
        (404, {'message': 'not found'}),
    ],
)
def test_poll_purged_statement(private_key, response):
    with pytest.raises(StatementNotFoundError):
        make_client(FakeHttp(response), private_key).poll('h')


def test_cancel(private_key):
    http = FakeHttp((200, {'message': 'successfully canceled'}))

    make_client(http, private_key).cancel('01b2-handle')

    (call,) = http.calls
    assert (call.method, urlsplit(call.url).path) == ('POST', '/api/v2/statements/01b2-handle/cancel')
    assert call.body is None


def test_execute_does_not_accept_async_response(private_key):
    with pytest.raises(StatementTimeoutError, match='still running'):
        make_client(FakeHttp((202, {'statementHandle': 'h'})), private_key).execute(STATEMENT, 27, REQUEST_ID, 1000)


@pytest.mark.parametrize(
    ('code', 'sql_state', 'expected'),
    [
        ('000630', '57014', RuntimeErrorType.TIMEOUT),
        ('000604', '57014', RuntimeErrorType.CANCELLED),
        ('999999', '57014', RuntimeErrorType.TIMEOUT),
        ('001003', '42000', RuntimeErrorType.COMPILATION),
        ('000904', '42000', RuntimeErrorType.COMPILATION),
        ('002003', '42S02', RuntimeErrorType.COMPILATION),
        ('100038', '22018', RuntimeErrorType.EXECUTION),
        ('100051', '22012', RuntimeErrorType.EXECUTION),
        ('', '', RuntimeErrorType.EXECUTION),
    ],
)
def test_classify_failure(code, sql_state, expected):
    assert classify_failure(code, sql_state) is expected


@pytest.mark.parametrize(
    ('value', 'column', 'expected'),
    [
        (None, Column('X', 'text'), None),
        ('abc', Column('X', 'text'), 'abc'),
        ('123', Column('X', 'fixed', 0), 123),
        ('-12345678901234567890', Column('X', 'fixed', 0), -12345678901234567890),
        ('49.90', Column('X', 'fixed', 2), 49.9),
        ('1.5e3', Column('X', 'real'), 1500.0),
        ('NaN', Column('X', 'real'), 'NaN'),
        ('inf', Column('X', 'real'), 'inf'),
        ('true', Column('X', 'boolean'), True),
        ('false', Column('X', 'boolean'), False),
        ('0', Column('X', 'date'), '1970-01-01'),
        ('19723', Column('X', 'date'), '2024-01-01'),
        ('-1', Column('X', 'date'), '1969-12-31'),
        ('45296.123456789', Column('X', 'time'), '12:34:56.123456'),
        ('1700000000.123456789', Column('X', 'timestamp_ntz'), '2023-11-14T22:13:20.123456'),
        ('-1.500000000', Column('X', 'timestamp_ntz'), '1969-12-31T23:59:58.500000'),
        ('1700000000.000000000', Column('X', 'timestamp_ltz'), '2023-11-14T22:13:20+00:00'),
        ('1700000000.000000000 1560', Column('X', 'timestamp_tz'), '2023-11-15T00:13:20+02:00'),
        ('1700000000.000000000 1140', Column('X', 'timestamp_tz'), '2023-11-14T17:13:20-05:00'),
        ('{"a": [1, null]}', Column('X', 'variant'), {'a': [1, None]}),
        ('{"a": 1}', Column('X', 'object'), {'a': 1}),
        ('[1, 2]', Column('X', 'array'), [1, 2]),
        ('ABCD', Column('X', 'binary'), 'ABCD'),
    ],
)
def test_convert(value, column, expected):
    assert convert(value, column) == expected


def test_lazy_executor_creates_client_once():
    created = []

    class Executor:
        def execute(self, *args):
            return 'execute', args

        def submit(self, *args):
            return 'submit', args

        def cancel(self, handle):
            created.append(handle)

    def factory():
        created.append('client')
        return Executor()

    lazy = LazyExecutor(factory)
    assert not created
    assert lazy.execute(STATEMENT, 1, REQUEST_ID, 2) == ('execute', (STATEMENT, 1, REQUEST_ID, 2))
    assert lazy.submit(STATEMENT, 1, REQUEST_ID) == ('submit', (STATEMENT, 1, REQUEST_ID))
    lazy.cancel('h')
    assert created == ['client', 'h']


def test_settings_to_env_roundtrip():
    env = SETTINGS.to_env()

    assert env['FORNAX_SNOWFLAKE_ACCOUNT'] == 'myorg-myaccount'
    assert SnowflakeSettings.from_env(env) == SETTINGS


def test_settings_to_env_skips_unset():
    settings = SnowflakeSettings(account='a', user='u', private_key_secret_arn='arn')  # ruff: ignore[hardcoded-password-func-arg]

    assert set(settings.to_env()) == {
        'FORNAX_SNOWFLAKE_ACCOUNT',
        'FORNAX_SNOWFLAKE_USER',
        'FORNAX_SNOWFLAKE_PRIVATE_KEY_SECRET_ARN',
    }


class FakeSecretsManager:
    def __init__(self, secret):
        self.secret = secret
        self.calls = []

    def client(self, service):
        assert service == 'secretsmanager'
        return self

    def get_secret_value(self, SecretId):  # ruff: ignore[invalid-argument-name]
        self.calls.append(SecretId)
        return {'SecretString': self.secret}


def test_secrets_manager_key_loader(private_key, monkeypatch):
    boto3 = FakeSecretsManager(pem(private_key))
    monkeypatch.setitem(sys.modules, 'boto3', boto3)

    key = secrets_manager_key_loader('arn:key')()

    assert key.private_numbers() == private_key.private_numbers()
    assert boto3.calls == ['arn:key']


@pytest.mark.parametrize(
    'secret',
    [
        'generated-placeholder-value',
        '{"other": 1}',
        '-----BEGIN PRIVATE KEY-----\nxx',
        '{"private_key": "bm90IGEga2V5"}',
        '{"private_key": "not base64!"}',
    ],
)
def test_secrets_manager_key_loader_invalid_secret(monkeypatch, secret):
    monkeypatch.setitem(sys.modules, 'boto3', FakeSecretsManager(secret))

    with pytest.raises(SnowflakeUnavailableError, match='cannot load the Snowflake private key from arn:key'):
        secrets_manager_key_loader('arn:key')()
