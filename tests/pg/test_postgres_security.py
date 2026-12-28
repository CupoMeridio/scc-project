"""
FILE: tests/pg/test_postgres_security.py
PURPOSE: Real integration tests on PostgreSQL 18 (V5): Alembic migration without CREATEROLE,
       permission matrix of the 6 DB roles, Manager aggregate views, pseudonymised Training view,
       append-only audit_logs trigger and single manager_service path.
"""

import os
import secrets
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from saas_app.seed import seed_database  # noqa: E402
from saas_app.services import manager_service  # noqa: E402

PG_ADMIN_URL = os.getenv("PG_ADMIN_URL", "")
pytestmark = pytest.mark.skipif(
    not PG_ADMIN_URL,
    reason="Requires a real PostgreSQL through PG_ADMIN_URL (run `make test-pg`).",
)

ROLES = (
    "saas_iam",
    "saas_patient",
    "saas_doctor",
    "saas_manager",
    "saas_ingest",
    "saas_worker",
    "saas_trainer",
    "saas_aggregator",
    "saas_retention",
)


def _with_db(admin_url: str, dbname: str) -> str:
    base, _sep, _old = admin_url.rpartition("/")
    return f"{base}/{dbname}"


def _with_role(admin_url: str, role: str, password: str, dbname: str) -> str:
    # admin_url has the form postgresql+psycopg://user:pass@host:port/db
    scheme, rest = admin_url.split("://", 1)
    _creds, host_part = rest.split("@", 1)
    host_only = host_part.rsplit("/", 1)[0]
    return f"{scheme}://{role}:{password}@{host_only}/{dbname}"


@pytest.fixture(scope="module")
def pg_security_env():
    dbname = f"scc_pg_test_{uuid.uuid4().hex[:8]}"
    migrator_pw = "Mig_" + secrets.token_hex(12)
    role_pws = {r: f"Pw_{r}_" + secrets.token_hex(12) for r in ROLES}

    admin_engine = create_engine(PG_ADMIN_URL, isolation_level="AUTOCOMMIT", future=True)
    with admin_engine.connect() as conn:
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname='saas_migrator'")).first():
            conn.execute(text(f"CREATE ROLE saas_migrator WITH LOGIN PASSWORD '{migrator_pw}'"))
        else:
            conn.execute(text(f"ALTER ROLE saas_migrator WITH LOGIN PASSWORD '{migrator_pw}' NOCREATEROLE"))
        for r, pw in role_pws.items():
            if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname=:r"), {"r": r}).first():
                conn.execute(text(f"CREATE ROLE {r} WITH LOGIN PASSWORD '{pw}'"))
            else:
                conn.execute(text(f"ALTER ROLE {r} WITH LOGIN PASSWORD '{pw}'"))
        conn.execute(text(f"CREATE DATABASE {dbname} OWNER saas_migrator"))

    migrator_url = _with_role(PG_ADMIN_URL, "saas_migrator", migrator_pw, dbname)
    alembic_cfg = AlembicConfig(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", migrator_url)

    old_salt = os.environ.get("TRAINING_PSEUDO_SALT")
    os.environ["TRAINING_PSEUDO_SALT"] = "pg-test-salt-" + secrets.token_hex(8)
    try:
        alembic_command.upgrade(alembic_cfg, "head")
        mig_engine = create_engine(migrator_url, future=True)
        MigSession = sessionmaker(bind=mig_engine, autocommit=False, autoflush=False)
        with MigSession() as db:
            seed_database(
                db,
                staff_must_change_password=False,
                force_minimal=True,
                patient_pw="TestPatient-2026!",
                doctor_pw="TestDoctor-2026!",
                manager_pw="TestManager-2026!",
            )
        yield dbname, migrator_url, role_pws
    finally:
        if old_salt is None:
            os.environ.pop("TRAINING_PSEUDO_SALT", None)
        else:
            os.environ["TRAINING_PSEUDO_SALT"] = old_salt
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": dbname},
            )
            conn.execute(text(f"DROP DATABASE IF EXISTS {dbname}"))
        admin_engine.dispose()


def _role_engine(role_url: str):
    return create_engine(role_url, future=True)


def _assert_denied(engine, sql: str) -> None:
    with engine.connect() as conn:
        with pytest.raises(ProgrammingError):
            conn.execute(text(sql))
        conn.rollback()


def test_pg_least_privilege_matrix(pg_security_env, monkeypatch: pytest.MonkeyPatch):
    dbname, migrator_url, role_pws = pg_security_env

    # 1. saas_manager: reads ONLY the 3 aggregate views + runs the real manager_service; everything else is forbidden.
    mgr_url = _with_role(PG_ADMIN_URL, "saas_manager", role_pws["saas_manager"], dbname)
    mgr_engine = _role_engine(mgr_url)
    MgrSession = sessionmaker(bind=mgr_engine, autocommit=False, autoflush=False)
    try:
        with MgrSession() as db:
            fake_req = SimpleNamespace(state=SimpleNamespace(request_id="pg-test-req"))
            fake_user = SimpleNamespace(id=1, role="manager", username="manager")
            monkeypatch.setattr(manager_service, "collect_ml_pod_metrics", lambda: [])
            dash = manager_service.get_dashboard(db, fake_user, fake_req)
            assert dash.total_patients >= 1
            assert dash.total_doctors >= 2
            # The seed refreshes the aggregate view: the counts are already there and the date is known.
            assert dash.aggregates_generated_at is not None
        for forbidden in (
            "SELECT count(*) FROM users",
            "SELECT count(*) FROM doctor_profiles",
            "SELECT count(*) FROM patients",
            "SELECT count(*) FROM cgm_readings",
            "SELECT count(*) FROM meals_predictions",
            "SELECT count(*) FROM interventions",
            "SELECT count(*) FROM devices",
            "SELECT actor_username, detail_json FROM audit_logs",
            "SELECT count(*) FROM v_training_cgm_series",
        ):
            _assert_denied(mgr_engine, forbidden)
    finally:
        mgr_engine.dispose()

    # 1b. MATERIALIZED aggregate view, refreshed only by the aggregation job (MAINTAIN
    #     privilege). A change to the operational data does not reach the manager until the view
    #     is refreshed.
    mig_engine0 = _role_engine(migrator_url)
    wrk_engine0 = _role_engine(_with_role(PG_ADMIN_URL, "saas_worker", role_pws["saas_worker"], dbname))
    agg_engine0 = _role_engine(_with_role(PG_ADMIN_URL, "saas_aggregator", role_pws["saas_aggregator"], dbname))
    mgr_engine0 = _role_engine(mgr_url)
    clin_engine0 = _role_engine(_with_role(PG_ADMIN_URL, "saas_doctor", role_pws["saas_doctor"], dbname))
    try:
        with mig_engine0.connect() as conn:
            kinds = dict(conn.execute(text(
                "SELECT relname, relkind FROM pg_class WHERE relname IN "
                "('v_manager_overview', 'v_manager_risk_distribution', 'v_manager_weekly_interventions')"
            )).all())
            assert kinds == {
                "v_manager_overview": "m",
                "v_manager_risk_distribution": "m",
                "v_manager_weekly_interventions": "m",
            }

        def manager_counts():
            with mgr_engine0.connect() as conn:
                return conn.execute(text(
                    "SELECT total_interventions, generated_at FROM v_manager_overview"
                )).one()

        before_count, before_at = manager_counts()
        with mig_engine0.begin() as conn:
            pid, did = conn.execute(text("SELECT id, doctor_id FROM patients LIMIT 1")).one()
            conn.execute(text(
                "INSERT INTO interventions (patient_id, doctor_id, created_at, intervention_type, cause, notes) "
                "VALUES (:p, :d, NOW(), 'reminder', 'model_error', 'pg test point 12')"
            ), {"p": pid, "d": did})
        assert manager_counts()[0] == before_count  # view not refreshed yet

        with agg_engine0.begin() as conn:
            for view in ("v_manager_overview", "v_manager_risk_distribution", "v_manager_weekly_interventions"):
                conn.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}"))
        after_count, after_at = manager_counts()
        assert after_count == before_count + 1
        assert after_at > before_at

        # Only the aggregation job refreshes it, without being able to read it or the tables.
        _assert_denied(agg_engine0, "SELECT * FROM v_manager_overview")
        _assert_denied(agg_engine0, "SELECT count(*) FROM meals_predictions")
        _assert_denied(mgr_engine0, "REFRESH MATERIALIZED VIEW v_manager_overview")
        _assert_denied(wrk_engine0, "REFRESH MATERIALIZED VIEW v_manager_overview")
        _assert_denied(clin_engine0, "REFRESH MATERIALIZED VIEW v_manager_overview")
        _assert_denied(wrk_engine0, "SELECT * FROM v_manager_overview")
    finally:
        for eng in (mig_engine0, wrk_engine0, agg_engine0, mgr_engine0, clin_engine0):
            eng.dispose()

    # 2a. saas_doctor: patients, diets, flags and interventions; ZERO users / revoked_tokens / devices
    #     and no meal inserts (forecasts originate only from the patient service).
    clin_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_doctor", role_pws["saas_doctor"], dbname))
    try:
        with clin_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM patients")).scalar_one() >= 1
            assert conn.execute(text("SELECT full_name FROM patients LIMIT 1")).scalar_one()
            assert conn.execute(text("SELECT count(*) FROM doctor_profiles")).scalar_one() >= 2
        for forbidden in (
            "SELECT count(*) FROM users",
            "SELECT count(*) FROM revoked_tokens",
            "SELECT count(*) FROM devices",
            "INSERT INTO meals_predictions (patient_id, carbs_g) SELECT id, 1 FROM patients WHERE false",
            "UPDATE meals_predictions SET carbs_g = 0 WHERE false",
            "UPDATE patients SET doctor_id = doctor_id WHERE false",
        ):
            _assert_denied(clin_engine, forbidden)
    finally:
        clin_engine.dispose()

    # 2b. saas_patient: profile without name and email, samples and meals; it can only insert meals.
    pat_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_patient", role_pws["saas_patient"], dbname))
    try:
        with pat_engine.connect() as conn:
            assert conn.execute(text("SELECT patient_code, diet_carb_limit_g FROM patients LIMIT 1")).first()
            assert conn.execute(text("SELECT full_name FROM doctor_profiles LIMIT 1")).scalar_one()
            assert conn.execute(text("SELECT count(*) FROM cgm_readings")).scalar_one() >= 0
        for forbidden in (
            "SELECT full_name FROM patients LIMIT 1",
            "SELECT email FROM patients LIMIT 1",
            "SELECT email FROM doctor_profiles LIMIT 1",
            "SELECT count(*) FROM users",
            "SELECT count(*) FROM interventions",
            "SELECT action FROM audit_logs LIMIT 1",
            "UPDATE patients SET diet_carb_limit_g = 1 WHERE false",
            "UPDATE meals_predictions SET flag_reviewed_at = now() WHERE false",
        ):
            _assert_denied(pat_engine, forbidden)
    finally:
        pat_engine.dispose()

    # 3. saas_iam: manages users/revoked_tokens and the devices, only patient_code from patients;
    #    zero clinical PII.
    iam_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_iam", role_pws["saas_iam"], dbname))
    try:
        with iam_engine.begin() as conn:
            assert conn.execute(text("SELECT count(*) FROM users")).scalar_one() >= 3
            assert conn.execute(text("SELECT patient_code FROM patients LIMIT 1")).scalar_one()
            # The real device operations of the IAM (auth/devices.py): associate, revoke, renew.
            pid = conn.execute(text("SELECT id FROM patients LIMIT 1")).scalar_one()
            dev_id = conn.execute(text(
                "INSERT INTO devices (patient_id, created_at) VALUES (:p, now()) RETURNING id"
            ), {"p": pid}).scalar_one()
            conn.execute(text("UPDATE devices SET revoked_at = now() WHERE id = :d"), {"d": dev_id})
            assert conn.execute(text(
                "SELECT id FROM devices WHERE id = :d AND patient_id = :p AND revoked_at IS NULL"
            ), {"d": dev_id, "p": pid}).first() is None
        for forbidden in (
            "SELECT full_name FROM patients LIMIT 1",
            "SELECT email FROM patients LIMIT 1",
            "SELECT count(*) FROM doctor_profiles",
            "SELECT count(*) FROM cgm_readings",
            "SELECT count(*) FROM meals_predictions",
            "DELETE FROM devices WHERE false",
            "UPDATE devices SET patient_id = patient_id WHERE false",
        ):
            _assert_denied(iam_engine, forbidden)
    finally:
        iam_engine.dispose()

    # 4. saas_ingest has no permission left (migration 010: the ingestion endpoint reaches no
    #    database); saas_worker reads only the association between device and patient.
    ing_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_ingest", role_pws["saas_ingest"], dbname))
    wrk_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_worker", role_pws["saas_worker"], dbname))
    try:
        for forbidden in (
            "SELECT count(*) FROM devices",
            "SELECT count(*) FROM patients",
            "SELECT count(*) FROM users",
            "SELECT count(*) FROM cgm_readings",
            "SELECT count(id) FROM audit_logs",
        ):
            _assert_denied(ing_engine, forbidden)

        with wrk_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM cgm_readings")).scalar_one() >= 1
            assert conn.execute(text("SELECT id, patient_code FROM patients LIMIT 1")).first() is not None
            conn.execute(text(
                "SELECT id, declared_at FROM meals_predictions "
                "WHERE actual_glucose_30m_mmol IS NULL AND outcome_code <> 'NO_RECENT_DATA' LIMIT 1"
            ))
        with wrk_engine.connect() as conn:
            # The real association check of the worker (repositories.device_associated).
            assert conn.execute(text(
                "SELECT d.id FROM devices d WHERE d.patient_id IS NOT NULL AND d.revoked_at IS NULL LIMIT 1"
            )).first() is not None
        _assert_denied(wrk_engine, "SELECT count(*) FROM users")
        _assert_denied(wrk_engine, "SELECT created_at FROM devices LIMIT 1")
        _assert_denied(wrk_engine, "UPDATE devices SET revoked_at = now() WHERE false")
        for column in ("full_name", "email", "diet_carb_limit_g", "target_max_mmol"):
            _assert_denied(wrk_engine, f"SELECT {column} FROM patients LIMIT 1")
        for column in ("carbs_g", "forecasted_glucose_mmol", "outcome_message"):
            _assert_denied(wrk_engine, f"SELECT {column} FROM meals_predictions LIMIT 1")
        _assert_denied(wrk_engine, "UPDATE meals_predictions SET carbs_g = 0 WHERE id = -1")
    finally:
        ing_engine.dispose()
        wrk_engine.dispose()

    # 5. saas_trainer: reads ONLY v_training_cgm_series with pseudo_patient_id SHA-256 (64 hex chars).
    trn_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_trainer", role_pws["saas_trainer"], dbname))
    try:
        with trn_engine.connect() as conn:
            pid = conn.execute(text("SELECT pseudo_patient_id FROM v_training_cgm_series LIMIT 1")).scalar_one()
            assert len(pid) == 64 and all(c in "0123456789abcdef" for c in pid)
        for forbidden in (
            "SELECT count(*) FROM users",
            "SELECT count(*) FROM patients",
            "SELECT count(*) FROM cgm_readings",
            "SELECT count(*) FROM doctor_profiles",
        ):
            _assert_denied(trn_engine, forbidden)
    finally:
        trn_engine.dispose()

    # 6. Append-only trigger on audit_logs + DROP TRIGGER blocked for the application roles
    mig_engine = _role_engine(migrator_url)
    clin_engine2 = _role_engine(_with_role(PG_ADMIN_URL, "saas_doctor", role_pws["saas_doctor"], dbname))
    try:
        for stmt in (
            "UPDATE audit_logs SET action='TAMPERED'",
            "DELETE FROM audit_logs",
            "TRUNCATE TABLE audit_logs",
        ):
            _assert_denied(mig_engine, stmt)
            _assert_denied(clin_engine2, stmt)
        _assert_denied(clin_engine2, "DROP TRIGGER audit_log_no_modification ON audit_logs")
    finally:
        mig_engine.dispose()
        clin_engine2.dispose()

    # 7. Retention job with its own role: deletes all the data of a patient who
    #    withdrew consent, without being able to read the clinical data, and records it in the audit log.
    from datetime import datetime, timezone

    from sqlalchemy.orm import Session

    from saas_app import retention

    mig_engine3 = _role_engine(migrator_url)
    ret_engine = _role_engine(_with_role(PG_ADMIN_URL, "saas_retention", role_pws["saas_retention"], dbname))
    try:
        with mig_engine3.begin() as conn:
            pid, uid = conn.execute(text("SELECT id, user_id FROM patients ORDER BY id LIMIT 1")).one()
            conn.execute(text("UPDATE patients SET consent_withdrawn_at = NOW() WHERE id = :p"), {"p": pid})
        with Session(ret_engine) as db:
            summary = retention.run(db, datetime.now(timezone.utc))
        assert summary["patients_erased"] == 1
        with mig_engine3.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM patients WHERE id = :p"), {"p": pid}).scalar_one() == 0
            assert conn.execute(text("SELECT count(*) FROM users WHERE id = :u"), {"u": uid}).scalar_one() == 0
            assert conn.execute(text("SELECT count(*) FROM cgm_readings WHERE patient_id = :p"), {"p": pid}).scalar_one() == 0
            assert conn.execute(text(
                "SELECT count(*) FROM audit_logs WHERE action = 'RETENTION_PATIENT_ERASED' AND target_patient_id = :p"
            ), {"p": pid}).scalar_one() == 1
        _assert_denied(ret_engine, "SELECT glucose_mmol FROM cgm_readings LIMIT 1")
        _assert_denied(ret_engine, "SELECT full_name FROM patients LIMIT 1")
    finally:
        mig_engine3.dispose()
        ret_engine.dispose()
