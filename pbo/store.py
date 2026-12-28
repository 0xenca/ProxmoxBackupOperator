"""Datos en JSON: ajustes, claves, estado, historial y auditoría."""

import copy
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


from .i18n import LANGUAGES

LOG_DAYS = 30  # lo que se guardan el historial y la auditoría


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

    def prune(self, days: int = LOG_DAYS) -> None:
        """Quita los apuntes de hace más de `days` días. Solo toca los archivos de este registro."""
        limit = time.time() - days * 86400
        with self.lock:
            for path in sorted(self.folder.glob(f"{self.name}-????-??.jsonl")):
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                keep = [x for x in lines if self._time(x) >= limit]
                if not keep:
                    path.unlink()
                elif len(keep) < len(lines):
                    _write_atomic(path, "\n".join(keep) + "\n")

    @staticmethod
    def _time(line: str) -> float:
        try:
            return float(json.loads(line)["ts"])
        except (ValueError, KeyError, TypeError):
            return 0

    def last(self, count: int = 200, match=None) -> list[dict]:
        """Los más recientes primero. Nunca enseña más de lo que se guarda."""
        limit = time.time() - LOG_DAYS * 86400
        out: list[dict] = []
        for path in sorted(self.folder.glob(f"{self.name}-*.jsonl"), reverse=True):
            for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and (entry.get("ts") or 0) >= limit and (match is None or match(entry)):
                    out.append(entry)
                    if len(out) >= count:
                        return out
        return out


DEFAULT_SETTINGS = {
    "language": "es",  # las instalaciones de antes de haber idiomas están en español; las nuevas empiezan en inglés
    "mode": "simulacion",  # simulacion | prueba | real
    "test_machines": [],  # claves "ID/nombre" que actúan de verdad en modo prueba
    "keep_previous": 0,  # copias anteriores que se guardan de cada máquina, además de la última
    "manage_external": False,  # permiso general para borrar copias que no hizo la app
    "proxmox": {"host": "", "port": 8006, "token_id": "", "tls": "huella", "cert_pem": "", "storage": ""},
    "schedule": {"time": "03:00", "weekdays": [0, 1, 2, 3, 4, 5, 6], "timezone": ""},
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
    "away": {},  # nodo apagado -> cuándo se vio así por primera vez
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
        new = not any(self.folder.glob("ajustes.json*"))
        self.settings = self._settings.load()
        if new:
            self.settings["language"] = "en"
        elif self.settings["language"] not in LANGUAGES:
            self.settings["language"] = "es"
        self.secrets = self._secrets.load()
        self.state = self._state.load()
        self.history = JsonLog(self.folder, "historial")
        self.audit_log = JsonLog(self.folder, "auditoria")
        self._space = JsonFile(self.folder / "espacio.json", {"days": {}})
        self.space = self._space.load()
        self._reading = JsonFile(self.folder / "lectura.json", {"at": None, "machines": [], "copies": [], "storages": []})
        self.reading = self._reading.load()
        self.prune_logs()
        for f in (self._settings, self._secrets, self._state, self._space, self._reading):
            if f.recovered:
                self.audit("automático", "recuperar archivo dañado", f.path.name, "aviso")

    def prune_logs(self) -> None:
        self.history.prune()
        self.audit_log.prune()

    def note_space(self, day: str, size: int, count: int, keep: list[str]) -> None:
        """Apunta lo que ocupan hoy las copias. Solo quedan los días de `keep`."""
        with self.lock:
            days = {**self.space["days"], day: {"size": size, "count": count}}
            self.space["days"] = {d: v for d, v in sorted(days.items()) if d in keep}
            self._space.save(self.space)

    def save_reading(self, at: float | None, machines: list, copies: list, storages: list) -> None:
        """Guarda la última lectura de Proxmox para enseñarla también después de reiniciar."""
        with self.lock:
            self._reading.save({"at": at, "machines": machines, "copies": copies, "storages": storages})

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
