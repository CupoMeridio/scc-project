"""Helpers shared by the SaaS API tests (the saas_env fixture is in conftest.py)."""

from fastapi.testclient import TestClient

from saas_app.config import saas_settings


def login_client(app, username: str, password: str) -> TestClient:
    """Client with an open session: the login must succeed and leave the HttpOnly cookie."""
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    assert saas_settings.COOKIE_NAME in client.cookies
    return client
