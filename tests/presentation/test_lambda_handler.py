import json
from unittest.mock import AsyncMock, patch

from src.infrastructure.database import is_serverless_env
from src.presentation.lambda_handler import handler as http_handler
from src.presentation.lambda_worker import handler as worker_handler


def _apigw_v2_event(method: str, path: str, headers: dict | None = None) -> dict:
    return {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": "",
        "headers": headers or {},
        "requestContext": {
            "accountId": "123456789012",
            "apiId": "py-api-test",
            "domainName": "py.execute-api.us-east-1.amazonaws.com",
            "domainPrefix": "py",
            "http": {
                "method": method,
                "path": path,
                "protocol": "HTTP/1.1",
                "sourceIp": "127.0.0.1",
                "userAgent": "pytest",
            },
            "requestId": "req-py-1",
            "routeKey": f"{method} {path}",
            "stage": "$default",
            "time": "24/Dec/2026:00:00:00 +0000",
            "timeEpoch": 1798070400000,
        },
        "isBase64Encoded": False,
    }


def test_is_serverless_env_detects_lambda_and_flag(monkeypatch):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.delenv("SERVERLESS", raising=False)
    assert is_serverless_env() is False

    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "inventory-python-api")
    assert is_serverless_env() is True

    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("SERVERLESS", "true")
    assert is_serverless_env() is True


def test_lambda_http_health_returns_200():
    response = http_handler(_apigw_v2_event("GET", "/health"), {})
    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["status"] == "healthy"


def test_lambda_worker_drains_single_outbox_batch():
    publisher = AsyncMock()
    worker = AsyncMock()
    worker.process_batch.return_value = 3

    with patch("src.presentation.lambda_worker.build_event_delivery", return_value=(publisher, worker)):
        result = worker_handler({"source": "aws.events"}, {})

    assert result == {"status": "ok", "processed": 3}
    publisher.start.assert_awaited_once()
    worker.process_batch.assert_awaited_once()
    publisher.stop.assert_awaited_once()
