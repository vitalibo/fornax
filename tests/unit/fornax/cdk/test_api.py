import re
import shutil
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk.assertions import Match, Template

from fornax.cdk import FornaxApi, SnowflakeConfig
from fornax.cdk.api import storage_integration_sql

EXAMPLE_REPORTS = Path(__file__).parents[4] / 'examples' / 'reports'


def synth(reports_dir, removal_policy=cdk.RemovalPolicy.DESTROY, **snowflake) -> Template:
    stack = cdk.Stack(cdk.App(context={'aws:cdk:bundling-stacks': []}), 'Test')
    secret = secretsmanager.Secret(stack, 'Key')
    config = SnowflakeConfig(account='myorg-myaccount', user='FORNAX_SVC', private_key_secret=secret, **snowflake)
    FornaxApi(stack, 'Api', reports_dir=reports_dir, snowflake=config, removal_policy=removal_policy)
    return Template.from_stack(stack)


@pytest.fixture(scope='module')
def template():
    return synth(EXAMPLE_REPORTS)


def test_lambda_function(template):
    template.has_resource_properties('AWS::Lambda::Function', {
        'Runtime': 'python3.14',
        'Architectures': ['arm64'],
        'Handler': 'fornax.handler.lambda_handler',
        'MemorySize': 512,
        'Timeout': 30,
        'Environment': {
            'Variables': {
                'FORNAX_REPORTS_DIR': 'reports',
                'FORNAX_SNOWFLAKE_ACCOUNT': 'myorg-myaccount',
                'FORNAX_SNOWFLAKE_USER': 'FORNAX_SVC',
                'FORNAX_SNOWFLAKE_PRIVATE_KEY_SECRET_ARN': {'Ref': Match.string_like_regexp('^Key')},
                'FORNAX_SNOWFLAKE_STORAGE_INTEGRATION': 'FORNAX_S3_INT',
                'FORNAX_RUNS_TABLE': Match.any_value(),
                'FORNAX_EXPORTS_BUCKET': {'Ref': Match.string_like_regexp('^ApiExports')},
            },
        },
    })
    template.has_resource_properties('AWS::Logs::LogGroup', {'RetentionInDays': 30})


def test_rest_api_from_reports(template):
    template.resource_count_is('AWS::ApiGateway::RestApi', 1)
    template.resource_count_is('AWS::ApiGateway::Account', 0)
    template.has_resource_properties('AWS::ApiGateway::RestApi', {
        'EndpointConfiguration': {'Types': ['REGIONAL']},
        'Body': {
            'paths': Match.object_like({
                '/reports': Match.any_value(),
                '/reports/sales/daily/sync': Match.any_value(),
                '/reports/inventory/snapshot/async/{runId}': Match.any_value(),
            }),
        },
    })
    template.has_resource_properties('AWS::ApiGateway::Stage', {
        'StageName': 'v1',
        'MethodSettings': [Match.object_like({'ThrottlingRateLimit': 10, 'ThrottlingBurstLimit': 20})],
    })


def test_single_wildcard_invoke_permission(template):
    template.resource_count_is('AWS::Lambda::Permission', 1)
    template.has_resource_properties('AWS::Lambda::Permission', {
        'Principal': 'apigateway.amazonaws.com',
        'SourceArn': {'Fn::Join': ['', Match.array_with([Match.string_like_regexp(r'/\*/\*/\*$')])]},
    })


def test_deployment_changes_with_reports(tmp_path):
    reports = tmp_path / 'reports'
    shutil.copytree(EXAMPLE_REPORTS, reports)

    def deployment_id():
        return next(iter(synth(reports).find_resources('AWS::ApiGateway::Deployment')))

    before = deployment_id()
    snapshot = reports / 'inventory' / 'snapshot.yaml'
    snapshot.write_text(snapshot.read_text().replace('  - async\n', '  - async\n  - sync\n'))

    assert deployment_id() != before


def test_snowflake_context_settings():
    template = synth(EXAMPLE_REPORTS, warehouse='WH', role='ROLE', database='DB', schema='PUBLIC')

    template.has_resource_properties('AWS::Lambda::Function', {
        'Environment': {
            'Variables': Match.object_like({
                'FORNAX_SNOWFLAKE_WAREHOUSE': 'WH',
                'FORNAX_SNOWFLAKE_ROLE': 'ROLE',
                'FORNAX_SNOWFLAKE_DATABASE': 'DB',
                'FORNAX_SNOWFLAKE_SCHEMA': 'PUBLIC',
            }),
        },
    })


def test_lambda_can_read_private_key_secret(template):
    template.has_resource_properties('AWS::IAM::Policy', {
        'PolicyDocument': {
            'Statement': Match.array_with([
                {
                    'Action': ['secretsmanager:GetSecretValue', 'secretsmanager:DescribeSecret'],
                    'Effect': 'Allow',
                    'Resource': {'Ref': Match.string_like_regexp('^Key')},
                },
            ]),
        },
    })


def test_runs_table(template):
    template.resource_count_is('AWS::DynamoDB::GlobalTable', 1)
    template.has_resource('AWS::DynamoDB::GlobalTable', {
        'DeletionPolicy': 'Delete',
        'Properties': {
            'KeySchema': [{'AttributeName': 'pk', 'KeyType': 'HASH'}, {'AttributeName': 'runId', 'KeyType': 'RANGE'}],
            'BillingMode': 'PAY_PER_REQUEST',
            'TimeToLiveSpecification': {'AttributeName': 'expiresAt', 'Enabled': True},
        },
    })
    template.has_resource_properties('AWS::Lambda::Function', {
        'Environment': {
            'Variables': Match.object_like({'FORNAX_RUNS_TABLE': {'Ref': Match.string_like_regexp('^ApiRuns')}}),
        },
    })


def test_lambda_can_only_read_and_write_runs(template):
    template.has_resource_properties('AWS::IAM::Policy', {
        'PolicyDocument': {
            'Statement': Match.array_with([
                {
                    'Action': ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem'],
                    'Effect': 'Allow',
                    'Resource': {'Fn::GetAtt': [Match.string_like_regexp('^ApiRuns'), 'Arn']},
                },
            ]),
        },
    })


def test_exports_bucket(template):
    template.resource_count_is('AWS::S3::Bucket', 1)
    template.has_resource('AWS::S3::Bucket', {
        'DeletionPolicy': 'Delete',
        'Properties': Match.object_like({
            'PublicAccessBlockConfiguration': {
                'BlockPublicAcls': True,
                'BlockPublicPolicy': True,
                'IgnorePublicAcls': True,
                'RestrictPublicBuckets': True,
            },
            'BucketEncryption': {
                'ServerSideEncryptionConfiguration': [{'ServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}],
            },
            'LifecycleConfiguration': {
                'Rules': [
                    {
                        'ExpirationInDays': 10,
                        'AbortIncompleteMultipartUpload': {'DaysAfterInitiation': 1},
                        'Status': 'Enabled',
                    },
                ],
            },
        }),
    })
    template.has_resource_properties('AWS::S3::BucketPolicy', {
        'PolicyDocument': {
            'Statement': Match.array_with([
                Match.object_like({
                    'Effect': 'Deny',
                    'Action': 's3:*',
                    'Condition': {'Bool': {'aws:SecureTransport': 'false'}},
                }),
            ]),
        },
    })
    template.resource_count_is('Custom::S3AutoDeleteObjects', 1)


def test_retained_storage():
    template = synth(EXAMPLE_REPORTS, removal_policy=cdk.RemovalPolicy.RETAIN)

    template.has_resource('AWS::S3::Bucket', {'DeletionPolicy': 'Retain'})
    template.has_resource('AWS::DynamoDB::GlobalTable', {'DeletionPolicy': 'Retain'})
    template.resource_count_is('Custom::S3AutoDeleteObjects', 0)


def test_lambda_can_read_exports(template):
    template.has_resource_properties('AWS::IAM::Policy', {
        'PolicyDocument': {
            'Statement': Match.array_with([
                {
                    'Action': 's3:GetObject',
                    'Effect': 'Allow',
                    'Resource': {
                        'Fn::Join': ['', [{'Fn::GetAtt': [Match.string_like_regexp('^ApiExports'), 'Arn']}, '/*']],
                    },
                },
            ]),
        },
        'Roles': [{'Ref': Match.string_like_regexp('^ApiFunctionServiceRole')}],
    })


def test_snowflake_role_before_storage_integration(template):
    template.has_resource_properties('AWS::IAM::Role', {
        'AssumeRolePolicyDocument': {
            'Statement': [
                {
                    'Action': 'sts:AssumeRole',
                    'Effect': 'Allow',
                    'Principal': {'AWS': {'Fn::Join': ['', Match.array_with([':root'])]}},
                },
            ],
        },
        'Description': 'Snowflake Storage Integration (Fornax)',
    })


def test_snowflake_role_trusts_storage_integration():
    template = synth(
        EXAMPLE_REPORTS,
        aws_iam_user_arn='arn:aws:iam::123456789012:user/abc1-b-self1234',
        external_id='MYACCOUNT_SFCRole=2_abc=',
    )

    template.has_resource_properties('AWS::IAM::Role', {
        'AssumeRolePolicyDocument': {
            'Statement': [
                {
                    'Action': 'sts:AssumeRole',
                    'Effect': 'Allow',
                    'Principal': {'AWS': 'arn:aws:iam::123456789012:user/abc1-b-self1234'},
                    'Condition': {'StringEquals': {'sts:ExternalId': 'MYACCOUNT_SFCRole=2_abc='}},
                },
            ],
        },
    })


def test_snowflake_role_can_only_write_exports(template):
    template.has_resource_properties('AWS::IAM::Policy', {
        'PolicyDocument': {
            'Statement': [
                {
                    'Action': ['s3:PutObject', 's3:DeleteObject'],
                    'Effect': 'Allow',
                    'Resource': {
                        'Fn::Join': ['', [{'Fn::GetAtt': [Match.string_like_regexp('^ApiExports'), 'Arn']}, '/*']],
                    },
                },
                {
                    'Action': ['s3:ListBucket', 's3:GetBucketLocation'],
                    'Effect': 'Allow',
                    'Resource': {'Fn::GetAtt': [Match.string_like_regexp('^ApiExports'), 'Arn']},
                },
            ],
        },
        'Roles': [{'Ref': Match.string_like_regexp('^ApiSnowflakeRole')}],
    })


def test_outputs(template):
    names = {re.sub(r'[0-9A-F]{8}$', '', name) for name in template.find_outputs('*')}

    assert names == {'ApiRestApiEndpoint', 'ApiExportsBucketUri', 'ApiSnowflakeRoleArn', 'ApiStorageIntegrationSql'}


@pytest.mark.parametrize(
    ('role', 'grant'),
    [('FORNAX_ROLE', ' GRANT USAGE ON INTEGRATION FORNAX_S3_INT TO ROLE FORNAX_ROLE;'), (None, '')],
)
def test_storage_integration_sql(role, grant):
    secret = secretsmanager.Secret.from_secret_name_v2(cdk.Stack(), 'Key', 'key')
    config = SnowflakeConfig(account='acc', user='U', private_key_secret=secret, role=role)

    sql = storage_integration_sql(config, 'arn:aws:iam::123456789012:role/sf', 's3://exports/')

    assert sql == (
        "CREATE STORAGE INTEGRATION IF NOT EXISTS FORNAX_S3_INT TYPE = EXTERNAL_STAGE STORAGE_PROVIDER = 'S3' "
        "ENABLED = TRUE STORAGE_AWS_ROLE_ARN = 'arn:aws:iam::123456789012:role/sf' "
        f"STORAGE_ALLOWED_LOCATIONS = ('s3://exports/');{grant} DESC STORAGE INTEGRATION FORNAX_S3_INT;"
    )
