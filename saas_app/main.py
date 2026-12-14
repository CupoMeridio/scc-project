"""
FILE: saas_app/main.py
RUOLO: Applicazione FastAPI SaaS con validazione fail-fast dei segreti e header OWASP/CSP/HSTS.
"""

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from sqlalchemy import text

from common.http_security import apply_security_headers, request_id_from_header
from saas_app.auth import (
    _get_revocation_redis,
    reload_revocations_into_identity_store,
    reset_revocation_redis,
    revocations_loaded,
)
from saas_app.config import STATELESS_AUTH_MODES, configure_logging, saas_settings
from saas_app.db import SessionLocal
from saas_app.iam_client import close_iam_client
from saas_app.ml_client import close_http_client
from saas_app.queue_client import close_sync_redis
from saas_app.routers import auth, doctor, ingestion, manager, patient

configure_logging()
logger = logging.getLogger("saas-api")


_ROUTERS_BY_MODE = {
    "all": (auth.router, patient.router, doctor.router, manager.router, ingestion.router),
    "iam": (auth.router,),
    # Servizio paziente e servizio medico: stessa immagine, Deployment e ruoli del database separati.
    "patient": (patient.router,),
    "doctor": (doctor.router,),
    "manager": (manager.router,),
    "ingest": (ingestion.router,),
}


# Ogni quanto l'IAM controlla che l'identity store abbia ancora il marcatore delle revoche.
REVOCATION_WATCH_SECONDS = 5


def _reload_revocations_if_needed() -> None:
    """Identity store vuoto (avvio o riavvio di Redis): l'IAM riprende le revoche da PostgreSQL."""
    try:
        if revocations_loaded():
            return
        with SessionLocal() as db:
            count = reload_revocations_into_identity_store(db)
        logger.info("[✓] Revoche ancora valide ricaricate nell'identity store: %d.", count)
    except Exception as exc:
        # Senza marcatore i servizi rifiutano le sessioni: si riprova al giro successivo.
        logger.error("Ricaricamento delle revoche nell'identity store fallito: %s", exc)


def _watch_revocations(stop: threading.Event) -> None:
    while not stop.wait(REVOCATION_WATCH_SECONDS):
        _reload_revocations_if_needed()


def create_app(service_mode: str | None = None) -> FastAPI:
    """Costruisce l'app FastAPI abilitando solo i router della zona applicativa scelta."""
    active_mode = (service_mode or saas_settings.SERVICE_MODE or "all").strip().lower()
    if active_mode not in _ROUTERS_BY_MODE:
        raise ValueError(f"SERVICE_MODE non valido: {active_mode}")

    @asynccontextmanager
    async def _mode_lifespan(application: FastAPI):
        require_jwt = active_mode != "ingest"
        saas_settings.validate_security_secrets(require_jwt=require_jwt)
        logger.info(
            "[✓] Backend SaaS avviato (SAAS_ENV=%s, SERVICE_MODE=%s).",
            saas_settings.SAAS_ENV,
            active_mode,
        )
        stop_watch = threading.Event()
        if active_mode == "iam":
            _reload_revocations_if_needed()
            threading.Thread(target=_watch_revocations, args=(stop_watch,), daemon=True,
                             name="revocation-watch").start()
        yield
        stop_watch.set()
        close_http_client()
        close_iam_client()
        close_sync_redis()
        reset_revocation_redis()
        logger.info("Chiusura Backend SaaS completata.")

    application = FastAPI(
        title=saas_settings.PROJECT_NAME,
        version=saas_settings.VERSION,
        description="Backend SaaS RBAC (IAM, Paziente, Diabetologo, Center Manager, CGM Ingestion).",
        docs_url=None if saas_settings.SAAS_ENV == "production" else "/api/docs",
        redoc_url=None if saas_settings.SAAS_ENV == "production" else "/api/redoc",
        openapi_url=None if saas_settings.SAAS_ENV == "production" else "/api/openapi.json",
        lifespan=_mode_lifespan,
    )
    application.state.service_mode = active_mode

    @application.middleware("http")
    async def security_tracing_middleware(request: Request, call_next) -> Response:
        request_id = request_id_from_header(request.headers.get("X-Request-ID", ""))
        request.state.request_id = request_id
        response: Response = await call_next(request)
        apply_security_headers(response, request_id)
        return response

    @application.get("/api/health", tags=["Monitoring"])
    def health() -> dict:
        return {
            "status": "healthy",
            "service": "saas-api",
            "service_mode": active_mode,
            "version": saas_settings.VERSION,
        }

    @application.get("/api/ready", tags=["Monitoring"])
    def ready() -> dict:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        rev_redis = _get_revocation_redis(readonly=True)
        if rev_redis is not None and active_mode in STATELESS_AUTH_MODES:
            rev_redis.ping()
        return {
            "status": "ready",
            "service": "saas-api",
            "service_mode": active_mode,
            "database": "ok",
        }

    for router in _ROUTERS_BY_MODE[active_mode]:
        application.include_router(router)
    return application


app = create_app()
