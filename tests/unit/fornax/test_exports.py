from uuid import UUID

import pytest

from fornax.exports import ExportTarget
from fornax.models import AsyncFormat, Compression
from fornax.renderer import Binding, Statement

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
