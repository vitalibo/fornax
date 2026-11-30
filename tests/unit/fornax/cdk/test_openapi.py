from fornax.cdk.openapi import build_openapi
from fornax.models import Report
from fornax.reports import ReportRegistry

URI = 'arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/fn/invocations'


def make_registry(*reports):
    return ReportRegistry(
        Report.model_validate({'path': path, 'snowflake': {'query': 'SELECT 1'}} | extra) for path, extra in reports
    )


def test_build_openapi_routes_follow_modes():
    registry = make_registry(
        ('customers', {}),
        ('sales/daily', {'modes': ['sync']}),
        ('inventory/snapshot', {'modes': ['async']}),
    )

    spec = build_openapi(registry, URI)

    assert spec['openapi'] == '3.0.1'
    assert {path: sorted(set(ops) - {'parameters'}) for path, ops in spec['paths'].items()} == {
        '/reports': ['get'],
        '/reports/customers': ['get'],
        '/reports/customers/sync': ['post'],
        '/reports/customers/async': ['post'],
        '/reports/customers/async/{runId}': ['delete', 'get'],
        '/reports/inventory/snapshot': ['get'],
        '/reports/inventory/snapshot/async': ['post'],
        '/reports/inventory/snapshot/async/{runId}': ['delete', 'get'],
        '/reports/sales/daily': ['get'],
        '/reports/sales/daily/sync': ['post'],
    }


def test_build_openapi_operations_are_lambda_proxy():
    spec = build_openapi(make_registry(('customers', {})), URI)

    operations = [op for ops in spec['paths'].values() for name, op in ops.items() if name != 'parameters']
    assert len(operations) == 6
    for op in operations:
        assert op['x-amazon-apigateway-integration'] == {
            'type': 'aws_proxy',
            'httpMethod': 'POST',
            'uri': URI,
            'passthroughBehavior': 'when_no_match',
        }
    assert list(spec['paths']['/reports/customers/async']['post']['responses']) == ['202']
    assert spec['paths']['/reports/customers/async/{runId}']['parameters'] == [
        {'name': 'runId', 'in': 'path', 'required': True, 'schema': {'type': 'string'}},
    ]


def test_build_openapi_gateway_responses():
    responses = build_openapi(make_registry(), URI)['x-amazon-apigateway-gateway-responses']

    assert {name: r['statusCode'] for name, r in responses.items()} == {
        'MISSING_AUTHENTICATION_TOKEN': '404',
        'RESOURCE_NOT_FOUND': '404',
        'THROTTLED': '429',
        'INTEGRATION_TIMEOUT': '504',
    }
    assert responses['MISSING_AUTHENTICATION_TOKEN']['responseTemplates'] == {
        'application/json': '{"status": 404, "message": "Not Found", "requestId": "$context.requestId"}',
    }
    assert responses['THROTTLED']['responseParameters'] == {
        'gatewayresponse.header.X-Request-Id': 'context.requestId',
    }
