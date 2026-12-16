"""Audit log degli accessi ai dati clinici, scritto nella transazione della richiesta."""

from typing import Optional

from fastapi import Request
from sqlalchemy.orm import Session

from saas_app.auth.principal import Principal
from saas_app.models import AuditLog


def request_id_of(request: Request) -> str:
    """Id della richiesta assegnato dal middleware, riportato nell'audit log."""
    return getattr(request.state, "request_id", "unknown")


def add_audit_event(
    db: Session,
    user: Principal,
    action: str,
    request_id: str,
    target_patient_id: Optional[int] = None,
) -> None:
    """Aggiunge AuditLog nella transazione attiva senza commit separati."""
    db.add(
        AuditLog(
            actor_user_id=user.id,
            actor_role=user.role,
            action=action,
            target_patient_id=target_patient_id,
            request_id=request_id,
        )
    )
