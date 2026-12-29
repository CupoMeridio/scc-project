"""HTTP surface of the SaaS API: security headers, allowed methods, /api/health not blocked by the DB."""


import threading
import time

from fastapi.testclient import TestClient


def test_slow_db_does_not_block_health(saas_env):
    """P8: a slow DB in a `def` endpoint must not block /api/health."""
    app, _, monkeypatch, _ = saas_env
    from saas_app.services import patient_service

    original = patient_service.repo.get_patient_by_user_id

    def slow_lookup(db, user_id):
        time.sleep(0.4)
        return original(db, user_id)

    monkeypatch.setattr(patient_service.repo, "get_patient_by_user_id", slow_lookup)

    client = TestClient(app)
    assert client.post(
        "/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}
    ).status_code == 200

    slow_call = threading.Thread(target=lambda: client.get("/api/patient/summary"))
    slow_call.start()
    time.sleep(0.05)

    start = time.perf_counter()
    health = client.get("/api/health")
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    slow_call.join(timeout=10)

    assert health.status_code == 200
    assert elapsed_ms < 100.0, f"/api/health took {elapsed_ms:.1f} ms"

def test_p3_security_headers_and_405_on_write_methods(saas_env):
    """P3: the security headers must be present on the /api responses and disallowed
    write methods must receive 405 (the backend filters the methods, not the gateway)."""
    app, _, _, _ = saas_env
    client = TestClient(app)

    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "default-src 'none'" in res.headers["Content-Security-Policy"]
    assert "max-age=31536000" in res.headers["Strict-Transport-Security"]
    assert res.headers.get("X-Request-ID")

    for method in ("put", "delete"):
        rejected = getattr(client, method)("/api/health")
        assert rejected.status_code == 405, f"{method.upper()} /api/health -> {rejected.status_code}"
        # The security headers apply to error responses too.
        assert rejected.headers["X-Frame-Options"] == "DENY"

def test_p3_frontend_nginx_rejects_write_methods_and_sets_headers():
    """P3: the static portal (frontend/nginx.conf) must reject write methods with
    405 and declare the security headers."""
    from pathlib import Path

    conf = (Path(__file__).resolve().parent.parent / "frontend" / "nginx.conf").read_text(
        encoding="utf-8"
    )
    assert "request_method" in conf and "405" in conf
    for header in (
        "X-Frame-Options",
        "X-Content-Type-Options",
        "Referrer-Policy",
        "Content-Security-Policy",
    ):
        assert header in conf
