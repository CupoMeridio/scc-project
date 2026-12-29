"""
FILE: saas_app/worker.py
PURPOSE: Dedicated Ingestion Worker that consumes the Redis queue and writes to PostgreSQL (arch.pdf).
"""

import logging
import os
import signal
import time
from typing import List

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
from saas_app.services.ingestion_service import store_transmission

logger = logging.getLogger("cgm-ingestion-worker")

# Heartbeat file for the Kubernetes probes. /tmp is intentional: it is the only writable
# directory in the read-only container (readOnlyRootFilesystem) and the file is ephemeral,
# holds no sensitive data and is recreated at every cycle (bandit B108: accepted).
HEARTBEAT_PATH = os.getenv("WORKER_HEARTBEAT_PATH", "/tmp/cgm-worker-alive")
# After the first event of a batch, the next ones are taken only if already in the queue.
NEXT_EVENT_TIMEOUT_S = 0.01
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


def process_batch(raw_payloads: List[str]) -> None:
    """Store a batch of transmissions in one transaction: one commit for all of them. If any
    of them fails, nothing is stored and the caller processes them one by one."""
    events = [decode_envelope(raw)[0] for raw in raw_payloads]
    with SessionLocal() as db:
        for event in events:
            # store_transmission checks the association between device and patient and the consent,
            # then stores the new readings and, in the same transaction, assigns the ground truth
            # (actual_glucose_30m_mmol) to the meals whose +30 min has now been reached (P9).
            result = store_transmission(db, event, commit=False)
            logger.debug("Transmission %s: %d new samples.", result.status, result.samples)
        db.commit()


def process_raw_message(raw_payload: str) -> None:
    """Store one transmission."""
    process_batch([raw_payload])


def claim_batch(client, timeout: int = 5) -> List[str]:
    """Wait up to `timeout` seconds for an event, then take the events already in the queue, up to
    WORKER_BATCH_SIZE. Each one is moved to the in-flight list, as for a single event."""
    first = claim_for_processing(client, timeout=timeout)
    if first is None:
        return []
    batch = [first]
    while len(batch) < max(saas_settings.WORKER_BATCH_SIZE, 1):
        try:
            raw = claim_for_processing(client, timeout=NEXT_EVENT_TIMEOUT_S)
        except Exception as exc:
            # The events already claimed are processed; the queue is read again at the next cycle.
            logger.error("Error while reading the CGM queue: %s", exc)
            break
        if raw is None:
            break
        batch.append(raw)
    return batch


def process_one(client, raw_payload: str) -> None:
    """Process one event: ack when stored, otherwise a new attempt or the DLQ."""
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
        return
    _ack(client, raw_payload)


def _ack(client, raw_payload: str) -> None:
    try:
        ack_processed(client, raw_payload)
    except Exception as exc:
        logger.error("Redis ack failed (event recoverable at restart): %s", exc)


def handle_batch(client, batch: List[str]) -> None:
    """Store the batch in one transaction and ack its events; if it fails, process them one by
    one, so that only the faulty event is retried and, after the last attempt, moved to the DLQ."""
    try:
        process_batch(batch)
    except Exception as exc:
        logger.warning("Batch of %d events not stored (%s): processing them one by one.", len(batch), exc)
        for raw_payload in batch:
            process_one(client, raw_payload)
        return
    for raw_payload in batch:
        _ack(client, raw_payload)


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
            batch = claim_batch(client, timeout=5)
        except Exception as exc:
            logger.error("Error while reading the CGM queue: %s", exc)
            time.sleep(1.0)
            continue
        if batch:
            handle_batch(client, batch)

    client.close()
    logger.info("Ingestion Worker stopped.")


if __name__ == "__main__":
    main()
