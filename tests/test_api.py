"""Unit tests for the FastAPI + Mangum serverless API (mocked pipeline)."""

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import groq
import httpx

import api


client = TestClient(api.app)


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_chat_ui_endpoints():
    for path in ("/", "/chat"):
        response = client.get(path)
        assert response.status_code == 200
        assert "HR Policy Assistant" in response.text
        assert 'fetch("/ask"' in response.text


def test_ask_endpoint_returns_answer(monkeypatch):
    monkeypatch.setattr(api.config, "COGNITO_USER_POOL_ID", None)
    monkeypatch.setattr(api.config, "REDIS_RATE_LIMIT_PER_MIN", 0)
    api._agent = None
    fake_agent = MagicMock()

    with patch("api.build_hr_assistant", return_value=fake_agent) as mock_build, patch(
        "api.ask", return_value="20 days of paid annual leave."
    ) as mock_ask:
        response = client.post("/ask", json={"question": "How many annual leave days?"})

    assert response.status_code == 200
    assert response.json() == {"answer": "20 days of paid annual leave."}
    mock_build.assert_called_once()
    mock_ask.assert_called_once_with(fake_agent, "How many annual leave days?")
    api._agent = None


def test_ask_endpoint_rejects_blank_question(monkeypatch):
    monkeypatch.setattr(api.config, "COGNITO_USER_POOL_ID", None)
    monkeypatch.setattr(api.config, "REDIS_RATE_LIMIT_PER_MIN", 0)
    response = client.post("/ask", json={"question": "   "})
    assert response.status_code == 400


def test_ask_endpoint_handles_rate_limit(monkeypatch):
    monkeypatch.setattr(api.config, "COGNITO_USER_POOL_ID", None)
    monkeypatch.setattr(api.config, "REDIS_RATE_LIMIT_PER_MIN", 0)
    api._agent = MagicMock()
    dummy_resp = httpx.Response(429, request=httpx.Request("POST", "https://api.groq.com"))
    err = groq.RateLimitError("rate limit", response=dummy_resp, body=None)

    with patch("api.ask", side_effect=err):
        response = client.post("/ask", json={"question": "What is WFH policy?"})

    assert response.status_code == 429
    api._agent = None

