"""Shared test configuration: the ML service runs in the test environment.

Outside tests the Ed25519 model signature is mandatory (app/main.py,
signature_required); the tests that check it set the key explicitly.
ML_ENV must be set before app.config is imported.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ML_ENV", "test")

# The Model Repository runs only in Linux containers and locks its files with fcntl, which Windows
# does not have: the tests use a single process, so there the lock can do nothing.
if sys.platform == "win32":
    sys.modules.setdefault("fcntl", SimpleNamespace(LOCK_EX=2, LOCK_UN=8, flock=lambda *_: None))

from app.main import app as ml_app
from common.keygen import generate_ed25519_pair
from saas_app import db as saas_db
from saas_app import repositories as saas_repo
from saas_app.auth import issue_for_active_device, reset_rate_limiters
from saas_app.config import saas_settings
from saas_app.main import app as saas_app
from saas_app.seed import seed_database
from saas_app.services import doctor_service


@pytest.fixture()
def saas_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_saas.db"
    test_engine = saas_db.build_engine(f"sqlite:///{db_file}")
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

    monkeypatch.setattr(saas_db, "engine", test_engine)
    monkeypatch.setattr(saas_db, "SessionLocal", test_session_local)

    from saas_app import main as saas_main

    monkeypatch.setattr(saas_main, "SessionLocal", test_session_local)
    from saas_app.routers import ingestion as ingestion_router

    monkeypatch.setattr(ingestion_router, "SessionLocal", test_session_local)
    priv_pem, pub_pem = generate_ed25519_pair()
    monkeypatch.setattr(saas_settings, "SAAS_ENV", "test")
    monkeypatch.setattr(saas_settings, "COOKIE_SECURE", False)
    monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setattr(saas_settings, "JWT_PUBLIC_KEY_PEM", pub_pem)
    monkeypatch.setattr(saas_settings, "IAM_PROVISION_TOKEN", "p" * 40)
    monkeypatch.setattr(saas_settings, "TOTP_ENCRYPTION_KEY", "ab" * 32)
    monkeypatch.setattr(saas_settings, "TOTP_REQUIRED_ROLES", frozenset())
    monkeypatch.setattr(saas_settings, "DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    saas_settings.validate_security_secrets()
    reset_rate_limiters()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    alembic_cfg = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    alembic_command.upgrade(alembic_cfg, "head")
    with test_session_local() as session:
        patient_codes = seed_database(
            session,
            staff_must_change_password=False,
            force_minimal=True,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
        )
        # Device tokens issued by the IAM for the seeded devices, keyed as "patient_<code>".
        device_tokens = {}
        for code in patient_codes:
            patient = saas_repo.get_patient_ref_by_code(session, code)
            device_tokens[f"patient_{code}"] = issue_for_active_device(session, patient)[1]
        session.commit()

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
        monkeypatch.setattr(doctor_service, "SessionLocal", test_session_local)

        yield saas_app, test_session_local, monkeypatch, device_tokens
