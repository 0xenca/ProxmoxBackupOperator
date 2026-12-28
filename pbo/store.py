"""Datos en JSON: ajustes, claves, estado, historial y auditoría."""

import copy
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


class CorruptFile(Exception):
    pass


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _merge(default, value):
    """Completa lo que falte en `value` con los valores de fábrica."""
    if isinstance(default, dict) and isinstance(value, dict):
        out = {k: _merge(v, value[k]) if k in value else copy.deepcopy(v) for k, v in default.items()}
        out.update({k: v for k, v in value.items() if k not in default})
        return out
    return value


class JsonFile:
    """Un archivo JSON que nunca queda a medias y guarda la versión anterior en `.bak`."""

    def __init__(self, path: Path, default: dict, required: bool = False):
        self.path = Path(path)
        self.default = default
        self.required = required
        self.recovered = False

    def _parse(self, path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("no es un objeto JSON")
        return data

    def load(self) -> dict:
        bak = self.path.with_name(self.path.name + ".bak")
        if not self.path.exists() and not bak.exists():
            return copy.deepcopy(self.default)
        for candidate in (self.path, bak):
            try:
                data = self._parse(candidate)
            except (OSError, ValueError):
                self.recovered = True
                continue
            return _merge(self.default, data)
        if self.required:
            raise CorruptFile(f"No se puede leer {self.path} ni su copia .bak")
        os.replace(self.path if self.path.exists() else bak,
                   self.path.with_name(f"{self.path.name}.roto-{int(time.time())}"))
        return copy.deepcopy(self.default)

    def save(self, data: dict) -> None:
        text = json.dumps(data, ensure_ascii=False, indent=2)
        if self.path.exists():
            try:
                old = self.path.read_text(encoding="utf-8")
                json.loads(old)
                if old == text:
                    return
                _write_atomic(self.path.with_name(self.path.name + ".bak"), old)
            except (OSError, ValueError):
                pass
        _write_atomic(self.path, text)


class JsonLog:
    """Registro al que solo se añade: un objeto JSON por línea y un archivo por mes."""

    def __init__(self, folder: Path, name: str):
        self.folder = Path(folder)
        self.name = name
        self.lock = threading.Lock()

    def add(self, entry: dict) -> None:
        now = time.time()
        entry = {"ts": now, **entry}
        month = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
        path = self.folder / f"{self.name}-{month}.jsonl"
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self.lock:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                size = os.fstat(fd).st_size
                # Una línea cortada por un apagón no debe estropear la siguiente.
                if size and os.pread(fd, 1, size - 1) != b"\n":
                    line = "\n" + line
                os.write(fd, line.encode())
                os.fsync(fd)
            finally:
                os.close(fd)

    def last(self, count: int = 200, match=None) -> list[dict]:
        out: list[dict] = []
        for path in sorted(self.folder.glob(f"{self.name}-*.jsonl"), reverse=True):
            for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and (match is None or match(entry)):
                    out.append(entry)
                    if len(out) >= count:
                        return out
        return out


DEFAULT_SETTINGS = {
    "mode": "simulacion",  # simulacion | prueba | real
    "test_machines": [],  # claves "ID/nombre" que actúan de verdad en modo prueba
    "keep_previous": 0,  # copias anteriores que se guardan de cada máquina, además de la última
    "manage_external": False,  # permiso general para borrar copias que no hizo la app
    "proxmox": {"host": "", "port": 8006, "token_id": "", "tls": "huella", "cert_pem": "", "storage": ""},
    "schedule": {"time": "03:00", "weekdays": [0, 1, 2, 3, 4, 5, 6], "timezone": ""},
    "speed_limit": 0,  # MB/s de cada copia; 0 es sin límite
    "frequency_days": 7,
    "machines": {},  # "ID/nombre": {"excluded": bool, "frequency_days": int | None}
    "retry_minutes": [15, 60, 240],
    "telegram": {"enabled": False, "chat_id": ""},
    "panel": {"username": "admin", "port": 8080, "trusted_proxy": ""},
}

DEFAULT_SECRETS = {"password": "", "proxmox_token": "", "telegram_token": ""}

DEFAULT_STATE = {
    "queue": [],
    "current": None,
    "copies": {},  # volid -> lo que se sabe de cada copia
    "usage": {},  # ID -> último uso visto
    "task_cursor": {},  # nodo -> hasta dónde se ha leído el registro de tareas
    "log_from": {},  # nodo -> desde cuándo hay registro de tareas
    "last_review": None,
    "to_delete": {},  # copias antiguas con permiso para borrarse -> intentos hechos
    "connection": {"ok": None, "error": "", "since": None},
}


class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self._settings = JsonFile(self.folder / "ajustes.json", DEFAULT_SETTINGS, required=True)
        self._secrets = JsonFile(self.folder / "claves.json", DEFAULT_SECRETS, required=True)
        self._state = JsonFile(self.folder / "estado.json", DEFAULT_STATE)
        self.settings = self._settings.load()
        self.secrets = self._secrets.load()
        self.state = self._state.load()
        self.history = JsonLog(self.folder, "historial")
        self.audit_log = JsonLog(self.folder, "auditoria")
        for f in (self._settings, self._secrets, self._state):
            if f.recovered:
                self.audit("automático", "recuperar archivo dañado", f.path.name, "aviso")

    def save_settings(self) -> None:
        with self.lock:
            self._settings.save(self.settings)

    def save_secrets(self) -> None:
        with self.lock:
            self._secrets.save(self.secrets)

    def save_state(self) -> None:
        with self.lock:
            self._state.save(self.state)

    def audit(self, who: str, action: str, target: str = "", result: str = "correcto",
              detail: str = "", ip: str = "", vmid: int | None = None, name: str | None = None) -> None:
        self.audit_log.add({"who": who, "action": action, "target": str(target),
                            "result": result, "detail": detail, "ip": ip,
                            **({"vmid": vmid, "name": name} if vmid is not None else {})})
