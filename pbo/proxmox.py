"""Cliente mínimo de la API de Proxmox VE. Solo contiene las llamadas que la app necesita."""

import hashlib
import ssl
from typing import Callable
from urllib.parse import quote

import httpx


class ProxmoxError(Exception):
    """Fallo al hablar con Proxmox, explicado para una persona."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class WriteBlocked(Exception):
    """La app está en modo simulación (o en prueba) y no puede tocar esa máquina."""


def fetch_certificate(host: str, port: int) -> str:
    try:
        return ssl.get_server_certificate((host, port), timeout=10)
    except (OSError, ValueError) as e:
        raise ProxmoxError(f"No se puede leer el certificado de {host}:{port} ({e})") from None


def fingerprint(pem: str) -> str:
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _tls_context(cert_pem: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if cert_pem:
        # Solo vale exactamente el certificado que el usuario ha dado por bueno.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        ctx.load_verify_locations(cadata=cert_pem)
    return ctx


class Proxmox:
    def __init__(self, host: str, port: int, token_id: str, token: str, tls: str, cert_pem: str,
                 guard: Callable[[int, str], None], timeout: float = 30):
        if tls == "huella" and not cert_pem:
            raise ProxmoxError("Falta confirmar la huella del certificado de Proxmox en Ajustes")
        self.guard = guard
        self.http = httpx.Client(
            base_url=f"https://{host}:{port}/api2/json",
            headers={"Authorization": f"PVEAPIToken={token_id}={token}"},
            verify=_tls_context(cert_pem if tls == "huella" else ""),
            timeout=httpx.Timeout(timeout, read=120),
            trust_env=False,
        )

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, path: str, **kw):
        try:
            r = self.http.request(method, path, **kw)
        except httpx.HTTPError as e:
            text = str(e)
            if "CERTIFICATE_VERIFY_FAILED" in text:
                raise ProxmoxError("El certificado de Proxmox no es el que confirmaste. "
                                   "Revisa la huella en Ajustes") from None
            raise ProxmoxError(f"No hay conexión con Proxmox ({type(e).__name__})") from None
        if r.status_code == 401:
            raise ProxmoxError("Proxmox rechaza el token: puede estar mal escrito, borrado o caducado", 401)
        if r.status_code == 403:
            raise ProxmoxError(f"Al usuario de Proxmox le falta un permiso ({r.reason_phrase})", 403)
        if r.status_code >= 400:
            detail = r.reason_phrase
            try:
                errors = r.json().get("errors")
                if errors:
                    detail += " " + "; ".join(f"{k}: {v}" for k, v in errors.items())
            except (ValueError, AttributeError):
                pass
            raise ProxmoxError(f"Proxmox responde con un error: {detail}", r.status_code)
        try:
            return r.json().get("data")
        except (ValueError, AttributeError):
            raise ProxmoxError("Proxmox ha dado una respuesta que no se entiende") from None

    def _get(self, path: str, /, _timeout: float | None = None, **params):
        extra = {"timeout": _timeout} if _timeout else {}
        return self._call("GET", path, params=params, **extra)

    # --- Lectura -----------------------------------------------------------

    def version(self) -> str:
        return self._get("/version").get("version", "?")

    def missing(self, path: str, needed: list[str]) -> list[str]:
        """Permisos de `needed` que le faltan a este token en `path`."""
        have = (self._get("/access/permissions", path=path) or {}).get(path) or {}
        return [p for p in needed if p not in have]

    def resources(self) -> list[dict]:
        return self._get("/cluster/resources") or []

    def config(self, node: str, kind: str, vmid: int) -> dict:
        # Sin `current`, Proxmox mezcla los cambios pendientes de aplicar, que las copias no llevan.
        return self._get(f"/nodes/{node}/{kind}/{vmid}/config", current=1) or {}

    def is_running(self, node: str, kind: str, vmid: int) -> bool:
        """Estado al momento. La lista general de Proxmox puede ir unos segundos por detrás."""
        s = self._get(f"/nodes/{node}/{kind}/{vmid}/status/current") or {}
        return s.get("status") == "running" and s.get("lock") != "backup"

    def storages(self, node: str) -> list[dict]:
        return self._get(f"/nodes/{node}/storage", content="backup") or []

    def backups(self, node: str, storage: str) -> list[dict]:
        return self._get(f"/nodes/{node}/storage/{quote(storage)}/content", content="backup") or []

    def backup_config(self, node: str, volid: str) -> str:
        return self._get(f"/nodes/{node}/vzdump/extractconfig", _timeout=60, volume=volid) or ""

    def tasks(self, node: str, **params) -> list[dict]:
        return self._get(f"/nodes/{node}/tasks", source="all", **params) or []

    def task_status(self, node: str, upid: str) -> dict:
        return self._get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/status") or {}

    def task_log(self, node: str, upid: str) -> list[str]:
        lines: list[str] = []
        while True:
            page = self._get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/log",
                             start=len(lines), limit=2000) or []
            lines += [str(x.get("t", "")) for x in page]
            if len(page) < 2000 or len(lines) >= 40000:
                return lines

    # --- Escritura: todas pasan por el guardián ----------------------------

    def start_backup(self, node: str, vmid: int, name: str, storage: str, protected: bool) -> str:
        self.guard(vmid, name)
        data = {
            "vmid": vmid, "storage": storage, "mode": "snapshot", "compress": "zstd",
            # Proxmox borraría por su cuenta mirando solo el ID; de eso se encarga la app.
            "remove": 0,
            # La hora de la copia no se sabe hasta que Proxmox la empieza: se añade al terminar.
            "notes-template": "{{guestname}}, {{vmid}}",
        }
        if protected:
            data["protected"] = 1
        return self._call("POST", f"/nodes/{node}/vzdump", data=data)

    def delete_backup(self, node: str, storage: str, volid: str, vmid: int, name: str) -> str | None:
        self.guard(vmid, name)
        return self._call("DELETE", f"/nodes/{node}/storage/{quote(storage)}/content/{quote(volid, safe='')}")

    def set_protected(self, node: str, storage: str, volid: str, protected: bool, vmid: int, name: str) -> None:
        self.guard(vmid, name)
        self._call("PUT", f"/nodes/{node}/storage/{quote(storage)}/content/{quote(volid, safe='')}",
                   data={"protected": int(protected)})

    def set_notes(self, node: str, storage: str, volid: str, notes: str, vmid: int, name: str) -> None:
        self.guard(vmid, name)
        self._call("PUT", f"/nodes/{node}/storage/{quote(storage)}/content/{quote(volid, safe='')}", data={"notes": notes})

    def stop_task(self, node: str, upid: str) -> None:
        self._call("DELETE", f"/nodes/{node}/tasks/{quote(upid, safe='')}")
