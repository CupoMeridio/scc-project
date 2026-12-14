"""
FILE: common/http_security.py
RUOLO: Request-ID e header di sicurezza comuni alle API (servizio ML e backend SaaS).
"""

import re
import uuid

from starlette.responses import Response

# Accetta solo identificativi alfanumerici con trattini (max 64 caratteri): un Request-ID
# arbitrario finirebbe nei log e negli header (log injection, header injection).
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

API_CSP = "default-src 'none'; frame-ancestors 'none';"


def request_id_from_header(raw: str) -> str:
    """Riusa il Request-ID del chiamante se ben formato, altrimenti ne genera uno nuovo."""
    return raw if raw and _REQUEST_ID_RE.match(raw) else uuid.uuid4().hex[:12]


def apply_security_headers(response: Response, request_id: str, with_csp: bool = True) -> None:
    """Header OWASP per risposte JSON di API (nessun contenuto attivo da caricare)."""
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if with_csp:
        response.headers["Content-Security-Policy"] = API_CSP
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
