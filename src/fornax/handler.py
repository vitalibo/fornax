"""Stub Lambda handler: answers every route with `501 Not Implemented` and echoes the matched route.

Deliberately depends only on the standard library so the Lambda package needs no third-party code yet.
"""

from __future__ import annotations

import json
from typing import Any

REQUEST_ID_HEADER = 'X-Request-Id'


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # ruff: ignore[unused-function-argument]
    request_id = _request_id(event)
    body = {
        'status': 501,
        'message': 'Not Implemented',
        'requestId': request_id,
        'route': {
            'method': event.get('httpMethod'),
            'resource': event.get('resource'),
            'pathParameters': event.get('pathParameters'),
        },
    }
    return {
        'statusCode': 501,
        'headers': {'Content-Type': 'application/json', REQUEST_ID_HEADER: request_id},
        'body': json.dumps(body),
    }


def _request_id(event: dict[str, Any]) -> str:
    headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
    return headers.get(REQUEST_ID_HEADER.lower()) or (event.get('requestContext') or {}).get('requestId', '')
