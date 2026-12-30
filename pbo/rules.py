"""Las reglas, sin red ni disco: cuándo copiar y qué borrar."""

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

COPY, SKIP, WAIT = "copiar", "no", "esperar"

# Tareas de Proxmox que significan que la máquina se ha usado.
START_TASKS = {"qmstart", "vzstart", "qmresume", "vzresume", "qmreboot", "vzreboot", "qmreset"}
# Tareas que cambian su contenido, aunque terminen mal.
CHANGE_TASKS = {"qmrestore", "vzrestore", "qmrollback", "vzrollback", "qmcreate", "vzcreate", "qmmove", "move_volume",
                "qmdestroy", "vzdestroy", "vzmount", "push_file"}

# Notas, datos internos de Proxmox y cosas que cambia él solo: no son cambios de la máquina.
_IGNORED_CONFIG = {"digest", "lock", "parent", "description", "snaptime", "vmstate", "lxc", "cipassword", "meta", "vmgenid"}
# Pueden llevar claves: se compara su huella y nunca se guardan ni se enseñan.
_PRIVATE_CONFIG = {"args", "sshkeys", "ciuser", "cicustom"}
PRIVATE = "huella:"


def may_have_started(status) -> bool:
    """¿Pudo llegar a encenderse? Con un tiempo agotado o una tarea cortada, Proxmox no lo sabe: cuenta como uso."""
    status = str(status or "OK")
    return status.startswith(("OK", "WARNINGS", "RUNNING")) or "timeout" in status or "unexpected status" in status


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


def _plain(value: str) -> str:
    """La misma opción se puede escribir de varias formas: 1 y on, 2 y 2.0, 1024M y 1G."""
    if value.lower() in ("yes", "on", "true"):
        return "1"
    if value.lower() in ("no", "off", "false"):
        return "0"
    if re.fullmatch(r"\d+\.0+", value):
        return value.split(".")[0]
    m = re.fullmatch(r"(\d+)([KMGT])", value)
    if m:
        number, unit = int(m[1]), "KMGT".index(m[2])
        while number and number % 1024 == 0 and unit < 3:
            number, unit = number // 1024, unit + 1
        return f"{number}{'KMGT'[unit]}"
    return value


def config_options(config: dict) -> dict[str, str]:
    """La configuración, opción a opción, para poder comparar la de Proxmox con la guardada en una copia.

    No importa el orden ni la forma de escribirlas, y se deja fuera lo que es solo informativo.
    """
    out = {}
    for key, raw in config.items():
        key, value = "ide2" if key == "cdrom" else key, str(raw).strip()
        if key in _IGNORED_CONFIG or key.startswith(("unused", "lxc.")):
            continue
        if key in _PRIVATE_CONFIG:
            out[key] = PRIVATE + hashlib.sha256(value.encode()).hexdigest()[:16]
            continue
        parts = value.split(",")
        if len(parts) == 1 and "=" not in value:
            out[key] = _plain(value)
            continue
        disc = "media=cdrom" in parts
        for part in parts:
            option, eq, v = part.partition("=")
            if not eq:
                option, v = "", part
            if option in ("file", "volume"):
                option = ""
            if option == "ms-cert" or (disc and option == "size"):
                continue
            name = f"{key} {option}".strip()
            out[name] = f"{out[name]},{_plain(v)}" if name in out else _plain(v)
    return out


def config_changes(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    """Qué opciones son distintas, con lo que había y lo que hay. Lo privado se nombra sin enseñarlo."""
    def shown(v):
        return "nada" if v is None else "oculto" if v.startswith(PRIVATE) else v
    return [{"option": k, "before": shown(before.get(k)), "after": shown(after.get(k))}
            for k in sorted(before.keys() | after.keys()) if before.get(k) != after.get(k)]


def config_name(config: dict, kind: str, vmid: int) -> str:
    """El nombre tal como lo enseña Proxmox, también cuando la máquina no tiene."""
    if kind == "lxc":
        return config.get("hostname") or f"CT{vmid}"
    return config.get("name") or f"VM {vmid}"


@dataclass
class Decision:
    action: str
    reason: str


def short(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%d/%m/%y %H:%M")


def days_text(n: int) -> str:
    return "1 día" if n == 1 else f"{n} días"


def when(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%d/%m/%Y a las %H:%M")


def note_time(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M:%S")


def decide(*, excluded: bool, running: bool, copy: dict | None, last_used: float | None,
           config: dict | None, log_from: float | None, frequency_days: int,
           now: float, tz: ZoneInfo) -> Decision:
    """`copy` es la última copia de este nombre e ID: time, running, config."""
    if excluded:
        return Decision(SKIP, "Está excluida.")
    if copy is None:
        return Decision(COPY, "No tiene ninguna copia con este nombre e ID.")
    last = short(copy["time"], tz)
    if running:
        # Se cuentan días de calendario: la cola hace que las copias no empiecen siempre a la misma hora.
        # Si la cola la retrasó hasta pasada la medianoche, cuenta el día de la revisión que la pidió.
        day = date.fromisoformat(copy["day"]) if copy.get("day") else datetime.fromtimestamp(copy["time"], tz).date()
        days = (datetime.fromtimestamp(now, tz).date() - day).days
        if days >= frequency_days:
            return Decision(COPY, f"Está encendida y le toca: última copia el {last}, frecuencia de {days_text(frequency_days)}.")
        return Decision(WAIT, f"Está encendida y aún no le toca: última copia el {last}, frecuencia de {days_text(frequency_days)}.")
    if last_used and last_used > copy["time"]:
        return Decision(COPY, f"Se ha usado después de su última copia: estaba encendida el {when(last_used, tz)}.")
    if copy.get("running"):
        return Decision(COPY, "Su última copia se hizo con la máquina encendida y ahora está apagada.")
    changes = config_changes(copy["config"], config) if copy.get("config") and config else []
    if changes:
        names = ", ".join(c["option"] for c in changes[:3]) + (f" y {len(changes) - 3} más" if len(changes) > 3 else "")
        return Decision(COPY, f"Ha cambiado su configuración desde la última copia: {names}.")
    if copy.get("running") is None or log_from is None or log_from > copy["time"]:
        return Decision(COPY, "Ante la duda: no hay registros para asegurar que no se ha usado desde su última copia.")
    if not copy.get("config") or not config:
        return Decision(COPY, "Ante la duda: no se puede comparar su configuración con la de la última copia.")
    return Decision(SKIP, f"Está apagada, sin uso ni cambios desde su última copia, del {last}.")


def replacement(copies: list[dict], vmid: int, name: str) -> dict | None:
    """La copia que hace que sobren las anteriores: la última buena sin proteger."""
    return newest([c for c in copies if not c["protected"] and not c.get("warned")], vmid, name)


def newest(copies: list[dict], vmid: int, name: str) -> dict | None:
    own = [c for c in copies if c["vmid"] == vmid and c["name"] == name and c["size"] > 0]
    return max(own, key=lambda c: c["time"], default=None)


def superseded(copies: list[dict], keep: dict, previous: int = 0) -> list[dict]:
    """Copias que sobran al existir `keep`: mismo nombre e ID, más antiguas y sin proteger.

    Una copia protegida va aparte y una con avisos no es de fiar: ninguna de las dos sustituye a otra.
    De las anteriores se conservan las `previous` más nuevas que sean buenas.
    """
    if keep["protected"] or keep.get("warned") or keep["name"] is None or keep["size"] <= 0 or all(c["volid"] != keep["volid"] for c in copies):
        return []
    older = [c for c in copies
             if c["volid"] != keep["volid"] and c["vmid"] == keep["vmid"] and c["name"] == keep["name"]
             and not c["protected"] and c["time"] < keep["time"]]
    good = sorted((c for c in older if not c.get("warned") and c["size"] > 0), key=lambda c: c["time"], reverse=True)
    kept = {c["volid"] for c in good[:previous]}
    return [c for c in older if c["volid"] not in kept]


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
