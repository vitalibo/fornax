import shutil
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk.assertions import Match, Template

from fornax.cdk import FornaxApi, SnowflakeConfig

EXAMPLE_REPORTS = Path(__file__).parents[4] / 'examples' / 'reports'


def synth(reports_dir, **snowflake) -> Template:
    stack = cdk.Stack(cdk.App(context={'aws:cdk:bundling-stacks': []}), 'Test')
    secret = secretsmanager.Secret(stack, 'Key')
    config = SnowflakeConfig(account='myorg-myaccount', user='FORNAX_SVC', private_key_secret=secret, **snowflake)
    FornaxApi(stack, 'Api', reports_dir=reports_dir, snowflake=config)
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
                'FORNAX_RUNS_TABLE': Match.any_value(),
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
