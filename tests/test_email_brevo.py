"""Brevo HTTPS REST API email delivery tests.

Mocks httpx.post so no real email is sent. Verifies the code is delivered via
Brevo (200) and that a provider error yields HTTP 503 (no OTP leak).
"""
import uuid

import httpx
from fastapi.testclient import TestClient

from app import schema
from app.main import app

client = TestClient(app)


def _brevo_env(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "brevo-key-123")
    monkeypatch.setenv("EMAIL_FROM", "TableOrder <orders@example.com>")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    monkeypatch.delenv("EMAIL_API_KEY", raising=False)


def test_brevo_otp_delivery_success(monkeypatch):
    schema.create_all()
    _brevo_env(monkeypatch)
    captured = {}

    class FakeResponse:
        status_code = 200
        text = '{"messageId":"msg-1"}'

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)

    email = f"brevo_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/customer/request-otp", json={"email": email})
    assert r.status_code == 200, r.text
    assert captured["url"] == "https://api.brevo.com/v3/smtp/email"
    assert captured["headers"]["api-key"] == "brevo-key-123"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["json"]["sender"] == {"name": "TableOrder", "email": "orders@example.com"}
    assert captured["json"]["to"] == [{"email": email}]
    assert captured["json"]["subject"] == "Your TableOrder verification code"
    assert "Your one-time code is:" in captured["json"]["textContent"]


def test_brevo_provider_error_returns_503(monkeypatch):
    schema.create_all()
    _brevo_env(monkeypatch)

    class FakeResponse:
        status_code = 400
        text = '{"code":"invalid_key"}'

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)

    email = f"brevoerr_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/customer/request-otp", json={"email": email})
    assert r.status_code == 503, r.text
    assert "dev_code" not in r.json()


def test_brevo_sender_email_plain(monkeypatch):
    schema.create_all()
    monkeypatch.setenv("BREVO_API_KEY", "brevo-key-123")
    monkeypatch.setenv("EMAIL_FROM", "orders@example.com")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    monkeypatch.delenv("EMAIL_API_KEY", raising=False)
    captured = {}

    class FakeResponse:
        status_code = 200
        text = "{}"

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)

    email = f"plain_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/customer/request-otp", json={"email": email})
    assert r.status_code == 200
    assert captured["json"]["sender"]["email"] == "orders@example.com"
    assert captured["json"]["sender"]["name"] == "TableOrder"
