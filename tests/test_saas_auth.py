"""IAM della SaaS API: login, cookie HttpOnly, sessioni e refresh, password, TOTP, rate limit, RBAC."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from saas_app import repositories as saas_repo
from saas_app.auth import reset_rate_limiters, verify_password
from saas_app.config import SaasSettings, saas_settings
from saas_app.models import AuditLog, User
from tests.saas_helpers import login_client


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

    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    d_client = login_client(app, "dr.rossi", "TestDoctor-2026!")
    m_client = login_client(app, "manager", "TestManager-2026!")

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
    d_client = login_client(app, "dr.rossi", "TestDoctor-2026!")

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

    from datetime import datetime, timedelta, timezone

    import jwt as pyjwt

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
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    with SessionLocal() as db:
        user = saas_repo.get_user_by_username(db, "patient_591")
        user.is_active = False
        db.commit()
    assert p_client.get("/api/auth/me").status_code == 403
    anon = TestClient(app)
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 403


def test_per_user_and_meal_rate_limits(saas_env, monkeypatch):
    """Punto 10: limite per utente autenticato (non per IP) e limite più stretto sui pasti."""
    app, SessionLocal, _, _ = saas_env
    with SessionLocal() as db:
        db.query(User).filter(User.username == "patient_591").update({"must_change_password": False})
        db.commit()
    patient = login_client(app, "patient_591", "TestPatient-2026!")
    doctor = login_client(app, "dr.bianchi", "TestDoctor-2026!")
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
    patient = login_client(app, "patient_591", "TestPatient-2026!")
    doctor = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    manager = login_client(app, "manager", "TestManager-2026!")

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
    client = login_client(app, "manager", "TestManager-2026!")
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
    client = login_client(app, "manager", "TestManager-2026!")
    assert client.post("/api/auth/logout").status_code == 200
    stale = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: client.cookies.get(saas_settings.REFRESH_COOKIE_NAME) or "x"})
    assert stale.post("/api/auth/refresh").status_code == 401

    # Cambio password: chiude le sessioni sugli altri dispositivi, non quella corrente.
    laptop = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    phone = login_client(app, "dr.bianchi", "TestDoctor-2026!")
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

    from saas_app.auth import totp as auth_totp
    from saas_app.models import User

    monkeypatch.setattr(saas_settings, "TOTP_REQUIRED_ROLES", frozenset({"doctor", "manager"}))
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(auth_totp.time, "time", lambda: clock["now"])

    def code_at(secret: str, offset_steps: int = 0) -> str:
        return pyotp.TOTP(secret).at(clock["now"] + offset_steps * 30)

    # Il medico senza secondo fattore entra, ma raggiunge solo l'attivazione.
    doctor = login_client(app, "dr.bianchi", "TestDoctor-2026!")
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
    patient = login_client(app, "patient_591", "TestPatient-2026!")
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
