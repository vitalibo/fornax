"""OpenAPI 3.0 definition for `SpecRestApi`, generated from the report registry (explicit routes per report/mode)."""

from __future__ import annotations

from typing import Any

from fornax.models import Mode, Report
from fornax.reports import ReportRegistry

_NOT_FOUND_TEMPLATE = '{"status": 404, "message": "Not Found", "requestId": "$context.requestId"}'
_GATEWAY_RESPONSES = {
    'MISSING_AUTHENTICATION_TOKEN': (404, _NOT_FOUND_TEMPLATE),
    'RESOURCE_NOT_FOUND': (404, _NOT_FOUND_TEMPLATE),
    'THROTTLED': (429, '{"status": 429, "message": "Too Many Requests", "requestId": "$context.requestId"}'),
    'INTEGRATION_TIMEOUT': (504, '{"status": 504, "message": "Gateway Timeout", "requestId": "$context.requestId"}'),
}


def build_openapi(registry: ReportRegistry, integration_uri: str, title: str = 'Fornax API') -> dict[str, Any]:
    """Build the OpenAPI document; every operation is a Lambda proxy integration to `integration_uri`."""

    def operation(summary: str, success: str) -> dict[str, Any]:
        return {
            'summary': summary,
            'responses': {success: {'description': summary}},
            'x-amazon-apigateway-integration': {
                'type': 'aws_proxy',
                'httpMethod': 'POST',
                'uri': integration_uri,
                'passthroughBehavior': 'when_no_match',
            },
        }

    paths: dict[str, Any] = {'/reports': {'get': operation('List of available reports', '200')}}
    for report in registry:
        paths.update(_report_paths(report, operation))

    return {
        'openapi': '3.0.1',
        'info': {'title': title, 'version': '1.0'},
        'paths': paths,
        'x-amazon-apigateway-gateway-responses': {
            name: {
                'statusCode': str(status),
                'responseParameters': {
                    'gatewayresponse.header.X-Request-Id': 'context.requestId',
                },
                'responseTemplates': {'application/json': template},
            }
            for name, (status, template) in _GATEWAY_RESPONSES.items()
        },
    }


def _report_paths(report: Report, operation: Any) -> dict[str, Any]:
    base = f'/reports/{report.path}'
    run_id = {'name': 'runId', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}

    paths: dict[str, Any] = {
        base: {'get': operation(f'Describe report {report.path}', '200')},
    }
    if Mode.SYNC in report.modes:
        paths[f'{base}/sync'] = {
            'post': operation(f'Run report {report.path} synchronously', '200'),
        }
    if Mode.ASYNC in report.modes:
        paths[f'{base}/async'] = {
            'post': operation(f'Submit async export of {report.path}', '202'),
        }
        paths[f'{base}/async/{{runId}}'] = {
            'parameters': [run_id],
            'get': operation(f'Status of an async run of {report.path}', '200'),
            'delete': operation(f'Cancel an async run of {report.path}', '200'),
        }
    return paths
