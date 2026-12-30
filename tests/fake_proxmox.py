"""Un Proxmox de mentira: habla HTTPS como la API real, pero todo está en memoria.

`python tests/fake_proxmox.py` lo deja funcionando para probar el panel sin tocar nada de verdad.
"""

import json
import re
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

TOKEN_ID, TOKEN = "copias@pve!app", "11111111-2222-3333-4444-555555555555"
NODE, STORAGE = "pve", "nube"


class FakeProxmox:
    def __init__(self, clock=time.time, task_seconds=0.0):
        self.clock = clock
        self.task_seconds = task_seconds
        self.lock = threading.RLock()
        self.guests: dict[int, dict] = {}
        self.backups: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.storage_active = True
        self.privs = {"/vms": ["VM.Audit", "VM.Backup"], "/nodes": ["Sys.Audit"],
                      f"/storage/{STORAGE}": ["Datastore.Audit", "Datastore.AllocateSpace"]}
        self.storage_type, self.storage_shared = "cifs", 1
        self.fail_next: list[str] = []  # resultados con los que terminarán las próximas copias
        self.lose_response = False  # la copia se lanza, pero la respuesta se pierde
        self.hide_new = 0  # listados en los que la copia nueva aún no aparece
        self.missing_file = False  # la tarea dice OK, pero no deja archivo
        self.fail_delete = False
        self.fail_notes = False
        self.start_delay = 0  # lo que tarda en empezar una copia desde que se le pide
        self.down = False
        self.break_paths = []  # rutas que cortan la conexión
        self.stale = {}  # máquinas que la lista general enseña encendidas aunque ya no lo estén
        self.counter = 0
        self._serve()

    # --- Preparar escenas -------------------------------------------------

    def guest(self, vmid, name, kind="qemu", running=False, **config):
        base = {"cores": 2, "memory": 2048, ("hostname" if kind == "lxc" else "name"): name}
        self.guests[vmid] = {"vmid": vmid, "name": name, "type": kind, "running": running, "config": {**base, **config}}

    def backup(self, vmid, ago_days, name=None, size=5_000_000_000, protected=False, running=False, config=None, log=True):
        """Una copia hecha hace días por la tarea programada de Proxmox."""
        g = self.guests.get(vmid, {"type": "qemu", "config": {"name": name}})
        ctime = int(self.clock() - ago_days * 86400)
        key = "hostname" if g["type"] == "lxc" else "name"
        config = {**g["config"], **(config or {}), **({key: name} if name else {})}
        volid = self._volid(g["type"], vmid, ctime)
        self.backups[volid] = {"volid": volid, "vmid": vmid, "ctime": ctime, "size": size, "protected": protected,
                               "config": config, "notes": config.get(key), "content": "backup", "format": "vma.zst"}
        if log:
            self.task("vzdump", vmid, ctime - 1, 60, log=self._log(vmid, g["type"], running, volid))
        return volid

    def task(self, kind, vmid="", start=None, seconds=1, status="OK", user="root@pam", log=()):
        with self.lock:
            self.counter += 1
            start = int(self.clock() if start is None else start)
            upid = f"UPID:{NODE}:{self.counter:08X}:0001:{start:08X}:{kind}:{vmid}:{user}:"
            self.tasks[upid] = {"upid": upid, "type": kind, "id": str(vmid), "user": user, "node": NODE,
                                "starttime": start, "end": start + seconds, "result": status, "log": list(log)}
            return upid

    def start(self, vmid, ago=0, minutes=0):
        """Encendida hace `ago` segundos; si `minutes`, ya se apagó."""
        self.task("vzstart" if self.guests[vmid]["type"] == "lxc" else "qmstart", vmid, self.clock() - ago)
        self.guests[vmid]["running"] = not minutes

    @staticmethod
    def _log(vmid, kind, running, volid):
        return [f"INFO: starting new backup job: vzdump {vmid}", f"INFO: Starting Backup of VM {vmid} ({kind})",
                f"INFO: status = {'running' if running else 'stopped'}",
                f"INFO: creating vzdump archive '/mnt/pve/{STORAGE}/dump/{volid.split('/')[-1]}'"]

    @staticmethod
    def _volid(kind, vmid, ctime):
        stamp = time.strftime("%Y_%m_%d-%H_%M_%S", time.localtime(ctime))
        return f"{STORAGE}:backup/vzdump-{kind}-{vmid}-{stamp}.{'tar' if kind == 'lxc' else 'vma'}.zst"

    def wrote(self):
        return [c for c in self.calls if c[0] != "GET"]

    # --- API ----------------------------------------------------------------

    def _task_out(self, t):
        done = self.clock() >= t["end"]
        if done and t.get("on_done"):
            t.pop("on_done")()
        return done

    def handle(self, method, path, q):
        with self.lock:
            for t in self.tasks.values():
                self._task_out(t)
            if path == "/version":
                return {"version": "9.3.1"}
            if path == "/access/permissions":
                return {q["path"]: {p: 1 for p in self.privs.get(q["path"], [])}}
            if path == "/cluster/resources":
                busy = {int(t["id"]) for t in self.tasks.values() if t.get("on_done")}
                return [{"type": "node", "node": NODE, "status": "online"}][:len(self.privs["/nodes"])] + [
                    {"type": g["type"], "vmid": v, "name": g["name"], "node": NODE,
                     # Igual que el Proxmox real: una máquina apagada parece encendida mientras se copia.
                     "status": "running" if g["running"] or self.stale.get(v, 0) > self.clock() or (v in busy and g["type"] == "qemu") else "stopped",
                     **({"lock": "backup"} if v in busy else {"lock": g["lock"]} if g.get("lock") else {})}
                    for v, g in self.guests.items()]
            m = re.fullmatch(r"/nodes/pve/(qemu|lxc)/(\d+)/status/current", path)
            if m:
                g = self.guests[int(m[2])]
                return {"status": "running" if g["running"] else "stopped", "vmid": int(m[2])}
            m = re.fullmatch(r"/nodes/pve/(qemu|lxc)/(\d+)/config", path)
            if m:
                pending = {} if q.get("current") == "1" else self.guests[int(m[2])].get("pending", {})
                return {**self.guests[int(m[2])]["config"], **pending, "digest": "x", "description": "nota"}
            if path == "/nodes/pve/storage":
                return [{"storage": STORAGE, "type": self.storage_type, "shared": self.storage_shared, "active": int(self.storage_active),
                         "content": "backup"}]
            base = f"/nodes/pve/storage/{STORAGE}/content"
            if path == base:
                if not self.storage_active:
                    raise ApiError(500, "storage 'nube' is not online")
                hidden = set()
                if self.hide_new > 0:
                    self.hide_new -= 1
                    hidden = {v for v, b in self.backups.items() if b.get("fresh")}
                return [{k: v for k, v in b.items() if k not in ("config", "fresh")}
                        for b in self.backups.values() if b["volid"] not in hidden]
            if path.startswith(base + "/"):
                return self._volume(method, unquote(path[len(base) + 1:]), q)
            if path == "/nodes/pve/vzdump/extractconfig":
                c = self.backups[q["volume"]]["config"]
                if c is None:
                    raise ApiError(500, "unable to extract configuration")
                return "#nota\n" + "\n".join(f"{k}: {v}" for k, v in c.items()) + "\n[antes]\ncores: 99\n"
            if path == "/nodes/pve/vzdump":
                return self._vzdump(q)
            if path == "/nodes/pve/tasks":
                out = [t for t in self.tasks.values()
                       if t["starttime"] >= int(q.get("since", 0)) and t["starttime"] <= int(q.get("until", 1 << 40))
                       and q.get("typefilter", t["type"]) == t["type"]]
                out.sort(key=lambda t: -t["starttime"])
                first = int(q.get("start", 0))
                return [{**{k: t[k] for k in ("upid", "type", "id", "user", "node", "starttime")},
                         **({"endtime": t["end"], "status": t["result"]} if self._task_out(t) else {})}
                        for t in out[first:first + int(q.get("limit", 50))]]
            m = re.fullmatch(r"/nodes/pve/tasks/([^/]+)(/status|/log)?", path)
            if m:
                t = self.tasks.get(unquote(m[1]))
                if not t:
                    raise ApiError(500, "no such task")
                if method == "DELETE":
                    t.update(end=self.clock(), result="unexpected status")
                    t.pop("on_done", None)
                    return None
                if m[2] == "/log":
                    first = int(q.get("start", 0))
                    return [{"n": i + 1, "t": x} for i, x in enumerate(t["log"])][first:first + int(q.get("limit", 50))]
                return {"status": "stopped", "exitstatus": t["result"]} if self._task_out(t) else {"status": "running"}
            raise ApiError(501, f"no implementado: {path}")

    def _volume(self, method, volid, q):
        b = self.backups.get(volid)
        if not b:
            raise ApiError(500, "volume does not exist")
        if method == "PUT":
            if "protected" in q:
                b["protected"] = q["protected"] == "1"
            if "notes" in q:
                if self.fail_notes:
                    raise ApiError(403, "Permission check failed")
                b["notes"] = q["notes"]
            return None
        if b["protected"]:
            raise ApiError(500, "can't remove protected backup")
        if self.fail_delete:
            return self.task("imgdel", "", status="unable to unlink", user=TOKEN_ID)
        del self.backups[volid]
        return self.task("imgdel", "", user=TOKEN_ID)

    def _vzdump(self, q):
        vmid = int(q["vmid"])
        g = self.guests[vmid]
        asked = int(self.clock())
        now = asked + self.start_delay
        volid = self._volid(g["type"], vmid, now)
        while volid in self.backups:
            now += 1
            volid = self._volid(g["type"], vmid, now)
        notes = q.get("notes-template", "").replace("{{guestname}}", g["name"]).replace("{{vmid}}", str(vmid))
        result = self.fail_next.pop(0) if self.fail_next else "OK"
        upid = self.task("vzdump", vmid, asked, self.start_delay + self.task_seconds, result, TOKEN_ID,
                         self._log(vmid, g["type"], g["running"], volid))

        def finish():
            self.stale[vmid] = self.clock() + 10
            if (result == "OK" or result.startswith("WARN")) and not self.missing_file:
                self.backups[volid] = {"volid": volid, "vmid": vmid, "ctime": now, "size": 4_000_000_000, "fresh": True,
                                       "protected": q.get("protected") == "1", "config": dict(g["config"]),
                                       "notes": notes, "content": "backup", "format": "vma.zst"}
            if q.get("remove", "1") != "0":  # lo que haría Proxmox si la app no lo desactivara
                for v in [v for v, b in self.backups.items() if b["vmid"] == vmid and v != volid]:
                    del self.backups[v]
        self.tasks[upid]["on_done"] = finish
        self._task_out(self.tasks[upid])
        if self.lose_response:
            self.lose_response = False
            raise ConnectionAbortedError
        return upid

    # --- Servidor ---------------------------------------------------------------

    def _serve(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *a):
                pass

            def _any(self):
                url = urlsplit(self.path)
                raw = url.query
                if self.command in ("POST", "PUT"):
                    raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                q = {k: v[0] for k, v in parse_qs(raw).items()}
                path = url.path.removeprefix("/api2/json")
                status, reason, data = 200, "OK", None
                try:
                    if fake.down or any(x in unquote(self.path) for x in fake.break_paths):
                        raise ConnectionAbortedError
                    if self.headers.get("Authorization") != f"PVEAPIToken={TOKEN_ID}={TOKEN}":
                        raise ApiError(401, "authentication failure")
                    fake.calls.append((self.command, unquote(path), q))
                    data = fake.handle(self.command, path, q)
                except ApiError as e:
                    status, reason = e.args
                except ConnectionAbortedError:
                    self.close_connection = True
                    return
                body = json.dumps({"data": data}).encode()
                self.send_response(status, reason)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _any

        self.cert_pem, keyfile = certificate()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(keyfile)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ApiError(Exception):
    pass


_cert = None


def certificate(fresh=False):
    """Certificado firmado por una autoridad propia, como el que trae Proxmox."""
    global _cert
    if _cert is None or fresh:
        d = Path(tempfile.mkdtemp(prefix="pve-falso-"))
        run = lambda *a: subprocess.run(["openssl", *a], check=True, capture_output=True, cwd=d)
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "30",
            "-subj", "/CN=Proxmox Virtual Environment")
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=pve.local")
        run("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "leaf.pem", "-days", "30")
        pem = (d / "leaf.pem").read_text()
        (d / "both.pem").write_text(pem + (d / "leaf.key").read_text())
        result = pem, str(d / "both.pem")
        if fresh:
            return result
        _cert = result
    return _cert


def demo(fake: FakeProxmox) -> None:
    fake.guest(100, "servidor-web", running=True)
    fake.guest(101, "windows-pruebas")
    fake.guest(102, "nginx", kind="lxc", running=True)
    fake.guest(103, "juegos")
    fake.guest(104, "archivo-antiguo")
    fake.task("aptupdate", start=fake.clock() - 200 * 86400)
    fake.backup(100, 9, running=True)
    fake.backup(101, 3)
    fake.start(101, ago=86400, minutes=40)
    fake.backup(102, 2, running=True)
    fake.backup(104, 1)
    fake.backup(104, 12)
    fake.backup(104, 40, protected=True)
    fake.backup(110, 60, name="maquina-eliminada")


if __name__ == "__main__":
    f = FakeProxmox(task_seconds=20)
    demo(f)
    print(f"Proxmox de mentira en 127.0.0.1:{f.port}\nToken: {TOKEN_ID}\nClave: {TOKEN}\nCtrl+C para terminar.")
    threading.Event().wait()
