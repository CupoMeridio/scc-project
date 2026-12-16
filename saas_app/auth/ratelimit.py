"""Rate limit condivisi tra repliche via Redis, con ripiego in memoria, e ritardo crescente sui login falliti."""

import logging
import threading
import time
from collections import defaultdict, deque
from typing import Callable, Deque, Dict, Optional, Tuple, Union

import redis
from fastapi import HTTPException, status

from saas_app.auth.revocation import _redis_kwargs
from saas_app.config import saas_settings

logger = logging.getLogger("saas-api.auth")


class RateLimiter:
    """
    Limite a finestra fissa per chiave, con contatore atomico Redis condiviso tra repliche
    (INCR + EXPIRE NX in transazione) e ripiego in memoria se Redis non è raggiungibile.
    In ripiego ogni replica conta da sé: il limite effettivo diventa N volte quello nominale.
    """

    _REDIS_RETRY_INTERVAL = 30.0

    def __init__(
        self,
        prefix: str,
        max_attempts: Union[int, Callable[[], int]],
        window_seconds: int,
        detail: str,
        redis_url: Callable[[], str],
    ):
        self.prefix = prefix
        self._max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.detail = detail
        self._redis_url = redis_url
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._redis: Optional[redis.Redis] = None
        self._last_redis_check: float = 0.0

    @property
    def max_attempts(self) -> int:
        value = self._max_attempts
        return int(value() if callable(value) else value)

    def _get_redis(self) -> Optional[redis.Redis]:
        now = time.monotonic()
        if self._redis is not None:
            try:
                self._redis.ping()
                return self._redis
            except Exception:
                self._redis = None
                self._last_redis_check = now
        if now - self._last_redis_check < self._REDIS_RETRY_INTERVAL:
            return None
        self._last_redis_check = now
        url = self._redis_url()
        if url:
            try:
                self._redis = redis.from_url(url, **_redis_kwargs())
                self._redis.ping()
                return self._redis
            except Exception:
                self._redis = None
        return None

    def _reject(self) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=self.detail,
            headers={"Retry-After": str(self.window_seconds)},
        )

    def check_and_record(self, client_key: str) -> None:
        limit = self.max_attempts
        if limit <= 0:
            return
        r = self._get_redis()
        if r is not None:
            try:
                redis_key = f"{self.prefix}:{client_key}"
                pipe = r.pipeline(transaction=True)
                pipe.incr(redis_key)
                pipe.expire(redis_key, self.window_seconds, nx=True)
                results = pipe.execute()
                if int(results[0]) > limit:
                    raise self._reject()
                return
            except HTTPException:
                raise
            except Exception:
                self._redis = None

        now = time.monotonic()
        with self._lock:
            q = self._hits[client_key]
            while q and (now - q[0]) > self.window_seconds:
                q.popleft()
            if len(q) >= limit:
                raise self._reject()
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
        r = self._get_redis()
        if r is not None:
            try:
                for key in r.scan_iter(f"{self.prefix}:*"):
                    r.delete(key)
            except Exception as exc:
                logger.warning("Reset del rate limiter Redis non riuscito: %s", exc)


# Brute force sul login: 12 tentativi/min per IP e per username (contatore su Redis IAM).
login_rate_limiter = RateLimiter(
    prefix="login_rate",
    max_attempts=12,
    window_seconds=60,
    detail="Troppi tentativi di accesso ravvicinati. Riprova tra un minuto.",
    redis_url=lambda: saas_settings.REDIS_URL,
)


def _ratelimit_redis_url() -> str:
    return saas_settings.REDIS_RATELIMIT_URL or saas_settings.REDIS_URL


# Uso dell'API da parte del singolo utente autenticato: la chiave è l'id utente,
# quindi utenti diversi dietro lo stesso IP (NAT di un ambulatorio) non si bloccano a vicenda.
user_rate_limiter = RateLimiter(
    prefix="ratelimit:user",
    max_attempts=lambda: saas_settings.USER_RATE_LIMIT_PER_MIN,
    window_seconds=60,
    detail="Troppe richieste ravvicinate da questo account. Riprova tra un minuto.",
    redis_url=_ratelimit_redis_url,
)

# Dichiarazione del pasto: ogni richiesta chiama il servizio di previsione.
meal_rate_limiter = RateLimiter(
    prefix="ratelimit:meal",
    max_attempts=lambda: saas_settings.MEAL_RATE_LIMIT_PER_MIN,
    window_seconds=60,
    detail="Troppe dichiarazioni di pasto ravvicinate. Riprova tra un minuto.",
    redis_url=_ratelimit_redis_url,
)


class FailedLoginTracker(RateLimiter):
    """
    Tentativi falliti per account, nell'identity store condiviso tra le repliche IAM.

    Un blocco dopo N errori permetterebbe a chiunque conosca lo username di un medico di
    tenerne l'account bloccato senza conoscere la password. Dopo FREE_FAILURES errori
    consecutivi l'IAM impone invece un ritardo crescente prima di valutare il tentativo
    successivo (1 s, 2 s, 4 s, ... fino a 15 minuti). Il contatore si azzera con un login
    riuscito e scade dopo un'ora senza errori. Il ritardo non si applica a un browser che
    presenta il cookie firmato di un precedente login riuscito dello stesso account.
    """

    FREE_FAILURES = 5
    MAX_DELAY_SECONDS = 900
    COUNTER_TTL_SECONDS = 3600

    def __init__(self) -> None:
        super().__init__(
            prefix="login_fail",
            max_attempts=1,
            window_seconds=self.COUNTER_TTL_SECONDS,
            detail="",
            redis_url=lambda: saas_settings.REDIS_URL,
        )
        self._memory: Dict[str, Tuple[int, float]] = {}

    @classmethod
    def delay_after(cls, failures: int) -> int:
        if failures < cls.FREE_FAILURES:
            return 0
        return min(2 ** (failures - cls.FREE_FAILURES), cls.MAX_DELAY_SECONDS)

    def _read(self, username: str) -> Tuple[int, float]:
        r = self._get_redis()
        if r is not None:
            try:
                data = r.hgetall(f"{self.prefix}:{username}")
                return int(data.get("count", 0)), float(data.get("next_at", 0.0))
            except Exception:
                self._redis = None
        with self._lock:
            return self._memory.get(username, (0, 0.0))

    def check(self, username: str, known_browser: bool) -> None:
        """429 con Retry-After se l'account è nel periodo di attesa e il browser non è noto."""
        if known_browser:
            return
        _, next_at = self._read(username)
        wait = next_at - time.time()
        if wait > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Troppi tentativi falliti per questo account. Riprova tra {int(wait) + 1} secondi.",
                headers={"Retry-After": str(int(wait) + 1)},
            )

    def record_failure(self, username: str) -> int:
        """Conta un errore e fissa il prossimo istante utile; ritorna il ritardo imposto (s)."""
        key = f"{self.prefix}:{username}"
        r = self._get_redis()
        if r is not None:
            try:
                count = int(r.hincrby(key, "count", 1))
                delay = self.delay_after(count)
                pipe = r.pipeline(transaction=True)
                pipe.hset(key, "next_at", time.time() + delay)
                pipe.expire(key, self.COUNTER_TTL_SECONDS)
                pipe.execute()
                return delay
            except Exception:
                self._redis = None
        with self._lock:
            count = self._memory.get(username, (0, 0.0))[0] + 1
            delay = self.delay_after(count)
            self._memory[username] = (count, time.time() + delay)
            return delay

    def record_success(self, username: str) -> None:
        r = self._get_redis()
        if r is not None:
            try:
                r.delete(f"{self.prefix}:{username}")
            except Exception:
                self._redis = None
        with self._lock:
            self._memory.pop(username, None)

    def reset(self) -> None:
        with self._lock:
            self._memory.clear()
        super().reset()


failed_login_tracker = FailedLoginTracker()


def reset_rate_limiters() -> None:
    for limiter in (login_rate_limiter, user_rate_limiter, meal_rate_limiter, failed_login_tracker):
        limiter.reset()
