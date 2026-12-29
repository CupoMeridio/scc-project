"""
FILE: tests/test_zone_architecture.py
PURPOSE: Tests of the isolated zones (V1 EdDSA/Redis revocation/2-step provisioning),
       fail-closed Model Repository and Training Zone (with importorskip torch for V5).
"""

import base64
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import main as ml_main
from app.config import settings as ml_settings
from common.keygen import generate_ed25519_pair
from saas_app import auth as saas_auth
from saas_app import db as saas_db
from saas_app import iam_client, model_repo
from saas_app.auth import read_device_token, reset_rate_limiters
from saas_app.auth import revocation as auth_revocation
from saas_app.config import SaasSettings, saas_settings
from saas_app.main import create_app
from saas_app.model_repo import config as model_repo_config
from saas_app.models import User
from saas_app.seed import seed_database


class _FakeRevocationRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get(self, key: str):
        return self.store.get(key)

    def mget(self, keys):
        return [self.store.get(k) for k in keys]

    def setex(self, key: str, _ttl: int, value: str) -> None:
        self.store[key] = value

    def set(self, key: str, value: str) -> None:
        self.store[key] = value

    def exists(self, key: str) -> int:
        return int(key in self.store)

    def info(self, _section: str) -> dict:
        return {"run_id": "fake"}

    def pipeline(self, transaction: bool = True):
        return self

    def execute(self) -> list:
        return []

    def ping(self) -> bool:
        return True

    def close(self) -> None:
        pass


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "zone_test.db"
    test_engine = saas_db.build_engine(f"sqlite:///{db_file}")
    TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

    monkeypatch.setattr(saas_db, "engine", test_engine)
    monkeypatch.setattr(saas_db, "SessionLocal", TestSessionLocal)

    from saas_app import main as saas_main
    from saas_app.services import doctor_service

    monkeypatch.setattr(saas_main, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(doctor_service, "SessionLocal", TestSessionLocal)

    priv_pem, pub_pem = generate_ed25519_pair()
    monkeypatch.setattr(saas_settings, "SAAS_ENV", "test")
    monkeypatch.setattr(saas_settings, "COOKIE_SECURE", False)
    monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setattr(saas_settings, "JWT_PUBLIC_KEY_PEM", pub_pem)
    monkeypatch.setattr(saas_settings, "IAM_PROVISION_TOKEN", "p" * 40)
    monkeypatch.setattr(saas_settings, "TOTP_ENCRYPTION_KEY", "ab" * 32)
    monkeypatch.setattr(saas_settings, "TOTP_REQUIRED_ROLES", frozenset())
    monkeypatch.setattr(saas_settings, "DATABASE_URL", f"sqlite:///{db_file}")
    saas_settings.validate_security_secrets(require_jwt=True)
    reset_rate_limiters()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    alembic_cfg = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    alembic_command.upgrade(alembic_cfg, "head")

    with TestSessionLocal() as session:
        seed_database(
            session,
            staff_must_change_password=False,
            force_minimal=True,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
        )
    return TestSessionLocal


def test_service_mode_router_isolation(isolated_db):
    """Each SaaS Deployment exposes ONLY the routers of its own zone (V1)."""
    iam_app = create_app("iam")
    with TestClient(iam_app) as tc:
        assert tc.get("/api/auth/me").status_code == 401
        assert tc.post("/api/auth/internal/verify", json={}).status_code == 404
        assert tc.post("/api/auth/internal/users/lookup", json={}).status_code == 404
        assert tc.delete("/api/auth/internal/patients/1").status_code == 404
        assert tc.get("/api/patient/summary").status_code == 404
        assert tc.get("/api/doctor/patients").status_code == 404
        assert tc.get("/api/manager/dashboard").status_code == 404
        assert tc.post("/api/cgm/ingest", json={}).status_code == 404

    # Patient service and doctor service: each one exposes only its own routes.
    with TestClient(create_app("patient")) as tc:
        assert tc.post("/api/auth/login", json={}).status_code == 404
        assert tc.get("/api/patient/summary").status_code == 401
        assert tc.get("/api/doctor/patients").status_code == 404
        assert tc.get("/api/manager/dashboard").status_code == 404
        assert tc.post("/api/cgm/ingest", json={}).status_code == 404
    with TestClient(create_app("doctor")) as tc:
        assert tc.post("/api/auth/login", json={}).status_code == 404
        assert tc.get("/api/patient/summary").status_code == 404
        assert tc.get("/api/doctor/patients").status_code == 401
        assert tc.post("/api/patient/meals", json={"carbs_g": 10}).status_code == 404
        assert tc.get("/api/manager/dashboard").status_code == 404

    manager_app = create_app("manager")
    with TestClient(manager_app) as tc:
        assert tc.post("/api/auth/login", json={}).status_code == 404
        assert tc.get("/api/patient/summary").status_code == 404
        assert tc.get("/api/manager/dashboard").status_code == 401
        assert tc.post("/api/cgm/ingest", json={}).status_code == 404

    ingest_app = create_app("ingest")
    with TestClient(ingest_app) as tc:
        assert tc.post("/api/auth/login", json={}).status_code == 404
        assert tc.get("/api/patient/summary").status_code == 404
        assert tc.get("/api/manager/dashboard").status_code == 404
        assert tc.post("/api/cgm/ingest", json={}).status_code in (401, 422)

    # The ingestion endpoint verifies the device tokens: it needs the public key, never the private one.
    priv_pem, pub_pem = generate_ed25519_pair()
    cfg = SaasSettings()
    cfg.SAAS_ENV = "production"
    cfg.SERVICE_MODE = "ingest"
    cfg.JWT_PRIVATE_KEY_PEM = ""
    cfg.JWT_PUBLIC_KEY_PEM = ""
    with pytest.raises(RuntimeError, match="JWT_PUBLIC_KEY_PEM"):
        cfg.validate_security_secrets(require_jwt=True)
    cfg.JWT_PUBLIC_KEY_PEM = pub_pem
    cfg.validate_security_secrets(require_jwt=True)

    # Manager, patient and doctor in production must not require the JWT private key nor the IAM to verify.
    mgr_cfg = SaasSettings()
    mgr_cfg.SAAS_ENV = "production"
    mgr_cfg.SERVICE_MODE = "manager"
    mgr_cfg.JWT_PRIVATE_KEY_PEM = ""
    mgr_cfg.JWT_PUBLIC_KEY_PEM = pub_pem
    mgr_cfg.IAM_PROVISION_TOKEN = ""
    mgr_cfg.validate_security_secrets(require_jwt=True)

    # The IAM in production requires the private key and the provisioning token.
    iam_cfg = SaasSettings()
    iam_cfg.SAAS_ENV = "production"
    iam_cfg.SERVICE_MODE = "iam"
    iam_cfg.JWT_PRIVATE_KEY_PEM = priv_pem
    iam_cfg.JWT_PUBLIC_KEY_PEM = pub_pem
    iam_cfg.IAM_PROVISION_TOKEN = "x" * 32
    # ...and the AES-256 key of the TOTP secrets.
    iam_cfg.TOTP_ENCRYPTION_KEY = ""
    with pytest.raises(RuntimeError, match="TOTP_ENCRYPTION_KEY"):
        iam_cfg.validate_security_secrets(require_jwt=True)
    iam_cfg.TOTP_ENCRYPTION_KEY = "ab" * 32
    iam_cfg.validate_security_secrets(require_jwt=True)


def test_eddsa_local_verification_revocation_and_2step_provisioning(
    isolated_db, monkeypatch: pytest.MonkeyPatch
):
    """V1: local EdDSA verification without the IAM, revocation through read-only Redis and 2-step pending/active provisioning."""
    fake_redis = _FakeRevocationRedis()
    monkeypatch.setattr(auth_revocation, "_get_revocation_redis", lambda readonly=True: fake_redis)

    iam_app = create_app("iam")
    patient_app = create_app("patient")
    doctor_app = create_app("doctor")
    manager_app = create_app("manager")

    with TestClient(iam_app) as iam_tc:
        # 1. Provisioning endpoint protected by X-Provision-Token (401) and proxy header block (403).
        assert (
            iam_tc.post(
                "/api/auth/internal/patients/provision",
                json={"username": "p_unauth", "idempotency_key": "idem_12345"},
            ).status_code
            == 401
        )
        assert (
            iam_tc.post(
                "/api/auth/internal/patients/provision",
                json={"username": "p_unauth", "idempotency_key": "idem_12345"},
                headers={"X-Provision-Token": "p" * 40, "X-Forwarded-Proto": "https"},
            ).status_code
            == 403
        )

        # Doctor login + manager login + patient login with must_change_password=True
        doc_login = iam_tc.post(
            "/api/auth/login",
            json={"username": "dr.rossi", "password": "TestDoctor-2026!"},
        )
        assert doc_login.status_code == 200
        doc_cookie = doc_login.cookies.get(saas_settings.COOKIE_NAME)

        mgr_login = iam_tc.post(
            "/api/auth/login",
            json={"username": "manager", "password": "TestManager-2026!"},
        )
        assert mgr_login.status_code == 200
        mgr_cookie = mgr_login.cookies.get(saas_settings.COOKIE_NAME)

        pat_login = iam_tc.post(
            "/api/auth/login",
            json={"username": "patient_591", "password": "TestPatient-2026!"},
        )
        assert pat_login.status_code == 200
        pat_cookie = pat_login.cookies.get(saas_settings.COOKIE_NAME)
        assert doc_cookie and mgr_cookie and pat_cookie

        # 2. "IAM down" simulation: the private key is removed and the IAM URL is blocked.
        # The patient, doctor and manager services must keep serving valid EdDSA tokens and enforce mcp=True!
        saved_priv_pem = saas_settings.JWT_PRIVATE_KEY_PEM
        monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", "")
        monkeypatch.setattr(saas_settings, "IAM_INTERNAL_URL", "http://unreachable-iam")

        with TestClient(patient_app) as pat_tc, TestClient(doctor_app) as clin_tc, TestClient(manager_app) as mgr_tc:
            monkeypatch.setattr(saas_settings, "SERVICE_MODE", "patient")
            # A patient with mcp=True is blocked locally with 403 without calling the IAM
            pat_tc.cookies.set(saas_settings.COOKIE_NAME, pat_cookie)
            blocked_pat = pat_tc.get("/api/patient/summary")
            assert blocked_pat.status_code == 403
            assert blocked_pat.json()["detail"]["code"] == "PASSWORD_CHANGE_REQUIRED"

            # The doctor reaches /api/doctor/patients even with the IAM unreachable
            monkeypatch.setattr(saas_settings, "SERVICE_MODE", "doctor")
            clin_tc.cookies.set(saas_settings.COOKIE_NAME, doc_cookie)
            patients_res = clin_tc.get("/api/doctor/patients")
            assert patients_res.status_code == 200
            assert len(patients_res.json()) >= 1
            assert patients_res.json()[0]["full_name"]

            # The manager reaches the aggregate views (same single path as production, V5)
            monkeypatch.setattr(saas_settings, "SERVICE_MODE", "manager")
            mgr_tc.cookies.set(saas_settings.COOKIE_NAME, mgr_cookie)
            from saas_app.services import manager_service
            monkeypatch.setattr(manager_service, "collect_ml_pod_metrics", lambda: [])
            dash_res = mgr_tc.get("/api/manager/dashboard")
            assert dash_res.status_code == 200
            assert dash_res.json()["total_patients"] >= 1

        # 3. Only the doctor service is connected to the IAM to test 2-step pending -> active provisioning
        class _IamTestClientProxy:
            def post(self, path, json=None, headers=None):
                # The IAM runs in this process: it signs the device token with its own key,
                # which the doctor service does not hold.
                rel = path.replace("http://diabetes-iam-service", "")
                monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", saved_priv_pem)
                try:
                    return iam_tc.post(rel, json=json, headers=headers)
                finally:
                    monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", "")

        monkeypatch.setattr(saas_settings, "IAM_INTERNAL_URL", "http://diabetes-iam-service")
        monkeypatch.setattr(saas_settings, "SERVICE_MODE", "doctor")
        monkeypatch.setattr(iam_client, "get_iam_client", lambda: _IamTestClientProxy())

        with TestClient(doctor_app) as clin_tc:
            clin_tc.cookies.set(saas_settings.COOKIE_NAME, doc_cookie)
            reg_res = clin_tc.post(
                "/api/doctor/patients",
                json={
                    "patient_code": "888",
                    "username": "patient_888",
                    "full_name": "Patient Eight",
                    "email": "p888@example.test",
                    "consent_confirmed": True,
                },
            )
            assert reg_res.status_code == 201
            temp_pw = reg_res.json()["temporary_password"]
            assert reg_res.json()["patient_code"] == "888"
            # The IAM associated the device and returned its first token, signed by the IAM key.
            assert read_device_token(reg_res.json()["device_token"])["pcd"] == "888"

            # Collision on patient_code -> the clinical profile fails, but the IAM account stays `pending` (cannot log in)
            dup_res = clin_tc.post(
                "/api/doctor/patients",
                json={
                    "patient_code": "888",
                    "username": "patient_888_dup",
                    "full_name": "Duplicate Patient",
                    "email": "p888_dup@example.test",
                    "consent_confirmed": True,
                },
            )
            assert dup_res.status_code == 409

        # The private key is restored on the IAM to test new patient login and logout/revocation
        monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", saved_priv_pem)
        assert iam_tc.post(
            "/api/auth/login",
            json={"username": "patient_888", "password": temp_pw},
        ).status_code == 200

        with isolated_db() as s:
            dup_u = s.execute(select(User).where(User.username == "patient_888_dup")).scalar_one()
            assert dup_u.status == "pending"

        # Logout publishes the JTI on Redis -> the doctor service sees the revoked token immediately
        iam_tc.cookies.clear()
        iam_tc.cookies.set(saas_settings.COOKIE_NAME, doc_cookie)
        assert iam_tc.post("/api/auth/logout").status_code == 200
        with TestClient(doctor_app) as clin_tc:
            monkeypatch.setattr(saas_settings, "SERVICE_MODE", "doctor")
            clin_tc.cookies.clear()
            clin_tc.cookies.set(saas_settings.COOKIE_NAME, doc_cookie)
            assert clin_tc.get("/api/doctor/patients").status_code == 401


BASELINE_DIR = Path(__file__).resolve().parent.parent / "model"
REPO_TOKEN = "r" * 40


def _publish_payload(metadata, onnx_bytes: bytes, include_baseline_data: bool = True) -> dict:
    """Body of PUT /models/publish: manifest (dict or bytes) and weights in base64; the optional external
    weights of the baseline are added if they exist (the export keeps them in model.onnx)."""
    meta_bytes = metadata if isinstance(metadata, bytes) else json.dumps(metadata).encode("utf-8")
    payload = {
        "metadata_b64": base64.b64encode(meta_bytes).decode("ascii"),
        "onnx_b64": base64.b64encode(onnx_bytes).decode("ascii"),
    }
    data_path = BASELINE_DIR / "model.onnx.data"
    if include_baseline_data and data_path.is_file():
        payload["data_b64"] = base64.b64encode(data_path.read_bytes()).decode("ascii")
    return payload


@pytest.fixture()
def model_repo_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Model Repository on a temporary folder with the repository baseline and new signing keys."""
    priv_pem, pub_pem = generate_ed25519_pair()
    storage_dir = tmp_path / "repo_storage"
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_DIR", storage_dir)
    monkeypatch.setattr(model_repo_config, "BASELINE_MODEL_DIR", BASELINE_DIR)
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_UPLOAD_TOKEN", REPO_TOKEN)
    monkeypatch.setattr(model_repo_config, "MODEL_SIGNING_PUBLIC_KEY_PEM", pub_pem)
    monkeypatch.setattr(model_repo_config, "SAAS_ENV", "test")
    return SimpleNamespace(priv_pem=priv_pem, pub_pem=pub_pem, storage_dir=storage_dir)


def test_model_repo_integrity_publish_and_ml_fail_closed(tmp_path, monkeypatch: pytest.MonkeyPatch, model_repo_env):
    """V4: the Model Repository verifies SHA-256 + Ed25519; ML is fail-closed if unsigned or tampered with."""
    from common.model_signing import sign_manifest_ed25519

    priv_pem, pub_pem = model_repo_env.priv_pem, model_repo_env.pub_pem
    repo_root = BASELINE_DIR

    with TestClient(model_repo.app) as repo_tc:
        ready = repo_tc.get("/ready")
        assert ready.status_code == 200
        manifest = repo_tc.get("/models/current/manifest").json()
        assert "model.onnx" in manifest["files"]
        assert "model_metadata.json" in manifest["files"]

        meta_bytes = (repo_root / "model_metadata.json").read_bytes()
        onnx_bytes = (repo_root / "model.onnx").read_bytes()
        bad_auth = repo_tc.put(
            "/models/publish",
            headers={"X-Repo-Token": "wrong"},
            json=_publish_payload(meta_bytes, onnx_bytes, include_baseline_data=False),
        )
        assert bad_auth.status_code == 401

        # Manifest NOT signed rejected when MODEL_SIGNING_PUBLIC_KEY_PEM is active -> 422
        unsigned_meta = json.loads(meta_bytes.decode("utf-8"))
        unsigned_meta["model_version"] = "2.0.0-unsigned"
        unsigned_res = repo_tc.put(
            "/models/publish", headers={"X-Repo-Token": REPO_TOKEN}, json=_publish_payload(unsigned_meta, onnx_bytes)
        )
        assert unsigned_res.status_code == 422

        # Tampered checksum rejected -> 422
        signed_meta = json.loads(meta_bytes.decode("utf-8"))
        signed_meta["model_version"] = "2.0.0-challenger"
        signed_meta["manifest_signature"] = sign_manifest_ed25519(signed_meta, priv_pem)
        tampered = repo_tc.put(
            "/models/publish", headers={"X-Repo-Token": REPO_TOKEN}, json=_publish_payload(signed_meta, b"corrupted-onnx")
        )
        assert tampered.status_code == 422

        # Valid, signed publication
        pub_ok = repo_tc.put(
            "/models/publish", headers={"X-Repo-Token": REPO_TOKEN}, json=_publish_payload(signed_meta, onnx_bytes)
        )
        assert pub_ok.status_code == 200
        # Published but not in service until the administrator promotes it.
        assert repo_tc.get("/ready").json()["model_version"] != "2.0.0-challenger"
        # Manifest without a gate outcome: fail-closed, it needs a forced promotion with a reason.
        with pytest.raises(model_repo.RepositoryError):
            model_repo.promote("2.0.0-challenger")
        assert model_repo.promote("2.0.0-challenger", force=True, reason="ML synchronisation test")[1] == "2.0.0-challenger"
        assert repo_tc.get("/ready").json()["model_version"] == "2.0.0-challenger"

        orig_model_path = ml_settings.MODEL_PATH
        orig_meta_path = ml_settings.METADATA_PATH
        cache_dir = tmp_path / "ml_cache"

        class _RespWrapper(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        def _failing_urlopen(_req, timeout=5.0, context=None):
            raise OSError("repository unreachable")

        monkeypatch.setattr(ml_settings, "MODEL_REPO_URL", "http://diabetes-model-repo")
        monkeypatch.setattr(ml_settings, "MODEL_CACHE_DIR", str(cache_dir))
        monkeypatch.setattr(ml_main.urllib.request, "urlopen", _failing_urlopen)
        assert ml_main.initialize_model_state() is False
        assert ml_main.onnx_session is None

        # With a wrong public key the Ed25519 verification fails and /ready answers 503
        _, wrong_pub = generate_ed25519_pair()

        def _repo_urlopen(req, timeout=5.0, context=None):
            url = req.full_url.replace("http://diabetes-model-repo", "")
            r = repo_tc.get(url)
            assert r.status_code == 200
            return _RespWrapper(r.content)

        monkeypatch.setattr(ml_main.urllib.request, "urlopen", _repo_urlopen)
        monkeypatch.setattr(ml_settings, "MODEL_SIGNING_PUBLIC_KEY_PEM", wrong_pub)
        assert ml_main.initialize_model_state() is False
        assert ml_main.onnx_session is None
        with TestClient(ml_main.app) as ml_tc:
            assert ml_tc.get("/ready").status_code == 503

        # With the right public key the pod downloads, verifies SHA-256 + Ed25519 and starts
        monkeypatch.setattr(ml_settings, "MODEL_SIGNING_PUBLIC_KEY_PEM", pub_pem)
        assert ml_main.initialize_model_state() is True
        assert ml_main.onnx_session is not None
        assert ml_main.model_metadata["model_version"] == "2.0.0-challenger"

        monkeypatch.setattr(ml_settings, "MODEL_SIGNING_PUBLIC_KEY_PEM", "")
        monkeypatch.setattr(ml_settings, "MODEL_REPO_URL", "")
        monkeypatch.setattr(ml_settings, "MODEL_PATH", orig_model_path)
        monkeypatch.setattr(ml_settings, "METADATA_PATH", orig_meta_path)
        assert ml_main.initialize_model_state() is True


def _signed_bundle(
    priv_pem: str, version: str, onnx_bytes: bytes, base_meta: dict, gate_passed: bool | None = True
) -> dict:
    """Signed publication bundle for a version with arbitrary weights (repository tests only)."""
    from common.model_signing import sign_manifest_ed25519

    meta = dict(base_meta)
    meta.pop("manifest_signature", None)
    meta.pop("promotion_gate", None)
    if gate_passed is not None:
        meta["promotion_gate"] = {"passed": gate_passed, "champion_version": "1.0.0", "results": {}}
    meta["model_version"] = version
    meta["model_sha256"] = hashlib.sha256(onnx_bytes).hexdigest()
    meta["artifacts_integrity"] = {"model.onnx": meta["model_sha256"]}
    meta["manifest_signature"] = sign_manifest_ed25519(meta, priv_pem)
    return _publish_payload(meta, onnx_bytes, include_baseline_data=False)


def test_model_repo_keeps_versions_and_restores_previous(monkeypatch: pytest.MonkeyPatch, capsys, model_repo_env):
    """Point 8: immutable versions, active pointer, verified rollback, limited retention."""
    from common.model_signing import sign_manifest_ed25519

    priv_pem, storage_dir = model_repo_env.priv_pem, model_repo_env.storage_dir
    repo_root = BASELINE_DIR
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_MAX_VERSIONS", 3)
    headers = {"X-Repo-Token": REPO_TOKEN}
    base_meta = json.loads((repo_root / "model_metadata.json").read_text(encoding="utf-8"))

    with TestClient(model_repo.app) as tc:
        assert tc.get("/models/versions").json()["active_version"] == "1.0.0"

        # The deploy re-signs the baseline: same weights, only the manifest changes; the active version stays.
        signed_base = dict(base_meta)
        signed_base["manifest_signature"] = sign_manifest_ed25519(signed_base, priv_pem)
        resign = tc.put("/models/publish", headers=headers,
                        json=_publish_payload(signed_base, (repo_root / "model.onnx").read_bytes()))
        assert resign.status_code == 200 and resign.json()["status"] == "resigned"

        # Publication of 1.0.1: it stays pending, the version in service does not change.
        pub = tc.put("/models/publish", headers=headers,
                     json=_signed_bundle(priv_pem, "1.0.1", b"weights-101", base_meta))
        assert pub.status_code == 200 and pub.json()["active_version"] == "1.0.0"
        assert tc.get("/models/current/manifest").json()["model_version"] == "1.0.0"
        listed = {v["model_version"]: v for v in tc.get("/models/versions").json()["versions"]}
        assert listed["1.0.1"]["pending"] and not listed["1.0.1"]["active"]

        # Administrator promotion (default: the most recent): 1.0.1 goes into service,
        # 1.0.0 stays stored and downloadable by version.
        assert model_repo.main(["promote"]) == 0
        assert "1.0.0 -> 1.0.1" in capsys.readouterr().out
        manifest = tc.get("/models/current/manifest").json()
        assert manifest["model_version"] == "1.0.1"
        assert manifest["latest_version"] == "1.0.1"
        assert tc.get("/models/current/model.onnx").content == b"weights-101"
        assert tc.get("/models/versions/1.0.0/model.onnx").content == (repo_root / "model.onnx").read_bytes()
        listed = {v["model_version"]: v for v in tc.get("/models/versions").json()["versions"]}
        assert set(listed) == {"1.0.0", "1.0.1"} and listed["1.0.1"]["active"] and listed["1.0.0"]["signed"]
        assert not listed["1.0.1"]["pending"]
        assert model_repo.main(["promote"]) == 1  # already in service

        # Published versions are immutable; names cannot leave the directory.
        conflict = tc.put("/models/publish", headers=headers,
                          json=_signed_bundle(priv_pem, "1.0.1", b"other-weights", base_meta))
        assert conflict.status_code == 409
        assert tc.put("/models/publish", headers=headers,
                      json=_signed_bundle(priv_pem, "../escape", b"x", base_meta)).status_code == 422
        assert tc.get("/models/versions/..%2F..%2Fetc/model.onnx").status_code == 404
        assert tc.get("/models/versions/9.9.9/model.onnx").status_code == 404

        # Rollback from the operator CLI: back to the previous version.
        assert model_repo.main(["rollback"]) == 0
        assert "1.0.1 -> 1.0.0" in capsys.readouterr().out
        manifest = tc.get("/models/current/manifest").json()
        assert manifest["model_version"] == "1.0.0"
        assert manifest["latest_version"] == "1.0.1"  # retraining will number from here (1.0.2)
        assert model_repo.main(["rollback", "--to", "1.0.0"]) == 1  # already active

        # A version tampered with on the PVC does not go back into service.
        (storage_dir / "versions" / "1.0.1" / "model.onnx").write_bytes(b"tampered")
        assert model_repo.main(["rollback", "--to", "1.0.1"]) == 1
        assert "cannot be activated" in capsys.readouterr().err
        assert model_repo.main(["promote", "--to", "1.0.1"]) == 1
        assert model_repo.active_version() == "1.0.0"

        # Gate not passed: published and pending, but it can be promoted only with --force and a reason.
        assert tc.put("/models/publish", headers=headers,
                      json=_signed_bundle(priv_pem, "1.0.2", b"w-102", base_meta, gate_passed=False)).status_code == 200
        listed = {v["model_version"]: v for v in tc.get("/models/versions").json()["versions"]}
        assert listed["1.0.2"]["pending"] and listed["1.0.2"]["gate"] == "failed"
        assert model_repo.main(["promote"]) == 1
        assert "did not pass the Champion/Challenger gate" in capsys.readouterr().err
        assert model_repo.main(["promote", "--force"]) == 1  # reason mandatory
        assert model_repo.main(["promote", "--force", "--reason", "hypoglycemia detected 26% -> 44%"]) == 0
        assert model_repo.active_version() == "1.0.2"
        forced = [e for e in model_repo.read_history() if e.get("action") == "promote"][-1]
        assert forced["forced"] is True and forced["gate"] == "failed" and "44%" in forced["reason"]
        assert model_repo.main(["show", "1.0.2"]) == 0
        assert '"passed": false' in capsys.readouterr().out
        assert model_repo.main(["rollback"]) == 0

        # The gate outcome is signed: changing it on the PVC invalidates the version.
        meta_102 = storage_dir / "versions" / "1.0.2" / "model_metadata.json"
        tampered_meta = json.loads(meta_102.read_text(encoding="utf-8"))
        tampered_meta["promotion_gate"]["passed"] = True
        meta_102.write_text(json.dumps(tampered_meta), encoding="utf-8")
        assert model_repo.main(["promote", "--to", "1.0.2"]) == 1
        assert "cannot be activated" in capsys.readouterr().err

        # Retention: at most 3 versions; active, previous, baseline and the most recent one
        # (awaiting promotion) are not removed.
        for v in ("1.0.3", "1.0.4", "1.0.5"):
            assert tc.put("/models/publish", headers=headers,
                          json=_signed_bundle(priv_pem, v, f"w-{v}".encode(), base_meta)).status_code == 200
        assert model_repo.active_version() == "1.0.0"
        assert model_repo.stored_versions() == ["1.0.0", "1.0.2", "1.0.5"]
        actions = [e["action"] for e in model_repo.read_history()]
        assert actions[:5] == ["bootstrap", "resign", "publish", "promote", "rollback"]
        assert actions.count("prune") == 3


def test_backup_asymmetric_encryption_and_tamper_rejection(tmp_path):
    """V6: X25519+AES-256-GCM encrypted backup; private key not needed to encrypt; tampering fails."""
    from cryptography.exceptions import InvalidTag

    from saas_app.backup_crypto import generate_backup_keypair, open_file, seal_file

    priv_b64, pub_b64 = generate_backup_keypair()
    plain = tmp_path / "sample.dump"
    sealed = tmp_path / "sample.dump.enc"
    restored = tmp_path / "restored.dump"

    payload = b"PGDMP" + (b"clinical-row-data-1234567890" * 5000)
    plain.write_bytes(payload)
    seal_file(plain, sealed, pub_b64)
    open_file(sealed, restored, priv_b64)
    assert restored.read_bytes() == payload

    # Wrong private key rejected
    wrong_priv, _ = generate_backup_keypair()
    with pytest.raises(InvalidTag):
        open_file(sealed, tmp_path / "bad.dump", wrong_priv)

    # 1-byte tampering of the encrypted payload rejected
    corrupted = bytearray(sealed.read_bytes())
    corrupted[len(corrupted) // 2] ^= 0xFF
    bad_enc = tmp_path / "tampered.dump.enc"
    bad_enc.write_bytes(bytes(corrupted))
    with pytest.raises(InvalidTag):
        open_file(bad_enc, tmp_path / "bad2.dump", priv_b64)
    # The frames before the tampered one were authentic, but no partial dump is left behind.
    assert not (tmp_path / "bad2.dump").exists()
    assert not (tmp_path / "bad2.dump.part").exists()

    # Truncated backup (terminator missing): refused, and an existing dump is not overwritten.
    truncated = tmp_path / "truncated.dump.enc"
    truncated.write_bytes(sealed.read_bytes()[: len(sealed.read_bytes()) // 2])
    with pytest.raises(ValueError):
        open_file(truncated, restored, priv_b64)
    assert restored.read_bytes() == payload
    assert not (tmp_path / "restored.dump.part").exists()


def test_hypoglycemia_alert_stats_report_false_alerts_and_mcnemar():
    """Information for the administrator next to the gate: false alerts and paired McNemar test."""
    pytest.importorskip("torch")
    import numpy as np

    from model.retrain_pipeline import _mcnemar_exact_p, build_gate_record, hypoglycemia_alert_stats

    # 10 true hypoglycemia windows, 10 in range. The Champion detects 2 of them and raises no
    # false alert; the Challenger detects 8 and raises 3 false alerts.
    target = np.array([1] * 10 + [4] * 10)
    champ = np.array([3.0] * 2 + [5.0] * 8 + [6.5] * 10)
    chal = np.array([3.0] * 8 + [5.0] * 2 + [3.0] * 3 + [6.5] * 7)
    stats = hypoglycemia_alert_stats(champ, chal, target)
    assert stats["hypo_alerts_champion"] == 2 and stats["hypo_false_alerts_champion"] == 0
    assert stats["hypo_alerts_challenger"] == 11 and stats["hypo_false_alerts_challenger"] == 3
    assert stats["hypo_alert_precision_challenger"] == 8 / 11
    assert stats["hypo_detected_only_challenger"] == 6 and stats["hypo_detected_only_champion"] == 0
    # 6 discordant pairs all in favour of the Challenger: p = 2 / 2**6.
    assert stats["hypo_mcnemar_p"] == 2 / 64
    assert _mcnemar_exact_p(0, 0) == 1.0
    assert _mcnemar_exact_p(3, 3) == 1.0
    # In the signed manifest a very small p-value is not rounded to 0.
    record = build_gate_record(False, {"hypo_mcnemar_p": _mcnemar_exact_p(46, 1), "rmse_gain": 0.000123}, "1.0.0", 0.005, 0.01)
    assert 0 < record["results"]["hypo_mcnemar_p"] < 1e-11
    assert record["results"]["rmse_gain"] == 0.0001


def test_training_zone_splits_champion_eval_and_promotion_gate():
    """Training Zone: clean skip if torch is missing (V5); post-trained_until split, bootstrap CI and ONNX eval."""
    pytest.importorskip("torch")
    import numpy as np

    from model.retrain_pipeline import (
        SplitTensors,
        TrainingRow,
        bootstrap_promotion_decision,
        build_temporal_splits_from_series,
        evaluate_onnx_champion_with_preds,
        should_promote_challenger,
    )

    t_old = datetime(2019, 1, 1, 6, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)
    cutoff = datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = [
        TrainingRow(
            pseudo_patient_id="pseudo_a",
            recorded_at=t_old + timedelta(minutes=5 * i),
            glucose_mmol=6.0 + 0.3 * np.sin(i / 6.0),
            insulin_u=1.0,
            cho_rate=0.0,
        )
        for i in range(60)
    ] + [
        TrainingRow(
            pseudo_patient_id="pseudo_a",
            recorded_at=t_new + timedelta(minutes=5 * i),
            glucose_mmol=6.5 + 0.3 * np.sin(i / 6.0),
            insulin_u=1.2 if i % 12 == 0 else 0.0,
            cho_rate=4.0 if i % 24 == 0 else 0.0,
        )
        for i in range(200)
    ]
    train, val, test = build_temporal_splits_from_series(rows, trained_until=cutoff)
    assert len(train.y_delta) > 0
    assert len(val.y_delta) > 0
    assert len(test.y_delta) > 0
    assert train.seq.shape[1:] == (13, 2)
    assert train.exog.shape[1] == 14

    assert should_promote_challenger(1.100, 0.70, 1.090, 0.70) is True
    assert should_promote_challenger(1.100, 0.70, 1.098, 0.75) is False
    assert should_promote_challenger(1.100, 0.70, 1.050, 0.65) is False

    # Bootstrap CI: an identical or noisy Challenger is not promoted; a clearly better one is
    rng = np.random.default_rng(7)
    g_true = np.full(120, 6.5, dtype=np.float32)
    target_cls = np.full(120, 4, dtype=np.int64)
    # 40 true hypoglycemia windows (2.0 mmol/L, class 1), for the hypoglycemia check.
    g_true[:40] = 2.0
    target_cls[:40] = 1
    champ_pred = g_true + rng.normal(0.0, 1.1, size=120).astype(np.float32)
    worse_chal = g_true + rng.normal(0.0, 1.25, size=120).astype(np.float32)
    better_chal = g_true + rng.normal(0.0, 0.45, size=120).astype(np.float32)

    ok_bad, _ = bootstrap_promotion_decision(g_true, champ_pred, worse_chal, target_cls)
    ok_tie, _ = bootstrap_promotion_decision(g_true, champ_pred, champ_pred, target_cls)
    ok_good, ci_good = bootstrap_promotion_decision(g_true, champ_pred, better_chal, target_cls)
    assert ok_bad is False
    assert ok_tie is False
    assert ok_good is True
    assert ci_good["rmse_gain_ci_lo"] >= 0.005
    assert ci_good["hypo_windows"] == 40

    # Better on average but blind to hypoglycemia (it predicts all of them at 4.5): not published.
    hypo_blind = better_chal.copy()
    hypo_blind[:40] = 4.5
    ok_blind, ci_blind = bootstrap_promotion_decision(g_true, champ_pred, hypo_blind, target_cls)
    assert ok_blind is False
    assert ci_blind["hypo_sensitivity_challenger"] == 0.0
    # Without enough hypoglycemia windows in the test the check cannot be assessed: fail-closed.
    ok_few, _ = bootstrap_promotion_decision(g_true[40:], champ_pred[40:], better_chal[40:], target_cls[40:])
    assert ok_few is False

    model_dir = Path(__file__).resolve().parent.parent / "model"
    rmse, mae, acc, meta, _ = evaluate_onnx_champion_with_preds(model_dir, test)
    assert rmse >= 0.0
    assert mae >= 0.0
    assert 0.0 <= acc <= 1.0
    assert "scaler" in meta

    empty = SplitTensors(
        seq=np.empty((0, 13, 2), dtype=np.float32),
        exog=np.empty((0, 14), dtype=np.float32),
        y_delta=np.empty((0,), dtype=np.float32),
        g_now=np.empty((0,), dtype=np.float32),
        risk_classes=np.empty((0,), dtype=np.int64),
    )
    assert empty.seq.shape == (0, 13, 2)


def _load_ingress_resources():
    import yaml

    path = Path(__file__).resolve().parent.parent / "k8s" / "ingress.yaml"
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]
    policies = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in docs if d.get("kind") == "Policy"}
    virtualservers = [d for d in docs if d.get("kind") == "VirtualServer"]
    vsrs = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in docs if d.get("kind") == "VirtualServerRoute"}
    return docs, policies, virtualservers, vsrs


def _resolve_ingress_routes(policies, virtualservers, vsrs):
    vs = virtualservers[0]
    vs_ns = vs["metadata"]["namespace"]

    def resolved(owner_ns, refs):
        names = []
        for ref in refs or []:
            key = (ref.get("namespace", owner_ns), ref["name"])
            assert key in policies, f"Policy {key} referenced but not defined"
            names.append(key)
        return names

    routes = {}
    for route in vs["spec"]["routes"]:
        if "route" in route:
            ns, _, name = route["route"].partition("/")
            vsr = vsrs.get((ns, name))
            assert vsr is not None, f"VirtualServerRoute {route['route']} missing"
            assert vsr["spec"]["host"] == vs["spec"]["host"]
            upstreams = {u["name"]: u for u in vsr["spec"]["upstreams"]}
            for sub in vsr["spec"]["subroutes"]:
                assert sub["path"].startswith(route["path"]), f"{sub['path']} outside {route['path']}"
                assert upstreams[sub["action"]["pass"]]["tls"]["enable"] is True
                routes[sub["path"]] = resolved(ns, sub.get("policies"))
        else:
            routes[route["path"]] = resolved(vs_ns, route.get("policies"))
    return vs, routes


def test_ingress_routes_each_role_through_iam_verification():
    """Point 11: F5 gateway — each role service goes through the IAM check (externalAuth Policy);
    login, auth, health, ready, ingestion and frontend do not. /predict and /metrics are not exposed.
    VirtualServer and Policies in the dmz; the routes towards identity and app are delegated to
    VirtualServerRoutes in their namespaces."""
    docs, policies, virtualservers, vsrs = _load_ingress_resources()
    assert not [d for d in docs if d.get("kind") == "Ingress"], "no community Ingress must be present"
    assert len(virtualservers) == 1, "exactly one VirtualServer"
    vs = virtualservers[0]
    vs_ns = vs["metadata"]["namespace"]
    assert vs_ns == "dmz"
    assert {ns for ns, _ in policies} == {"dmz"}, "the gateway Policies live in the dmz"

    # No annotations or snippets
    for res in [vs, *policies.values(), *vsrs.values()]:
        ann = res["metadata"].get("annotations", {})
        assert not any("snippet" in k.lower() for k in ann), f"no snippet in {res['metadata']['name']}"

    # TLS redirect 308 + secret diabetes-tls-cert, ingressClassName nginx (F5 IngressClass)
    tls = vs["spec"].get("tls", {})
    assert tls.get("secret") == "diabetes-tls-cert"
    assert tls.get("redirect", {}).get("enable") is True
    assert tls.get("redirect", {}).get("code") == 308
    assert vs["spec"].get("ingressClassName") == "nginx"

    # Effective routes: those of the VirtualServer plus the subroutes of the delegated VirtualServerRoutes.
    vs, routes = _resolve_ingress_routes(policies, virtualservers, vsrs)

    for forbidden in ("/predict", "/metrics"):
        assert not any(p.lstrip("=").startswith(forbidden) for p in routes), f"{forbidden} must not be exposed"

    # Protected roles: patient/doctor/manager must have the externalAuth Policy towards the IAM (identity)
    for role in ("patient", "doctor", "manager"):
        route_path = f"/api/{role}"
        assert route_path in routes, f"route {route_path} missing"
        refs = routes[route_path]
        auth = ("dmz", f"{role}-auth")
        assert auth in refs, f"Policy {auth} not referenced in {route_path}"
        ext_auth = policies[auth]["spec"].get("externalAuth", {})
        assert ext_auth.get("authURI") == f"/api/auth/verify?role={role}"
        assert ext_auth.get("authServiceName") == "identity/diabetes-iam-service"
        assert ext_auth.get("authServicePorts") == [443]
        assert ext_auth.get("sslEnabled") is True
        assert ("dmz", "api-rate-limit") in refs, f"api-rate-limit not referenced in {route_path}"
        assert ("dmz", "api-conn-limit") in refs, f"api-conn-limit not referenced in {route_path}"

    # Routes without role check at the gateway: login, auth, health, ready, device
    # ingestion (key verified by the service) and frontend.
    no_auth_routes = ["/api/auth/login", "/api/health", "/api/ready", "/api/auth", "=/api/cgm/ingest", "/"]
    for route_path in no_auth_routes:
        assert route_path in routes, f"route {route_path} missing"
        for key in routes[route_path]:
            assert "externalAuth" not in policies[key]["spec"], f"externalAuth not expected on {route_path}"
    assert ("dmz", "login-rate-limit") in routes["/api/auth/login"]
    assert ("dmz", "login-conn-limit") in routes["/api/auth/login"]
    assert ("dmz", "api-rate-limit") in routes["=/api/cgm/ingest"]

    # rateLimit Policy check: API 10r/s burst 50, login 20r/m burst 20, frontend 20r/s burst 100
    policies = {name: d for (_, name), d in policies.items()}
    api_rl = policies.get("api-rate-limit", {}).get("spec", {}).get("rateLimit", {})
    assert api_rl.get("rate") == "10r/s"
    assert api_rl.get("burst") == 50
    assert api_rl.get("rejectCode") == 429

    login_rl = policies.get("login-rate-limit", {}).get("spec", {}).get("rateLimit", {})
    assert login_rl.get("rate") == "20r/m"
    assert login_rl.get("burst") == 20
    assert login_rl.get("rejectCode") == 429

    frontend_rl = policies.get("frontend-rate-limit", {}).get("spec", {}).get("rateLimit", {})
    assert frontend_rl.get("rate") == "20r/s"
    assert frontend_rl.get("burst") == 100
    assert frontend_rl.get("rejectCode") == 429

    # connectionLimit Policy check: API 20, login 5
    api_cl = policies.get("api-conn-limit", {}).get("spec", {}).get("connectionLimit", {})
    assert api_cl.get("connections") == 20
    assert api_cl.get("rejectCode") == 429

    login_cl = policies.get("login-conn-limit", {}).get("spec", {}).get("connectionLimit", {})
    assert login_cl.get("connections") == 5
    assert login_cl.get("rejectCode") == 429


def test_champion_rebuilt_from_onnx_matches_runtime():
    """Fine-tuning starts from the Champion rebuilt from its ONNX: outputs identical to ONNX Runtime."""
    pytest.importorskip("torch")
    pytest.importorskip("onnx")
    from pathlib import Path

    import numpy as np
    import onnxruntime as ort
    import torch

    from model.retrain_pipeline import load_champion_torch

    model_dir = Path(__file__).resolve().parent.parent / "model"
    model = load_champion_torch(model_dir)
    rng = np.random.default_rng(1)
    seq = rng.normal(size=(32, 13, 2)).astype(np.float32)
    exog = rng.normal(size=(32, 14)).astype(np.float32)
    ref = ort.InferenceSession(str(model_dir / "model.onnx"), providers=["CPUExecutionProvider"]).run(
        None, {"seq": seq, "exog": exog}
    )[0].reshape(-1)
    with torch.no_grad():
        got = model(torch.from_numpy(seq), torch.from_numpy(exog)).numpy()
    assert np.abs(ref - got).max() < 1e-4


def test_seed_replay_timestamps_are_continuous_except_sensor_gaps():
    """Seed: one reading every 5 min up to now; a gap in the CSV becomes a gap in time."""
    from saas_app.seed import replay_timestamps

    def row(g_prev, g_now, cho_now=0.0, cho_next=0.0):
        return {"G(t-1)": str(g_prev), "G(t)": str(g_now), "CHO(t)": str(cho_now), "CHO(t+1)": str(cho_next)}

    rows = [row(5.0, 5.1), row(5.1, 5.2), row(5.2, 5.3), row(9.0, 9.1), row(9.1, 9.2)]
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    ts = replay_timestamps(rows, now)
    steps = [(b - a).total_seconds() / 60 for a, b in zip(ts, ts[1:])]
    assert ts[-1] == now
    assert steps == [5, 5, 35, 5]


def test_model_signature_is_mandatory_outside_tests(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Fail-closed model signature: without a public key no service accepts the model."""
    import shutil

    from common.model_integrity import (
        ModelIntegrityError,
        public_pem_from_private,
        verify_model_dir,
    )
    from common.model_signing import sign_manifest_ed25519

    priv_pem, pub_pem = generate_ed25519_pair()
    assert public_pem_from_private(priv_pem) == pub_pem

    # Signed model folder, copied from the repository baseline.
    model_dir = tmp_path / "signed"
    model_dir.mkdir()
    shutil.copy2(Path(ml_settings.MODEL_PATH), model_dir / "model.onnx")
    meta = json.loads(Path(ml_settings.METADATA_PATH).read_text(encoding="utf-8"))
    meta.pop("manifest_signature", None)
    meta["manifest_signature"] = sign_manifest_ed25519(meta, priv_pem)
    (model_dir / "model_metadata.json").write_text(json.dumps(meta), encoding="utf-8")

    # Common verification: valid signature, missing key, wrong key, tampered manifest.
    assert verify_model_dir(model_dir, pub_pem)["model_version"] == meta["model_version"]
    with pytest.raises(ModelIntegrityError, match="not configured"):
        verify_model_dir(model_dir, "")
    with pytest.raises(ModelIntegrityError, match="signature invalid"):
        verify_model_dir(model_dir, generate_ed25519_pair()[1])
    tampered = dict(meta, trained_until="2030-01-01T00:00:00+00:00")
    (model_dir / "model_metadata.json").write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ModelIntegrityError, match="signature invalid"):
        verify_model_dir(model_dir, pub_pem)  # so the trainer rejects a tampered Champion

    # ML service in production without a key: the model is not loaded.
    monkeypatch.setattr(ml_settings, "ML_ENV", "production")
    monkeypatch.setattr(ml_settings, "MODEL_SIGNING_PUBLIC_KEY_PEM", "")
    assert ml_main.verify_artifacts_integrity(json.loads(Path(ml_settings.METADATA_PATH).read_text())) is False

    # Model Repository in production without a key: it does not start and activates no versions.
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_DIR", tmp_path / "repo")
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_UPLOAD_TOKEN", "r" * 40)
    monkeypatch.setattr(model_repo_config, "MODEL_SIGNING_PUBLIC_KEY_PEM", "")
    monkeypatch.delenv("MODEL_SIGNING_PUBLIC_KEY_PEM", raising=False)
    monkeypatch.setattr(model_repo_config, "SAAS_ENV", "production")
    with pytest.raises(RuntimeError, match="MODEL_SIGNING_PUBLIC_KEY_PEM"), TestClient(model_repo.app):
        pass
    (model_dir / "model_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ModelIntegrityError, match="not configured"):
        model_repo._verify_dir_integrity(model_dir, require_signature=True)


def test_revocation_redis_client_per_url(monkeypatch: pytest.MonkeyPatch):
    """Revocation reads (ACL revocation_ro) and writes do not share the client."""
    saas_auth.reset_revocation_redis()
    monkeypatch.setattr(saas_settings, "REDIS_URL", "redis://writer:pw@redis-a:6379/0")
    monkeypatch.setattr(saas_settings, "REDIS_REVOCATION_URL", "redis://revocation_ro:pw@redis-a:6379/0")
    monkeypatch.setattr(saas_settings, "REDIS_CA_CERT_PATH", "")
    try:
        reader = saas_auth._get_revocation_redis(readonly=True)
        writer = saas_auth._get_revocation_redis(readonly=False)
        assert reader is not writer
        assert reader.connection_pool.connection_kwargs["username"] == "revocation_ro"
        assert writer.connection_pool.connection_kwargs["username"] == "writer"
        assert saas_auth._get_revocation_redis(readonly=True) is reader
    finally:
        saas_auth.reset_revocation_redis()


def test_champion_quality_check_and_reports(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """In-service quality: alert above +20% RMSE or -5 accuracy points; report in the repository."""
    import datetime as dt

    from model.quality_check import (
        MIN_FORECASTS,
        ForecastOutcome,
        check_champion_quality,
    )

    now = dt.datetime(2026, 12, 14, tzinfo=dt.timezone.utc)
    meta = {"model_version": "1.0.2", "test_metrics": {"test_rmse_mmol_l": 1.0, "test_risk_class_accuracy": 0.80}}

    def forecasts(error: float, n: int = MIN_FORECASTS, version: str = "1.0.2"):
        # Glucose at 6 mmol/L: an error of 0.5 stays in the same band, one of 3 does not.
        return [ForecastOutcome(version, 6.0 + error, 6.0) for _ in range(n)]

    ok = check_champion_quality(forecasts(0.5), meta, now)
    assert ok["status"] == "ok" and ok["rmse_mmol_l"] == 0.5 and ok["band_accuracy"] == 1.0
    worse = check_champion_quality(forecasts(1.25), meta, now)  # +25% RMSE
    assert worse["status"] == "alert" and "RMSE" in worse["reasons"][0]
    bands = check_champion_quality(forecasts(0.0, n=28) + forecasts(3.0, n=12), meta, now)  # 70%
    assert bands["band_accuracy"] < 0.75 and any("band accuracy" in r for r in bands["reasons"])
    # Forecasts of another version or too few: the comparison is not meaningful.
    assert check_champion_quality(forecasts(3.0, version="1.0.1"), meta, now)["status"] == "insufficient_data"
    assert check_champion_quality(forecasts(3.0, n=MIN_FORECASTS - 1), meta, now)["status"] == "insufficient_data"

    monkeypatch.setattr(model_repo_config, "MODEL_REPO_DIR", tmp_path / "repo_storage")
    monkeypatch.setattr(model_repo_config, "BASELINE_MODEL_DIR", Path(__file__).resolve().parent.parent / "model")
    monkeypatch.setattr(model_repo_config, "MODEL_REPO_UPLOAD_TOKEN", "r" * 40)
    monkeypatch.setattr(model_repo_config, "SAAS_ENV", "test")
    with TestClient(model_repo.app) as tc:
        assert tc.get("/reports/latest").status_code == 404
        worse["retrain_outcome"] = "published_gate_failed"
        assert tc.put("/reports", json=worse).status_code == 401
        assert tc.put("/reports", json=worse, headers={"X-Repo-Token": "r" * 40}).status_code == 200
        latest = tc.get("/reports/latest").json()
        assert latest["status"] == "alert" and latest["champion_version"] == "1.0.2"
        assert latest["retrain_outcome"] == "published_gate_failed"


def test_identity_store_restart_refuses_sessions_until_revocations_reloaded(
    isolated_db, monkeypatch: pytest.MonkeyPatch
):
    """Identity store restarted empty: 503 until the IAM reloads the revocations; a revoked token stays revoked."""
    from saas_app import main as saas_main

    fake_redis = _FakeRevocationRedis()
    monkeypatch.setattr(auth_revocation, "_get_revocation_redis", lambda readonly=True: fake_redis)

    with TestClient(create_app("iam")) as iam_tc:
        assert fake_redis.exists(saas_auth.REVOCATIONS_LOADED_KEY)   # written at IAM startup
        cookies = []
        for _ in range(2):
            login = iam_tc.post("/api/auth/login", json={"username": "dr.rossi", "password": "TestDoctor-2026!"})
            assert login.status_code == 200
            cookies.append(login.cookies.get(saas_settings.COOKIE_NAME))
            iam_tc.cookies.clear()
        revoked_cookie, valid_cookie = cookies
        iam_tc.cookies.set(saas_settings.COOKIE_NAME, revoked_cookie)
        assert iam_tc.post("/api/auth/logout").status_code == 200

    with TestClient(create_app("doctor")) as clin_tc:
        monkeypatch.setattr(saas_settings, "SERVICE_MODE", "doctor")
        clin_tc.cookies.set(saas_settings.COOKIE_NAME, valid_cookie)
        assert clin_tc.get("/api/doctor/patients").status_code == 200

        fake_redis.store.clear()                                       # restart: empty identity store
        assert clin_tc.get("/api/doctor/patients").status_code == 503  # fail-closed

        saas_main._reload_revocations_if_needed()                      # IAM control round
        assert clin_tc.get("/api/doctor/patients").status_code == 200
        clin_tc.cookies.set(saas_settings.COOKIE_NAME, revoked_cookie)
        assert clin_tc.get("/api/doctor/patients").status_code == 401  # revocation reloaded from PostgreSQL


def test_postgres_connection_budget_fits_max_connections():
    """
    Sum of the possible PostgreSQL connections at the maximum number of replicas (HPA, plus the extra
    rolling-update pod) and with all jobs running together: it must stay at least 30 below
    max_connections, the reserve for the operator, the replica and the superuser. Without a budget,
    under load the IAM and the patient service would exhaust the connections ("too many clients").
    """
    import math

    import yaml

    from saas_app.config import SaasSettings

    k8s = Path(__file__).resolve().parent.parent / "k8s"
    docs = [d for f in sorted(k8s.glob("*.yaml")) for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d]
    hpa_max = {d["spec"]["scaleTargetRef"]["name"]: d["spec"]["maxReplicas"]
               for d in docs if d.get("kind") == "HorizontalPodAutoscaler"}
    pg = next(d for d in docs if d.get("apiVersion", "").startswith("postgresql.cnpg.io/")
              and d.get("kind") == "Cluster" and d["metadata"]["name"] == "diabetes-pg")
    max_connections = int(pg["spec"]["postgresql"]["parameters"]["max_connections"])

    def pod_spec(doc):
        if doc["kind"] == "CronJob":
            return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        return doc["spec"]["template"]["spec"]

    budget = {}
    for doc in docs:
        if doc.get("kind") not in ("Deployment", "Job", "CronJob"):
            continue
        for c in pod_spec(doc)["containers"]:
            env = {e["name"]: e.get("value") for e in c.get("env", [])}
            if "DATABASE_URL" not in env:
                continue
            per_process = int(env.get("DB_POOL_SIZE") or SaasSettings.DB_POOL_SIZE) + int(
                env.get("DB_MAX_OVERFLOW") or SaasSettings.DB_MAX_OVERFLOW)
            argv = [str(a) for a in (c.get("command") or []) + (c.get("args") or [])]
            processes = int(argv[argv.index("--workers") + 1]) if "--workers" in argv else 1
            pods = 1
            if doc["kind"] == "Deployment":
                name = doc["metadata"]["name"]
                replicas = hpa_max.get(name, doc["spec"].get("replicas", 1))
                surge = (doc["spec"].get("strategy", {}).get("rollingUpdate", {}) or {}).get("maxSurge", "25%")
                surge = math.ceil(replicas * int(surge[:-1]) / 100) if isinstance(surge, str) else int(surge)
                pods = replicas + surge
            budget[doc["metadata"]["name"]] = pods * processes * per_process

    total = sum(budget.values())
    assert {"diabetes-patient-api", "diabetes-iam-api", "diabetes-doctor-api"} <= budget.keys()
    assert total <= max_connections - 30, f"budget {total} > {max_connections - 30}: {budget}"


def test_identity_check_unavailable_answers_503_on_protected_routes():
    """NGINX turns a failed identity check (IAM 503, no IAM pod) into a 500: every route with an
    externalAuth Policy maps it to a 503 with a JSON body, so the client knows it can retry."""
    _, policies, _, vsrs = _load_ingress_resources()
    auth_policies = {key for key, p in policies.items() if "externalAuth" in p["spec"]}
    protected = 0
    for (ns, _), vsr in vsrs.items():
        for sub in vsr["spec"]["subroutes"]:
            refs = {(r.get("namespace", ns), r["name"]) for r in sub.get("policies", [])}
            if not refs & auth_policies:
                continue
            protected += 1
            pages = sub.get("errorPages", [])
            assert any(500 in p["codes"] and p["return"]["code"] == 503
                       and p["return"]["type"] == "application/json" for p in pages), sub["path"]
    assert protected == 3
