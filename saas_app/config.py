"""
FILE: saas_app/config.py
PURPOSE: 12-Factor configuration with per-zone isolation (SERVICE_MODE), EdDSA JWT and dedicated secrets.
"""

import logging
import os
import re

_INSECURE_DEFAULTS = {
    "",
    "dev-insecure-change-in-production-jwt-secret-key-32bytes",
    "changeme",
    "secret",
}

VALID_SERVICE_MODES = frozenset({"all", "iam", "patient", "doctor", "manager", "ingest"})
# Services that verify tokens locally (public key + identity store), without calling the IAM.
STATELESS_AUTH_MODES = frozenset({"patient", "doctor", "manager"})


class SaasSettings:
    PROJECT_NAME: str = "OhioT1DM SaaS Portal & IAM API"
    VERSION: str = "1.0.0"

    SAAS_ENV: str = os.getenv("SAAS_ENV", "production").lower()
    SERVICE_MODE: str = os.getenv("SERVICE_MODE", "all").lower()

    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "sqlite:///./saas_local.db",
    )
    # PostgreSQL connections per process: pool + overflow. Each service sizes them in its
    # manifest so that the total at the maximum number of replicas (HPA) stays below max_connections
    # (k8s/postgres-ha.yaml, checked by tests/test_zone_architecture.py). Beyond the pool,
    # requests wait for a free connection for up to DB_POOL_TIMEOUT seconds, instead of
    # making PostgreSQL fail with "too many clients".
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "2"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "1"))
    DB_POOL_TIMEOUT: int = int(os.getenv("DB_POOL_TIMEOUT", "10"))
    # Transmissions that the ingestion worker stores in one transaction. Every commit waits for the
    # write of the WAL and for the synchronous standby: with one commit per transmission the
    # worker would store far fewer than the 10,000 transmissions per minute of the SLA.
    WORKER_BATCH_SIZE: int = int(os.getenv("WORKER_BATCH_SIZE", "50"))

    # EdDSA (Ed25519) asymmetric signature: private key ONLY in the IAM; public key in the services
    # for local verification without HTTP calls to the IAM at each request (V1).
    JWT_PRIVATE_KEY_PEM: str = os.getenv("JWT_PRIVATE_KEY_PEM", "").replace("\\n", "\n")
    JWT_PUBLIC_KEY_PEM: str = os.getenv("JWT_PUBLIC_KEY_PEM", "").replace("\\n", "\n")
    # Short access tokens (15 minutes), renewed with a single-use refresh token; the session
    # ends anyway REFRESH_SESSION_HOURS after login.
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "15"))
    REFRESH_SESSION_HOURS: int = int(os.getenv("REFRESH_SESSION_HOURS", "8"))
    # Validity of a CGM device token: the device renews it before the expiry, so a copied
    # token stops working within this time.
    DEVICE_TOKEN_HOURS: int = int(os.getenv("DEVICE_TOKEN_HOURS", "24"))

    # Two-step patient provisioning (ONLY doctor service -> iam with a dedicated credential).
    # The manager holds no credential nor network path towards the IAM.
    IAM_INTERNAL_URL: str = os.getenv("IAM_INTERNAL_URL", "")
    IAM_PROVISION_TOKEN: str = os.getenv("IAM_PROVISION_TOKEN", "")
    IAM_CA_CERT_PATH: str = os.getenv("IAM_CA_CERT_PATH", "")

    COOKIE_NAME: str = os.getenv("COOKIE_NAME", "__Host-scc_session")
    # Signed cookie of a browser that has already logged in with the account: it is exempt from the delay
    # on failed attempts, so whoever guesses passwords cannot lock out the legitimate user.
    KNOWN_BROWSER_COOKIE_NAME: str = os.getenv("KNOWN_BROWSER_COOKIE_NAME", "__Host-scc_known")
    REFRESH_COOKIE_NAME: str = os.getenv("REFRESH_COOKIE_NAME", "__Host-scc_refresh")
    # Two-step login: after the password, a short cookie waits for the TOTP code.
    MFA_COOKIE_NAME: str = os.getenv("MFA_COOKIE_NAME", "__Host-scc_mfa")
    # AES-256 key (64 hexadecimal characters) of the TOTP secrets: only in the IAM.
    TOTP_ENCRYPTION_KEY: str = os.getenv("TOTP_ENCRYPTION_KEY", "")
    # Roles for which the second factor is mandatory; for patients it is optional.
    TOTP_REQUIRED_ROLES: frozenset = frozenset(
        r.strip() for r in os.getenv("TOTP_REQUIRED_ROLES", "doctor,manager").split(",") if r.strip()
    )
    COOKIE_SECURE: bool = os.getenv(
        "COOKIE_SECURE",
        "false" if SAAS_ENV in ("test", "dev") else "true",
    ).lower() in ("1", "true", "yes")

    ML_SERVICE_URL: str = os.getenv(
        "ML_SERVICE_URL",
        "http://diabetes-forecasting-service",
    )
    ML_HEADLESS_HOST: str = os.getenv(
        "ML_HEADLESS_HOST",
        "diabetes-forecasting-headless",
    )
    ML_METRICS_PORT: int = int(os.getenv("ML_METRICS_PORT", "8000"))
    ML_CA_CERT_PATH: str = os.getenv("ML_CA_CERT_PATH", "")

    REDIS_URL: str = os.getenv("REDIS_URL", "")
    REDIS_REVOCATION_URL: str = os.getenv("REDIS_REVOCATION_URL", "")
    REDIS_CA_CERT_PATH: str = os.getenv("REDIS_CA_CERT_PATH", "")
    REDIS_QUEUE_NAME: str = os.getenv("REDIS_QUEUE_NAME", "cgm:ingest:queue")
    # Rate limit counters shared across replicas: ACL user `ratelimit_rw`, which can only
    # increment and expire `ratelimit:*` keys (patient, doctor and manager have no REDIS_URL).
    REDIS_RATELIMIT_URL: str = os.getenv("REDIS_RATELIMIT_URL", "")

    # Rate limit per authenticated user (point 10). The SLA is 5000 requests/min in
    # total (~83/s): a user can use at most 120/min (2/s, about 2.4%), well above
    # real use (each page makes 2-5 API calls). Meal declaration calls the
    # model: 6/min per patient. Value 0 = limit disabled (stress tests only).
    # Retention period of samples, meals and predictions agreed with the
    # center: past it, the retention job deletes them.
    RETENTION_DAYS: int = int(os.getenv("RETENTION_DAYS", "365"))
    USER_RATE_LIMIT_PER_MIN: int = int(os.getenv("USER_RATE_LIMIT_PER_MIN", "120"))
    MEAL_RATE_LIMIT_PER_MIN: int = int(os.getenv("MEAL_RATE_LIMIT_PER_MIN", "6"))
    # Login attempts per address per minute on the IAM. The stress test raises it while it logs in
    # its test patients, who all come from one computer.
    LOGIN_RATE_LIMIT_PER_MIN: int = int(os.getenv("LOGIN_RATE_LIMIT_PER_MIN", "12"))


    # The OhioT1DM dataset is neither in git nor in the seed image.
    # The seed Job receives it from a read-only mounted volume (k8s/seed-demo-job.yaml).
    DATASET_DIR: str = os.getenv(
        "DATASET_DIR",
        "Diabetes/GlucoseClassification",
    )

    CGM_MAX_AGE_MINUTES: int = int(os.getenv("CGM_MAX_AGE_MINUTES", "15"))
    CGM_STEP_MINUTES: int = int(os.getenv("CGM_STEP_MINUTES", "5"))
    CGM_STEP_TOLERANCE_MINUTES: int = int(os.getenv("CGM_STEP_TOLERANCE_MINUTES", "1"))
    CGM_TIMESTAMP_FUTURE_TOLERANCE_MINUTES: int = int(os.getenv("CGM_TIMESTAMP_FUTURE_TOLERANCE_MINUTES", "2"))
    CGM_TIMESTAMP_MAX_AGE_HOURS: int = int(os.getenv("CGM_TIMESTAMP_MAX_AGE_HOURS", "24"))

    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    def validate_security_secrets(self, require_jwt: bool = True) -> None:
        """
        Fail fast at startup if keys or valid tokens for the active zone are missing.

        - `iam` / `all`: require JWT_PRIVATE_KEY_PEM + JWT_PUBLIC_KEY_PEM (Ed25519).
        - `iam` and `doctor`: use the dedicated `IAM_PROVISION_TOKEN` for patient registration.
        - `patient`, `doctor` and `manager`: verify JWTs locally with `JWT_PUBLIC_KEY_PEM` (zero shared secrets for auth).
        - `ingest`: verifies the device tokens with `JWT_PUBLIC_KEY_PEM` only.
        - `worker` / `seed`: use neither JWT keys nor provisioning tokens.
        """
        if self.SERVICE_MODE not in VALID_SERVICE_MODES:
            raise RuntimeError(f"[FAIL-CLOSED] Invalid SERVICE_MODE '{self.SERVICE_MODE}'.")

        if self.SAAS_ENV == "test":
            return

        if not require_jwt:
            return

        if not (1 <= self.JWT_EXPIRE_MINUTES <= 15):
            raise RuntimeError(
                "[FAIL-CLOSED] In production JWT_EXPIRE_MINUTES must be between 1 and 15 minutes."
            )
        if not (1 <= self.REFRESH_SESSION_HOURS <= 8):
            raise RuntimeError("[FAIL-CLOSED] In production REFRESH_SESSION_HOURS must be between 1 and 8 hours.")
        if not (1 <= self.DEVICE_TOKEN_HOURS <= 24):
            raise RuntimeError("[FAIL-CLOSED] In production DEVICE_TOKEN_HOURS must be between 1 and 24 hours.")

        if self.SERVICE_MODE in ("all", "iam") and "BEGIN PRIVATE KEY" not in self.JWT_PRIVATE_KEY_PEM:
            raise RuntimeError("[FAIL-CLOSED] JWT_PRIVATE_KEY_PEM (Ed25519 PKCS8) missing or invalid.")

        if (self.SERVICE_MODE in ("all", "iam", "ingest") or self.SERVICE_MODE in STATELESS_AUTH_MODES) and (
            "BEGIN PUBLIC KEY" not in self.JWT_PUBLIC_KEY_PEM
        ):
            raise RuntimeError("[FAIL-CLOSED] JWT_PUBLIC_KEY_PEM (Ed25519 SPKI) missing or invalid.")

        needs_provision_token = self.SERVICE_MODE == "iam" or (
            self.SERVICE_MODE == "doctor" and bool(self.IAM_INTERNAL_URL)
        )
        if needs_provision_token and (
            self.IAM_PROVISION_TOKEN in _INSECURE_DEFAULTS or len(self.IAM_PROVISION_TOKEN) < 32
        ):
            raise RuntimeError(
                "[FAIL-CLOSED] IAM_PROVISION_TOKEN missing, insecure or shorter than 32 characters."
            )

        if self.SERVICE_MODE in ("all", "iam") and not re.fullmatch(r"[0-9a-fA-F]{64}", self.TOTP_ENCRYPTION_KEY):
            raise RuntimeError("[FAIL-CLOSED] TOTP_ENCRYPTION_KEY missing or not 32 hexadecimal bytes.")


saas_settings = SaasSettings()


def configure_logging() -> None:
    """Log format shared by the SaaS services and jobs (component name on every line)."""
    logging.basicConfig(
        level=getattr(logging, saas_settings.LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
