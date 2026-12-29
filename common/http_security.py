"""
FILE: common/http_security.py
PURPOSE: Request-ID and security headers shared by the APIs (ML service and SaaS backend).
"""

import re
import uuid

from starlette.responses import Response

# Only alphanumeric identifiers with hyphens (at most 64 characters) are accepted: an arbitrary
# Request-ID would end up in logs and headers (log injection, header injection).
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

API_CSP = "default-src 'none'; frame-ancestors 'none';"


def request_id_from_header(raw: str) -> str:
    """Reuse the caller's Request-ID when well formed, otherwise generate a new one."""
    return raw if raw and _REQUEST_ID_RE.match(raw) else uuid.uuid4().hex[:12]


def apply_security_headers(response: Response, request_id: str, with_csp: bool = True) -> None:
    """OWASP headers for JSON API responses (no active content to load)."""
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if with_csp:
        response.headers["Content-Security-Policy"] = API_CSP
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
