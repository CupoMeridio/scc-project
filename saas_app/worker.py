"""
FILE: saas_app/worker.py
PURPOSE: Dedicated Ingestion Worker that consumes the Redis queue and writes to PostgreSQL (arch.pdf).
"""

import logging
import os
import signal
import time

from saas_app import repositories as repo
from saas_app.config import configure_logging, saas_settings
from saas_app.db import SessionLocal
from saas_app.queue_client import (
    MAX_PROCESS_ATTEMPTS,
    ack_processed,
    build_sync_redis,
    claim_for_processing,
    decode_envelope,
    recover_inflight,
    requeue_failed,
)
from saas_app.schemas import CgmIngestRequest
from saas_app.services.ingestion_service import persist_sample

logger = logging.getLogger("cgm-ingestion-worker")

# Heartbeat file for the Kubernetes probes. /tmp is intentional: it is the only writable
# directory in the read-only container (readOnlyRootFilesystem) and the file is ephemeral,
# holds no sensitive data and is recreated at every cycle (bandit B108: accepted).
HEARTBEAT_PATH = os.getenv("WORKER_HEARTBEAT_PATH", "/tmp/cgm-worker-alive")
_running = True



def _heartbeat() -> None:
    """Update the file checked by the Kubernetes probes."""
    try:
        with open(HEARTBEAT_PATH, "w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
    except OSError as exc:  # pragma: no cover - diagnostic
        logger.warning("Cannot update the worker heartbeat: %s", exc)


def _handle_stop(signum, _frame):
    global _running
    logger.info("Received signal %s: graceful worker shutdown...", signum)
    _running = False


def process_raw_message(raw_payload: str) -> None:
    data, _attempt = decode_envelope(raw_payload)
    req = CgmIngestRequest.model_validate(data)
    with SessionLocal() as db:
        patient = repo.get_patient_ref_by_code(db, req.patient_code)
        if patient is None:
            raise ValueError(f"Patient '{req.patient_code}' not found for the queued event.")
        if not repo.patient_consent_active(db, patient.id):
            # Without consent (or after withdrawal) the sample is never stored.
            logger.info("Sample discarded: consent missing or withdrawn (patient id %s).", patient.id)
            return
        # persist_sample stores the reading and, in the same transaction, assigns the ground
        # truth (actual_glucose_30m_mmol) to the meals whose +30 min has now been reached (P9).
        persist_sample(db, req, patient)


def main() -> None:
    configure_logging()
    # The worker neither signs nor verifies tokens: it validates only the secrets it actually uses (P12).
    saas_settings.validate_security_secrets(require_jwt=False)
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    client = build_sync_redis()
    recover_inflight(client)
    _heartbeat()
    logger.info("[✓] Ingestion Worker started, listening on queue '%s'.", saas_settings.REDIS_QUEUE_NAME)

    while _running:
        _heartbeat()
        try:
            raw_payload = claim_for_processing(client, timeout=5)
        except Exception as exc:
            logger.error("Error while reading the CGM queue: %s", exc)
            time.sleep(1.0)
            continue
        if raw_payload is None:
            continue

        try:
            process_raw_message(raw_payload)
        except Exception as exc:
            logger.error("Error while processing a queued CGM sample: %s", exc)
            try:
                if requeue_failed(client, raw_payload):
                    logger.warning("Event put back in the queue for a new attempt.")
                else:
                    logger.critical(
                        "Event moved to the DLQ '%s' after %d attempts.",
                        saas_settings.REDIS_QUEUE_NAME + ":dlq",
                        MAX_PROCESS_ATTEMPTS,
                    )
            except Exception as redis_exc:
                # The message stays in-flight: it is recovered when the worker restarts.
                logger.error("Cannot update the Redis state of the event: %s", redis_exc)
            time.sleep(1.0)
            continue

        try:
            ack_processed(client, raw_payload)
        except Exception as exc:
            logger.error("Redis ack failed (event recoverable at restart): %s", exc)

    client.close()
    logger.info("Ingestion Worker stopped.")


if __name__ == "__main__":
    main()
