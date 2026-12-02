from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import boto3
import pytest
from botocore.config import Config

from fornax.exports import ExportTarget
from fornax.models import AsyncFormat, Compression
from fornax.renderer import Binding, Statement
from fornax.runs import ExportFile
from fornax.snowflake import Column, ResultSet, SnowflakeUnavailableError

RUN_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')
TARGET = ExportTarget('fornax-exports', 'FORNAX_S3_INT')
QUERY = Statement(
    sql='SELECT id, amount FROM sales WHERE tenant_id = ?',
    bindings=(Binding('TEXT', 'acme'),),
    role='TENANT_ACME_READER',
    session={'QUERY_TAG': 'fornax:acme:sales/summary'},
)
PREFIX = f'acme/sales/summary/{RUN_ID}/'


def test_prefix():
    assert TARGET.prefix('acme', 'sales/summary', RUN_ID) == PREFIX


def test_copy_into_csv():
    statement = TARGET.copy_into(QUERY, PREFIX, AsyncFormat.CSV, Compression.GZIP)

    assert statement.sql == (
        f"COPY INTO 's3://fornax-exports/{PREFIX}'\n"
        'FROM (\n'
        'SELECT id, amount FROM sales WHERE tenant_id = ?\n'
        ')\n'
        'STORAGE_INTEGRATION = FORNAX_S3_INT\n'
        "FILE_FORMAT = (TYPE = CSV FIELD_OPTIONALLY_ENCLOSED_BY = '\"' NULL_IF = () EMPTY_FIELD_AS_NULL = FALSE "
        'COMPRESSION = GZIP)\n'
        'HEADER = TRUE\n'
        'DETAILED_OUTPUT = TRUE'
    )
    assert (statement.bindings, statement.role, statement.session) == (QUERY.bindings, QUERY.role, QUERY.session)


def test_copy_into_json_wraps_rows_into_objects():
    statement = TARGET.copy_into(QUERY, PREFIX, AsyncFormat.JSON, Compression.ZSTD)

    assert statement.sql == (
        f"COPY INTO 's3://fornax-exports/{PREFIX}'\n"
        'FROM (\n'
        'SELECT OBJECT_CONSTRUCT_KEEP_NULL(*) FROM (\n'
        'SELECT id, amount FROM sales WHERE tenant_id = ?\n'
        ')\n'
        ')\n'
        'STORAGE_INTEGRATION = FORNAX_S3_INT\n'
        'FILE_FORMAT = (TYPE = JSON COMPRESSION = ZSTD)\n'
        'DETAILED_OUTPUT = TRUE'
    )


@pytest.mark.parametrize('compression', [Compression.SNAPPY, Compression.NONE])
def test_copy_into_parquet(compression):
    statement = TARGET.copy_into(QUERY, PREFIX, AsyncFormat.PARQUET, compression)

    assert statement.sql.endswith(
        f'FILE_FORMAT = (TYPE = PARQUET COMPRESSION = {compression.name})\nHEADER = TRUE\nDETAILED_OUTPUT = TRUE'
    )


@pytest.mark.parametrize(
    'sql',
    [
        'SELECT 1;',
        '  SELECT 1 ;  \n',
        'SELECT 1\n-- trailing comment',
    ],
)
def test_copy_into_embeds_query_safely(sql):
    statement = TARGET.copy_into(Statement(sql), PREFIX, AsyncFormat.CSV, Compression.NONE)

    query = statement.sql.split('FROM (\n', 1)[1].split('\n)\nSTORAGE_INTEGRATION', 1)[0]
    assert query == sql.strip().removesuffix(';').rstrip()


@pytest.mark.parametrize(
    ('env', 'expected'),
    [
        ({'FORNAX_EXPORTS_BUCKET': 'b', 'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION': 'INT'}, ExportTarget('b', 'INT')),
        ({'FORNAX_EXPORTS_BUCKET': 'b'}, None),
        ({'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION': 'INT'}, None),
        ({'FORNAX_EXPORTS_BUCKET': '', 'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION': 'INT'}, None),
    ],
)
def test_from_env(env, expected):
    assert ExportTarget.from_env(env) == expected


def test_from_env_creates_s3_client():
    target = ExportTarget.from_env({'FORNAX_EXPORTS_BUCKET': 'b', 'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION': 'INT'})

    assert target.s3.meta.service_model.service_name == 's3'


def copy_output(*rows, columns=('FILE_NAME', 'FILE_SIZE', 'ROW_COUNT')):
    types = {'FILE_NAME': Column('FILE_NAME', 'text'), 'FILE_SIZE': Column('FILE_SIZE', 'fixed', 0)}
    return ResultSet(tuple(types.get(name, Column(name, 'fixed', 0)) for name in columns), [list(r) for r in rows])


@pytest.mark.parametrize(
    'file_name',
    ['data_0_0_0.csv.gz', f'{PREFIX}data_0_0_0.csv.gz', f's3://fornax-exports/{PREFIX}data_0_0_0.csv.gz'],
)
def test_files(file_name):
    result = copy_output([file_name, 1024, 10], ['data_0_1_0.csv.gz', 512, 5])

    assert TARGET.files(result, PREFIX) == (
        ExportFile(f'{PREFIX}data_0_0_0.csv.gz', 1024, 10),
        ExportFile(f'{PREFIX}data_0_1_0.csv.gz', 512, 5),
    )


def test_files_lowercase_columns():
    result = copy_output(['data_0_0_0.json.gz', 1, 1], columns=('file_name', 'file_size', 'row_count'))

    assert TARGET.files(result, PREFIX) == (ExportFile(f'{PREFIX}data_0_0_0.json.gz', 1, 1),)


@pytest.mark.parametrize('rows', [[], [[None, 0, 0]], [['', 0, 0]]])
def test_files_without_rows(rows):
    assert TARGET.files(copy_output(*rows), PREFIX) == ()


def test_files_unexpected_columns():
    result = copy_output([10, 100, 50], columns=('ROWS_UNLOADED', 'INPUT_BYTES', 'OUTPUT_BYTES'))

    with pytest.raises(SnowflakeUnavailableError, match='ROWS_UNLOADED, INPUT_BYTES, OUTPUT_BYTES'):
        TARGET.files(result, PREFIX)


def test_link():
    s3 = boto3.client(
        's3',
        region_name='eu-west-1',
        aws_access_key_id='AKIDEXAMPLE',
        aws_secret_access_key='secret',  # ruff: ignore[hardcoded-password-func-arg]
        config=Config(signature_version='s3v4'),
    )
    target = ExportTarget('fornax-exports', 'FORNAX_S3_INT', s3)

    url = urlsplit(target.link(ExportFile(f'{PREFIX}data_0_0_0.csv.gz', 1024, 10)))

    assert url.netloc.startswith('fornax-exports.s3.')
    assert url.path == f'/{PREFIX}data_0_0_0.csv.gz'
    query = parse_qs(url.query)
    assert query['X-Amz-Expires'] == ['86400']
    assert query['X-Amz-Algorithm'] == ['AWS4-HMAC-SHA256']
