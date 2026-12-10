"""Tests for POST /admin/restart-server (Railway deployment restart).

The endpoint reads RAILWAY_API_TOKEN / RAILWAY_DEPLOYMENT_ID from the
environment and calls Railway's GraphQL deploymentRestart mutation. No real
token or deployment ID exists in the repo — the Railway call is mocked.

Run from api/: python -m pytest tests/test_restart_server.py
"""
import json
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from routes.monitoring_routes import RAILWAY_GRAPHQL_URL, bp as monitoring_bp


@pytest.fixture()
def app_client():
    app = Flask(__name__)
    app.register_blueprint(monitoring_bp)
    return app.test_client()


def _clear_env(monkeypatch):
    monkeypatch.delenv("RAILWAY_API_TOKEN", raising=False)
    monkeypatch.delenv("RAILWAY_DEPLOYMENT_ID", raising=False)


def _set_env(monkeypatch):
    monkeypatch.setenv("RAILWAY_API_TOKEN", "test-token")
    monkeypatch.setenv("RAILWAY_DEPLOYMENT_ID", "dep-123")


def _ok_response():
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": {"deploymentRestart": True}}
    return resp


def test_unconfigured_when_env_unset(app_client, monkeypatch):
    _clear_env(monkeypatch)
    resp = app_client.post("/admin/restart-server")
    assert resp.status_code == 503
    assert resp.get_json() == {"success": False, "error": "server restart not configured"}


def test_unconfigured_when_only_token_set(app_client, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "test-token")
    resp = app_client.post("/admin/restart-server")
    assert resp.status_code == 503
    assert resp.get_json()["success"] is False


def test_unconfigured_when_only_deployment_id_set(app_client, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("RAILWAY_DEPLOYMENT_ID", "dep-123")
    resp = app_client.post("/admin/restart-server")
    assert resp.status_code == 503
    assert resp.get_json()["success"] is False


def test_restart_ok_calls_railway(app_client, monkeypatch):
    _set_env(monkeypatch)
    with patch("routes.monitoring_routes.requests.post", return_value=_ok_response()) as mock_post:
        resp = app_client.post("/admin/restart-server")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert args[0] == RAILWAY_GRAPHQL_URL
    assert kwargs["headers"]["Authorization"] == "Bearer test-token"
    query = kwargs["json"]["query"]
    assert "deploymentRestart" in query
    assert "dep-123" in query


def test_restart_graphql_errors_are_failure(app_client, monkeypatch):
    _set_env(monkeypatch)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"errors": [{"message": "not found"}]}
    with patch("routes.monitoring_routes.requests.post", return_value=resp):
        result = app_client.post("/admin/restart-server")
    assert result.status_code == 502
    assert result.get_json()["success"] is False


def test_restart_railway_http_error_is_failure(app_client, monkeypatch):
    _set_env(monkeypatch)
    resp = MagicMock()
    resp.status_code = 401
    with patch("routes.monitoring_routes.requests.post", return_value=resp):
        result = app_client.post("/admin/restart-server")
    assert result.status_code == 502
    assert result.get_json()["success"] is False


def test_restart_railway_unreachable_is_failure(app_client, monkeypatch):
    _set_env(monkeypatch)
    import requests

    with patch(
        "routes.monitoring_routes.requests.post",
        side_effect=requests.ConnectionError("boom"),
    ):
        result = app_client.post("/admin/restart-server")
    assert result.status_code == 502
    assert result.get_json()["success"] is False
