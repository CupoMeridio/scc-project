"""Superficie HTTP della SaaS API: header di sicurezza, metodi ammessi, /api/health non bloccato dal DB."""


import threading
import time

from fastapi.testclient import TestClient


def test_slow_db_does_not_block_health(saas_env):
    """P8: un DB lento in un endpoint `def` non deve bloccare /api/health."""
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
    assert elapsed_ms < 100.0, f"/api/health ha impiegato {elapsed_ms:.1f} ms"

def test_p3_security_headers_and_405_on_write_methods(saas_env):
    """P3: gli header di sicurezza devono essere presenti sulle risposte di /api e i metodi
    di scrittura non ammessi devono ricevere 405 (il filtro metodi NON è più nell'Ingress)."""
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
        # Gli header di sicurezza valgono anche sulle risposte di errore.
        assert rejected.headers["X-Frame-Options"] == "DENY"

def test_p3_frontend_nginx_rejects_write_methods_and_sets_headers():
    """P3: il portale statico (frontend/nginx.conf) deve respingere i metodi di scrittura con
    405 e dichiarare gli header di sicurezza (prima erano nell'Ingress, ora nel frontend)."""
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
