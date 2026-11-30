import json

from fornax.handler import lambda_handler


def make_event(headers=None):
    return {
        'httpMethod': 'GET',
        'resource': '/reports/sales/summary/async/{runId}',
        'pathParameters': {'runId': '019ac2f4'},
        'headers': headers,
        'requestContext': {'requestId': 'apigw-request-id'},
    }


def test_lambda_handler_returns_not_implemented():
    response = lambda_handler(make_event({'x-request-id': 'client-id'}), None)

    assert response['statusCode'] == 501
    assert response['headers'] == {'Content-Type': 'application/json', 'X-Request-Id': 'client-id'}
    assert json.loads(response['body']) == {
        'status': 501,
        'message': 'Not Implemented',
        'requestId': 'client-id',
        'route': {
            'method': 'GET',
            'resource': '/reports/sales/summary/async/{runId}',
            'pathParameters': {'runId': '019ac2f4'},
        },
    }


def test_lambda_handler_falls_back_to_gateway_request_id():
    response = lambda_handler(make_event(None), None)

    assert response['headers']['X-Request-Id'] == 'apigw-request-id'
    assert json.loads(response['body'])['requestId'] == 'apigw-request-id'
