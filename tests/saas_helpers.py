"""Helper condivisi dai test della SaaS API (la fixture saas_env è in conftest.py)."""

from fastapi.testclient import TestClient

from saas_app.config import saas_settings


def login_client(app, username: str, password: str) -> TestClient:
    """Client con la sessione già aperta: il login deve riuscire e lasciare il cookie HttpOnly."""
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    assert saas_settings.COOKIE_NAME in client.cookies
    return client
