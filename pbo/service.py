"""El motor: consulta Proxmox, decide, copia de una en una y borra lo que sobra."""

import logging
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import rules, stats
from .notify import Notifier
from .proxmox import Proxmox, ProxmoxError, WriteBlocked
from .rules import COPY, Decision, key_of

log = logging.getLogger("pbo")

RETRY_READ_SECONDS = 60  # si no se puede leer Proxmox a la hora de revisar, cada cuánto se vuelve a probar
FRESH_SECONDS = 60  # antes de copiar no se repite una lectura tan reciente
CATCH_UP_SECONDS = 2 * 3600  # si la app estaba parada a la hora de revisar, aún lo hace dentro de este margen
FIRST_LOG_DAYS = 90
FILE_WAIT_SECONDS = 600  # lo que puede tardar el almacenamiento en enseñar una copia recién hecha
NAME_RETRY_SECONDS = (300, 1800, 7200, 21600)  # esperas para volver a leer el nombre de una copia que no se dejó
MAX_TASKS = 50000
FORGET_SECONDS = 30 * 86400
DELETE_TRIES = 5
# Lo que hace falta para reconocer más tarde una copia que Proxmox ya ha hecho o está haciendo.
TRACE = ("node", "storage", "reference", "running", "config", "before", "requested", "upid")
AUTO = "automático"


class NotAllowed(Exception):
    """Algo que se ha pedido desde el panel y no se puede hacer. El texto es para la persona."""


class Service:
    def __init__(self, store, clock=time.time, sleep=None, notifier=None):
        self.store = store
        self.clock = clock
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.sleep = sleep or (lambda s: self.stop.wait(s))
        self.notifier = notifier or Notifier(store)
        # La última lectura de Proxmox. Se guarda en disco: al arrancar no se lee nada por leer.
        self.machines: list[dict] = store.reading["machines"]
        self.copies: list[dict] = store.reading["copies"]
        self.storages: list[dict] = store.reading["storages"]
        self.refreshed_at: float | None = store.reading["at"]
        self.phase = ""  # qué se está leyendo ahora mismo, para enseñarlo en el panel
        self.refresh_lock = threading.Lock()
        self.started_at = clock()
        self.last_queued: list[str] = []
        self._last_try = 0.0
        self._last_prune = clock()
        self._ask_names = True  # al arrancar se reintentan ya todos los nombres que falten
        self._clean_after = 0.0
        self._client: Proxmox | None = None
        self._client_key = None
        self._client_lock = threading.Lock()

    # --- Ajustes y permisos --------------------------------------------------

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.store.settings["schedule"]["timezone"] or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    def may_act(self, vmid: int, name: str | None) -> bool:
        with self.store.lock:
            s = self.store.settings
            return s["mode"] == "real" or (s["mode"] == "prueba" and key_of(vmid, name) in s["test_machines"])

    def _guard(self, vmid: int, name: str) -> None:
        if not self.may_act(vmid, name):
            raise WriteBlocked(f"Modo simulación: no se toca {name} ({vmid})")

    def configured(self) -> bool:
        with self.store.lock:
            p = self.store.settings["proxmox"]
            return bool(p["host"] and p["token_id"] and self.store.secrets["proxmox_token"] and p["storage"]
                        and (p["tls"] != "huella" or p["cert_pem"]))

    def client(self) -> Proxmox:
        with self.store.lock:
            p = self.store.settings["proxmox"]
            key = (p["host"], p["port"], p["token_id"], self.store.secrets["proxmox_token"], p["tls"], p["cert_pem"])
        with self._client_lock:
            if self._client is None or self._client_key != key:
                # El cliente anterior no se cierra: otro hilo puede estar usándolo.
                self._client = Proxmox(*key, guard=self._guard)
                self._client_key = key
            return self._client

    def machine_settings(self, key: str) -> tuple[bool, int]:
        with self.store.lock:
            m = self.store.settings["machines"].get(key, {})
            return bool(m.get("excluded")), int(m.get("frequency_days") or self.store.settings["frequency_days"])

    # --- Lectura ---------------------------------------------------------------

    def forget_reading(self) -> None:
        """Al cambiar de servidor o de almacenamiento, lo leído del anterior ya no vale."""
        with self.store.lock:
            self.machines, self.copies, self.storages, self.refreshed_at = [], [], [], None
            self.store.save_reading(None, [], [], [])

    def ensure_fresh(self) -> bool:
        """Antes de trabajar se lee Proxmox, salvo que se acabe de leer."""
        fresh = self.refreshed_at is not None and 0 <= self.clock() - self.refreshed_at < FRESH_SECONDS
        return fresh or self.refresh(names=True)

    def refresh(self, names: bool = False) -> bool:
        """Lee máquinas, tareas y copias. Devuelve False si no se ha podido.

        Con `names` vuelve a preguntar ya el nombre de las copias que no se dejaron leer."""
        with self.refresh_lock:
            self._ask_names |= names
            try:
                self._refresh()
            except ProxmoxError as e:
                self._connection(False, str(e))
                return False
            finally:
                self.phase = ""
            self._connection(True, "")
            return True

    def _connection(self, ok: bool, error: str) -> None:
        with self.store.lock:
            before = self.store.state["connection"]
            if before["ok"] == ok and before["error"] == error:
                return
            self.store.state["connection"] = {"ok": ok, "error": error, "since": self.clock()}
            self.store.save_state()
        if not ok:
            self.store.history.add({"kind": "conexión", "result": "error", "detail": error})
            if before["ok"] is not False:
                self.notifier.send(f"⚠️ No puedo revisar tus máquinas: {error}")
        elif before["ok"] is False:
            self.store.history.add({"kind": "conexión", "result": "correcto", "detail": "Conexión recuperada"})
            self.notifier.send("✅ Vuelvo a tener conexión con Proxmox y con el almacenamiento.")

    def _refresh(self) -> None:
        api = self.client()
        started = self.clock()
        self.phase = "Conectando con Proxmox"
        resources = api.resources()
        nodes = [r["node"] for r in resources if r.get("type") == "node" and r.get("status") == "online"]
        if not nodes:
            raise ProxmoxError("Proxmox no enseña ningún servidor encendido. ¿Le falta el permiso Sys.Audit al usuario?")
        guests = [r for r in resources if r.get("type") in ("qemu", "lxc")]

        with self.store.lock:
            # De un servidor apagado no se puede leer si algo se usó en él: hasta que vuelva hay duda.
            away = self.store.state["away"]
            for node in self.store.state["task_cursor"]:
                if node not in nodes:
                    away.setdefault(node, started)
            for node in nodes:
                away.pop(node, None)

        # Primero el uso: hay que apuntarlo aunque el almacenamiento no esté conectado.
        # Mientras se copia una máquina apagada, y unos segundos después, Proxmox la enseña como encendida.
        self.phase = "Leyendo el registro de encendidos"
        copied_lately = any([self._read_tasks(api, node, started) for node in nodes])
        for g in guests:
            g["running"] = g.get("status") == "running" and g.get("lock") != "backup"
            if g["running"] and copied_lately:
                try:
                    g["running"] = api.is_running(g["node"], g["type"], g["vmid"])
                except ProxmoxError as e:
                    if e.status is None:
                        raise
        with self.store.lock:
            current = self.store.state["current"]
            usage = self.store.state["usage"]
            for g in guests:
                if g["running"] and not (current and current["vmid"] == g["vmid"]):
                    usage[str(g["vmid"])] = max(usage.get(str(g["vmid"]), 0), started)
        with self.store.lock:
            self.store.save_state()
            storage = self.store.settings["proxmox"]["storage"]
        self.phase = "Leyendo la lista de copias"
        found, copies = self._list_copies(api, nodes, storage)

        machines = []
        for i, g in enumerate(guests, 1):
            self.phase = f"Leyendo las máquinas: {i} de {len(guests)}"
            vmid = int(g["vmid"])
            name = g.get("name") or rules.config_name({}, g["type"], vmid)
            options, error = None, ""
            try:
                options = rules.config_options(api.config(g["node"], g["type"], vmid))
            except ProxmoxError as e:
                if e.status is None:
                    raise
                error = str(e)
            machines.append({"vmid": vmid, "name": name, "key": key_of(vmid, name), "node": g["node"],
                             "kind": g["type"], "running": g["running"], "lock": g.get("lock") or "",
                             "config": options, "error": error})

        self.phase = "Comprobando de quién es cada copia"
        self._learn_copies(api, copies)
        with self.store.lock:
            # Una copia terminada mientras se leía la lista puede faltar en ella.
            listed = {c["volid"] for c in copies}
            copies += [c for c in self.copies if c["volid"] not in listed and c.get("recorded", 0) >= started]
            self.storages = found
            self.copies = copies
            self.machines = sorted(machines, key=lambda m: m["vmid"])
            self.refreshed_at = started
            self.store.save_state()
            self.store.save_reading(started, self.machines, self.copies, self.storages)
            self.store.note_space(stats.day_of(started, self.tz), sum(c["size"] for c in self.copies), len(self.copies),
                                  stats.last_days(started, self.tz))

    def _list_copies(self, api: Proxmox, nodes: list[str], storage: str) -> tuple[list[dict], list[dict]]:
        found: dict[str, dict] = {}
        copies: dict[str, dict] = {}
        active = False
        for node in nodes:
            for s in api.storages(node):
                found.setdefault(s["storage"], s)
                if s["storage"] != storage or not s.get("active"):
                    continue
                if s.get("shared") and active:
                    continue
                active = True
                for b in api.backups(node, storage):
                    if b.get("vmid") is None:
                        continue
                    copies[b["volid"]] = {
                        "volid": b["volid"], "node": node, "vmid": int(b["vmid"]), "time": b.get("ctime") or 0,
                        "size": b.get("size") or 0, "protected": bool(b.get("protected")), "notes": b.get("notes") or "",
                        "name": None}
        if storage not in found:
            raise ProxmoxError(f"El almacenamiento «{storage}» no aparece en Proxmox o el usuario no puede verlo")
        if not active:
            raise ProxmoxError(f"El almacenamiento «{storage}» no está conectado")
        with self.store.lock:
            for c in copies.values():
                self._annotate(c)
        return sorted(found.values(), key=lambda s: s["storage"]), list(copies.values())

    def _annotate(self, c: dict) -> None:
        known = self.store.state["copies"].get(c["volid"], {})
        c["name"] = known.get("name")
        c["running"] = known.get("running")
        c["config"] = known.get("config")
        c["ours"] = bool(known.get("ours"))
        c["authorized"] = bool(known.get("authorized"))
        c["warned"] = bool(known.get("warned"))
        c["day"] = known.get("day")
        c["problem"] = known.get("problem", "")
        # En las copias propias cuenta el momento justo anterior a pedirlas.
        c["time"] = known.get("time") or c["time"]

    def _learn_copies(self, api: Proxmox, copies: list[dict]) -> None:
        """Averigua de quién es cada copia que no hizo la app, leyendo lo que guardan la copia y Proxmox."""
        with self.store.lock:
            # Una copia que falta puede ser un fallo pasajero del almacenamiento: solo se olvida al cabo de un mes.
            known = self.store.state["copies"]
            present = {c["volid"] for c in copies}
            now = self.clock()
            for volid, info in list(known.items()):
                if volid in present:
                    info.pop("missing_since", None)
                elif info.setdefault("missing_since", now) < now - FORGET_SECONDS:
                    del known[volid]
        ask_all, self._ask_names = self._ask_names, False
        unreachable = 0
        for c in copies:
            with self.store.lock:
                info = dict(self.store.state["copies"].get(c["volid"], {}))
            if (info.get("name") is not None and "config" in info) \
                    or (not ask_all and self.clock() < info.get("retry_at", 0)) or unreachable >= 2:
                continue
            problem = "Proxmox no ha devuelto su configuración"
            try:
                saved = rules.parse_config(api.backup_config(c["node"], c["volid"]))
            except ProxmoxError as e:
                # Un archivo que no se deja leer no puede impedir que se revise todo lo demás.
                unreachable += e.status is None
                saved, problem = {}, str(e)
            if saved and info.get("name") is not None:
                info["config"] = rules.config_options(saved)  # apuntada por una versión que no la guardaba
            elif saved:
                kind = "lxc" if "vzdump-lxc-" in c["volid"] or ":backup/ct/" in c["volid"] else "qemu"
                info.update(name=rules.config_name(saved, kind, c["vmid"]), config=rules.config_options(saved),
                            running=self._was_running(api, c))
            else:
                tries = info.get("tries", 0)
                info.update(problem=problem, tries=tries + 1,
                            retry_at=self.clock() + NAME_RETRY_SECONDS[min(tries, len(NAME_RETRY_SECONDS) - 1)])
            with self.store.lock:
                self.store.state["copies"].setdefault(c["volid"], {}).update(info)
                self._annotate(c)

    def _was_running(self, api: Proxmox, c: dict) -> bool | None:
        try:
            for t in api.tasks(c["node"], typefilter="vzdump", since=int(c["time"]) - 86400, until=int(c["time"]) + 60,
                               limit=100):
                if t["starttime"] <= c["time"] + 5 and (not t.get("endtime") or t["endtime"] >= c["time"]):
                    state = rules.status_in_log(api.task_log(c["node"], t["upid"]), c["vmid"])
                    if state is not None:
                        return state
        except ProxmoxError:
            pass
        return None

    def _read_tasks(self, api: Proxmox, node: str, now: float) -> bool:
        """Apunta los encendidos del registro de tareas. Dice si hay copias en marcha o recién terminadas."""
        with self.store.lock:
            cursor = self.store.state["task_cursor"].get(node)
        first = cursor is None
        since = int(now - FIRST_LOG_DAYS * 86400) if first else int(cursor) - 900
        tasks: list[dict] = []
        while True:
            page = api.tasks(node, since=since, limit=500, start=len(tasks))
            tasks += page
            if len(page) < 500 or len(tasks) >= MAX_TASKS:
                break
        # Si Proxmox ya ha tirado apuntes que no se llegaron a leer, el registro solo vale desde el más antiguo que queda.
        log_from = None
        older = len(tasks) < MAX_TASKS and api.tasks(node, until=since, limit=1)
        if not older:
            log_from = min((t["starttime"] for t in tasks), default=now)
        elif first:
            log_from = since
        with self.store.lock:
            usage = self.store.state["usage"]
            for t in tasks:
                vmid, kind = str(t.get("id") or ""), t.get("type")
                if vmid.isdigit() and (kind in rules.CHANGE_TASKS
                                       or (kind in rules.START_TASKS and rules.may_have_started(t.get("status")))):
                    usage[vmid] = max(usage.get(vmid, 0), t["starttime"])
            self.store.state["task_cursor"][node] = now
            if log_from is not None:
                self.store.state["log_from"][node] = log_from
        copies = tasks if first else tasks + api.tasks(node, typefilter="vzdump", since=int(now - 3 * 86400), limit=100)
        return any(t.get("type") == "vzdump" and (not t.get("endtime") or t["endtime"] > now - 120) for t in copies)

    # --- Decisiones ---------------------------------------------------------------

    def decision(self, m: dict) -> tuple[Decision, dict | None]:
        with self.store.lock:
            copy = rules.newest(self.copies, m["vmid"], m["name"])
            excluded, days = self.machine_settings(m["key"])
            froms = [*self.store.state["log_from"].values(), *self.store.state["away"].values()]
            d = rules.decide(excluded=excluded, running=m["running"], copy=copy,
                             last_used=self.store.state["usage"].get(str(m["vmid"])), config=m["config"],
                             log_from=max(froms) if froms else None, frequency_days=days, now=self.clock(), tz=self.tz)
            return d, copy

    def next_review(self) -> float | None:
        s = self.store.settings["schedule"]
        return rules.next_slot(self.clock(), s["time"], s["weekdays"], self.tz)

    def review_due(self) -> bool:
        with self.store.lock:
            s, state = self.store.settings["schedule"], self.store.state
            now = self.clock()
            slot = rules.last_slot(now, s["time"], s["weekdays"], self.tz)
            if state["last_review"] is None:
                state["last_review"] = now  # recién instalada: la primera revisión es la próxima programada
                self.store.save_state()
                return False
            if slot is None or state["last_review"] >= slot:
                return False
            # Si lo que faltaba era la conexión, se revisa al recuperarla aunque hayan pasado horas.
            return self.started_at <= slot or now - slot < CATCH_UP_SECONDS

    def review(self, who: str = AUTO) -> list[dict]:
        """Decide sobre todas las máquinas y pone en cola las que toquen."""
        results, queued = [], []
        cause = "revisión programada" if who == AUTO else f"«Revisar ahora», pulsado por {who}"
        with self.store.lock:
            mode = self.store.settings["mode"]
            for m in self.machines:
                d, _ = self.decision(m)
                real = self.may_act(m["vmid"], m["name"])
                results.append({"vmid": m["vmid"], "name": m["name"], "action": d.action, "reason": d.reason,
                                "simulated": not real})
                if d.action == COPY and real and self._enqueue(m, who, manual=False, protected=False, cause=cause):
                    queued.append(f"{m['name']} ({m['vmid']})")
            self.store.state["last_review"] = self.clock()
            self.store.save_state()
        copies = sum(r["action"] == COPY for r in results)
        self.store.history.add({"kind": "revisión", "result": "correcto", "mode": mode, "who": who,
                                "detail": f"{len(results)} máquinas revisadas, {copies} para copiar", "machines": results})
        if who == AUTO:
            self.store.audit(who, "revisar", detail=self.review_summary(results, queued))
        self.last_queued = queued
        self.wake.set()
        return results

    @staticmethod
    def review_summary(results: list[dict], queued: list[str]) -> str:
        return f"{len(results)} máquinas revisadas. " + (f"Puestas en cola: {', '.join(queued)}." if queued
                                                         else "Ninguna puesta en cola.")

    # --- Cola ---------------------------------------------------------------------

    def _enqueue(self, m: dict, who: str, manual: bool, protected: bool, cause: str) -> bool:
        current = self.store.state["current"]
        waiting = next((j for j in self.store.state["queue"] if j["vmid"] == m["vmid"]), None)
        if current and current["vmid"] == m["vmid"]:
            return False
        if waiting:
            if not manual and waiting["name"] == m["name"]:
                return False
            self.store.state["queue"].remove(waiting)  # la petición manual sustituye al reintento que esperaba
        self.store.state["queue"].append({"id": uuid.uuid4().hex, "vmid": m["vmid"], "name": m["name"], "who": who,
                                          "manual": manual, "protected": protected, "cause": cause, "attempt": 0, "not_before": 0,
                                          "day": datetime.fromtimestamp(self.clock(), self.tz).date().isoformat()})
        return True

    def machine(self, vmid: int) -> dict:
        m = next((x for x in self.machines if x["vmid"] == vmid), None)
        if m is None:
            raise NotAllowed("Esa máquina ya no aparece en Proxmox.")
        return m

    def copy_now(self, vmid: int, who: str, protected: bool = False) -> None:
        with self.store.lock:
            m = self.machine(vmid)
            if not self.may_act(m["vmid"], m["name"]):
                raise NotAllowed("La app está en modo simulación para esta máquina, así que no se copia.")
            if not self._enqueue(m, who, manual=True, protected=protected,
                                 cause=f"«Copiar ahora», pulsado por {who}"):
                raise NotAllowed("Esa máquina ya se está copiando.")
            self.store.save_state()
        self.wake.set()

    def configure_machine(self, vmid: int, excluded: bool, days: int | None) -> tuple[str, bool]:
        """Guarda los ajustes de una máquina. Al excluirla, sale de la cola la copia automática que esperaba:
        si no, bastaría con volver a incluirla para que empezase fuera de su hora."""
        with self.store.lock:
            m = self.machine(vmid)
            old = self.store.settings["machines"].get(m["key"], {})
            self.store.settings["machines"][m["key"]] = {"excluded": excluded, "frequency_days": days}
            self.store.save_settings()
            queue = self.store.state["queue"]
            stay = [j for j in queue if not excluded or j["manual"] or key_of(j["vmid"], j["name"]) != m["key"]]
            removed = len(stay) < len(queue)
            if removed:
                self.store.state["queue"] = stay
                self.store.save_state()

        def yes(v):
            return "sí" if v else "no"

        def every(v):
            return rules.days_text(v) if v else "la general"
        changes = [f"{label}: {before} → {after}" for label, before, after in (
            ("excluida", yes(old.get("excluded")), yes(excluded)),
            ("frecuencia", every(old.get("frequency_days")), every(days))) if before != after]
        if removed:
            changes.append("quitada de la cola la copia que esperaba")
        return "; ".join(changes) or "sin cambios", removed

    def unqueue(self, job_id: str) -> str:
        with self.store.lock:
            job = next((j for j in self.store.state["queue"] if j["id"] == job_id), None)
            if job is None:
                raise NotAllowed("Esa copia ya no está en la cola.")
            self.store.state["queue"].remove(job)
            self.store.save_state()
            return f"Esperaba por: {job.get('cause') or 'petición anterior'}"

    def cancel_current(self) -> str:
        with self.store.lock:
            current = self.store.state["current"]
            if not current or not current.get("upid"):
                raise NotAllowed("No hay ninguna copia en marcha que se pueda cancelar.")
            current["cancelled"] = True
            self.store.save_state()
            node, upid = current["node"], current["upid"]
        self.client().stop_task(node, upid)
        return f"Tarea de Proxmox: {upid}"

    def take_job(self) -> dict | None:
        with self.store.lock:
            now = self.clock()
            job = next((j for j in self.store.state["queue"] if j["not_before"] <= now), None)
            if job is None or self.store.state["current"]:
                return None
            self.store.state["queue"].remove(job)
            self.store.state["current"] = {"node": None, "upid": None, **job, "started": now}
            self.store.save_state()
            return self.store.state["current"]

    def _set(self, current: dict, **values) -> None:
        with self.store.lock:
            current.update(values)
            self.store.save_state()

    # --- Copiar ---------------------------------------------------------------------

    def run_job(self, current: dict) -> None:
        """Hace una copia de principio a fin, o retoma la que quedó a medias."""
        try:
            outcome = self._copy(current)
        except WriteBlocked as e:
            outcome = {"result": "cancelada", "detail": str(e)}
        except ProxmoxError as e:
            outcome = {"result": "error", "detail": str(e)}
        except Exception as e:
            log.exception("Fallo inesperado al copiar")
            outcome = {"result": "error", "detail": f"Fallo inesperado de la app ({type(e).__name__})"}
        if self.stop.is_set() and outcome is None:
            return  # la app se está cerrando: la tarea sigue en Proxmox y se retoma al volver
        if current.get("cancelled") and outcome["result"] == "error":
            outcome = {"result": "cancelada", "detail": "Cancelada desde el panel."}
        self._finish(current, outcome)

    def _copy(self, cur: dict) -> dict | None:
        """Pide la copia, o reconoce la que ya se pidió en un intento anterior o antes de un reinicio."""
        with self.store.lock:
            storage = cur.get("storage") or self.store.settings["proxmox"]["storage"]
        # `requested` dice en qué intento se pidió; si fue en otro, solo se mira si aquella copia sí se hizo.
        retrying = bool(cur.get("requested")) and cur["requested"] != cur["attempt"] + 1
        if cur.get("requested") and not cur["upid"]:
            # Se pidió la copia, pero no llegó la respuesta: puede que Proxmox la tenga en marcha.
            self._set(cur, upid=self._find_lost_task(cur))
        copy = status = None
        if cur["upid"]:
            status = self._wait_task(cur["node"], cur["upid"])
            if status is None:
                return None
            if self._good(status):
                copy = self._find_new_copy(cur, storage, 0 if retrying else FILE_WAIT_SECONDS)
            elif not retrying:
                raise ProxmoxError(f"La copia ha fallado en Proxmox: {status}")
        if copy is None:
            if cur["upid"] and not retrying:
                raise ProxmoxError("Proxmox dice que terminó, pero la copia no aparece en el almacenamiento")
            self._set(cur, **{k: None for k in TRACE})
            with self.store.lock:
                storage = self.store.settings["proxmox"]["storage"]
            skipped = self._request(cur, storage)
            if skipped:
                return skipped
            status = self._wait_task(cur["node"], cur["upid"])
            if status is None:
                return None
            if not self._good(status):
                raise ProxmoxError(f"La copia ha fallado en Proxmox: {status}")
            copy = self._find_new_copy(cur, storage, FILE_WAIT_SECONDS)
            if copy is None:
                raise ProxmoxError("Proxmox dice que terminó, pero la copia no aparece en el almacenamiento")
        self._date_note(cur, storage, copy)
        return self._record(cur, copy, status)

    def _date_note(self, cur: dict, storage: str, copy: dict) -> None:
        """Completa la nota con la hora que Proxmox registró para la copia. Si no se puede, la copia vale igual."""
        if not copy.get("ctime"):
            return
        notes = f"{cur['name']}, {cur['vmid']}, {rules.note_time(copy['ctime'], self.tz)}"
        try:
            self.client().set_notes(cur["node"], storage, copy["volid"], notes, cur["vmid"], cur["name"])
        except (ProxmoxError, WriteBlocked) as e:
            log.warning("No se ha podido poner la hora en la nota de %s: %s", copy["volid"], e)

    @staticmethod
    def _good(status: str) -> bool:
        return status == "OK" or status.startswith("WARNINGS")

    def _record(self, cur: dict, copy: dict, status: str) -> dict:
        with self.store.lock:
            info = {"name": cur["name"], "time": cur["reference"], "running": cur["running"], "day": cur.get("day"),
                    "config": cur.get("config"), "ours": True, "authorized": True, "warned": status != "OK"}
            self.store.state["copies"][copy["volid"]] = info
            self.copies = [c for c in self.copies if c["volid"] != copy["volid"]] + [{
                "volid": copy["volid"], "node": cur["node"], "vmid": cur["vmid"], "size": copy["size"],
                "protected": bool(copy.get("protected")), "notes": "", "recorded": self.clock(), **info}]
            self.store.save_state()
        out = {"volid": copy["volid"], "size": copy["size"], "deleted": []}
        if status != "OK":
            return {**out, "result": "aviso", "detail": f"Copia hecha, pero Proxmox avisa de algo ({status}). "
                                                        "No se ha borrado la anterior; mira su registro."}
        deleted, problems = self.clean(copy["volid"])
        if problems:
            return {**out, "deleted": deleted, "result": "aviso",
                    "detail": "Copia hecha, pero no se ha podido borrar la anterior: " + "; ".join(problems)}
        return {**out, "deleted": deleted, "result": "correcto", "detail": "Copia hecha y comprobada."}

    def _request(self, cur: dict, storage: str) -> dict | None:
        self.ensure_fresh()  # si falla, lo que sigue lo explica
        api = self.client()
        reference = self.clock()
        guest = next((r for r in api.resources() if r.get("type") in ("qemu", "lxc") and r["vmid"] == cur["vmid"]), None)
        if guest is None:
            return {"result": "cancelada", "detail": "La máquina ya no existe en Proxmox."}
        name = guest.get("name") or rules.config_name({}, guest["type"], cur["vmid"])
        if name != cur["name"]:
            self._set(cur, name=name)  # se ha renombrado mientras esperaba: se copia con su nombre de ahora
        if not cur["manual"] and self.machine_settings(key_of(cur["vmid"], name))[0]:
            return {"result": "cancelada", "detail": "La máquina se ha excluido."}
        self._guard(cur["vmid"], name)
        if guest.get("lock"):
            raise ProxmoxError(f"La máquina está ocupada en Proxmox ({guest['lock']})")
        node = guest["node"]
        if not any(s["storage"] == storage and s.get("active") for s in api.storages(node)):
            raise ProxmoxError(f"El almacenamiento «{storage}» no está conectado")
        options = rules.config_options(api.config(node, guest["type"], cur["vmid"]))
        before = [b["volid"] for b in api.backups(node, storage)]
        self._set(cur, node=node, storage=storage, reference=reference,
                  running=api.is_running(node, guest["type"], cur["vmid"]),
                  config=options, before=before, requested=cur["attempt"] + 1)
        try:
            upid = api.start_backup(node, cur["vmid"], name, storage, cur["protected"])
        except ProxmoxError as e:
            if e.status is not None:
                raise
            # Sin respuesta no se sabe si Proxmox recibió la orden: se busca antes de darla por perdida.
            self.sleep(10)
            upid = self._find_lost_task(cur)
            if not upid:
                raise
        self._set(cur, upid=upid)
        self.store.audit(cur["who"], "empezar copia", vmid=cur["vmid"], name=cur["name"],
                         detail=f"Motivo: {cur.get('cause') or 'petición anterior'}. Intento {cur['attempt'] + 1}. "
                                f"Almacenamiento: {storage}. Tarea de Proxmox: {upid}")
        return None

    def _find_lost_task(self, cur: dict) -> str | None:
        api = self.client()
        with self.store.lock:
            user = self.store.settings["proxmox"]["token_id"]
        for t in api.tasks(cur["node"], typefilter="vzdump", since=int(cur["reference"]) - 5, limit=50):
            if str(t.get("id")) == str(cur["vmid"]) and t.get("user") in (user, user.split("!")[0]):
                return t["upid"]
        return None

    def _wait_task(self, node: str, upid: str) -> str | None:
        """Espera sin límite: una copia grande puede tardar horas, y un corte entre app y Proxmox no la detiene."""
        refusals = 0
        while not self.stop.is_set():
            try:
                # El cliente se pide cada vez: la conexión se puede haber corregido en Ajustes mientras tanto.
                t = self.client().task_status(node, upid)
                refusals = 0
                if t.get("status") == "stopped":
                    return t.get("exitstatus") or "terminó sin decir el resultado"
            except ProxmoxError as e:
                refusals += e.status is not None
                if refusals >= 60:  # Proxmox contesta, pero ya no sabe nada de esa tarea
                    raise ProxmoxError(f"No se puede saber cómo terminó la tarea. {e}") from None
            self.sleep(5)
        return None

    def _find_new_copy(self, cur: dict, storage: str, wait: float) -> dict | None:
        """Busca el archivo que ha dejado la tarea. Ni un corte breve ni un almacenamiento lento dan la copia por perdida."""
        limit = self.clock() + wait
        while not self.stop.is_set():
            try:
                expected = rules.archive_in_log(self.client().task_log(cur["node"], cur["upid"]))
                for b in self.client().backups(cur["node"], storage):
                    fresh = b["volid"] not in cur["before"] and b.get("vmid") == cur["vmid"] and (b.get("size") or 0) > 0
                    if fresh and (expected is None or b["volid"].rsplit("/", 1)[-1] == expected):
                        return b
            except ProxmoxError as e:
                if self.clock() >= limit:
                    raise ProxmoxError(f"La copia terminó, pero no se ha podido comprobar. {e}") from None
            if self.clock() >= limit:
                return None
            self.sleep(10)
        raise ProxmoxError("La app se está cerrando")

    # --- Borrar -----------------------------------------------------------------------

    def _may_delete(self, c: dict) -> bool:
        with self.store.lock:
            return c["ours"] or c["authorized"] or self.store.settings["manage_external"]

    def surplus(self) -> list[dict]:
        """Copias que sobran ahora mismo. Las de máquinas eliminadas o renombradas no sobran nunca."""
        with self.store.lock:
            out = []
            for m in self.machines:
                keep = rules.replacement(self.copies, m["vmid"], m["name"])
                if keep:
                    out += rules.superseded(self.copies, keep, self.store.settings["keep_previous"])
            return sorted(out, key=lambda c: (c["vmid"], c["time"]))

    def clean(self, keep_volid: str, only: set[str] | None = None) -> tuple[list[str], list[str]]:
        """Borra lo que sobra al existir `keep_volid`, o solo las de `only`. Relee la lista antes de cada borrado."""
        with self.store.lock:
            storage = self.store.settings["proxmox"]["storage"]
        deleted: list[str] = []
        problems: list[str] = []
        failed: set[str] = set()
        while True:
            try:
                api = self.client()
                nodes = [r["node"] for r in api.resources() if r.get("type") == "node" and r.get("status") == "online"]
                _, copies = self._list_copies(api, nodes, storage)
            except ProxmoxError as e:
                return deleted, problems + [str(e)]
            with self.store.lock:
                previous = self.store.settings["keep_previous"]
            keep = next((c for c in copies if c["volid"] == keep_volid), None)
            if keep is None:
                return deleted, problems + ["la copia nueva ya no aparece en el almacenamiento"]
            todo = [c for c in rules.superseded(copies, keep, previous)
                    if self._may_delete(c) and c["volid"] not in failed and (only is None or c["volid"] in only)]
            if not todo:
                return deleted, problems
            c = todo[0]
            failed.add(c["volid"])  # como mucho un intento por copia
            try:
                self._delete(api, c, storage)
                deleted.append(c["volid"])
                self.store.audit(AUTO, "borrar copia", c["volid"], vmid=c["vmid"], name=c["name"],
                                 detail=f"Era del {rules.when(c['time'], self.tz)}. Sustituida por {keep_volid}")
            except (ProxmoxError, WriteBlocked) as e:
                problems.append(str(e))
                self.store.audit(AUTO, "borrar copia", c["volid"], "error", str(e),
                                 vmid=c["vmid"], name=c["name"])

    def _delete(self, api: Proxmox, c: dict, storage: str) -> None:
        upid = api.delete_backup(c["node"], storage, c["volid"], c["vmid"], c["name"])
        if upid:
            status = self._wait_task(c["node"], upid)
            if status != "OK":
                raise ProxmoxError(f"Proxmox no ha podido borrarla: {status or 'la app se está cerrando'}")

    def copy_by_volid(self, volid: str) -> dict:
        c = next((c for c in self.copies if c["volid"] == volid), None)
        if c is None:
            raise NotAllowed("Esa copia ya no aparece en el almacenamiento.")
        return c

    def _panel_guard(self, c: dict) -> None:
        if not self.may_act(c["vmid"], c["name"]):
            raise NotAllowed("La app está en modo simulación para esta máquina, así que no se toca la copia.")

    def delete_by_hand(self, volid: str) -> None:
        c = self.copy_by_volid(volid)
        self._panel_guard(c)
        if c["protected"]:
            raise NotAllowed("Está protegida. Quítale antes la protección.")
        with self.store.lock:
            storage = self.store.settings["proxmox"]["storage"]
        self._delete(self.client(), c, storage)
        self.refresh()

    def protect(self, volid: str, protected: bool) -> None:
        c = self.copy_by_volid(volid)
        self._panel_guard(c)
        with self.store.lock:
            storage = self.store.settings["proxmox"]["storage"]
        self.client().set_protected(c["node"], storage, volid, protected, c["vmid"], c["name"])
        self.refresh()

    def authorize(self, volids: list[str]) -> list[str]:
        """Permiso para borrar copias concretas que no hizo la app. Solo valen las que ahora sobran."""
        with self.store.lock:
            chosen = [c["volid"] for c in self.surplus() if c["volid"] in volids and self.may_act(c["vmid"], c["name"])]
            if not chosen:
                return []
            self._clean_after = 0.0
            for v in chosen:
                self.store.state["copies"].setdefault(v, {})["authorized"] = True
                self.copy_by_volid(v)["authorized"] = True
                self.store.state["to_delete"][v] = 0
            self.store.save_state()
        self.wake.set()
        return chosen

    def clean_authorized(self) -> None:
        """Borra exactamente las copias antiguas que se han autorizado en el panel, y ninguna más."""
        if not self.ensure_fresh():
            self._clean_after = self.clock() + 300
            return
        with self.store.lock:
            asked = self.store.state["to_delete"]
            groups: dict[str, set[str]] = {}
            for c in self.surplus():
                if c["volid"] in asked and self.may_act(c["vmid"], c["name"]):
                    keep = rules.replacement(self.copies, c["vmid"], c["name"])
                    groups.setdefault(keep["volid"], set()).add(c["volid"])
            wanted = set().union(*groups.values())
            for v in [v for v in asked if v not in wanted]:  # ya no existen, o han dejado de sobrar
                self._forget_permission(v)
        for keep_volid, volids in groups.items():
            keep = self.copy_by_volid(keep_volid)
            deleted, problems = self.clean(keep_volid, volids)
            with self.store.lock:
                for v in volids:
                    asked[v] = asked.get(v, 0) + 1
                    if v in deleted:
                        del asked[v]
                    elif asked[v] >= DELETE_TRIES:
                        self._forget_permission(v)  # vuelve a salir en el panel para que decida la persona
            self.store.history.add({"kind": "limpieza", "vmid": keep["vmid"], "name": keep["name"], "deleted": deleted,
                                    "result": "aviso" if problems else "correcto",
                                    "detail": "; ".join(problems) or f"{len(deleted)} copias antiguas borradas"})
        with self.store.lock:
            self._clean_after = self.clock() + 3600 if asked else 0
            self.store.save_state()
        self.refresh()

    def _forget_permission(self, volid: str) -> None:
        self.store.state["to_delete"].pop(volid, None)
        info = self.store.state["copies"].get(volid)
        if info and not info.get("ours"):
            info["authorized"] = False

    # --- Terminar ---------------------------------------------------------------------

    def _finish(self, cur: dict, out: dict) -> None:
        now = self.clock()
        label = f"{cur['name']} ({cur['vmid']})"
        retry_at = None
        with self.store.lock:
            delays = self.store.settings["retry_minutes"]
            if out["result"] == "error" and cur["attempt"] < len(delays):
                retry_at = now + delays[cur["attempt"]] * 60
                self.store.state["queue"].append({
                    **{k: cur[k] for k in ("id", "vmid", "name", "who", "manual", "protected", "day")}, "cause": cur.get("cause"),
                    # Para reconocer en el siguiente intento una copia que en realidad sí se hizo.
                    **{k: cur.get(k) for k in TRACE},
                    "attempt": cur["attempt"] + 1, "not_before": retry_at})
            self.store.state["current"] = None
            self.store.save_state()
        self.store.history.add({"kind": "copia", "vmid": cur["vmid"], "name": cur["name"], "who": cur["who"],
                                "attempt": cur["attempt"] + 1, "started": cur["started"], "ended": now,
                                "retry_at": retry_at, **out})
        facts = [out["detail"].rstrip(".")]
        if out.get("volid"):
            facts.append(f"{out['size'] / 1e9:.1f} GB en {max(1, round((now - cur['started']) / 60))} min")
        facts.append(f"Copias anteriores borradas: {len(out['deleted'])}" if out.get("deleted") else "No se ha borrado ninguna copia")
        if retry_at:
            facts.append(f"Se reintenta el {rules.when(retry_at, self.tz)}")
        self.store.audit(cur["who"], "terminar copia", out.get("volid", ""), out["result"], ". ".join(facts),
                         vmid=cur["vmid"], name=cur["name"])
        if out["result"] == "correcto":
            minutes = max(1, round((now - cur["started"]) / 60))
            self.notifier.send(f"✅ {label}: copia hecha en {minutes} min, {out['size'] / 1e9:.1f} GB."
                               + (f" Copias anteriores borradas: {len(out['deleted'])}." if out["deleted"] else ""))
        elif out["result"] == "aviso":
            self.notifier.send(f"⚠️ {label}: {out['detail']}")
        elif out["result"] == "error" and cur["attempt"] == 0 and retry_at:
            self.notifier.send(f"❌ {label}: {out['detail']}. Lo reintento a las "
                               f"{rules.when(retry_at, self.tz)[-5:]}. No se ha borrado nada.")
        elif out["result"] == "error" and not retry_at:
            self.notifier.send(f"🛑 {label}: han fallado todos los intentos. {out['detail']}. "
                               "Se conserva la copia anterior, si la había.")
        self.refresh()

    # --- Hilos ------------------------------------------------------------------------

    def monitor_once(self) -> None:
        """Si toca la revisión programada, lee Proxmox y revisa. Si no toca, no lee nada."""
        if self.configured() and self.review_due() and self.refresh(names=True):
            self.review()

    def work_once(self) -> bool:
        """Una vuelta de trabajo. Devuelve True si ha hecho algo."""
        with self.store.lock:
            current = self.store.state["current"]
            cleaning = self.store.state["to_delete"] and self.clock() >= self._clean_after
        if not self.configured():
            return False
        if not current and cleaning:
            self.clean_authorized()
            return True
        current = current or self.take_job()
        if not current:
            return False
        self.run_job(current)
        return True

    def _loop(self, step, pause: float) -> None:
        while not self.stop.is_set():
            busy = False
            try:
                busy = step()
            except Exception:
                log.exception("Fallo inesperado")
            if not busy:
                self.wake.clear()
                (self.stop if step == self._monitor_step else self.wake).wait(pause)

    def _monitor_step(self) -> None:
        now = self.clock()
        if now - self._last_prune >= 86400:
            self._last_prune = now
            self.store.prune_logs()
        if now - self._last_try >= RETRY_READ_SECONDS and self.configured() and self.review_due():
            self._last_try = now
            self.monitor_once()

    def start(self) -> None:
        for step, pause in ((self._monitor_step, 5), (self.work_once, 5)):
            threading.Thread(target=self._loop, args=(step, pause), daemon=True, name=step.__name__).start()

    def close(self) -> None:
        self.stop.set()
        self.wake.set()
