import shutil
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from fornax.cdk import FornaxApi

EXAMPLE_REPORTS = Path(__file__).parents[4] / 'examples' / 'reports'


def synth(reports_dir, **kwargs) -> Template:
    stack = cdk.Stack(cdk.App(context={'aws:cdk:bundling-stacks': []}), 'Test')
    FornaxApi(stack, 'Api', reports_dir=reports_dir, **kwargs)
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
        'Environment': {'Variables': {'FORNAX_REPORTS_DIR': 'reports'}},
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
