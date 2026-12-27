"""Las reglas de Andre, sin red ni disco: cuándo copiar y qué borrar."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

COPY, SKIP, WAIT = "copiar", "no", "esperar"

# Tareas de Proxmox que significan que la máquina se ha usado.
START_TASKS = {"qmstart", "vzstart", "qmresume", "vzresume", "qmreboot", "vzreboot", "qmreset"}
# Tareas que cambian su contenido, aunque terminen mal.
CHANGE_TASKS = {"qmrestore", "vzrestore", "qmrollback", "vzrollback", "qmcreate", "vzcreate", "qmmove", "move_volume"}

_IGNORED_CONFIG = {"digest", "lock", "parent", "description", "snaptime", "vmstate", "lxc", "cipassword"}


def key_of(vmid, name) -> str:
    return f"{vmid}/{name}"


def parse_config(text: str) -> dict:
    """Configuración guardada dentro de una copia, solo la parte actual."""
    out = {}
    for line in text.splitlines():
        if line.startswith("["):
            break
        m = re.match(r"^([a-z][\w-]*):\s*(.*)$", line)
        if m:
            out[m[1]] = m[2].strip()
    return out


def config_hash(config: dict) -> str:
    clean = {k: str(v) for k, v in config.items()
             if k not in _IGNORED_CONFIG and not k.startswith(("unused", "lxc."))}
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()


def config_name(config: dict, kind: str, vmid: int) -> str:
    """El nombre tal como lo enseña Proxmox, también cuando la máquina no tiene."""
    if kind == "lxc":
        return config.get("hostname") or f"CT{vmid}"
    return config.get("name") or f"VM {vmid}"


@dataclass
class Decision:
    action: str
    reason: str


def when(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%d/%m/%Y a las %H:%M")


def decide(*, excluded: bool, running: bool, copy: dict | None, last_used: float | None,
           current_hash: str | None, log_from: float | None, frequency_days: int,
           now: float, tz: ZoneInfo) -> Decision:
    """`copy` es la última copia de este nombre e ID: time, running, config_hash."""
    if excluded:
        return Decision(SKIP, "Está excluida.")
    if copy is None:
        return Decision(COPY, "No tiene ninguna copia con este nombre e ID.")
    last = when(copy["time"], tz)
    if running:
        # Se cuentan días de calendario: la cola hace que las copias no empiecen siempre a la misma hora.
        # Si la cola la retrasó hasta pasada la medianoche, cuenta el día de la revisión que la pidió.
        day = date.fromisoformat(copy["day"]) if copy.get("day") else datetime.fromtimestamp(copy["time"], tz).date()
        days = (datetime.fromtimestamp(now, tz).date() - day).days
        if days >= frequency_days:
            return Decision(COPY, f"Está encendida y le toca: última copia el {last}, frecuencia de {frequency_days} días.")
        return Decision(WAIT, f"Está encendida y aún no le toca: última copia el {last}, frecuencia de {frequency_days} días.")
    if last_used and last_used > copy["time"]:
        return Decision(COPY, f"Se ha usado después de su última copia: estaba encendida el {when(last_used, tz)}.")
    if copy.get("running"):
        return Decision(COPY, "Su última copia se hizo con la máquina encendida y ahora está apagada.")
    if copy.get("config_hash") and current_hash and copy["config_hash"] != current_hash:
        return Decision(COPY, "Ha cambiado su configuración desde la última copia.")
    if copy.get("running") is None or log_from is None or log_from > copy["time"]:
        return Decision(COPY, "Ante la duda: no hay registros para asegurar que no se ha usado desde su última copia.")
    if not copy.get("config_hash") or not current_hash:
        return Decision(COPY, "Ante la duda: no se puede comparar su configuración con la de la última copia.")
    return Decision(SKIP, f"Está apagada y no se ha usado ni ha cambiado desde su última copia, del {last}.")


def replacement(copies: list[dict], vmid: int, name: str) -> dict | None:
    """La copia que hace que sobren las anteriores: la última buena sin proteger."""
    return newest([c for c in copies if not c["protected"] and not c.get("warned")], vmid, name)


def newest(copies: list[dict], vmid: int, name: str) -> dict | None:
    own = [c for c in copies if c["vmid"] == vmid and c["name"] == name and c["size"] > 0]
    return max(own, key=lambda c: c["time"], default=None)


def superseded(copies: list[dict], keep: dict) -> list[dict]:
    """Copias que sobran al existir `keep`: mismo nombre e ID, más antiguas y sin proteger.

    Una copia protegida va aparte y una con avisos no es de fiar: ninguna de las dos sustituye a otra.
    """
    if keep["protected"] or keep.get("warned") or keep["name"] is None or keep["size"] <= 0 or all(c["volid"] != keep["volid"] for c in copies):
        return []
    return [c for c in copies
            if c["volid"] != keep["volid"] and c["vmid"] == keep["vmid"] and c["name"] == keep["name"]
            and not c["protected"] and c["time"] < keep["time"]]


def _slot(day, hhmm: str, tz: ZoneInfo) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=tz)


def last_slot(now: float, hhmm: str, weekdays: list[int], tz: ZoneInfo) -> float | None:
    today = datetime.fromtimestamp(now, tz).date()
    for back in range(8):
        slot = _slot(today - timedelta(days=back), hhmm, tz)
        if slot.weekday() in weekdays and slot.timestamp() <= now:
            return slot.timestamp()
    return None


def next_slot(now: float, hhmm: str, weekdays: list[int], tz: ZoneInfo) -> float | None:
    today = datetime.fromtimestamp(now, tz).date()
    for ahead in range(8):
        slot = _slot(today + timedelta(days=ahead), hhmm, tz)
        if slot.weekday() in weekdays and slot.timestamp() > now:
            return slot.timestamp()
    return None


def status_in_log(lines: list[str], vmid: int) -> bool | None:
    """¿Estaba encendida la máquina cuando Proxmox hizo esta copia? Lo dice su propio registro."""
    inside = False
    for line in lines:
        m = re.search(r"Starting Backup of VM (\d+)", line)
        if m:
            inside = int(m[1]) == vmid
        elif inside:
            m = re.search(r"INFO: status(?: =|:) (\w+)", line)
            if m:
                return m[1] == "running"
    return None


def archive_in_log(lines: list[str]) -> str | None:
    """Nombre del archivo que ha creado una tarea de copia."""
    for line in lines:
        m = re.search(r"creating (?:vzdump )?archive '([^']+)'", line)
        if m:
            return m[1].rsplit("/", 1)[-1]
    return None
