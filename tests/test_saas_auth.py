"""SaaS API IAM: login, HttpOnly cookies, sessions and refresh, passwords, TOTP, rate limits, RBAC."""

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

    # Password > 72 bytes rejected with 422
    too_long = anon.post("/api/auth/login", json={"username": "manager", "password": "A" * 73})
    assert too_long.status_code == 422

    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    d_client = login_client(app, "dr.rossi", "TestDoctor-2026!")
    m_client = login_client(app, "manager", "TestManager-2026!")

    # RBAC isolation through HttpOnly cookies
    assert p_client.get("/api/doctor/patients").status_code == 403
    assert p_client.get("/api/manager/dashboard").status_code == 403
    assert d_client.get("/api/patient/summary").status_code == 403
    assert d_client.get("/api/manager/dashboard").status_code == 403
    assert m_client.get("/api/patient/summary").status_code == 403
    assert m_client.get("/api/doctor/patients").status_code == 403

    # Token revocation at logout even if the client keeps the old cookie
    saved_cookie = p_client.cookies.get(saas_settings.COOKIE_NAME)
    out = p_client.post("/api/auth/logout")
    assert out.status_code == 200
    assert p_client.get("/api/auth/me").status_code == 401
    replay = TestClient(app, cookies={saas_settings.COOKIE_NAME: saved_cookie})
    assert replay.get("/api/auth/me").status_code == 401

    # Per-address rate limit on /api/auth/login (different usernames: the IP counts)
    reset_rate_limiters()
    for i in range(12):
        r = anon.post("/api/auth/login", json={"username": f"guess{i}", "password": "wrongpassword"})
        assert r.status_code == 401
    blocked = anon.post("/api/auth/login", json={"username": "guess99", "password": "wrongpassword"})
    assert blocked.status_code == 429

def test_password_change_flow_and_session_invalidation(saas_env):
    """The password change is forced for patients and invalidates all earlier sessions."""
    app, _, _, _ = saas_env
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"})
    assert res.status_code == 200
    assert res.json()["user"]["must_change_password"] is True
    assert client.get("/api/auth/me").json()["must_change_password"] is True

    old_cookie = client.cookies.get(saas_settings.COOKIE_NAME)

    # Wrong old password → 401
    bad_old = client.post(
        "/api/auth/change-password",
        json={"old_password": "PasswordSbagliata1", "new_password": "NuovaPass456!"},
    )
    assert bad_old.status_code == 401

    # New password too common → 422
    common = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "password"},
    )
    assert common.status_code == 422

    # New password too short → 422 (schema policy)
    too_short = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "short"},
    )
    assert too_short.status_code == 422

    # Valid change → 200, flag cleared
    new_pw = "NuovaPass456!"
    ok = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": new_pw},
    )
    assert ok.status_code == 200
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["must_change_password"] is False

    # The earlier sessions are invalidated (pwdv claim no longer valid)
    replay = TestClient(app, cookies={saas_settings.COOKIE_NAME: old_cookie})
    assert replay.get("/api/auth/me").status_code == 401

    # The old password no longer works, the new one does
    anon = TestClient(app)
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": new_pw}).status_code == 200

def test_must_change_password_enforced_server_side(saas_env):
    """N3: with must_change_password set the server blocks everything except /me, /change-password and /logout."""
    app, _, _, _ = saas_env
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 200

    # The rule is enforced by the server (rule 14), not only by the frontend.
    blocked = client.get("/api/patient/summary")
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "PASSWORD_CHANGE_REQUIRED"
    assert client.get("/api/patient/history").status_code == 403

    # The paths needed for the change stay reachable.
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200

    # Log in again (the logout revoked the token) and complete the change.
    assert client.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 200
    ok = client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "PasswordNuova456!"},
    )
    assert ok.status_code == 200
    # After the change navigation is back to normal.
    assert client.get("/api/patient/summary").status_code == 200

def test_register_patient_returns_server_generated_password_once(saas_env, caplog):
    """N3: the password is generated by the server, returned only once and never written to logs or audit."""
    app, SessionLocal, _, _ = saas_env
    d_client = login_client(app, "dr.rossi", "TestDoctor-2026!")

    # The payload accepts no password chosen by the doctor: the extra field is ignored.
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

    # The password sent by the doctor is not used: login works only with the temporary one.
    anon = TestClient(app)
    reset_rate_limiters()
    assert anon.post("/api/auth/login", json={"username": "patient_777", "password": "PasswordSceltaDalMedico1!"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "patient_777", "password": temp_password}).status_code == 200

    # The DB holds only the password hash, never the plaintext.
    with SessionLocal() as db:
        user = saas_repo.get_user_by_username(db, "patient_777")
        assert user is not None and user.must_change_password is True
        assert temp_password not in user.password_hash
        assert verify_password(temp_password, user.password_hash)

        # The temporary password must not appear in any audit event.
        audit_rows = db.execute(select(AuditLog)).scalars().all()
        for row in audit_rows:
            assert temp_password not in row.action

    # Nor in the application logs.
    assert temp_password not in caplog.text

def test_login_failures_impose_increasing_delay_not_lockout(saas_env):
    """
    After 5 consecutive errors the account gets a growing delay (even when changing IP), not a
    lockout: the browser that has already logged in with the account still gets in, and a successful
    login resets the counter.
    """
    from saas_app.auth import FailedLoginTracker, failed_login_tracker

    assert [FailedLoginTracker.delay_after(n) for n in (4, 5, 6, 9, 30)] == [0, 1, 2, 16, 900]

    app, _, _, _ = saas_env
    reset_rate_limiters()
    # Doctor's browser: successful login before the attack, it receives the signed cookie.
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

    # The legitimate user on their own browser is not delayed.
    assert own_browser.post(
        "/api/auth/login", json={"username": "manager", "password": "TestManager-2026!"}
    ).status_code == 200
    # The successful login reset the counter: the new browser gets in too.
    assert attacker.post(
        "/api/auth/login",
        json={"username": "manager", "password": "TestManager-2026!"},
        headers={"X-Forwarded-For": "203.0.113.201"},
    ).status_code == 200
    # The cookie of one account does not exempt another account.
    from saas_app.auth import is_known_browser

    known = own_browser.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME)
    assert is_known_browser(known, "manager") is True
    assert is_known_browser(known, "dr.bianchi") is False
    failed_login_tracker.reset()

def test_bcrypt_hash_rewritten_as_argon2id_at_login(saas_env):
    """Existing bcrypt hashes stay valid and become Argon2id at the first successful login."""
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
    """Even with a non-existent user the Argon2id hash is verified (no timing oracle)."""
    app, _, _, _ = saas_env
    from saas_app.routers import auth as auth_router

    calls = []
    real_verify = auth_router.verify_password

    def spy(password, password_hash):
        calls.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(auth_router, "verify_password", spy)
    anon = TestClient(app)
    r = anon.post("/api/auth/login", json={"username": "nonexistent_user", "password": "Whatever123!"})
    assert r.status_code == 401
    assert len(calls) == 1

def test_jwt_algorithm_and_inactive_user_rejected(saas_env):
    """Tokens with an algorithm other than EdDSA (e.g. HMAC confusion with the public key) and disabled users are rejected."""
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

    # Disabled user: existing session 403 and new login 403
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    with SessionLocal() as db:
        user = saas_repo.get_user_by_username(db, "patient_591")
        user.is_active = False
        db.commit()
    assert p_client.get("/api/auth/me").status_code == 403
    anon = TestClient(app)
    assert anon.post("/api/auth/login", json={"username": "patient_591", "password": "TestPatient-2026!"}).status_code == 403


def test_per_user_and_meal_rate_limits(saas_env, monkeypatch):
    """Point 10: limit per authenticated user (not per IP) and a stricter limit on meals."""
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
    # Same IP as the test client, different user: not blocked.
    assert doctor.get("/api/doctor/patients").status_code == 200

    # 0 disables the limit (used only by the stress test exception).
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 0)
    assert patient.get("/api/patient/summary").status_code == 200

    # Meals: their own limit, checked before calling the prediction service.
    reset_rate_limiters()
    monkeypatch.setattr(saas_settings, "MEAL_RATE_LIMIT_PER_MIN", 2)
    for _ in range(2):
        assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code != 429
    assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code == 429
    last = patient.get("/api/patient/summary")
    assert last.status_code == 200, last.text

def test_login_rate_limit_still_applies_per_ip(saas_env):
    """The anti brute-force limit per address stays at 12 attempts per minute."""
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
    """Point 11: the check called by the Ingress (auth-url) to route by role."""
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    anon = TestClient(app)
    assert anon.get("/api/auth/verify", params={"role": "patient"}).status_code == 401
    # The demo patient has a mandatory password change: it still passes at the gateway,
    # because the block (with the code read by the frontend) is enforced by the services.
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

    # It does not count in the per-user rate limit of point 10.
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 1)
    for _ in range(5):
        assert doctor.get("/api/auth/verify", params={"role": "doctor"}).status_code == 200
    monkeypatch.setattr(saas_settings, "USER_RATE_LIMIT_PER_MIN", 120)

    # Disabled account: 401 straight away, without waiting for the token to expire.
    with SessionLocal() as db:
        db.query(User).filter(User.username == "dr.bianchi").update({"is_active": False})
        db.commit()
    assert doctor.get("/api/auth/verify", params={"role": "doctor"}).status_code == 401

    # Token revoked at logout: 401.
    saved = manager.cookies.get(saas_settings.COOKIE_NAME)
    assert manager.post("/api/auth/logout").status_code == 200
    stale = TestClient(app)
    stale.cookies.set(saas_settings.COOKIE_NAME, saved)
    assert stale.get("/api/auth/verify", params={"role": "manager"}).status_code == 401

def test_refresh_tokens_rotate_once_and_reuse_closes_session(saas_env):
    """15 min access token + single-use refresh: reuse after the grace window closes the session."""
    from datetime import datetime, timedelta, timezone

    from saas_app.models import RefreshToken

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    client = login_client(app, "manager", "TestManager-2026!")
    first_refresh = client.cookies.get(saas_settings.REFRESH_COOKIE_NAME)
    first_access = client.cookies.get(saas_settings.COOKIE_NAME)
    assert first_refresh and first_access

    # Renewal: new cookies, the old refresh token becomes used.
    r = client.post("/api/auth/refresh")
    assert r.status_code == 200
    second_refresh = client.cookies.get(saas_settings.REFRESH_COOKIE_NAME)
    assert second_refresh != first_refresh
    assert client.get("/api/auth/me").status_code == 200

    # Immediate reuse (e.g. two tabs): tolerated, the session stays open.
    other_tab = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: first_refresh})
    assert other_tab.post("/api/auth/refresh").status_code == 409
    assert client.get("/api/auth/me").status_code == 200

    # Reuse past the grace window: copied token, the whole session is closed.
    with SessionLocal() as db:
        used = db.query(RefreshToken).filter(RefreshToken.used_at.isnot(None)).one()
        used.used_at = datetime.now(timezone.utc) - timedelta(seconds=60)
        db.commit()
    thief = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: first_refresh})
    assert thief.post("/api/auth/refresh").status_code == 401
    assert client.get("/api/auth/me").status_code == 401  # access token revoked
    assert client.post("/api/auth/refresh").status_code == 401  # the legitimate refresh too
    with SessionLocal() as db:
        assert db.query(RefreshToken).count() == 0

    # Logout: the session and its refresh token disappear.
    client = login_client(app, "manager", "TestManager-2026!")
    assert client.post("/api/auth/logout").status_code == 200
    stale = TestClient(app, cookies={saas_settings.REFRESH_COOKIE_NAME: client.cookies.get(saas_settings.REFRESH_COOKIE_NAME) or "x"})
    assert stale.post("/api/auth/refresh").status_code == 401

    # Password change: closes the sessions on the other devices, not the current one.
    laptop = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    phone = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    changed = laptop.post(
        "/api/auth/change-password",
        json={"old_password": "TestDoctor-2026!", "new_password": "NewPassword-Strong-2026!"},
    )
    assert changed.status_code == 200
    assert laptop.get("/api/auth/me").status_code == 200
    assert phone.get("/api/auth/me").status_code == 401
    assert phone.post("/api/auth/refresh").status_code == 401
    assert laptop.post("/api/auth/refresh").status_code == 200

def test_totp_required_for_staff_optional_for_patients(saas_env, monkeypatch):
    """TOTP: mandatory for doctor and manager, single-use code, two-step login."""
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

    # The doctor without a second factor gets in, but reaches only the enrolment.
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
    assert stored.startswith("v1:") and secret not in stored  # encrypted, not in plaintext

    assert doctor.post("/api/auth/totp/activate", json={"code": "000000"}).status_code == 422
    assert doctor.post("/api/auth/totp/activate", json={"code": code_at(secret)}).status_code == 200
    assert doctor.get("/api/doctor/patients").status_code == 200
    assert doctor.post("/api/auth/totp/setup").status_code == 409  # cannot be replaced from a session
    assert doctor.post(
        "/api/auth/totp/disable", json={"password": "TestDoctor-2026!", "code": code_at(secret, 1)}
    ).status_code == 403  # mandatory for the doctor

    # Two-step login: the password alone does not open the session.
    clock["now"] += 60
    fresh = TestClient(app)
    first = fresh.post("/api/auth/login", json={"username": "dr.bianchi", "password": "TestDoctor-2026!"})
    assert first.status_code == 200 and first.json()["mfa_required"] is True
    assert saas_settings.COOKIE_NAME not in fresh.cookies
    mfa_cookie = fresh.cookies.get(saas_settings.MFA_COOKIE_NAME)
    # The first-step cookie does not count as a session.
    assert TestClient(app, cookies={saas_settings.COOKIE_NAME: mfa_cookie}).get("/api/auth/me").status_code == 401
    assert fresh.post("/api/auth/login/totp", json={"code": "123456"}).status_code == 401
    code = code_at(secret)
    ok = fresh.post("/api/auth/login/totp", json={"code": code})
    assert ok.status_code == 200 and ok.json()["user"]["username"] == "dr.bianchi"
    assert fresh.get("/api/doctor/patients").status_code == 200

    # The same code is not valid a second time (replay).
    again = TestClient(app)
    assert again.post("/api/auth/login", json={"username": "dr.bianchi", "password": "TestDoctor-2026!"}).json()["mfa_required"]
    assert again.post("/api/auth/login/totp", json={"code": code}).status_code == 401
    # Without the first step the code is not enough.
    assert TestClient(app).post("/api/auth/login/totp", json={"code": code_at(secret, 1)}).status_code == 401

    # Patient: optional, can be enabled and disabled with password and code.
    patient = login_client(app, "patient_591", "TestPatient-2026!")
    patient.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "PazienteNuova-2026!"},
    )
    assert patient.get("/api/auth/me").json()["mfa_setup_required"] is False
    p_secret = pyotp.parse_uri(patient.post("/api/auth/totp/setup").json()["otpauth_uri"]).secret
    assert patient.post("/api/auth/totp/activate", json={"code": code_at(p_secret)}).status_code == 200
    assert patient.post(
        "/api/auth/totp/disable", json={"password": "wrong", "code": code_at(p_secret, 1)}
    ).status_code == 401
    assert patient.post(
        "/api/auth/totp/disable", json={"password": "PazienteNuova-2026!", "code": code_at(p_secret, 1)}
    ).status_code == 200
    assert patient.get("/api/auth/me").json()["totp_enabled"] is False
