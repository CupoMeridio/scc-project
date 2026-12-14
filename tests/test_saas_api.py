"""
FILE: tests/test_saas_api.py
RUOLO: Suite di test per IAM/Cookie HttpOnly, RBAC, revoca, correttezza clinica, servizi e idempotenza.
"""

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker


def _ephemeral_ed25519_pems() -> tuple[str, str]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return priv_pem, pub_pem

from app.main import app as ml_app
from saas_app import db as saas_db
from saas_app import repositories as saas_repo
from saas_app.auth import hash_device_key, reset_rate_limiters, verify_password
from saas_app.config import SaasSettings, saas_settings
from saas_app.main import app as saas_app
from saas_app.models import AuditLog, CgmReading, Device, MealPrediction, Patient, User
from saas_app.seed import seed_database
from saas_app.services import doctor_service


@pytest.fixture()
def saas_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_saas.db"
    test_engine = saas_db.build_engine(f"sqlite:///{db_file}")
    TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

    monkeypatch.setattr(saas_db, "engine", test_engine)
    monkeypatch.setattr(saas_db, "SessionLocal", TestSessionLocal)

    from saas_app import main as saas_main
    monkeypatch.setattr(saas_main, "SessionLocal", TestSessionLocal)
    priv_pem, pub_pem = _ephemeral_ed25519_pems()
    monkeypatch.setattr(saas_settings, "SAAS_ENV", "test")
    monkeypatch.setattr(saas_settings, "COOKIE_SECURE", False)
    monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setattr(saas_settings, "JWT_PUBLIC_KEY_PEM", pub_pem)
    monkeypatch.setattr(saas_settings, "IAM_PROVISION_TOKEN", "p" * 40)
    monkeypatch.setattr(saas_settings, "TOTP_ENCRYPTION_KEY", "ab" * 32)
    # Secondo fattore obbligatorio verificato nel suo test; altrove i ruoli entrano con la password.
    monkeypatch.setattr(saas_settings, "TOTP_REQUIRED_ROLES", frozenset())
    monkeypatch.setattr(saas_settings, "DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    saas_settings.validate_security_secrets()
    reset_rate_limiters()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig
    from pathlib import Path

    alembic_cfg = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    alembic_command.upgrade(alembic_cfg, "head")
    with TestSessionLocal() as session:
        device_keys = seed_database(
            session,
            force_minimal=True,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
        )

    with TestClient(ml_app) as ml_tc:
        def fake_call_ml_predict(patient_code: str, glucose_history, exogenous_inputs):
            resp = ml_tc.post(
                "/predict",
                json={
                    "patient_id": f"patient_{patient_code}",
                    "glucose_history": glucose_history,
                    "exogenous_inputs": exogenous_inputs,
                },
            )
            assert resp.status_code == 200
            from saas_app.clinical import MlPredictResponse
            return MlPredictResponse.model_validate(resp.json())

        def fake_collect_metrics():
            return [ml_tc.get("/metrics").json()]

        from saas_app.services import manager_service, patient_service
        monkeypatch.setattr(patient_service, "call_ml_predict", fake_call_ml_predict)
        monkeypatch.setattr(manager_service, "collect_ml_pod_metrics", fake_collect_metrics)
        # doctor_service apre una Session separata per l'audit degli accessi negati.
        monkeypatch.setattr(doctor_service, "SessionLocal", TestSessionLocal)

        yield saas_app, TestSessionLocal, monkeypatch, device_keys


def _login_client(app, username: str, password: str) -> TestClient:
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    assert saas_settings.COOKIE_NAME in client.cookies
    return client


def test_fail_fast_on_missing_secrets_in_production():
    cfg = SaasSettings()
    cfg.SAAS_ENV = "production"
    cfg.SERVICE_MODE = "iam"
    cfg.JWT_PRIVATE_KEY_PEM = ""
    with pytest.raises(RuntimeError):
        cfg.validate_security_secrets()


def test_rbac_cookie_logout_revocation_and_rate_limit(saas_env):
    app, _, _, _ = saas_env

    anon = TestClient(app)
    assert anon.get("/api/patient/summary").status_code == 401
    assert anon.get("/api/doctor/patients").status_code == 401
    assert anon.get("/api/manager/dashboard").status_code == 401

    # Password > 72 byte rifiutata con 422
    too_long = anon.post("/api/auth/login", json={"username": "manager", "password": "A" * 73})
    assert too_long.status_code == 422

    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    d_client = _login_client(app, "dr.rossi", "TestDoctor-2026!")
    m_client = _login_client(app, "manager", "TestManager-2026!")

    # Isolamento RBAC tramite cookie HttpOnly
    assert p_client.get("/api/doctor/patients").status_code == 403
    assert p_client.get("/api/manager/dashboard").status_code == 403
    assert d_client.get("/api/patient/summary").status_code == 403
    assert d_client.get("/api/manager/dashboard").status_code == 403
    assert m_client.get("/api/patient/summary").status_code == 403
    assert m_client.get("/api/doctor/patients").status_code == 403

    # Verifica revoca token al logout anche se il client conserva il vecchio cookie
    saved_cookie = p_client.cookies.get(saas_settings.COOKIE_NAME)
    out = p_client.post("/api/auth/logout")
    assert out.status_code == 200
    assert p_client.get("/api/auth/me").status_code == 401
    replay = TestClient(app, cookies={saas_settings.COOKIE_NAME: saved_cookie})
    assert replay.get("/api/auth/me").status_code == 401

    # Rate limit per indirizzo su /api/auth/login (username diversi: conta l'IP)
    reset_rate_limiters()
    for i in range(12):
        r = anon.post("/api/auth/login", json={"username": f"guess{i}", "password": "wrongpassword"})
        assert r.status_code == 401
    blocked = anon.post("/api/auth/login", json={"username": "guess99", "password": "wrongpassword"})
    assert blocked.status_code == 429


def test_password_change_flow_and_session_invalidation(saas_env):
    """Il cambio password è forzato per i pazienti e invalida tutte le sessioni precedenti."""
    app, _, _, _ = saas_env
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"})
    assert res.status_code == 200
    assert res.json()["user"]["must_change_password"] is True
    assert client.get("/api/auth/me").json()["must_change_password"] is True

    old_cookie = client.cookies.get(saas_settings.COOKIE_NAME)

    # Vecchia password errata → 401
    bad_old = client.post(
        "/api/auth/change-password",
        json={"old_password": "PasswordSbagliata1", "new_password": "NuovaPass456!"},
    )
    assert bad_old.status_code == 401

    # Nuova password troppo comune → 422
    common = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "password"},
    )
    assert common.status_code == 422

    # Nuova password troppo corta → 422 (policy schema)
    too_short = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "corta"},
    )
    assert too_short.status_code == 422

    # Cambio valido → 200, flag rimosso
    new_pw = "NuovaPass456!"
    ok = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": new_pw},
    )
    assert ok.status_code == 200
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["must_change_password"] is False

    # Le sessioni precedenti sono invalidate (claim pwdv non più valido)
    replay = TestClient(app, cookies={saas_settings.COOKIE_NAME: old_cookie})
    assert replay.get("/api/auth/me").status_code == 401

    # La vecchia password non funziona più, la nuova sì
    anon = TestClient(app)
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": new_pw}).status_code == 200


def test_must_change_password_enforced_server_side(saas_env):
    """N3: con must_change_password attivo il server blocca tutto tranne /me, /change-password e /logout."""
    app, _, _, _ = saas_env
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 200

    # La regola è imposta dal server (regola 14), non solo dal frontend.
    blocked = client.get("/api/patient/summary")
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "PASSWORD_CHANGE_REQUIRED"
    assert client.get("/api/patient/history").status_code == 403

    # I percorsi necessari al cambio restano accessibili.
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200

    # Ripetiamo il login (il logout ha revocato il token) e completiamo il cambio.
    assert client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 200
    ok = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "PasswordNuova456!"},
    )
    assert ok.status_code == 200
    # Dopo il cambio la navigazione torna normale.
    assert client.get("/api/patient/summary").status_code == 200


def test_register_patient_returns_server_generated_password_once(saas_env, caplog):
    """N3: la password è generata dal server, restituita una sola volta e mai scritta nei log o nell'audit."""
    app, SessionLocal, _, _ = saas_env
    d_client = _login_client(app, "dr.rossi", "TestDoctor-2026!")

    # Il payload non accetta più una password scelta dal medico: il campo extra viene ignorato.
    with caplog.at_level("DEBUG"):
        res = d_client.post(
            "/api/doctor/patients",
            json={
                "full_name": "Giulia Test",
                "username": "patient_777",
                "email": "giulia@diabetes-saas.local",
                "patient_code": "777",
                "consent_confirmed": True,
                "diet_carb_limit_g": 60,
                "password": "PasswordSceltaDalMedico1!",
            },
        )
    assert res.status_code == 201, res.text
    body = res.json()
    temp_password = body["temporary_password"]
    assert len(temp_password) >= 16

    # La password scelta dal medico non è mai stata usata: il login funziona solo con quella temporanea.
    anon = TestClient(app)
    reset_rate_limiters()
    assert anon.post("/api/auth/login", json={"username": "patient_777", "password": "PasswordSceltaDalMedico1!"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "patient_777", "password": temp_password}).status_code == 200

    # In DB resta solo l'hash bcrypt, mai il testo in chiaro.
    with SessionLocal() as db:
        user = saas_repo.get_user_by_username(db, "patient_777")
        assert user is not None and user.must_change_password is True
        assert temp_password not in user.password_hash
        assert verify_password(temp_password, user.password_hash)

        # La password temporanea non deve comparire in nessun evento di audit.
        audit_rows = db.execute(select(AuditLog)).scalars().all()
        for row in audit_rows:
            assert temp_password not in row.action

    # Né nei log applicativi.
    assert temp_password not in caplog.text


def test_login_failures_impose_increasing_delay_not_lockout(saas_env):
    """
    Dopo 5 errori consecutivi l'account ha un ritardo crescente (anche cambiando IP), non un
    blocco: il browser che ha già fatto login con l'account entra comunque, e un login
    riuscito azzera il contatore.
    """
    from saas_app.auth import FailedLoginTracker, failed_login_tracker

    assert [FailedLoginTracker.delay_after(n) for n in (4, 5, 6, 9, 30)] == [0, 1, 2, 16, 900]

    app, _, _, _ = saas_env
    reset_rate_limiters()
    # Browser del medico: login riuscito prima dell'attacco, riceve il cookie firmato.
    own_browser = TestClient(app)
    ok = own_browser.post("/api/auth/login", json={"username": "manager", "password": "TestManager-2026!"})
    assert ok.status_code == 200
    assert own_browser.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME)

    attacker = TestClient(app)
    for i in range(5):
        r = attacker.post(
            "/api/auth/login",
            json={"username": "manager", "password": "wrongpassword"},
            headers={"X-Forwarded-For": f"203.0.113.{i}"},
        )
        assert r.status_code == 401
    delayed = attacker.post(
        "/api/auth/login",
        json={"username": "manager", "password": "TestManager-2026!"},
        headers={"X-Forwarded-For": "203.0.113.200"},
    )
    assert delayed.status_code == 429
    assert 1 <= int(delayed.headers["Retry-After"]) <= 2

    # L'utente legittimo dal proprio browser non subisce il ritardo.
    assert own_browser.post(
        "/api/auth/login", json={"username": "manager", "password": "TestManager-2026!"}
    ).status_code == 200
    # Il login riuscito ha azzerato il contatore: anche il nuovo browser rientra.
    assert attacker.post(
        "/api/auth/login",
        json={"username": "manager", "password": "TestManager-2026!"},
        headers={"X-Forwarded-For": "203.0.113.201"},
    ).status_code == 200
    # Il cookie di un account non esenta un altro account.
    from saas_app.auth import is_known_browser

    known = own_browser.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME)
    assert is_known_browser(known, "manager") is True
    assert is_known_browser(known, "dr.bianchi") is False
    failed_login_tracker.reset()


def test_bcrypt_hash_rewritten_as_argon2id_at_login(saas_env):
    """Gli hash bcrypt esistenti restano validi e diventano Argon2id al primo login riuscito."""
    import bcrypt as _bcrypt

    from saas_app.models import User

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    with SessionLocal() as db:
        user = db.query(User).filter(User.username == "manager").one()
        user.password_hash = _bcrypt.hashpw(b"TestManager-2026!", _bcrypt.gensalt()).decode()
        db.commit()
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "manager", "password": "TestManager-2026!"}).status_code == 200
    with SessionLocal() as db:
        stored = db.query(User).filter(User.username == "manager").one().password_hash
    assert stored.startswith("$argon2id$")
    assert client.post("/api/auth/login", json={"username": "manager", "password": "TestManager-2026!"}).status_code == 200


def test_timing_attack_mitigation_hashes_unknown_user(saas_env, monkeypatch: pytest.MonkeyPatch):
    """Anche con utente inesistente l'hash Argon2id viene verificato (nessun oracolo temporale)."""
    app, _, _, _ = saas_env
    from saas_app.routers import auth as auth_router

    calls = []
    real_verify = auth_router.verify_password

    def spy(password, password_hash):
        calls.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(auth_router, "verify_password", spy)
    anon = TestClient(app)
    r = anon.post("/api/auth/login", json={"username": "utente_inesistente", "password": "Qualunque123!"})
    assert r.status_code == 401
    assert len(calls) == 1


def test_jwt_algorithm_and_inactive_user_rejected(saas_env):
    """Token con algoritmo diverso da EdDSA (es. confusione HMAC con chiave pubblica) e utenti disattivati vengono rifiutati."""
    app, SessionLocal, _, _ = saas_env

    import jwt as pyjwt
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    forged = pyjwt.encode(
        {
            "sub": "1",
            "jti": "forged-jti",
            "username": "manager",
            "role": "manager",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        },
        "symmetric-key-confusion-attempt-32chars",
        algorithm="HS256",
    )
    forged_client = TestClient(app, cookies={saas_settings.COOKIE_NAME: forged})
    assert forged_client.get("/api/auth/me").status_code == 401

    # Utente disattivato: sessione esistente 403 e nuovo login 403
    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    with SessionLocal() as db:
        user = saas_repo.get_user_by_username(db, "patient_591")
        user.is_active = False
        db.commit()
    assert p_client.get("/api/auth/me").status_code == 403
    anon = TestClient(app)
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 403


def test_patient_meal_custom_targets_and_atomic_audit(saas_env):
    app, SessionLocal, _, _ = saas_env
    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    # N3: al primo accesso il server impone il cambio della password temporanea.
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    d_bianchi = _login_client(app, "dr.bianchi", "TestDoctor-2026!")

    summary = p_client.get("/api/patient/summary")
    assert summary.status_code == 200
    assert summary.json()["patient_code"] == "591"

    # Il medico abbassa target_max_mmol a 6.5 -> la previsione sopra 6.5 deve attivare RISK_OF_HYPERGLYCEMIA
    patients = d_bianchi.get("/api/doctor/patients").json()
    p591_id = next(p["patient_id"] for p in patients if p["patient_code"] == "591")
    assert d_bianchi.patch(
        f"/api/doctor/patients/{p591_id}/diet",
        json={"diet_carb_limit_g": 60.0, "target_min_mmol": 4.0, "target_max_mmol": 6.5},
    ).status_code == 200

    meal = p_client.post("/api/patient/meals", json={"carbs_g": 80.0})
    assert meal.status_code == 200
    data = meal.json()
    if data["forecasted_glucose_mmol_l"] >= 6.5:
        assert data["outcome_code"] == "RISK_OF_HYPERGLYCEMIA"
        assert data["doctor_flag"] is True

    for rng in ("week", "month", "year"):
        hist = p_client.get(f"/api/patient/history?range={rng}")
        assert hist.status_code == 200
        assert len(hist.json()["readings"]) > 0

    with SessionLocal() as db:
        audits = db.query(AuditLog).all()
        assert any(a.action == "PATIENT_DECLARE_MEAL" for a in audits)


def test_doctor_ownership_conflict_and_intervention(saas_env):
    app, SessionLocal, _, _ = saas_env
    rossi = _login_client(app, "dr.rossi", "TestDoctor-2026!")
    bianchi = _login_client(app, "dr.bianchi", "TestDoctor-2026!")

    rossi_codes = {p["patient_code"] for p in rossi.get("/api/doctor/patients").json()}
    assert "540" in rossi_codes and "591" not in rossi_codes

    p591_id = next(p["patient_id"] for p in bianchi.get("/api/doctor/patients").json() if p["patient_code"] == "591")
    # P6: accesso a paziente non assegnato → 404 (non rivela esistenza) + audit DOCTOR_ACCESS_DENIED
    denied = rossi.get(f"/api/doctor/patients/{p591_id}")
    assert denied.status_code == 404
    with SessionLocal() as db:
        denied_audits = db.query(AuditLog).filter(AuditLog.action == "DOCTOR_ACCESS_DENIED").all()
        assert len(denied_audits) >= 1
        assert denied_audits[-1].target_patient_id == p591_id

    # Paziente inesistente: stesso 404, non rivela esistenza
    assert rossi.get("/api/doctor/patients/99999").status_code == 404

    iv_res = bianchi.post(
        f"/api/doctor/patients/{p591_id}/interventions",
        json={
            "intervention_type": "diet_change",
            "cause": "patient_behavior",
            "notes": "Ridotti carboidrati a cena.",
            "new_diet_carb_limit_g": 45.0,
        },
    )
    assert iv_res.status_code == 201
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}").json()
    assert detail["diet_carb_limit_g"] == 45.0

    # Registrazione nuovo paziente + errore 409 su duplicato (la password è generata dal server, N3)
    new_payload = {
        "username": "patient_999",
        "email": "p999@diabetes-saas.local",
        "full_name": "Nuovo Paziente Test",
        "patient_code": "999",
        "consent_confirmed": True,
        "diet_carb_limit_g": 55.0,
    }
    reg = rossi.post("/api/doctor/patients", json=new_payload)
    assert reg.status_code == 201
    assert rossi.post("/api/doctor/patients", json=new_payload).status_code == 409

    # Il paziente accede con la password temporanea e la cambia al primo accesso (N3).
    temp_password = reg.json()["temporary_password"]
    new_p = _login_client(app, "patient_999", temp_password)
    assert new_p.post(
        "/api/auth/change-password",
        json={"old_password": temp_password, "new_password": "Paziente999Nuova!"},
    ).status_code == 200
    meal = new_p.post("/api/patient/meals", json={"carbs_g": 40.0})
    assert meal.status_code == 200
    assert meal.json()["outcome_code"] == "NO_RECENT_DATA"


def test_no_recent_data_uses_null_and_is_excluded_from_stats(saas_env):
    """N5: il pasto senza dati recenti ha valori nulli (non 0.0) e non entra in conteggi, MAE, distribuzione e bias."""
    app, SessionLocal, _, _ = saas_env
    manager = _login_client(app, "manager", "TestManager-2026!")
    doctor = _login_client(app, "dr.rossi", "TestDoctor-2026!")

    # Paziente nuovo, nessuna lettura CGM: ogni pasto ricade in NO_RECENT_DATA.
    reg = doctor.post(
        "/api/doctor/patients",
        json={
            "username": "patient_888",
            "email": "p888@diabetes-saas.local",
            "full_name": "Paziente Senza Sensore",
            "patient_code": "888",
            "consent_confirmed": True,
            "diet_carb_limit_g": 60,
        },
    )
    assert reg.status_code == 201, reg.text
    temp_password = reg.json()["temporary_password"]
    p_client = _login_client(app, "patient_888", temp_password)
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": temp_password, "new_password": "SenzaSensore123!"},
    ).status_code == 200

    before = manager.get("/api/manager/dashboard").json()
    assert before["aggregates_generated_at"] is not None  # punto 12: data della vista aggregata

    meal = p_client.post("/api/patient/meals", json={"carbs_g": 45.0})
    assert meal.status_code == 200
    body = meal.json()
    assert body["outcome_code"] == "NO_RECENT_DATA"
    # Nessun 0.0 inventato: i valori mancanti sono nulli.
    assert body["current_glucose_mmol_l"] is None
    assert body["current_glucose_mg_dl"] is None
    assert body["forecasted_glucose_mmol_l"] is None
    assert body["forecasted_glucose_mg_dl"] is None
    assert body["risk_class"] is None
    # RF07: il flag al medico è previsto solo per iper e ipoglicemia previste.
    assert body["doctor_flag"] is False

    history = p_client.get("/api/patient/history?range=week").json()
    record = next(m for m in history["meals"] if m["outcome_code"] == "NO_RECENT_DATA")
    assert record["current_glucose_mmol"] is None
    assert record["forecasted_glucose_mmol"] is None
    assert record["risk_class"] is None
    assert record["doctor_flag"] is False
    # Il medico non riceve segnalazioni per un pasto senza previsione (RF07).
    listed = next(p for p in doctor.get("/api/doctor/patients").json() if p["patient_code"] == "888")
    assert listed["active_flags_count"] == 0

    # Il record NO_RECENT_DATA non entra nelle statistiche aggregate del manager.
    after = manager.get("/api/manager/dashboard").json()
    assert after["total_meals_predictions"] == before["total_meals_predictions"]
    assert after["aggregated_risk_distribution"] == before["aggregated_risk_distribution"]
    assert after["avg_prediction_mae_mmol"] == before["avg_prediction_mae_mmol"]

    # Anche un record NO_RECENT_DATA "sporco" (con actual/forecast valorizzati, come farebbe
    # un backfill errato) deve restare fuori da MAE, distribuzione e bias: lo inseriamo a mano.
    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "888")
        now = datetime.now(timezone.utc)
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=now,
                carbs_g=30.0,
                current_glucose_mmol=None,
                forecasted_glucose_mmol=99.0,
                actual_glucose_30m_mmol=1.0,
                risk_class=None,
                outcome_code="NO_RECENT_DATA",
                outcome_message="record sporco di test",
                doctor_flag=True,
                model_version="none",
            )
        )
        # Un pasto reale con coppia previsione/reale, per il calcolo del bias.
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=now,
                carbs_g=40.0,
                current_glucose_mmol=6.0,
                forecasted_glucose_mmol=8.0,
                actual_glucose_30m_mmol=6.0,
                risk_class=4,
                outcome_code="PROCEED_REGULAR",
                outcome_message="ok",
                doctor_flag=False,
                model_version="1.0.0",
            )
        )
        db.commit()

    after2 = manager.get("/api/manager/dashboard").json()
    # Solo il pasto reale entra nel conteggio (la distribuzione per classe ha la sua soglia,
    # verificata in test_aggregated_views_hide_groups_below_five_patients).
    assert after2["total_meals_predictions"] == before["total_meals_predictions"] + 1

    # Bias del medico per il paziente 888: solo il pasto reale (8.0 - 6.0 = 2.0 mmol/L).
    patients = doctor.get("/api/doctor/patients").json()
    p888_id = next(p["patient_id"] for p in patients if p["patient_code"] == "888")
    detail = doctor.get(f"/api/doctor/patients/{p888_id}").json()
    assert detail["trends"]["mean_prediction_error_mmol"] == 2.0


def test_p9_ground_truth_backfill_and_optional_mae(saas_env):
    """P9: il worker riempie actual_glucose_30m_mmol a +30 min; senza coppie MAE e bias sono nulli."""
    app, SessionLocal, _, _ = saas_env
    from saas_app.schemas import CgmIngestRequest
    from saas_app.services.ingestion_service import persist_sample

    manager = _login_client(app, "manager", "TestManager-2026!")
    doctor = _login_client(app, "dr.rossi", "TestDoctor-2026!")

    # Nessuna coppia previsione/reale nel database: il MAE non è 0.0 ma nullo.
    with SessionLocal() as db:
        db.execute(delete(MealPrediction))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] is None

    # Nuovo paziente con un pasto dichiarato 30 minuti fa e senza verità a terra.
    reg = doctor.post(
        "/api/doctor/patients",
        json={
            "username": "patient_901",
            "email": "p901@diabetes-saas.local",
            "full_name": "Paziente Backfill",
            "patient_code": "901",
            "consent_confirmed": True,
            "diet_carb_limit_g": 60,
        },
    )
    assert reg.status_code == 201, reg.text
    patient_id = reg.json()["patient_id"]

    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "901")
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=datetime.now(timezone.utc) - timedelta(minutes=30),
                carbs_g=40.0,
                current_glucose_mmol=6.0,
                forecasted_glucose_mmol=8.0,
                actual_glucose_30m_mmol=None,
                risk_class=4,
                outcome_code="PROCEED_REGULAR",
                outcome_message="ok",
                doctor_flag=False,
                model_version="1.0.0",
            )
        )
        db.commit()

    # Senza verità a terra il MAE resta nullo e il modello non è dichiarato "allineato".
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] is None
    trends = doctor.get(f"/api/doctor/patients/{patient_id}").json()["trends"]
    assert trends["mean_prediction_error_mmol"] is None
    assert "Dati insufficienti" in trends["model_bias_label"]

    # Il worker salva la lettura CGM a +30 min: la verità a terra viene assegnata.
    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "901")
        persist_sample(
            db,
            CgmIngestRequest(
                patient_code="901", glucose_mmol=6.0, insulin_next_u=[0.0] * 6,
                recorded_at=datetime.now(timezone.utc),
            ),
            patient,
        )
        refreshed = db.execute(
            select(MealPrediction).where(MealPrediction.patient_id == patient.id)
        ).scalar_one()
        assert refreshed.actual_glucose_30m_mmol == 6.0

    # Coppia previsione 8.0 / reale 6.0: MAE e bias attesi 2.0 mmol/L.
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] == 2.0
    trends = doctor.get(f"/api/doctor/patients/{patient_id}").json()["trends"]
    assert trends["mean_prediction_error_mmol"] == 2.0


def test_manager_dashboard_privacy_and_offline_sla(saas_env):
    app, _, monkeypatch, _ = saas_env
    m_client = _login_client(app, "manager", "TestManager-2026!")

    res = m_client.get("/api/manager/dashboard")
    assert res.status_code == 200
    body_text = json.dumps(res.json())
    assert res.json()["service_available"] is True
    assert res.json()["ml_pods_online"] == 1
    assert "Marco Ferri" not in body_text
    assert "Alessandro Bruno" not in body_text
    assert "patient_591" not in body_text

    # Quando 0 pod ML sono raggiungibili, SLA non deve MAI risultare 100%
    def no_pods():
        return []

    from saas_app.services import manager_service
    monkeypatch.setattr(manager_service, "collect_ml_pod_metrics", no_pods)
    res_down = m_client.get("/api/manager/dashboard")
    assert res_down.status_code == 200
    assert res_down.json()["service_available"] is False
    assert res_down.json()["ml_pods_online"] == 0
    assert res_down.json()["overall_sla_compliance_rate"] == 0.0


def test_cgm_ingestion_idempotency(saas_env):
    app, SessionLocal, _, device_keys = saas_env
    client = TestClient(app)
    # Senza chiave dispositivo → 401
    assert client.post("/api/cgm/ingest", json={"patient_code": "591", "glucose_mmol": 6.5, "insulin_next_u": [1.0] * 6}).status_code == 401

    # Chiave reale generata dal seed (casuale, mostrata una sola volta): N1.
    device_key = device_keys["patient_591"]
    headers = {"X-Device-Key": device_key}

    # Timestamp valido (now)
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat()

    # Il seed può già contenere letture con gli stessi valori: si conta solo la differenza.
    def _count(value):
        with SessionLocal() as db:
            return db.query(CgmReading).filter(CgmReading.glucose_mmol == value).count()

    baseline_68, baseline_71 = _count(6.8), _count(7.1)
    r1 = client.post(
        "/api/cgm/ingest",
        json={"patient_code": "591", "glucose_mmol": 6.8, "insulin_u": 1.0, "insulin_next_u": [1.0] * 6, "cho_rate": 0.0, "recorded_at": ts},
        headers=headers,
    )
    # Secondo invio con stesso timestamp ma valore diverso → immutabile, primo resta
    r2 = client.post(
        "/api/cgm/ingest",
        json={"patient_code": "591", "glucose_mmol": 7.1, "insulin_u": 1.0, "insulin_next_u": [1.0] * 6, "cho_rate": 0.0, "recorded_at": ts},
        headers=headers,
    )
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r2.json()["status"] == "duplicate"

    assert _count(7.1) == baseline_71  # il secondo non ha sovrascritto
    assert _count(6.8) == baseline_68 + 1  # il primo è stato salvato una sola volta


def test_seed_device_keys_are_random_and_only_hashed(tmp_path):
    """N1: il seed genera chiavi casuali (>=43 char) e in DB salva solo lo SHA-256 (regola 17)."""
    generated = []
    for run in range(2):
        engine = saas_db.build_engine(f"sqlite:///{tmp_path / f'seed_keys_{run}.db'}")
        saas_db.Base.metadata.create_all(bind=engine)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        with SessionLocal() as db:
            keys = seed_database(
                db,
                force_minimal=True,
                patient_pw="TestPatient-2026!",
                doctor_pw="TestDoctor-2026!",
                manager_pw="TestManager-2026!",
            )
            generated.append(keys)
            patient = saas_repo.get_patient_by_code(db, "591")
            device = saas_repo.get_device_by_patient_id(db, patient.id)
            # Nel DB è salvato solo l'hash: la chiave in chiaro non compare mai.
            assert device.key_hash == hash_device_key(keys["patient_591"])
            assert keys["patient_591"] not in device.key_hash

    # Ogni chiave è lunga almeno 43 caratteri (32 byte base64url senza padding).
    for key in (*generated[0].values(), *generated[1].values()):
        assert len(key) >= 43

    # Due seed indipendenti producono chiavi diverse: nessuna chiave è derivabile da codice/username.
    assert generated[0]["patient_591"] != generated[1]["patient_591"]


def test_derived_device_key_is_rejected(saas_env):
    """N1: una chiave derivabile da codice+username (vecchio schema) viene rifiutata con 401."""
    app, _, _, _ = saas_env
    client = TestClient(app)
    res = client.post(
        "/api/cgm/ingest",
        json={"patient_code": "591", "glucose_mmol": 6.5, "insulin_next_u": [1.0] * 6},
        headers={"X-Device-Key": "device-key-591-patient_591"},
    )
    assert res.status_code == 401


def test_cgm_upsert_is_atomic_under_concurrency(saas_env):
    """Due worker concorrenti con la stessa chiave non devono generare duplicati né 500."""
    _, SessionLocal, _, _ = saas_env
    with SessionLocal() as db:
        patient_id = db.execute(
            select(Patient.id).where(Patient.patient_code == "591")
        ).scalar_one()

    ts = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def write(value: float) -> None:
        try:
            with SessionLocal() as db:
                barrier.wait(timeout=10)
                saas_repo.insert_cgm_reading(db, patient_id, ts, value, 1.0, [1.0] * 6, 0.0)
                db.commit()
        except Exception as exc:  # pragma: no cover - solo diagnostico
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(v,)) for v in (6.1, 9.4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, f"errori durante upsert concorrente: {errors}"
    with SessionLocal() as db:
        rows = (
            db.execute(
                select(CgmReading).where(
                    CgmReading.patient_id == patient_id,
                    CgmReading.recorded_at == ts,
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


def test_alembic_migrations_and_queued_worker(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from saas_app import worker
    from saas_app.services import ingestion_service

    db_file = tmp_path / "alembic_test.db"
    mig_engine = saas_db.build_engine(f"sqlite:///{db_file}")
    MigSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=mig_engine)

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    command.upgrade(cfg, "head")

    tables = set(inspect(mig_engine).get_table_names())
    assert {"users", "patients", "devices", "cgm_readings", "meals_predictions", "interventions", "revoked_tokens", "audit_logs"}.issubset(tables)

    monkeypatch.setattr(saas_db, "engine", mig_engine)
    monkeypatch.setattr(saas_db, "SessionLocal", MigSessionLocal)
    monkeypatch.setattr(worker, "SessionLocal", MigSessionLocal)
    monkeypatch.setattr(saas_settings, "SAAS_ENV", "test")
    saas_settings.validate_security_secrets()

    with MigSessionLocal() as db:
        device_keys = seed_database(
            db,
            force_minimal=True,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
        )

    queued_events = []

    def fake_enqueue(event):
        queued_events.append(event)

    monkeypatch.setattr(saas_settings, "REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(ingestion_service, "enqueue_cgm_sample", fake_enqueue)

    from saas_app import main as saas_main
    monkeypatch.setattr(saas_main, "SessionLocal", MigSessionLocal)
    monkeypatch.setattr(doctor_service, "SessionLocal", MigSessionLocal)

    ts = datetime.now(timezone.utc).isoformat()
    client = TestClient(saas_app)
    resp = client.post(
        "/api/cgm/ingest",
        json={"patient_code": "591", "glucose_mmol": 8.4, "insulin_u": 1.2, "insulin_next_u": [1.2] * 6, "cho_rate": 0.5, "recorded_at": ts},
        headers={"X-Device-Key": device_keys["patient_591"]},
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"
    assert len(queued_events) == 1

    # Il worker consuma l'envelope in coda e lo salva in modo idempotente in DB
    from saas_app import queue_client as qc

    worker.process_raw_message(qc.encode_event(queued_events[0]))
    worker.process_raw_message(qc.encode_event(queued_events[0]))

    with MigSessionLocal() as db:
        saved = db.query(CgmReading).filter(CgmReading.glucose_mmol == 8.4).all()
        assert len(saved) == 1


class _FakePipeline:
    def __init__(self, client):
        self.client = client
        self.ops = []

    def lrem(self, *args):
        self.ops.append(("lrem", args))
        return self

    def rpush(self, *args):
        self.ops.append(("rpush", args))
        return self

    def execute(self):
        return [getattr(self.client, op)(*args) for op, args in self.ops]


class _FakeRedis:
    """MinimoRedis in memoria per testare ack/retry/DLQ senza server Redis."""

    def __init__(self):
        self.lists = {}

    def _list(self, name):
        return self.lists.setdefault(name, [])

    def rpush(self, name, value):
        self._list(name).append(value)
        return len(self._list(name))

    def brpoplpush(self, source, destination, timeout=5):
        if not self._list(source):
            return None
        value = self._list(source).pop(0)
        self._list(destination).append(value)
        return value

    def lrem(self, name, count, value):
        items = self._list(name)
        if value in items:
            items.remove(value)
            return 1
        return 0

    def lrange(self, name, start, end):
        items = self._list(name)
        return list(items[start:] if end == -1 else items[start : end + 1])

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


def test_queue_ack_retry_dlq_and_crash_recovery():
    """Nessun messaggio va perso: ack, retry e DLQ dopo 3 tentativi."""
    from saas_app import queue_client as qc

    client = _FakeRedis()
    queue = saas_settings.REDIS_QUEUE_NAME
    event = {"patient_code": "591", "glucose_mmol": 6.5}

    client.rpush(queue, qc.encode_event(event))
    raw = qc.claim_for_processing(client, timeout=0)
    assert raw is not None
    assert len(client._list(qc.INFLIGHT_QUEUE_NAME)) == 1
    qc.ack_processed(client, raw)
    assert client._list(qc.INFLIGHT_QUEUE_NAME) == []

    # Primo fallimento: un nuovo evento viene reclamato e torna in coda con attempt=1
    client.rpush(queue, qc.encode_event(event))
    raw = qc.claim_for_processing(client, timeout=0)
    assert raw is not None
    assert qc.requeue_failed(client, raw) is True
    assert len(client._list(queue)) == 1
    assert qc.decode_envelope(client._list(queue)[0])[1] == 1

    # Altri due fallimenti: dopo MAX_PROCESS_ATTEMPTS finisce nella DLQ
    for expected_attempt in (2, 3):
        raw = qc.claim_for_processing(client, timeout=0)
        requeued = qc.requeue_failed(client, raw)
        assert requeued is (expected_attempt < qc.MAX_PROCESS_ATTEMPTS)
    assert client._list(queue) == []
    assert len(client._list(qc.DLQ_QUEUE_NAME)) == 1
    assert qc.decode_envelope(client._list(qc.DLQ_QUEUE_NAME)[0])[1] == 3

    # Un crash lascia il messaggio in-flight: al riavvio torna in coda
    orphan = qc.encode_event(event, 1)
    client.rpush(qc.INFLIGHT_QUEUE_NAME, orphan)
    assert qc.recover_inflight(client) == 1
    assert client._list(qc.INFLIGHT_QUEUE_NAME) == []
    assert client._list(queue) == [orphan]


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


def test_history_is_downsampled_for_month_and_year():
    """P11: month/year non devono restituire una lettura ogni 5 minuti."""
    from types import SimpleNamespace

    from saas_app.services.patient_service import _cgm_points

    base = datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc)
    readings = [
        SimpleNamespace(
            recorded_at=base + timedelta(minutes=5 * i),
            glucose_mmol=6.0 + i / 100.0,
            insulin_u=1.0,
            cho_rate=0.0,
        )
        for i in range(120)
    ]

    assert len(_cgm_points(readings, "week")) == 120
    assert len(_cgm_points(readings, "month")) == 11  # 00:05..10:00 -> 11 bucket orari
    assert len(_cgm_points(readings, "year")) == 1  # un solo giorno -> 1 bucket giornaliero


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


def test_meal_accepts_only_carbohydrates(saas_env):
    """RF03: il paziente dichiara solo i carboidrati; un campo insulina viene rifiutato dal server."""
    app, _, _, _ = saas_env
    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    resp = p_client.post("/api/patient/meals", json={"carbs_g": 50.0, "insulin_u": 2.0})
    assert resp.status_code == 422
    assert p_client.post("/api/patient/meals", json={"carbs_g": 50.0}).status_code == 200


def test_exogenous_insulin_comes_from_device_profile():
    """§1.4: I(t..t+6) è il profilo comunicato dal dispositivo, usato così com'è (niente valori costanti)."""
    from saas_app.clinical import build_exogenous_vector

    profile = [0.4, 0.4, 0.405, 0.46, 0.594, 0.786, 1.014]  # 540-ws-training, riga 6516
    exog = build_exogenous_vector(carbs_g=45.0, insulin_profile_u=profile)
    assert len(exog) == 14
    assert exog[0::2] == profile
    with pytest.raises(ValueError):
        build_exogenous_vector(carbs_g=45.0, insulin_profile_u=[1.0])


def test_meal_prediction_uses_insulin_profile_of_last_reading(saas_env):
    """Il vettore inviato al modello contiene I(t) e I(t+1..t+6) dell'ultima lettura del dispositivo."""
    app, SessionLocal, monkeypatch, _ = saas_env
    from saas_app.services import patient_service

    profile_next = [1.3, 1.6, 2.0, 2.4, 2.7, 2.9]
    with SessionLocal() as db:
        patient = db.query(Patient).filter(Patient.patient_code == "591").one()
        last = (
            db.query(CgmReading)
            .filter(CgmReading.patient_id == patient.id)
            .order_by(CgmReading.recorded_at.desc())
            .first()
        )
        last.insulin_u = 1.1
        last.insulin_next_u = profile_next
        db.commit()

    captured = {}
    real_call = patient_service.call_ml_predict

    def spy(patient_code, glucose_history, exogenous_inputs):
        captured["exog"] = exogenous_inputs
        return real_call(patient_code, glucose_history, exogenous_inputs)

    monkeypatch.setattr(patient_service, "call_ml_predict", spy)
    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    assert p_client.post("/api/patient/meals", json={"carbs_g": 40.0}).status_code == 200
    assert captured["exog"][0::2] == [1.1] + profile_next


def test_carb_load_limit_matches_prediction_service():
    """Il servizio paziente usa lo stesso tetto CHO che il servizio di previsione applica all'input."""
    from app.schemas import CHO_RATE_MAX as ML_CHO_RATE_MAX
    from saas_app.clinical import CHO_RATE_MAX, build_exogenous_vector, carb_load_exceeds_model_range

    assert CHO_RATE_MAX == ML_CHO_RATE_MAX
    # Un pasto singolo, anche al massimo consentito (300 g), resta nell'intervallo del modello.
    assert not carb_load_exceeds_model_range(build_exogenous_vector(300.0, [0.0] * 7))
    # Anche 300 g dichiarati 40 minuti prima (picco, circa 11) più un pasto piccolo restano dentro.
    assert not carb_load_exceeds_model_range(build_exogenous_vector(10.0, [0.0] * 7, [(300.0, 40.0)]))
    # Due pasti da 300 g a 40 minuti di distanza lo superano (circa 20 a +30 minuti).
    assert carb_load_exceeds_model_range(build_exogenous_vector(300.0, [0.0] * 7, [(300.0, 40.0)]))
    # Come nello stress test con un solo account: decine di pasti da 45 g in pochi secondi.
    assert carb_load_exceeds_model_range(build_exogenous_vector(45.0, [0.0] * 7, [(45.0, 0.1)] * 20))


def test_meal_over_model_carb_range_is_refused_without_prediction(saas_env):
    """
    Pasti delle ultime ore che si sommano oltre l'intervallo del modello: 422 con un messaggio
    per il paziente, nessuna chiamata al servizio di previsione e nessun pasto registrato
    (prima il servizio rispondeva 503 "servizio ML non disponibile").
    """
    app, SessionLocal, monkeypatch, _ = saas_env
    from saas_app.services import patient_service

    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    first = p_client.post("/api/patient/meals", json={"carbs_g": 300.0})
    assert first.status_code == 200
    with SessionLocal() as db:
        meal = db.get(MealPrediction, first.json()["meal_id"])
        meal.declared_at = meal.declared_at - timedelta(minutes=40)
        db.commit()
        meals_before = db.query(MealPrediction).count()

    def no_call(*_args, **_kwargs):
        raise AssertionError("il servizio di previsione non deve essere chiamato")

    monkeypatch.setattr(patient_service, "call_ml_predict", no_call)
    resp = p_client.post("/api/patient/meals", json={"carbs_g": 300.0})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "CARB_LOAD_OUT_OF_RANGE"
    with SessionLocal() as db:
        assert db.query(MealPrediction).count() == meals_before


def test_cgm_ingest_requires_insulin_profile(saas_env):
    """Il dispositivo deve inviare I(t+1..t+6): senza profilo la lettura è rifiutata."""
    app, _, _, device_keys = saas_env
    client = TestClient(app)
    headers = {"X-Device-Key": device_keys["patient_591"]}
    base = {"patient_code": "591", "glucose_mmol": 6.8, "insulin_u": 1.0, "cho_rate": 0.0}
    assert client.post("/api/cgm/ingest", json=base, headers=headers).status_code == 422
    short = dict(base, insulin_next_u=[1.0] * 5)
    assert client.post("/api/cgm/ingest", json=short, headers=headers).status_code == 422


# Righe reali del CSV OhioT1DM 540-ws-training(t+30).csv, colonne CHO(t), CHO(t+1..6).
# Riga 800: pasto isolato da 57 g all'istante t.
_OHIO_540_ROW_800_CHO = [0.0, 0.62877905, 1.1097912, 1.4690808, 1.7286124, 1.9068688, 2.019367]
# Riga 829: pasto da 50 g all'istante t, sommato alla coda del pasto da 57 g di 145 min prima.
_OHIO_540_ROW_829_CHO = [0.55063695, 1.0542524, 1.4319124, 1.706264, 1.8963708, 2.018243, 2.0852914]


def test_exogenous_carbs_match_training_hovorka_profile():
    """Item 2: i grammi dichiarati producono lo stesso profilo CHO visto dal modello in training."""
    from saas_app.clinical import build_exogenous_vector

    exog = build_exogenous_vector(carbs_g=57.0, insulin_profile_u=[1.0] * 7)
    assert exog[1::2] == pytest.approx(_OHIO_540_ROW_800_CHO, abs=1e-4)


def test_exogenous_carbs_include_previous_meals_tail():
    """I pasti precedenti si sommano al nuovo profilo, come nelle colonne CHO del dataset."""
    from saas_app.clinical import build_exogenous_vector

    exog = build_exogenous_vector(
        carbs_g=50.0,
        insulin_profile_u=[1.0] * 7,
        previous_meals=[(57.0, 145.0)],
    )
    assert exog[1::2] == pytest.approx(_OHIO_540_ROW_829_CHO, abs=1e-4)
    # Pasti più vecchi della memoria del modello non contribuiscono.
    assert build_exogenous_vector(0.0, [1.0] * 7, [(80.0, 400.0)])[1::2] == [0.0] * 7


def _write_fake_ohio_csv(path, meals, n_rows=40):
    """CSV con lo schema OhioT1DM: CHO generato con il profilo di Hovorka dei pasti dati."""
    import csv as _csv

    from saas_app.clinical import hovorka_cho_rate

    def g(j):
        return round(6.0 + 0.05 * j, 4)

    def ins(j):
        return round(1.0 + 0.01 * j, 4)

    def cho(j):
        return round(sum(hovorka_cho_rate(grams, 5.0 * (j - m)) for m, grams in meals), 7)

    header = [f"G(t-{k})" for k in range(12, 0, -1)] + ["G(t)", "I(t)", "CHO(t)"]
    for k in range(1, 7):
        header += [f"I(t+{k})", f"CHO(t+{k})"]
    header += ["G(t+6)"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = _csv.writer(f)
        w.writerow(header)
        for i in range(n_rows):
            row = [g(i - k) for k in range(12, 0, -1)] + [g(i), ins(i), cho(i)]
            for k in range(1, 7):
                row += [ins(i + k), cho(i + k)]
            row += [g(i + 6)]
            w.writerow(row)
    return g


def test_detect_dataset_meals_recovers_grams_and_time(tmp_path):
    """Punto 3: i pasti demo sono quelli reali del CSV, ricavati dalla curva CHO (grammi e riga)."""
    import csv as _csv

    from saas_app.seed import detect_dataset_meals

    path = tmp_path / "540" / "540-ws-testing(t+30).csv"
    _write_fake_ohio_csv(path, meals=[(5, 40.0), (20, 30.0)])
    with open(path, encoding="utf-8") as f:
        rows = list(_csv.DictReader(f))
    assert detect_dataset_meals(rows) == [(5, 40.0), (20, 30.0)]
    # Righe senza pasti: nessun pasto inventato.
    _write_fake_ohio_csv(path, meals=[])
    with open(path, encoding="utf-8") as f:
        assert detect_dataset_meals(list(_csv.DictReader(f))) == []


def test_seed_demo_meals_use_real_model_predictions(tmp_path, monkeypatch):
    """Punto 3: le previsioni dei pasti demo vengono dal modello, non da G(t+6) + bias."""
    from saas_app.clinical import MlPredictResponse

    # 80 righe: il seed legge solo le prime 40 (replay), che contengono entrambi i pasti.
    g = _write_fake_ohio_csv(
        tmp_path / "data" / "540" / "540-ws-testing(t+30).csv", meals=[(5, 40.0), (20, 30.0)], n_rows=80
    )
    monkeypatch.setattr(saas_settings, "DATASET_DIR", str(tmp_path / "data"))
    calls = []

    def fake_predict(patient_code, glucose_history, exogenous_inputs):
        calls.append((patient_code, glucose_history, exogenous_inputs))
        return MlPredictResponse(
            patient_id=f"patient_{patient_code}",
            current_glucose_mmol_l=glucose_history[-1],
            forecasted_glucose_mmol_l=7.7,
            risk_class=4,
            model_version="9.9.9",
        )

    engine = saas_db.build_engine(f"sqlite:///{tmp_path / 'seed_meals.db'}")
    saas_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionLocal() as db:
        seed_database(
            db,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
            predict=fake_predict,
        )
        patient = saas_repo.get_patient_by_code(db, "540")
        meals = (
            db.query(MealPrediction)
            .filter(MealPrediction.patient_id == patient.id)
            .order_by(MealPrediction.declared_at)
            .all()
        )
        assert [m.carbs_g for m in meals] == [40.0, 30.0]
        assert all(m.forecasted_glucose_mmol == 7.7 and m.model_version == "9.9.9" for m in meals)
        assert [m.actual_glucose_30m_mmol for m in meals] == [round(g(11), 2), round(g(26), 2)]
        # Solo il paziente con CSV ha pasti: per gli altri nessun pasto inventato.
        assert db.query(MealPrediction).count() == 2
        # Punto 4: nel DB entra solo la metà di replay del CSV di testing.
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient.id).count() == 40

    assert [c[0] for c in calls] == ["540", "540"]
    # Il secondo pasto include la coda del primo, come nel CSV (CHO(t) > 0 alla riga 20).
    assert calls[1][2][1] > 0.0


def test_seed_without_ml_service_creates_no_meals(tmp_path, monkeypatch):
    """Punto 3: se il modello non risponde il seed non inventa previsioni."""
    from saas_app.ml_client import MlServiceUnavailableError

    _write_fake_ohio_csv(tmp_path / "data" / "540" / "540-ws-testing(t+30).csv", meals=[(5, 40.0)])
    monkeypatch.setattr(saas_settings, "DATASET_DIR", str(tmp_path / "data"))

    def down(*_args):
        raise MlServiceUnavailableError("down")

    engine = saas_db.build_engine(f"sqlite:///{tmp_path / 'seed_noml.db'}")
    saas_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionLocal() as db:
        seed_database(
            db,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
            predict=down,
        )
        assert db.query(MealPrediction).count() == 0
        assert db.query(CgmReading).count() > 0


def test_replay_and_heldout_rows_are_disjoint_with_gap():
    """Punto 4: la parte di replay (nel cluster) e quella held-out (benchmark) non si toccano."""
    from common.dataset_split import SPLIT_GAP_ROWS, heldout_rows, replay_rows

    rows = list(range(2734))  # righe del CSV di testing del paziente 540
    replay, heldout = replay_rows(rows), heldout_rows(rows)
    assert replay == rows[:1367]
    assert heldout[0] - replay[-1] == SPLIT_GAP_ROWS + 1
    assert heldout[-1] == rows[-1]
    # 12 righe di storia + 6 di orizzonte: nessuna finestra held-out riusa campioni del replay.
    assert SPLIT_GAP_ROWS >= 12 + 6


def test_doctor_reviews_flags_and_triage_uses_only_pending(saas_env):
    """RF09: il medico segna i flag come visti; colore e conteggio usano solo quelli da rivedere."""
    app, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()  # dr.bianchi
        p540 = db.query(Patient).filter(Patient.patient_code == "540").one()  # dr.rossi

        def flagged(patient, minutes_ago, code="RISK_OF_HYPERGLYCEMIA"):
            meal = MealPrediction(
                patient_id=patient.id,
                declared_at=now - timedelta(minutes=minutes_ago),
                carbs_g=90.0,
                current_glucose_mmol=9.0,
                forecasted_glucose_mmol=12.5,
                risk_class=6,
                outcome_code=code,
                outcome_message="test",
                doctor_flag=True,
                model_version="1.0.0",
            )
            db.add(meal)
            return meal

        m1, m2 = flagged(p591, 30), flagged(p591, 20)
        other = flagged(p540, 10)
        db.commit()
        ids = (m1.id, m2.id, other.id)
        p591_id = p591.id

    bianchi = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    rossi = _login_client(app, "dr.rossi", "TestDoctor-2026!")

    def listed():
        return next(p for p in bianchi.get("/api/doctor/patients").json() if p["patient_id"] == p591_id)

    assert listed()["active_flags_count"] == 2
    assert listed()["status_color"] == "red"
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}").json()
    assert [f["id"] for f in detail["pending_flags"]] == [ids[1], ids[0]]

    # Un medico non può rivedere i flag di un paziente non suo (404, come per la lettura).
    assert rossi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={}).status_code == 404
    # Il pasto di un altro paziente passato tra gli id non viene toccato.
    res = bianchi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={"meal_ids": [ids[0], ids[2]]})
    assert res.status_code == 200
    assert res.json() == {"reviewed": 1, "pending_flags_count": 1}
    assert listed()["active_flags_count"] == 1

    res = bianchi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={})
    assert res.json() == {"reviewed": 1, "pending_flags_count": 0}
    assert listed()["active_flags_count"] == 0
    assert listed()["status_color"] != "red"
    assert bianchi.get(f"/api/doctor/patients/{p591_id}").json()["pending_flags"] == []
    # Campi extra rifiutati.
    assert bianchi.post(
        f"/api/doctor/patients/{p591_id}/flags/review", json={"meal_ids": [ids[0]], "all": True}
    ).status_code == 422

    with SessionLocal() as db:
        assert db.get(MealPrediction, ids[2]).flag_reviewed_at is None
        assert db.get(MealPrediction, ids[0]).flag_reviewed_at is not None
        assert db.query(AuditLog).filter(
            AuditLog.action == "DOCTOR_REVIEW_FLAGS", AuditLog.target_patient_id == p591_id
        ).count() == 2
        assert db.query(AuditLog).filter(
            AuditLog.action == "DOCTOR_ACCESS_DENIED", AuditLog.target_patient_id == p591_id
        ).count() >= 1


def test_doctor_detail_reports_deviations_and_trends(saas_env):
    """RF11/RF12: il dettaglio paziente espone le deviazioni previsto/misurato e i trend rilevati."""
    app, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()
        p591_id = p591.id
        db.query(MealPrediction).filter(MealPrediction.patient_id == p591_id).delete()
        limit = p591.diet_carb_limit_g
        # Tre sottostime ampie (previsto 6, misurato 8.5) e una previsione corretta, tutte sopra dieta.
        for hours_ago, forecast, actual in ((60, 6.0, 8.5), (40, 6.0, 8.5), (20, 6.0, 8.5), (5, 7.0, 7.2)):
            db.add(MealPrediction(
                patient_id=p591_id,
                declared_at=now - timedelta(hours=hours_ago),
                carbs_g=limit + 20,
                current_glucose_mmol=6.5,
                forecasted_glucose_mmol=forecast,
                actual_glucose_30m_mmol=actual,
                risk_class=4,
                outcome_code="PROCEED_WITH_WARNING",
                outcome_message="test",
                doctor_flag=False,
                model_version="1.0.0",
            ))
        # Un pasto senza dati recenti non entra nel confronto.
        db.add(MealPrediction(
            patient_id=p591_id,
            declared_at=now - timedelta(hours=1),
            carbs_g=10.0,
            current_glucose_mmol=None,
            forecasted_glucose_mmol=None,
            risk_class=None,
            outcome_code="NO_RECENT_DATA",
            outcome_message="test",
            doctor_flag=False,
            model_version="1.0.0",
        ))
        db.commit()

    bianchi = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}?range=week").json()

    devs = detail["deviations"]
    assert len(devs) == 4
    assert [d["significant"] for d in devs] == [True, True, True, False]
    assert devs[0]["deviation_mmol"] == -2.5
    trends = detail["trends"]
    assert trends["evaluated_predictions"] == 4
    assert trends["significant_deviations_count"] == 3
    assert trends["underestimation_count"] == 3
    codes = {t["code"] for t in trends["detected_trends"]}
    assert {"RECURRING_UNDERESTIMATION", "FREQUENT_ABOVE_DIET"} <= codes
    assert "NONE" not in codes


def test_ingest_and_worker_read_only_granted_columns(saas_env):
    """Punto 9: i percorsi di ingest e worker non leggono dati anagrafici o clinici non necessari."""
    from sqlalchemy import event

    from saas_app.schemas import CgmIngestRequest
    from saas_app.services.ingestion_service import persist_sample

    _, SessionLocal, _, _ = saas_env
    device_key = "column-privilege-test-key-0123456789"
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()
        db.add(Device(patient_id=p591.id, key_hash=hash_device_key(device_key)))
        meal = MealPrediction(
            patient_id=p591.id,
            declared_at=now - timedelta(minutes=30),
            carbs_g=40.0,
            current_glucose_mmol=6.0,
            forecasted_glucose_mmol=8.0,
            risk_class=4,
            outcome_code="PROCEED_REGULAR",
            outcome_message="ok",
            doctor_flag=False,
            model_version="1.0.0",
        )
        db.add(meal)
        db.commit()
        meal_id = meal.id

    statements: list[str] = []

    def _capture(_conn, _cursor, statement, *_args):
        statements.append(statement.lower())

    engine = SessionLocal.kw["bind"]
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        with SessionLocal() as db:
            device = saas_repo.get_active_device_by_key_hash(db, hash_device_key(device_key))  # ingest
            assert device is not None and device.patient.patient_code == "591"
            patient = saas_repo.get_patient_ref_by_code(db, "591")  # worker
            assert patient == device.patient
            res = persist_sample(
                db,
                CgmIngestRequest(patient_code="591", glucose_mmol=6.4, insulin_next_u=[0.0] * 6, recorded_at=now),
                patient,
            )
            assert res.status == "ingested"
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    sql = "\n".join(statements)
    assert sql
    for column in (
        "full_name", "email", "diet_carb_limit_g", "target_min_mmol", "target_max_mmol", "doctor_id",
        "carbs_g", "forecasted_glucose_mmol", "current_glucose_mmol", "outcome_message", "doctor_flag",
    ):
        assert column not in sql, f"colonna non concessa usata: {column}"
    with SessionLocal() as db:
        assert db.get(MealPrediction, meal_id).actual_glucose_30m_mmol == 6.4


def test_per_user_and_meal_rate_limits(saas_env, monkeypatch):
    """Punto 10: limite per utente autenticato (non per IP) e limite più stretto sui pasti."""
    app, SessionLocal, _, _ = saas_env
    with SessionLocal() as db:
        db.query(User).filter(User.username == "patient_591").update({"must_change_password": False})
        db.commit()
    patient = _login_client(app, "patient_591", "TestPatient-2026!")
    doctor = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    reset_rate_limiters()

    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 5)
    for _ in range(5):
        assert patient.get("/api/patient/summary").status_code == 200
    blocked = patient.get("/api/patient/summary")
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    # Stesso IP del test client, utente diverso: non è bloccato.
    assert doctor.get("/api/doctor/patients").status_code == 200

    # 0 disattiva il limite (usato solo dall'eccezione dello stress test).
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 0)
    assert patient.get("/api/patient/summary").status_code == 200

    # Pasti: limite proprio, controllato prima di chiamare il servizio di previsione.
    reset_rate_limiters()
    monkeypatch.setattr(saas_settings, "MEAL_RATE_LIMIT_PER_MIN", 2)
    for _ in range(2):
        assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code != 429
    assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code == 429
    last = patient.get("/api/patient/summary")
    assert last.status_code == 200, last.text


def test_login_rate_limit_still_applies_per_ip(saas_env):
    """Il limite anti brute-force per indirizzo resta di 12 tentativi al minuto."""
    app, _, _, _ = saas_env
    reset_rate_limiters()
    client = TestClient(app)
    codes = [
        client.post("/api/auth/login", json={"username": f"user{i}", "password": "wrong-password"}).status_code
        for i in range(13)
    ]
    assert codes[:12] == [401] * 12
    assert codes[12] == 429


def test_gateway_verify_checks_identity_state_and_role(saas_env, monkeypatch):
    """Punto 11: la verifica chiamata dall'Ingress (auth-url) per instradare in base al ruolo."""
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    anon = TestClient(app)
    assert anon.get("/api/auth/verify", params={"role": "patient"}).status_code == 401
    # Il paziente demo ha il cambio password obbligatorio: all'ingresso passa comunque,
    # perché il blocco (con il codice letto dal frontend) lo impongono i servizi.
    patient = _login_client(app, "patient_591", "TestPatient-2026!")
    doctor = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    manager = _login_client(app, "manager", "TestManager-2026!")

    assert patient.get("/api/auth/verify", params={"role": "patient"}).status_code == 200
    assert patient.get("/api/auth/verify", params={"role": "doctor"}).status_code == 403
    assert patient.get("/api/auth/verify", params={"role": "manager"}).status_code == 403
    assert doctor.get("/api/auth/verify", params={"role": "doctor"}).status_code == 200
    assert doctor.get("/api/auth/verify", params={"role": "manager"}).status_code == 403
    assert manager.get("/api/auth/verify", params={"role": "manager"}).status_code == 200
    assert manager.get("/api/auth/verify", params={"role": "patient"}).status_code == 403
    assert manager.get("/api/auth/verify", params={"role": "admin"}).status_code == 422

    # Non conta nel rate limit per utente del punto 10.
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 1)
    for _ in range(5):
        assert doctor.get("/api/auth/verify", params={"role": "doctor"}).status_code == 200
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 120)

    # Account disattivato: 401 subito, senza attendere la scadenza del token.
    with SessionLocal() as db:
        db.query(User).filter(User.username == "dr.bianchi").update({"is_active": False})
        db.commit()
    assert doctor.get("/api/auth/verify", params={"role": "doctor"}).status_code == 401

    # Token revocato al logout: 401.
    saved = manager.cookies.get(saas_settings.COOKIE_NAME)
    assert manager.post("/api/auth/logout").status_code == 200
    stale = TestClient(app)
    stale.cookies.set(saas_settings.COOKIE_NAME, saved)
    assert stale.get("/api/auth/verify", params={"role": "manager"}).status_code == 401


def test_refresh_tokens_rotate_once_and_reuse_closes_session(saas_env):
    """Access token 15 min + refresh monouso: il riuso dopo la tolleranza chiude la sessione."""
    from datetime import datetime, timedelta, timezone

    from saas_app.models import RefreshToken

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    client = _login_client(app, "manager", "TestManager-2026!")
    first_refresh = client.cookies.get(saas_settings.REFRESH_COOKIE_NAME)
    first_access = client.cookies.get(saas_settings.COOKIE_NAME)
    assert first_refresh and first_access

    # Rinnovo: nuovi cookie, il vecchio refresh token diventa usato.
    r = client.post("/api/auth/refresh")
    assert r.status_code == 200
    second_refresh = client.cookies.get(saas_settings.REFRESH_COOKIE_NAME)
    assert second_refresh != first_refresh
    assert client.get("/api/auth/me").status_code == 200

    # Riuso immediato (es. due schede): tollerato, la sessione resta aperta.
    other_tab = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: first_refresh})
    assert other_tab.post("/api/auth/refresh").status_code == 409
    assert client.get("/api/auth/me").status_code == 200

    # Riuso oltre la tolleranza: token copiato, l'intera sessione si chiude.
    with SessionLocal() as db:
        used = db.query(RefreshToken).filter(RefreshToken.used_at.isnot(None)).one()
        used.used_at = datetime.now(timezone.utc) - timedelta(seconds=60)
        db.commit()
    thief = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: first_refresh})
    assert thief.post("/api/auth/refresh").status_code == 401
    assert client.get("/api/auth/me").status_code == 401  # token di accesso revocato
    assert client.post("/api/auth/refresh").status_code == 401  # anche il refresh legittimo
    with SessionLocal() as db:
        assert db.query(RefreshToken).count() == 0

    # Logout: la sessione e il suo refresh token spariscono.
    client = _login_client(app, "manager", "TestManager-2026!")
    assert client.post("/api/auth/logout").status_code == 200
    stale = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: client.cookies.get(saas_settings.REFRESH_COOKIE_NAME) or "x"})
    assert stale.post("/api/auth/refresh").status_code == 401

    # Cambio password: chiude le sessioni sugli altri dispositivi, non quella corrente.
    laptop = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    phone = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    changed = laptop.post(
        "/api/auth/change-password",
        json={"old_password": "TestDoctor-2026!", "new_password": "NuovaPassword-Robusta-2026!"},
    )
    assert changed.status_code == 200
    assert laptop.get("/api/auth/me").status_code == 200
    assert phone.get("/api/auth/me").status_code == 401
    assert phone.post("/api/auth/refresh").status_code == 401
    assert laptop.post("/api/auth/refresh").status_code == 200


def test_totp_required_for_staff_optional_for_patients(saas_env, monkeypatch):
    """TOTP: obbligatorio per medico e responsabile, codice monouso, login in due passi."""
    import pyotp

    from saas_app import auth as saas_auth
    from saas_app.models import User

    monkeypatch.setattr(saas_settings, "TOTP_REQUIRED_ROLES", frozenset({"doctor", "manager"}))
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(saas_auth.time, "time", lambda: clock["now"])

    def code_at(secret: str, offset_steps: int = 0) -> str:
        return pyotp.TOTP(secret).at(clock["now"] + offset_steps * 30)

    # Il medico senza secondo fattore entra, ma raggiunge solo l'attivazione.
    doctor = _login_client(app, "dr.bianchi", "TestDoctor-2026!")
    me = doctor.get("/api/auth/me").json()
    assert me["mfa_setup_required"] is True and me["totp_enabled"] is False
    blocked = doctor.get("/api/doctor/patients")
    assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "MFA_SETUP_REQUIRED"

    setup = doctor.post("/api/auth/totp/setup")
    assert setup.status_code == 200
    body = setup.json()
    assert body["qr_svg_data_uri"].startswith("data:image/svg+xml")
    secret = pyotp.parse_uri(body["otpauth_uri"]).secret
    with SessionLocal() as db:
        stored = db.query(User).filter(User.username == "dr.bianchi").one().totp_secret_enc
    assert stored.startswith("v1:") and secret not in stored  # cifrato, non in chiaro

    assert doctor.post("/api/auth/totp/activate", json={"code": "000000"}).status_code == 422
    assert doctor.post("/api/auth/totp/activate", json={"code": code_at(secret)}).status_code == 200
    assert doctor.get("/api/doctor/patients").status_code == 200
    assert doctor.post("/api/auth/totp/setup").status_code == 409  # non si sostituisce da una sessione
    assert doctor.post(
        "/api/auth/totp/disable", json={"password": "TestDoctor-2026!", "code": code_at(secret, 1)}
    ).status_code == 403  # obbligatorio per il medico

    # Login in due passi: la password da sola non apre la sessione.
    clock["now"] += 60
    fresh = TestClient(app)
    first = fresh.post("/api/auth/login", json={"username": "dr.bianchi", "password": "TestDoctor-2026!"})
    assert first.status_code == 200 and first.json()["mfa_required"] is True
    assert saas_settings.COOKIE_NAME not in fresh.cookies
    mfa_cookie = fresh.cookies.get(saas_settings.MFA_COOKIE_NAME)
    # Il cookie del primo passo non vale come sessione.
    assert TestClient(app, cookies={saas_settings.COOKIE_NAME: mfa_cookie}).get("/api/auth/me").status_code == 401
    assert fresh.post("/api/auth/login/totp", json={"code": "123456"}).status_code == 401
    code = code_at(secret)
    ok = fresh.post("/api/auth/login/totp", json={"code": code})
    assert ok.status_code == 200 and ok.json()["user"]["username"] == "dr.bianchi"
    assert fresh.get("/api/doctor/patients").status_code == 200

    # Lo stesso codice non vale una seconda volta (replay).
    again = TestClient(app)
    assert again.post("/api/auth/login", json={"username": "dr.bianchi", "password": "TestDoctor-2026!"}).json()["mfa_required"]
    assert again.post("/api/auth/login/totp", json={"code": code}).status_code == 401
    # Senza il primo passo il codice non basta.
    assert TestClient(app).post("/api/auth/login/totp", json={"code": code_at(secret, 1)}).status_code == 401

    # Paziente: facoltativo, attivabile e disattivabile con password e codice.
    patient = _login_client(app, "patient_591", "TestPatient-2026!")
    patient.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "PazienteNuova-2026!"},
    )
    assert patient.get("/api/auth/me").json()["mfa_setup_required"] is False
    p_secret = pyotp.parse_uri(patient.post("/api/auth/totp/setup").json()["otpauth_uri"]).secret
    assert patient.post("/api/auth/totp/activate", json={"code": code_at(p_secret)}).status_code == 200
    assert patient.post(
        "/api/auth/totp/disable", json={"password": "sbagliata", "code": code_at(p_secret, 1)}
    ).status_code == 401
    assert patient.post(
        "/api/auth/totp/disable", json={"password": "PazienteNuova-2026!", "code": code_at(p_secret, 1)}
    ).status_code == 200
    assert patient.get("/api/auth/me").json()["totp_enabled"] is False


def test_aggregated_views_hide_groups_below_five_patients(saas_env):
    """Vista aggregata: una classe compare solo con almeno 5 pazienti; gli account di test non contano."""
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    manager = _login_client(app, "manager", "TestManager-2026!")
    with SessionLocal() as db:
        patients = db.query(Patient).order_by(Patient.id).all()
        assert len(patients) >= 5
        now = datetime.now(timezone.utc)

        def meal(patient_id: int) -> MealPrediction:
            return MealPrediction(
                patient_id=patient_id, declared_at=now, carbs_g=30.0, current_glucose_mmol=12.0,
                forecasted_glucose_mmol=16.0, risk_class=7, outcome_code="PROCEED_REGULAR",
                outcome_message="t", doctor_flag=False, model_version="1.0.0",
            )

        # Classe 7 per 4 pazienti distinti (con più pasti ciascuno): sotto soglia.
        for p in patients[:4]:
            db.add(meal(p.id))
            db.add(meal(p.id))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["aggregated_risk_distribution"]["7"] == 0

    with SessionLocal() as db:
        fifth = db.query(Patient).order_by(Patient.id).all()[4]
        fifth_user_id = fifth.user_id
        db.add(meal(fifth.id))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["aggregated_risk_distribution"]["7"] == 9

    # Se il quinto è un account di test, il gruppo torna sotto soglia.
    with SessionLocal() as db:
        user = db.get(User, fifth_user_id)
        user.is_test_account = True
        db.commit()
    dashboard = manager.get("/api/manager/dashboard").json()
    assert dashboard["aggregated_risk_distribution"]["7"] == 0
    assert dashboard["small_group_suppressed"] is (dashboard["total_patients"] < 5)


def test_consent_withdrawal_stops_ingestion_and_retention_erases_everything(saas_env, monkeypatch):
    """Consenso: obbligatorio alla registrazione; dopo la revoca niente nuovi dati e cancellazione completa."""
    from saas_app import queue_client as qc
    from saas_app import retention, worker
    from saas_app.models import Intervention, RefreshToken, RevokedToken

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    monkeypatch.setattr(worker, "SessionLocal", SessionLocal)
    doctor = _login_client(app, "dr.rossi", "TestDoctor-2026!")
    payload = {
        "username": "patient_777", "email": "p777@diabetes-saas.local", "full_name": "Paziente Consenso",
        "patient_code": "777", "diet_carb_limit_g": 60,
    }
    assert doctor.post("/api/doctor/patients", json=payload).status_code == 422  # consenso mancante
    reg = doctor.post("/api/doctor/patients", json={**payload, "consent_confirmed": True})
    assert reg.status_code == 201
    patient_id = reg.json()["patient_id"]
    patient = _login_client(app, "patient_777", reg.json()["temporary_password"])
    patient.post("/api/auth/change-password",
                 json={"old_password": reg.json()["temporary_password"], "new_password": "Consenso-2026!"})

    def sample(minutes_ago: int, glucose: float) -> str:
        ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
        return qc.encode_event({"patient_code": "777", "recorded_at": ts, "glucose_mmol": glucose,
                                "insulin_u": 0.0, "insulin_next_u": [0.0] * 6, "cho_rate": 0.0})

    worker.process_raw_message(sample(10, 6.1))
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient_id).count() == 1
        db.add(Intervention(patient_id=patient_id, doctor_id=db.get(Patient, patient_id).doctor_id,
                            intervention_type="reminder", cause="patient_behavior", notes="t",
                            created_at=datetime.now(timezone.utc)))
        db.commit()

    # Revoca registrata dal medico: niente nuovi campioni, il servizio paziente non tratta più i dati.
    out = doctor.post(f"/api/doctor/patients/{patient_id}/consent-withdrawal")
    assert out.status_code == 200
    listed = next(p for p in doctor.get("/api/doctor/patients").json() if p["patient_id"] == patient_id)
    assert listed["consent_withdrawn"] is True
    worker.process_raw_message(sample(5, 7.2))
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient_id).count() == 1
    assert patient.get("/api/patient/summary").status_code == 403
    assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code == 403

    # Dati scaduti di un altro paziente e token scaduti.
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        other = db.query(Patient).filter(Patient.patient_code == "591").one()
        other_id = other.id
        erased_user_id = db.get(Patient, patient_id).user_id
        old = now - timedelta(days=saas_settings.RETENTION_DAYS + 1)
        db.add(CgmReading(patient_id=other.id, recorded_at=old, glucose_mmol=5.0, insulin_u=0.0,
                          insulin_next_u=[0.0] * 6, cho_rate=0.0))
        db.add(RevokedToken(jti="expired-jti", expires_at=now - timedelta(minutes=1)))
        db.add(RevokedToken(jti="valid-jti", expires_at=now + timedelta(minutes=10)))
        db.commit()
    with SessionLocal() as db:
        other_cgm = db.query(CgmReading).filter(CgmReading.patient_id == other_id).count()

    with SessionLocal() as db:
        summary = retention.run(db, now)
    assert summary["patients_erased"] == 1
    assert summary["cgm_readings"] >= 1 and summary["revoked_tokens"] >= 1
    with SessionLocal() as db:
        assert db.get(Patient, patient_id) is None
        assert db.query(User).filter(User.username == "patient_777").first() is None
        for model in (CgmReading, MealPrediction, Intervention, Device):
            assert db.query(model).filter(model.patient_id == patient_id).count() == 0
        assert db.query(RefreshToken).filter(RefreshToken.user_id == erased_user_id).count() == 0
        assert db.query(CgmReading).filter(CgmReading.patient_id == other_id).count() == other_cgm - 1
        assert {t.jti for t in db.query(RevokedToken).all()} >= {"valid-jti"}
        assert "expired-jti" not in {t.jti for t in db.query(RevokedToken).all()}
        erased = db.query(AuditLog).filter(AuditLog.action == "RETENTION_PATIENT_ERASED").one()
        assert erased.target_patient_id == patient_id and erased.actor_role == "system"
    # L'account non esiste più.
    assert TestClient(app).post("/api/auth/login", json={"username": "patient_777", "password": "Consenso-2026!"}).status_code == 401


def test_sla_monitor_accounts_are_test_accounts_and_follow_the_secret(saas_env):
    """Account dell'SLA monitor: paziente di test con consenso, chiave dal Secret, fuori dalle statistiche."""
    from saas_app.auth import hash_device_key
    from saas_app.sla_accounts import SLA_DOCTOR_USERNAME, SLA_PATIENT_USERNAME, ensure_sla_monitor_accounts

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    manager = _login_client(app, "manager", "TestManager-2026!")
    before = manager.get("/api/manager/dashboard").json()["total_patients"]

    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2026!", "device-key-1")
    monitor = _login_client(app, SLA_PATIENT_USERNAME, "SlaMonitor-Pw-2026!")
    assert monitor.get("/api/auth/me").json()["must_change_password"] is False
    # Il medico di riferimento è disattivato: non entra.
    with SessionLocal() as db:
        assert db.query(User).filter(User.username == SLA_DOCTOR_USERNAME).one().is_active is False
    assert manager.get("/api/manager/dashboard").json()["total_patients"] == before

    # Nuovo Secret: password e chiave del dispositivo si riallineano, la vecchia chiave è revocata.
    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2027!", "device-key-2")
    with SessionLocal() as db:
        patient = db.query(Patient).filter(Patient.patient_code == "SLA-MONITOR").one()
        devices = {d.key_hash: d.revoked_at for d in db.query(Device).filter(Device.patient_id == patient.id)}
        assert devices[hash_device_key("device-key-2")] is None
        assert devices[hash_device_key("device-key-1")] is not None
    _login_client(app, SLA_PATIENT_USERNAME, "SlaMonitor-Pw-2027!")


def test_manager_dashboard_summarises_sla_monitor_measures(saas_env):
    """Il cruscotto riassume le misure del monitor delle ultime 24 ore (disponibilità, p99, qualità)."""
    from saas_app.models import SlaMeasure

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for i in range(199):
            db.add(SlaMeasure(measured_at=now - timedelta(minutes=i), kind="forecast", ok=True,
                              status_code=200, latency_ms=100.0 + i))
        db.add(SlaMeasure(measured_at=now, kind="forecast", ok=False, status_code=503, latency_ms=5.0))
        db.add(SlaMeasure(measured_at=now - timedelta(days=2), kind="forecast", ok=False, status_code=503))
        db.add(SlaMeasure(measured_at=now, kind="ingest", ok=True, status_code=202, latency_ms=80.0))
        db.add(SlaMeasure(measured_at=now, kind="model", ok=False, status_code=200, detail="alert"))
        db.commit()

    manager = _login_client(app, "manager", "TestManager-2026!")
    sla = manager.get("/api/manager/dashboard").json()["sla_monitor"]
    assert sla["forecast_checks"] == 200          # la misura di due giorni fa resta fuori
    assert sla["forecast_availability_pct"] == 99.5
    assert sla["forecast_p99_ms"] == 297.0        # nearest-rank sui soli controlli riusciti
    assert sla["ingest_checks"] == 1 and sla["ingest_ok_pct"] == 100.0
    assert sla["model_quality_status"] == "alert"


def test_measure_store_keeps_measures_until_database_answers(saas_env):
    """Misure tenute in memoria se PostgreSQL non risponde, poi scritte tutte insieme."""
    from saas_app import sla_monitor as sm
    from saas_app.models import SlaMeasure

    _, SessionLocal, _, _ = saas_env
    calls = {"n": 0}

    def flaky_factory():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database non raggiungibile")
        return SessionLocal()

    store = sm.MeasureStore(flaky_factory)
    store(SlaMeasure(measured_at=datetime.now(timezone.utc), kind="forecast", ok=True, latency_ms=10.0))
    store(SlaMeasure(measured_at=datetime.now(timezone.utc), kind="ingest", ok=True, latency_ms=20.0))
    with SessionLocal() as db:
        assert sorted(m.kind for m in db.query(SlaMeasure).all()) == ["forecast", "ingest"]


def test_retention_keeps_test_account_data_only_two_days(saas_env):
    """I campioni e i pasti del paziente dell'SLA monitor durano 2 giorni; quelli reali no."""
    from saas_app import retention
    from saas_app.sla_accounts import ensure_sla_monitor_accounts

    _, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=3)
    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2026!", "device-key-1")
        test_patient = db.query(Patient).filter(Patient.patient_code == "SLA-MONITOR").one()
        real_patient = db.query(Patient).filter(Patient.patient_code != "SLA-MONITOR").first()
        for patient in (test_patient, real_patient):
            db.add(CgmReading(patient_id=patient.id, recorded_at=old, glucose_mmol=6.0, insulin_u=0.0,
                              insulin_next_u=[0.0] * 6, cho_rate=0.0))
        db.commit()
        test_id, real_id = test_patient.id, real_patient.id

    with SessionLocal() as db:
        summary = retention.run(db, now)
    assert summary["test_cgm_readings"] == 1
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == test_id).count() == 0
        assert db.query(CgmReading).filter(CgmReading.patient_id == real_id,
                                           CgmReading.recorded_at == old).count() == 1


def test_patient_service_never_reads_patient_identity_columns(saas_env):
    """
    Il ruolo saas_patient non può leggere nome ed email dei pazienti: nessuna query servita
    dalle route del paziente (anche dopo un commit, quando l'ORM ricaricherebbe gli oggetti)
    deve toccare quelle colonne. SQLite non ha permessi per colonna, quindi li simula un hook.
    """
    from sqlalchemy import event

    app, _, _, _ = saas_env
    p_client = _login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200

    forbidden = ("patients.full_name", "patients.email", "doctor_profiles.email")
    seen: list[str] = []

    def _deny_identity_columns(conn, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if any(col in lowered for col in forbidden):
            seen.append(statement)
            raise PermissionError("permission denied for table patients")

    event.listen(saas_db.engine, "before_cursor_execute", _deny_identity_columns)
    try:
        summary = p_client.get("/api/patient/summary")
        assert summary.status_code == 200, summary.text
        assert "full_name" not in summary.json()
        assert summary.json()["doctor_name"]
        assert p_client.post("/api/patient/meals", json={"carbs_g": 20.0}).status_code == 200
        assert p_client.get("/api/patient/history?range=week").status_code == 200
    finally:
        event.remove(saas_db.engine, "before_cursor_execute", _deny_identity_columns)
    assert seen == []
