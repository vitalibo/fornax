from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import boto3
import pytest
from moto import mock_aws

from fornax.models import RunStatus
from fornax.runs import DynamoDBRunRepository, ExportFile, RunRecord, RunWriteConflictError

TABLE = 'Runs'
RUN_ID = UUID('019ac2f4-8b10-7c4d-9a12-3f4e5d6c7b8a')
CREATED = datetime(2026, 11, 26, 0, 15, tzinfo=UTC)
UPDATED = datetime(2026, 11, 26, 0, 16, tzinfo=UTC)
FINISHED = datetime(2026, 11, 26, 0, 16, 42, tzinfo=UTC)
EXPIRES = datetime(2026, 12, 3, 0, 15, tzinfo=UTC)
ERRORS = {'runtime': {'details': [{'type': 'timeout', 'msg': 'Query execution timed out'}]}}

SUBMITTED = RunRecord(
    tenant_id='acme',
    report_path='sales/summary',
    run_id=RUN_ID,
    status=RunStatus.SUBMITTED,
    created_at=CREATED,
    updated_at=CREATED,
    expires_at=EXPIRES,
)


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        (
            {'status': RunStatus.RUNNING, 'updated_at': UPDATED},
            {'status': 'RUNNING', 'updatedAt': '2026-11-26T00:16:00Z'},
        ),
        (
            {'status': RunStatus.COMPLETED, 'finished_at': FINISHED},
            {
                'status': 'COMPLETED',
                'finishedAt': '2026-11-26T00:16:42Z',
                'expiresAt': '2026-12-03T00:15:00Z',
                'links': ['https://a', 'https://b'],
            },
        ),
        (
            {'status': RunStatus.FAILED, 'finished_at': FINISHED, 'errors': ERRORS},
            {'status': 'FAILED', 'finishedAt': '2026-11-26T00:16:42Z', 'errors': ERRORS},
        ),
        (
            {'status': RunStatus.CANCELLED, 'finished_at': FINISHED},
            {'status': 'CANCELLED', 'finishedAt': '2026-11-26T00:16:42Z'},
        ),
        (
            {'status': RunStatus.EXPIRED, 'finished_at': FINISHED},
            {'status': 'EXPIRED', 'finishedAt': '2026-11-26T00:16:42Z'},
        ),
    ],
)
def test_to_run_exposes_fields_of_the_status(changes, expected):
    run = replace(SUBMITTED, **{'errors': ERRORS} | changes)

    assert run.to_run(('https://a', 'https://b')).to_response() == {
        'runId': str(RUN_ID),
        'createdAt': '2026-11-26T00:15:00Z',
    } | expected


def test_to_run_completed_without_files():
    run = replace(SUBMITTED, status=RunStatus.COMPLETED, finished_at=FINISHED)

    assert run.to_run().links == ()


@pytest.fixture
def client():
    with mock_aws():
        client = boto3.client('dynamodb', region_name='us-east-1')
        client.create_table(
            TableName=TABLE,
            KeySchema=[{'AttributeName': 'pk', 'KeyType': 'HASH'}, {'AttributeName': 'runId', 'KeyType': 'RANGE'}],
            AttributeDefinitions=[
                {'AttributeName': 'pk', 'AttributeType': 'S'},
                {'AttributeName': 'runId', 'AttributeType': 'S'},
            ],
            BillingMode='PAY_PER_REQUEST',
        )
        yield client


@pytest.fixture
def repository(client):
    return DynamoDBRunRepository(TABLE, client)


def test_create_stores_item(repository, client):
    repository.create(SUBMITTED)

    item = client.get_item(TableName=TABLE, Key={'pk': {'S': 'acme:sales/summary'}, 'runId': {'S': str(RUN_ID)}})
    assert item['Item'] == {
        'pk': {'S': 'acme:sales/summary'},
        'runId': {'S': str(RUN_ID)},
        'status': {'S': 'SUBMITTED'},
        'createdAt': {'S': '2026-11-26T00:15:00Z'},
        'updatedAt': {'S': '2026-11-26T00:15:00Z'},
        'expiresAt': {'N': '1796256900'},
        'version': {'N': '1'},
    }


def test_create_existing_run(repository):
    repository.create(SUBMITTED)

    with pytest.raises(RunWriteConflictError):
        repository.create(replace(SUBMITTED, status=RunStatus.FAILED))
    assert repository.get('acme', 'sales/summary', RUN_ID) == SUBMITTED


def test_get_round_trip(repository):
    run = replace(SUBMITTED, statement_handle='01b2-handle')
    repository.create(run)

    assert repository.get('acme', 'sales/summary', RUN_ID) == run


@pytest.mark.parametrize(('tenant_id', 'report_path'), [('globex', 'sales/summary'), ('acme', 'sales/daily')])
def test_get_is_scoped_to_tenant_and_report(repository, tenant_id, report_path):
    repository.create(SUBMITTED)

    assert repository.get(tenant_id, report_path, RUN_ID) is None


def test_update(repository):
    repository.create(SUBMITTED)
    completed = replace(
        SUBMITTED,
        status=RunStatus.COMPLETED,
        updated_at=FINISHED,
        finished_at=FINISHED,
        files=(ExportFile('data_0_0_0.csv.gz', 1024, 10), ExportFile('data_0_1_0.csv.gz', 512, 5)),
    )

    assert repository.update(completed) == replace(completed, version=2)
    assert repository.get('acme', 'sales/summary', RUN_ID) == replace(completed, version=2)


def test_update_failed_with_errors(repository):
    repository.create(SUBMITTED)
    failed = replace(SUBMITTED, status=RunStatus.FAILED, updated_at=FINISHED, finished_at=FINISHED, errors=ERRORS)

    repository.update(failed)

    assert repository.get('acme', 'sales/summary', RUN_ID) == replace(failed, version=2)


def test_update_keeps_unset_fields(repository):
    repository.create(replace(SUBMITTED, statement_handle='01b2-handle'))

    repository.update(replace(SUBMITTED, status=RunStatus.RUNNING, updated_at=UPDATED))

    assert repository.get('acme', 'sales/summary', RUN_ID).statement_handle == '01b2-handle'


def test_update_stale_version(repository):
    repository.create(SUBMITTED)
    repository.update(replace(SUBMITTED, status=RunStatus.RUNNING, updated_at=UPDATED))

    with pytest.raises(RunWriteConflictError):
        repository.update(replace(SUBMITTED, status=RunStatus.CANCELLED, finished_at=FINISHED))
    assert repository.get('acme', 'sales/summary', RUN_ID).status is RunStatus.RUNNING


@pytest.mark.parametrize('status', [s for s in RunStatus if s.is_terminal])
def test_update_terminal_run(repository, status):
    repository.create(replace(SUBMITTED, status=status, finished_at=FINISHED))

    with pytest.raises(RunWriteConflictError):
        repository.update(replace(SUBMITTED, status=RunStatus.CANCELLED, finished_at=FINISHED))
    assert repository.get('acme', 'sales/summary', RUN_ID).status is status


def test_update_missing_run(repository):
    with pytest.raises(RunWriteConflictError):
        repository.update(SUBMITTED)
    assert repository.get('acme', 'sales/summary', RUN_ID) is None


def test_from_env(client, monkeypatch):
    monkeypatch.setenv('FORNAX_RUNS_TABLE', TABLE)
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-east-1')

    DynamoDBRunRepository.from_env().create(SUBMITTED)

    assert DynamoDBRunRepository(TABLE, client).get('acme', 'sales/summary', RUN_ID) == SUBMITTED
