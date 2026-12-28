"""Contraseña, sesiones y bloqueo por intentos fallidos."""

import base64
import hashlib
import hmac
import secrets
import threading
import time

MIN_LENGTH = 10
MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
SESSION_SECONDS = 12 * 3600
_scrypt_lock = threading.Lock()  # cada comprobación gasta memoria: de una en una


def _derive(password: str, salt: bytes, n: int) -> bytes:
    with _scrypt_lock:
        return hashlib.scrypt(password.encode(), salt=salt, n=n, r=8, p=1, maxmem=128 * 1024 * 1024)


def hash_password(password: str) -> str:
    salt, n = secrets.token_bytes(16), 2 ** 15
    return f"scrypt${n}${base64.b64encode(salt).decode()}${base64.b64encode(_derive(password, salt, n)).decode()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, salt, digest = stored.split("$")
        return hmac.compare_digest(_derive(password, base64.b64decode(salt), int(n)), base64.b64decode(digest))
    except ValueError:
        return False


class Auth:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self.failures: dict[str, list[float]] = {}

    def locked_for(self, ip: str) -> int:
        """Segundos que faltan para que esa dirección pueda volver a intentarlo."""
        with self.lock:
            now = self.clock()
            for k in [k for k, v in self.failures.items() if v[-1] < now - LOCK_SECONDS]:
                del self.failures[k]
            f = self.failures.get(ip, [])
            return int(f[-1] + LOCK_SECONDS - now) + 1 if len(f) >= MAX_FAILURES else 0

    def attempt(self, ip: str) -> int:
        """Apunta el intento antes de comprobarlo, para que muchos a la vez no se salten el límite.

        Devuelve 0 si se puede intentar, o los segundos que faltan. Al acertar, `open` borra la cuenta."""
        wait = self.locked_for(ip)
        with self.lock:
            f = self.failures.setdefault(ip, [])
            if wait or len(f) >= MAX_FAILURES:
                return wait or LOCK_SECONDS
            f.append(self.clock())
            return 0

    def open(self, user: str, ip: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.failures.pop(ip, None)
            now = self.clock()
            self.sessions = {k: v for k, v in self.sessions.items() if v["until"] > now}
            self.sessions[self._id(token)] = {"user": user, "csrf": secrets.token_urlsafe(32),
                                              "until": now + SESSION_SECONDS}
        return token

    @staticmethod
    def _id(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def session(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self.lock:
            s = self.sessions.get(self._id(token))
            return s if s and s["until"] > self.clock() else None

    def close(self, token: str | None) -> None:
        with self.lock:
            self.sessions.pop(self._id(token or ""), None)

    def close_all(self) -> None:
        with self.lock:
            self.sessions.clear()
