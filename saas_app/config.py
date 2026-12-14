"""
FILE: saas_app/config.py
RUOLO: Configurazione 12-Factor con isolamento per zona (SERVICE_MODE), JWT EdDSA e segreti dedicati.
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
# Servizi che verificano i token in locale (chiave pubblica + identity store), senza chiamare l'IAM.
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
    # Connessioni PostgreSQL per processo: pool + overflow. Ogni servizio le dimensiona nel suo
    # manifest perché la somma al massimo delle repliche (HPA) resti sotto max_connections
    # (k8s/postgres-ha.yaml, verificato da tests/test_zone_architecture.py). Oltre il pool le
    # richieste attendono una connessione libera fino a DB_POOL_TIMEOUT secondi, invece di
    # far fallire PostgreSQL con "too many clients".
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "2"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "1"))
    DB_POOL_TIMEOUT: int = int(os.getenv("DB_POOL_TIMEOUT", "10"))

    # Firma asimmetrica EdDSA (Ed25519): chiave privata SOLO in IAM; chiave pubblica nei servizi
    # per verifica locale senza chiamate HTTP verso IAM ad ogni richiesta (V1).
    JWT_PRIVATE_KEY_PEM: str = os.getenv("JWT_PRIVATE_KEY_PEM", "").replace("\\n", "\n")
    JWT_PUBLIC_KEY_PEM: str = os.getenv("JWT_PUBLIC_KEY_PEM", "").replace("\\n", "\n")
    # Token di accesso brevi (15 minuti), rinnovati con un refresh token monouso; la sessione
    # termina comunque REFRESH_SESSION_HOURS dopo il login.
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "15"))
    REFRESH_SESSION_HOURS: int = int(os.getenv("REFRESH_SESSION_HOURS", "8"))

    # Provisioning pazienti in due passi (SOLO servizio medico -> iam con credenziale dedicata).
    # Il manager non possiede alcuna credenziale né percorso di rete verso IAM.
    IAM_INTERNAL_URL: str = os.getenv("IAM_INTERNAL_URL", "")
    IAM_PROVISION_TOKEN: str = os.getenv("IAM_PROVISION_TOKEN", "")
    IAM_CA_CERT_PATH: str = os.getenv("IAM_CA_CERT_PATH", "")

    COOKIE_NAME: str = os.getenv("COOKIE_NAME", "__Host-scc_session")
    # Cookie firmato di un browser che ha già fatto login con l'account: esenta dal ritardo
    # sui tentativi falliti, così chi indovina password non blocca l'utente legittimo.
    KNOWN_BROWSER_COOKIE_NAME: str = os.getenv("KNOWN_BROWSER_COOKIE_NAME", "__Host-scc_known")
    REFRESH_COOKIE_NAME: str = os.getenv("REFRESH_COOKIE_NAME", "__Host-scc_refresh")
    # Login a due passi: dopo la password, un cookie breve attende il codice TOTP.
    MFA_COOKIE_NAME: str = os.getenv("MFA_COOKIE_NAME", "__Host-scc_mfa")
    # Chiave AES-256 (64 caratteri esadecimali) dei segreti TOTP: solo nell'IAM.
    TOTP_ENCRYPTION_KEY: str = os.getenv("TOTP_ENCRYPTION_KEY", "")
    # Ruoli per cui il secondo fattore è obbligatorio; per i pazienti è facoltativo.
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
    # Contatori di rate limit condivisi tra repliche: utente ACL `ratelimit_rw`, che può solo
    # incrementare e far scadere chiavi `ratelimit:*` (paziente, medico e manager non hanno REDIS_URL).
    REDIS_RATELIMIT_URL: str = os.getenv("REDIS_RATELIMIT_URL", "")

    # Rate limit per singolo utente autenticato (punto 10). Lo SLA è 5000 richieste/min in
    # totale (~83/s): un utente può usarne al massimo 120/min (2/s, circa il 2.4%), molto sopra
    # l'uso reale (ogni pagina fa 2-5 chiamate API). La dichiarazione del pasto chiama il
    # modello: 6/min per paziente. Valore 0 = limite disattivato (solo per gli stress test).
    # Periodo di conservazione dei campioni, dei pasti e delle previsioni concordato con il
    # centro: oltre, il job di retention li cancella.
    RETENTION_DAYS: int = int(os.getenv("RETENTION_DAYS", "365"))
    USER_RATE_LIMIT_PER_MIN: int = int(os.getenv("USER_RATE_LIMIT_PER_MIN", "120"))
    MEAL_RATE_LIMIT_PER_MIN: int = int(os.getenv("MEAL_RATE_LIMIT_PER_MIN", "6"))


    # Il dataset OhioT1DM non è né nel git né nell'immagine seed.
    # Il Job di seed lo riceve da un volume montato in sola lettura (k8s/seed-demo-job.yaml).
    DATASET_DIR: str = os.getenv(
        "DATASET_DIR",
        "Diabetes/GlucoseClassification",
    )

    CGM_MAX_AGE_MINUTES: int = int(os.getenv("CGM_MAX_AGE_MINUTES", "15"))
    CGM_STEP_MINUTES: int = int(os.getenv("CGM_STEP_MINUTES", "5"))
    CGM_STEP_TOLERANCE_MINUTES: int = int(os.getenv("CGM_STEP_TOLERANCE_MINUTES", "1"))
    CGM_TIMESTAMP_FUTURE_TOLERANCE_MINUTES: int = int(os.getenv("CGM_TIMESTAMP_FUTURE_TOLERANCE_MINUTES", "2"))
    CGM_TIMESTAMP_MAX_AGE_HOURS: int = int(os.getenv("CGM_TIMESTAMP_MAX_AGE_HOURS", "24"))

    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8001"))
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    def validate_security_secrets(self, require_jwt: bool = True) -> None:
        """
        Fail-fast all'avvio se mancano chiavi o token validi per la zona attiva.

        - `iam` / `all`: richiede JWT_PRIVATE_KEY_PEM + JWT_PUBLIC_KEY_PEM (Ed25519).
        - `iam` e `doctor`: usano `IAM_PROVISION_TOKEN` dedicata per registrazione pazienti.
        - `patient`, `doctor` e `manager`: verificano i JWT in locale con `JWT_PUBLIC_KEY_PEM` (zero segreti condivisi per auth).
        - `ingest` / `worker` / `seed`: non usano chiavi JWT né token di provisioning.
        """
        if self.SERVICE_MODE not in VALID_SERVICE_MODES:
            raise RuntimeError(f"[FAIL-CLOSED] SERVICE_MODE '{self.SERVICE_MODE}' non valido.")

        if self.SAAS_ENV == "test":
            return

        if not require_jwt:
            return

        if not (1 <= self.JWT_EXPIRE_MINUTES <= 15):
            raise RuntimeError(
                "[FAIL-CLOSED] JWT_EXPIRE_MINUTES in produzione deve essere compreso tra 1 e 15 minuti."
            )
        if not (1 <= self.REFRESH_SESSION_HOURS <= 8):
            raise RuntimeError("[FAIL-CLOSED] REFRESH_SESSION_HOURS in produzione deve essere compreso tra 1 e 8 ore.")

        if self.SERVICE_MODE in ("all", "iam") and "BEGIN PRIVATE KEY" not in self.JWT_PRIVATE_KEY_PEM:
            raise RuntimeError("[FAIL-CLOSED] JWT_PRIVATE_KEY_PEM (Ed25519 PKCS8) mancante o non valida.")

        if (self.SERVICE_MODE in ("all", "iam") or self.SERVICE_MODE in STATELESS_AUTH_MODES) and (
            "BEGIN PUBLIC KEY" not in self.JWT_PUBLIC_KEY_PEM
        ):
            raise RuntimeError("[FAIL-CLOSED] JWT_PUBLIC_KEY_PEM (Ed25519 SPKI) mancante o non valida.")

        needs_provision_token = self.SERVICE_MODE == "iam" or (
            self.SERVICE_MODE == "doctor" and bool(self.IAM_INTERNAL_URL)
        )
        if needs_provision_token and (
            self.IAM_PROVISION_TOKEN in _INSECURE_DEFAULTS or len(self.IAM_PROVISION_TOKEN) < 32
        ):
            raise RuntimeError(
                "[FAIL-CLOSED] IAM_PROVISION_TOKEN mancante, insicuro o inferiore a 32 caratteri."
            )

        if self.SERVICE_MODE in ("all", "iam") and not re.fullmatch(r"[0-9a-fA-F]{64}", self.TOTP_ENCRYPTION_KEY):
            raise RuntimeError("[FAIL-CLOSED] TOTP_ENCRYPTION_KEY mancante o diversa da 32 byte esadecimali.")


saas_settings = SaasSettings()


def configure_logging() -> None:
    """Formato di log comune ai servizi e ai job SaaS (nome del componente in ogni riga)."""
    logging.basicConfig(
        level=getattr(logging, saas_settings.LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
