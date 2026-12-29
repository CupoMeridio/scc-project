"""CGM ingestion: transmissions, device tokens, queue with ack/retry/DLQ, worker and migrations."""


import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from common.keygen import generate_ed25519_pair
from saas_app import db as saas_db
from saas_app import repositories as saas_repo
from saas_app.auth import issue_for_active_device, read_device_token, revoke_devices
from saas_app.auth import tokens as tokens_module
from saas_app.config import saas_settings
from saas_app.main import app as saas_app
from saas_app.models import AuditLog, CgmReading, MealPrediction, Patient
from saas_app.seed import seed_database
from saas_app.services import doctor_service
from tests.saas_helpers import login_client


def _sample(value: float, recorded_at: datetime) -> dict:
    return {"glucose_mmol": value, "insulin_u": 1.0, "insulin_next_u": [1.0] * 6, "cho_rate": 0.0,
            "recorded_at": recorded_at.isoformat()}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _slot(minutes_ago: int) -> datetime:
    """A recent 5-minute slot, shifted by 17 s so that it never matches a seeded reading."""
    now = datetime.now(timezone.utc)
    last = now.replace(minute=(now.minute // 5) * 5, second=17, microsecond=0)
    return last - timedelta(minutes=minutes_ago)


def test_cgm_transmissions_are_idempotent(saas_env):
    """Each transmission carries the last hour: readings already stored are ignored, never overwritten."""
    app, SessionLocal, _, device_tokens = saas_env
    client = TestClient(app)
    first = [_sample(6.8, _slot(10)), _sample(6.9, _slot(5))]
    # Without a device token → 401
    assert client.post("/api/cgm/ingest", json={"samples": first}).status_code == 401

    headers = _bearer(device_tokens["patient_591"])

    def _count(value):
        with SessionLocal() as db:
            return db.query(CgmReading).filter(CgmReading.glucose_mmol == value).count()

    baseline_68, baseline_71 = _count(6.8), _count(7.1)
    r1 = client.post("/api/cgm/ingest", json={"samples": first}, headers=headers)
    assert r1.status_code == 201, r1.text
    assert r1.json() == {"status": "stored", "patient_code": "591", "samples": 2}

    # The next transmission repeats the window with a different value at an existing time,
    # plus a new reading: only the new one is stored and the old value stays.
    second = [_sample(7.1, _slot(10)), _sample(6.9, _slot(5)), _sample(7.0, _slot(0))]
    r2 = client.post("/api/cgm/ingest", json={"samples": second}, headers=headers)
    assert r2.status_code == 201
    assert r2.json()["samples"] == 1
    assert _count(7.1) == baseline_71
    assert _count(6.8) == baseline_68 + 1

    # At most the readings of one hour (13) per transmission.
    too_many = [_sample(6.0, _slot(5 * k)) for k in range(14)]
    assert client.post("/api/cgm/ingest", json={"samples": too_many}, headers=headers).status_code == 422


def test_device_token_is_signed_typed_and_not_a_session(saas_env):
    """The device token names device and patient; forged, expired or session tokens are refused."""
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    app, _, _, device_tokens = saas_env
    client = TestClient(app)
    token = device_tokens["patient_591"]
    claims = read_device_token(token)
    assert claims is not None and claims["typ"] == "device" and claims["pcd"] == "591"
    assert claims["exp"] - claims["iat"] == saas_settings.DEVICE_TOKEN_HOURS * 3600

    body = {"samples": [_sample(6.5, _slot(0))]}
    # Same claims signed by another key.
    other_key = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    forged = jwt.encode({**claims}, other_key, algorithm="EdDSA")
    assert client.post("/api/cgm/ingest", json=body, headers=_bearer(forged)).status_code == 401
    # Expired token.
    expired, _ = tokens_module._sign_token({k: v for k, v in claims.items() if k not in ("iat", "exp")},
                                           timedelta(seconds=-1))
    assert client.post("/api/cgm/ingest", json=body, headers=_bearer(expired)).status_code == 401
    # A user session cookie is not a device token, and a device token is not a session.
    patient = login_client(app, "patient_591", "TestPatient-2026!")
    session_token = patient.cookies[saas_settings.COOKIE_NAME]
    assert client.post("/api/cgm/ingest", json=body, headers=_bearer(session_token)).status_code == 401
    anon = TestClient(app)
    anon.cookies.set(saas_settings.COOKIE_NAME, token)
    assert anon.get("/api/patient/summary").status_code == 401


def test_device_token_renewal_and_revocation(saas_env):
    """A device renews its token while associated; once revoked it cannot renew and its samples are discarded."""
    app, SessionLocal, _, device_tokens = saas_env
    client = TestClient(app)
    token = device_tokens["patient_591"]

    renewed = client.post("/api/auth/device/renew", headers=_bearer(token))
    assert renewed.status_code == 200, renewed.text
    new_token = renewed.json()["device_token"]
    assert read_device_token(new_token)["sub"] == read_device_token(token)["sub"]
    assert client.post("/api/auth/device/renew").status_code == 401

    with SessionLocal() as db:
        patient = saas_repo.get_patient_ref_by_code(db, "591")
        assert revoke_devices(db, patient.id) == 1
        db.commit()

    # The ingestion endpoint still accepts the signature until the expiry, but nothing is stored.
    res = client.post("/api/cgm/ingest", json={"samples": [_sample(12.3, _slot(0))]}, headers=_bearer(new_token))
    assert res.status_code == 201
    assert res.json()["status"] == "discarded"
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.glucose_mmol == 12.3).count() == 0
    assert client.post("/api/auth/device/renew", headers=_bearer(new_token)).status_code == 401


def test_doctor_registers_replaces_and_revokes_the_device(saas_env):
    """The registration returns the first device token; the doctor can replace or revoke the device."""
    app, SessionLocal, _, _ = saas_env
    doctor = login_client(app, "dr.rossi", "TestDoctor-2026!")
    res = doctor.post("/api/doctor/patients", json={
        "full_name": "Device Test", "username": "patient_778", "email": "device778@diabetes-saas.local",
        "patient_code": "778", "consent_confirmed": True, "diet_carb_limit_g": 60,
    })
    assert res.status_code == 201, res.text
    body = res.json()
    first_token = body["device_token"]
    assert read_device_token(first_token)["pcd"] == "778"

    client = TestClient(app)
    sent = client.post("/api/cgm/ingest", json={"samples": [_sample(5.5, _slot(0))]}, headers=_bearer(first_token))
    assert sent.json() == {"status": "stored", "patient_code": "778", "samples": 1}

    replaced = doctor.post(f"/api/doctor/patients/{body['patient_id']}/device")
    assert replaced.status_code == 200, replaced.text
    second_token = replaced.json()["device_token"]
    assert read_device_token(second_token)["sub"] != read_device_token(first_token)["sub"]
    # The lost device is discarded, the new one is stored.
    lost = client.post("/api/cgm/ingest", json={"samples": [_sample(5.6, _slot(5))]}, headers=_bearer(first_token))
    assert lost.json()["status"] == "discarded"
    new = client.post("/api/cgm/ingest", json={"samples": [_sample(5.7, _slot(5))]}, headers=_bearer(second_token))
    assert new.json()["status"] == "stored"

    assert doctor.post(f"/api/doctor/patients/{body['patient_id']}/device/revoke").json()["revoked"] == 1
    gone = client.post("/api/cgm/ingest", json={"samples": [_sample(5.8, _slot(10))]}, headers=_bearer(second_token))
    assert gone.json()["status"] == "discarded"

    # Another doctor cannot touch the device of a patient not assigned to them.
    other = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    assert other.post(f"/api/doctor/patients/{body['patient_id']}/device").status_code == 404
    with SessionLocal() as db:
        actions = {row.action for row in db.query(AuditLog).all()}
    assert {"DOCTOR_REPLACE_DEVICE", "DOCTOR_REVOKE_DEVICE"} <= actions


def test_cgm_upsert_is_atomic_under_concurrency(saas_env):
    """Two concurrent workers with the same key must not create duplicates or 500s."""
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
        except Exception as exc:  # pragma: no cover - diagnostic only
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(v,)) for v in (6.1, 9.4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, f"errors during the concurrent upsert: {errors}"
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
    priv_pem, pub_pem = generate_ed25519_pair()
    monkeypatch.setattr(saas_settings, "JWT_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setattr(saas_settings, "JWT_PUBLIC_KEY_PEM", pub_pem)
    saas_settings.validate_security_secrets()

    with MigSessionLocal() as db:
        seed_database(
            db,
            staff_must_change_password=False,
            force_minimal=True,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
        )
        device_token = issue_for_active_device(db, saas_repo.get_patient_ref_by_code(db, "591"))[1]
        db.commit()

    queued_events = []

    def fake_enqueue(event):
        queued_events.append(event)

    monkeypatch.setattr(saas_settings, "REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(ingestion_service, "enqueue_cgm_sample", fake_enqueue)

    from saas_app import main as saas_main
    monkeypatch.setattr(saas_main, "SessionLocal", MigSessionLocal)
    monkeypatch.setattr(doctor_service, "SessionLocal", MigSessionLocal)

    client = TestClient(saas_app)
    resp = client.post(
        "/api/cgm/ingest",
        json={"samples": [_sample(8.4, _slot(0))]},
        headers=_bearer(device_token),
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"
    assert len(queued_events) == 1

    # The worker consumes the queued envelope and stores it idempotently in the DB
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
    """Minimal in-memory Redis to test ack/retry/DLQ without a Redis server."""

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
    """No message is lost: ack, retry and DLQ after 3 attempts."""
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

    # First failure: a new event is claimed and goes back to the queue with attempt=1
    client.rpush(queue, qc.encode_event(event))
    raw = qc.claim_for_processing(client, timeout=0)
    assert raw is not None
    assert qc.requeue_failed(client, raw) is True
    assert len(client._list(queue)) == 1
    assert qc.decode_envelope(client._list(queue)[0])[1] == 1

    # Two more failures: after MAX_PROCESS_ATTEMPTS it ends up in the DLQ
    for expected_attempt in (2, 3):
        raw = qc.claim_for_processing(client, timeout=0)
        requeued = qc.requeue_failed(client, raw)
        assert requeued is (expected_attempt < qc.MAX_PROCESS_ATTEMPTS)
    assert client._list(queue) == []
    assert len(client._list(qc.DLQ_QUEUE_NAME)) == 1
    assert qc.decode_envelope(client._list(qc.DLQ_QUEUE_NAME)[0])[1] == 3

    # A crash leaves the message in-flight: at restart it goes back to the queue
    orphan = qc.encode_event(event, 1)
    client.rpush(qc.INFLIGHT_QUEUE_NAME, orphan)
    assert qc.recover_inflight(client) == 1
    assert client._list(qc.INFLIGHT_QUEUE_NAME) == []
    assert client._list(queue) == [orphan]


def test_worker_stores_a_batch_in_one_transaction_and_isolates_a_faulty_event(saas_env, monkeypatch):
    """The worker stores the events of a batch with one commit and acks them; if one of them fails,
    the others are still stored one by one and only the faulty one gets a new attempt."""
    from saas_app import queue_client as qc
    from saas_app import worker
    from saas_app.services import ingestion_service

    app, SessionLocal, _, device_tokens = saas_env
    queued = []
    monkeypatch.setattr(saas_settings, "REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(ingestion_service, "enqueue_cgm_sample", queued.append)
    monkeypatch.setattr(worker, "SessionLocal", SessionLocal)
    client = TestClient(app)
    headers = _bearer(device_tokens["patient_591"])
    for value, minutes_ago in ((5.117, 20), (5.227, 15), (5.337, 10)):
        resp = client.post("/api/cgm/ingest", json={"samples": [_sample(value, _slot(minutes_ago))]}, headers=headers)
        assert resp.status_code == 202

    def _count(value):
        with SessionLocal() as db:
            return db.query(CgmReading).filter(CgmReading.glucose_mmol == value).count()

    redis = _FakeRedis()
    queue = saas_settings.REDIS_QUEUE_NAME
    for event in queued[:2]:
        redis.rpush(queue, qc.encode_event(event))
    commits = []
    real_commit = worker.SessionLocal.class_.commit
    monkeypatch.setattr(worker.SessionLocal.class_, "commit", lambda self: (commits.append(1), real_commit(self))[1])
    batch = worker.claim_batch(redis, timeout=0)
    assert len(batch) == 2 and len(redis._list(qc.INFLIGHT_QUEUE_NAME)) == 2
    worker.handle_batch(redis, batch)
    assert len(commits) == 1
    assert _count(5.117) == 1 and _count(5.227) == 1
    assert redis._list(qc.INFLIGHT_QUEUE_NAME) == [] and redis._list(queue) == []

    # A malformed event in the batch: the valid one is stored, the faulty one goes back to the queue.
    monkeypatch.setattr(worker.time, "sleep", lambda _s: None)
    redis.rpush(queue, qc.encode_event(queued[2]))
    redis.rpush(queue, qc.encode_event({"device_id": "x", "patient_id": 1, "samples": []}))
    worker.handle_batch(redis, worker.claim_batch(redis, timeout=0))
    assert _count(5.337) == 1
    assert redis._list(qc.INFLIGHT_QUEUE_NAME) == []
    assert len(redis._list(queue)) == 1 and qc.decode_envelope(redis._list(queue)[0])[1] == 1


def test_ingest_and_worker_read_only_granted_columns(saas_env):
    """Point 9: the worker path reads only the columns granted to saas_worker; the endpoint reads none."""
    from sqlalchemy import event

    from saas_app.services.ingestion_service import store_transmission

    _, SessionLocal, _, device_tokens = saas_env
    claims = read_device_token(device_tokens["patient_591"])
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()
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
        event_body = {"device_id": int(claims["sub"]), "patient_id": claims["pid"], "patient_code": "591",
                      "samples": [_sample(6.4, now)]}
        with SessionLocal() as db:
            res = store_transmission(db, event_body)
            assert res.status == "stored" and res.samples == 1
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    sql = "\n".join(statements)
    assert sql
    for column in (
        "full_name", "email", "diet_carb_limit_g", "target_min_mmol", "target_max_mmol", "doctor_id",
        "carbs_g", "forecasted_glucose_mmol", "current_glucose_mmol", "outcome_message", "doctor_flag",
        "devices.created_at",
    ):
        assert column not in sql, f"column not granted but used: {column}"
    with SessionLocal() as db:
        assert db.get(MealPrediction, meal_id).actual_glucose_30m_mmol == 6.4
