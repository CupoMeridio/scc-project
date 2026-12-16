"""Ingestione CGM: idempotenza, chiavi dei dispositivi, coda con ack/retry/DLQ, worker e migrazioni."""


import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from saas_app import db as saas_db
from saas_app import repositories as saas_repo
from saas_app.auth import hash_device_key
from saas_app.config import saas_settings
from saas_app.main import app as saas_app
from saas_app.models import CgmReading, Device, MealPrediction, Patient
from saas_app.seed import seed_database
from saas_app.services import doctor_service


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
    assert _count(6.8) == baseline_68 + 1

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
