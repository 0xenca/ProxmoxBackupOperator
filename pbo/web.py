"""El panel web."""

import hmac
import re
import socket
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import available_timezones

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import __version__, auth as authlib, proxmox, rules, stats
from .auth import Auth
from .i18n import LANGUAGES, translate
from .notify import send_telegram
from .proxmox import ProxmoxError, WriteBlocked
from .service import NotAllowed
from .store import LOG_DAYS

HERE = Path(__file__).parent
COOKIE = "pbo_session"
TOKEN_EXAMPLE = "copias@pve!app"  # usuario y token que propone el asistente
SETTING_NAMES = {
    "mode": "modo", "language": "idioma", "test_machines": "máquinas de prueba", "keep_previous": "copias anteriores que se guardan",
    "manage_external": "borrar también las que no hizo la app", "frequency_days": "frecuencia general en días",
    "retry_minutes": "minutos entre reintentos", "proxmox.host": "dirección de Proxmox", "proxmox.port": "puerto de Proxmox",
    "proxmox.token_id": "identificador del token", "proxmox.tls": "tipo de certificado", "proxmox.storage": "almacenamiento",
    "schedule.time": "hora de la revisión", "schedule.weekdays": "días de revisión", "schedule.timezone": "zona horaria",
    "telegram.enabled": "avisos activados", "telegram.chat_id": "chat de Telegram", "panel.username": "usuario del panel",
    "panel.port": "puerto del panel", "panel.trusted_proxy": "IP de nginx",
    "password": "contraseña del panel", "proxmox_token": "clave del token", "telegram_token": "clave del bot"}
MODES = ("simulacion", "prueba", "real")
WEEKDAYS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
                               "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


PAGES = ("/", "/copias", "/historial", "/auditoria", "/analiticas", "/ajustes", "/conectar")


class LoginNeeded(Exception):
    pass


class BadToken(Exception):
    pass


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1000:
            return f"{n:.0f} {unit}"
        n /= 1000
    return f"{n:.1f} GB" if n < 1000 else f"{n / 1000:.1f} TB"


def human_time(seconds: float) -> str:
    m = max(0, round(seconds / 60))
    if not m and seconds > 0:
        return "< 1 min"
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def create_app(store, service, on_restart=lambda: None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    auth = Auth()
    app.state.auth = auth
    templates = Jinja2Templates(directory=HERE / "templates")

    def lang() -> str:
        return store.settings["language"]

    def tr(text) -> str:
        """Traduce al enseñar lo que la app guarda o responde en español."""
        return translate(str(text or ""), lang())

    def literal(source: str, **values) -> Markup:
        """Un texto fijo de las plantillas. Los valores se escapan."""
        return Markup(translate(source, lang())).format(**values) if values else Markup(translate(source, lang()))

    templates.env.filters.update(size=human_size, duration=human_time,
                                 t=tr, when=lambda ts: tr(rules.when(ts, service.tz)) if ts else "—",
                                 short=lambda ts: tr(rules.short(ts, service.tz)) if ts else "—")
    templates.env.globals.update(version=__version__, log_days=LOG_DAYS, weekdays=WEEKDAYS, languages=LANGUAGES, lang=lang, _=literal)

    # --- Acceso ----------------------------------------------------------------

    def client_ip(request: Request) -> str:
        peer = request.client.host if request.client else "?"
        trusted = store.settings["panel"]["trusted_proxy"]
        if trusted and peer == trusted:
            # Solo se cree la última dirección, la que añade el propio nginx.
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
            return forwarded or peer
        return peer

    def user(request: Request) -> dict:
        s = auth.session(request.cookies.get(COOKIE))
        if not s:
            raise LoginNeeded
        return s

    async def form(request: Request, session: dict = Depends(user)):
        data = await request.form()
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), session["csrf"].encode()):
            raise BadToken
        return data

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            if k != "Cache-Control" or not request.url.path.startswith("/static"):
                response.headers[k] = v
        return response

    @app.exception_handler(LoginNeeded)
    async def _login_needed(request, exc):
        if request.url.path == "/estado":
            return JSONResponse({"login": True}, status_code=401)
        return RedirectResponse("/entrar", 303)

    @app.exception_handler(BadToken)
    async def _bad_token(request, exc):
        return HTMLResponse(tr("La página había caducado. Vuelve atrás, recárgala y repite la acción."), 403)

    def page(request: Request, name: str, session: dict, **ctx):
        with store.lock:
            state = store.state
            base = {"session": session, "csrf": session["csrf"], "settings": store.settings,
                    "connection": state["connection"], "current": state["current"], "queue": list(state["queue"]),
                    "zone": str(service.tz),
                    "zone_offset": int(datetime.now(service.tz).utcoffset().total_seconds() // 60),
                    "configured": service.configured(), "refreshed_at": service.refreshed_at,
                    "phase": service.phase,
                    "ok": request.query_params.get("ok"), "error": request.query_params.get("error")}
            return templates.TemplateResponse(request, name, {**base, **ctx})

    def origin(request: Request) -> str:
        """El asistente usa los mismos formularios que Ajustes, y hay que volver a él."""
        return "/conectar" if request.query_params.get("desde") == "asistente" else "/ajustes"

    def back(path: str, ok: str = "", error: str = "") -> RedirectResponse:
        query = f"?ok={quote(ok)}" if ok else f"?error={quote(error)}" if error else ""
        return RedirectResponse(path + query, 303)

    def act(request, session, path, action, target, fn, ok):
        """Ejecuta algo pedido desde el panel y lo deja en la auditoría, salga bien o mal."""
        about = dict(zip(("vmid", "name"), machine_of(target)))
        try:
            detail = fn()
        except (NotAllowed, ProxmoxError, WriteBlocked) as e:
            store.audit(session["user"], action, target, "error", str(e), client_ip(request), **about)
            return back(path, error=str(e))
        store.audit(session["user"], action, target, detail=detail if isinstance(detail, str) else "",
                    ip=client_ip(request), **about)
        return back(path, ok=ok() if callable(ok) else ok)

    def machine_of(target) -> tuple:
        """De qué máquina habla un apunte: su ID, «ID/nombre» o el archivo de una copia. Vacío si de ninguna."""
        target = str(target)
        m = re.match(r"(\d+)/(.+)$", target)
        if m:
            return int(m[1]), m[2]
        with store.lock:
            m = re.match(r"(\d+)(?:$|: )", target)
            if m:
                return int(m[1]), next((x["name"] for x in service.machines if x["vmid"] == int(m[1])), None)
            m = re.search(r"vzdump-(?:qemu|lxc|openvz)-(\d+)-|backup/(?:vm|ct)/(\d+)/", target)
            if m:
                return int(m[1] or m[2]), store.state["copies"].get(target, {}).get("name")
        return ()

    @app.get("/entrar")
    def login_page(request: Request):
        if auth.session(request.cookies.get(COOKIE)):
            return RedirectResponse("/", 303)
        return login_view(request)

    def login_view(request: Request, error: str = "", status: int = 200):
        # Antes de entrar, el idioma va en la dirección. Se guarda al entrar.
        chosen = request.query_params.get("idioma")
        chosen = chosen if chosen in LANGUAGES else ""
        now = chosen or lang()
        words = {"lang": lambda: now, "_": lambda x: Markup(translate(x, now)), "chosen": chosen, "error": translate(error, now)}
        return templates.TemplateResponse(request, "entrar.html", words, status_code=status)

    @app.post("/entrar")
    def login(request: Request, data=Depends(_raw_form)):
        ip = client_ip(request)
        wait = auth.attempt(ip)
        name, password = str(data.get("username", ""))[:100], str(data.get("password", ""))[:1000]
        if wait:
            error = f"Demasiados intentos. Prueba otra vez dentro de {max(1, round(wait / 60))} minutos."
            return login_view(request, error, 429)
        valid = authlib.check_password(password, store.secrets["password"])
        if not (hmac.compare_digest(name.encode(), store.settings["panel"]["username"].encode()) and valid):
            store.audit("desconocido", "iniciar sesión", "", "rechazado", ip=ip)
            return login_view(request, "Usuario o contraseña incorrectos.", 401)
        token = auth.open(name, ip)
        store.audit(name, "iniciar sesión", ip=ip)
        set_language(request.query_params.get("idioma"), name, ip)
        response = RedirectResponse("/", 303)
        peer = request.client.host if request.client else ""
        https = request.url.scheme == "https" or (peer and peer == store.settings["panel"]["trusted_proxy"]
                                                  and request.headers.get("x-forwarded-proto") == "https")
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=bool(https),
                            max_age=authlib.SESSION_SECONDS)
        return response

    def set_language(language, who: str, ip: str) -> None:
        with store.lock:
            before = lang()
            if language not in LANGUAGES or language == before:
                return
            store.settings["language"] = language
            store.save_settings()
        store.audit(who, "cambiar idioma", detail=f"idioma: {LANGUAGES[before]} → {LANGUAGES[language]}", ip=ip)

    @app.post("/idioma")
    def choose_language(request: Request, session=Depends(user), data=Depends(form)):
        set_language(data.get("language"), session["user"], client_ip(request))
        path = str(data.get("back", ""))
        return RedirectResponse(path if path in PAGES else "/", 303)

    @app.post("/salir")
    def logout(request: Request, session=Depends(user), data=Depends(form)):
        auth.close(request.cookies.get(COOKIE))
        store.audit(session["user"], "cerrar sesión", ip=client_ip(request))
        response = RedirectResponse("/entrar", 303)
        response.delete_cookie(COOKIE)
        return response

    # --- Máquinas -----------------------------------------------------------------

    @app.get("/")
    def machines(request: Request, session=Depends(user)):
        rows = []
        with store.lock:
            for m in service.machines:
                d, copy = service.decision(m)
                excluded, days = service.machine_settings(m["key"])
                own = store.settings["machines"].get(m["key"], {}).get("frequency_days")
                rows.append({**m, "decision": d, "last_copy": copy, "excluded": excluded, "days": days, "own_days": own,
                             "last_used": store.state["usage"].get(str(m["vmid"])),
                             "changes": rules.config_changes(copy["config"], m["config"])
                             if copy and copy.get("config") and m["config"] else [],
                             "acts": service.may_act(m["vmid"], m["name"]),
                             "copying": (store.state["current"] or {}).get("vmid") == m["vmid"]})
        acting = [r["name"] for r in rows if r["acts"] and r["decision"].action == rules.COPY]
        return page(request, "maquinas.html", session, rows=rows, acting=acting, next_review=service.next_review(),
                    recent=store.history.last(40), tab="maquinas")

    @app.get("/estado")
    def status(session=Depends(user)):
        with store.lock:
            cur = store.state["current"]
            return {"v": [service.refreshed_at, cur and [cur["id"], cur["attempt"]], len(store.state["queue"]),
                          store.state["connection"]["ok"], store.settings["mode"]],
                    "phase": tr(service.phase) if service.phase else ""}

    @app.post("/actualizar")
    def refresh(request: Request, session=Depends(user), data=Depends(form)):
        if not service.configured():
            return back("/", error="Falta configurar la conexión en Ajustes.")
        return back("/", ok="Datos actualizados.") if service.refresh(names=True) else back("/")

    @app.post("/revisar")
    def review(request: Request, session=Depends(user), data=Depends(form)):
        def run():
            if not service.configured() or not service.refresh():
                raise NotAllowed("No se puede revisar sin conexión con Proxmox y con el almacenamiento.")
            results = service.review(session["user"])
            return service.review_summary(results, service.last_queued)
        return act(request, session, "/", "revisar ahora", "", run, lambda: "Revisión hecha. " + (f"Copias en cola: {', '.join(service.last_queued)}." if service.last_queued
                                                 else "No se ha puesto ninguna copia en cola."))

    @app.post("/maquinas/{vmid}/copiar")
    def copy_now(vmid: int, request: Request, session=Depends(user), data=Depends(form)):
        protected = data.get("protected") == "1"
        return act(request, session, "/", "pedir copia" + (" protegida" if protected else ""), vmid,
                   lambda: service.copy_now(vmid, session["user"], protected), "Copia añadida a la cola.")

    @app.post("/maquinas/{vmid}/ajustes")
    def machine_settings(vmid: int, request: Request, session=Depends(user), data=Depends(form)):
        removed = [False]

        def run():
            raw = str(data.get("frequency_days", "")).strip()
            if raw and not (raw.isdigit() and 1 <= int(raw) <= 365):
                raise NotAllowed("La frecuencia tiene que ser un número de días entre 1 y 365.")
            detail, removed[0] = service.configure_machine(vmid, data.get("excluded") == "1", int(raw) if raw else None)
            return detail

        def message():
            if removed[0]:
                return "Guardado. Se ha quitado de la cola la copia automática que esperaba."
            return f"Guardado. No se copia nada ahora: se valorará en la revisión del {rules.when(service.next_review(), service.tz)}."
        return act(request, session, "/", "cambiar ajustes de máquina", vmid, run, message)

    @app.post("/cola/{job_id}/quitar")
    def unqueue(job_id: str, request: Request, session=Depends(user), data=Depends(form)):
        return act(request, session, "/", "quitar de la cola", str(data.get("label", ""))[:100],
                   lambda: service.unqueue(job_id), "Quitada de la cola.")

    @app.post("/cancelar")
    def cancel(request: Request, session=Depends(user), data=Depends(form)):
        return act(request, session, "/", "cancelar copia en marcha", str(data.get("label", ""))[:100],
                   service.cancel_current, "Se ha pedido a Proxmox que la detenga.")

    # --- Copias -------------------------------------------------------------------------

    @app.get("/copias")
    def copies(request: Request, session=Depends(user)):
        with store.lock:
            alive = {m["key"] for m in service.machines}
            surplus = {c["volid"] for c in service.surplus()}
            rows = [{**c, "alive": c["name"] is not None and rules.key_of(c["vmid"], c["name"]) in alive,
                     "surplus": c["volid"] in surplus, "acts": service.may_act(c["vmid"], c["name"]),
                     "latest": c["name"] is not None and c is rules.newest(service.copies, c["vmid"], c["name"])}
                    for c in sorted(service.copies, key=lambda c: (c["vmid"], c["name"] or "", -c["time"]))]
            pending = [r for r in rows if r["surplus"] and not (r["ours"] or r["authorized"]
                                                                or store.settings["manage_external"])]
            deleting = len(store.state["to_delete"])
        return page(request, "copias.html", session, rows=rows, pending=pending, deleting=deleting, tab="copias")

    @app.post("/copias/proteger")
    def protect(request: Request, session=Depends(user), data=Depends(form)):
        on, volid = data.get("protected") == "1", str(data.get("volid", ""))
        return act(request, session, "/copias", "proteger copia" if on else "desproteger copia", volid,
                   lambda: service.protect(volid, on), "Protegida." if on else "Protección quitada.")

    @app.post("/copias/borrar")
    def delete(request: Request, session=Depends(user), data=Depends(form)):
        volid = str(data.get("volid", ""))
        return act(request, session, "/copias", "borrar copia a mano", volid,
                   lambda: service.delete_by_hand(volid), "Copia borrada.")

    @app.post("/copias/autorizar")
    def authorize(request: Request, session=Depends(user), data=Depends(form)):
        chosen: list[str] = []

        def run():
            chosen.extend(service.authorize([str(v) for v in data.getlist("volid")]))
            if not chosen:
                raise NotAllowed("No se ha autorizado ninguna: marca alguna y comprueba que no estás en simulación.")
        response = act(request, session, "/copias", "autorizar borrado de copias antiguas", len(data.getlist("volid")),
                       run, "Autorizado. Se borrarán en unos segundos.")
        for v in chosen:
            store.audit(session["user"], "autorizar borrado", v, ip=client_ip(request),
                        **dict(zip(("vmid", "name"), machine_of(v))))
        return response

    # --- Historial y auditoría --------------------------------------------------------------

    @app.get("/analiticas")
    def analytics(request: Request, session=Depends(user)):
        with store.lock:
            space = dict(store.space["days"])
        entries = store.history.last(ALL, lambda e: e.get("kind") == "copia")
        return page(request, "analiticas.html", session, **stats.summary(entries, space, service.clock(), service.tz),
                    since=min(space, default=None), tab="analiticas")

    def date_text(e: dict, seconds: bool = False) -> str:
        return datetime.fromtimestamp(e["ts"], service.tz).strftime("%d/%m/%y %H:%M" + (":%S" if seconds else ""))

    def history_row(e: dict) -> dict:
        """Cómo se lee un apunte del historial. Los filtros buscan en estos mismos textos."""
        text = str(e.get("detail") or "")
        detail = [text]
        if (e.get("attempt") or 0) > 1:
            detail.append(f"Intento {e['attempt']}.")
        if e.get("retry_at"):
            detail.append(f"Se reintenta el {rules.when(e['retry_at'], service.tz)}.")
        if e.get("deleted") and e.get("kind") == "copia":
            detail.append(f"Copias anteriores borradas: {len(e['deleted'])}.")
        if len(detail) > 1 and text and text[-1] not in ".!?":
            detail[0] = text + "."
        what = tr(e.get("kind")).capitalize() + (f" {tr('de')} {e['name']}" if e.get("name") else "")
        return {**e, "fecha": tr(date_text(e)), "que": what, "detalle": " ".join(tr(x) for x in detail),
                "maquina": str(e["vmid"]) if e.get("name") else "", "quien": tr(e.get("who")),
                "resultado": e.get("result", "")}

    def audit_row(e: dict) -> dict:
        # Los apuntes de versiones anteriores solo llevaban el ID o el archivo.
        vmid, name = (e["vmid"], e.get("name")) if "vmid" in e else machine_of(e.get("target", "")) or (None, None)
        target, detail = tr(e.get("target")), str(e.get("detail") or "")
        if vmid is not None and (target == str(vmid) or target.startswith(f"{vmid}/")):
            target = ""
        return {**e, "vmid": vmid, "name": name, "target": target, "fecha": tr(date_text(e, seconds=True)),
                "quien": tr(e.get("who")), "desde": e.get("ip") or "", "accion": (lambda x: x[:1].upper() + x[1:])(tr(e.get("action"))),
                "maquina": "" if vmid is None else f"{name or tr('sin nombre')} {vmid}", "resultado": e.get("result", ""),
                "detalle": tr(readable(detail) if e.get("action") == "cambiar ajustes" else detail)}

    @app.get("/historial")
    def history(request: Request, session=Depends(user)):
        vmid = request.query_params.get("vmid", "")
        match = (lambda e: e.get("vmid") == int(vmid)) if vmid.isdecimal() else None
        rows = [history_row(e) for e in store.history.last(ALL, match)]
        return page(request, "historial.html", session, vmid=vmid if match else "", tab="historial",
                    **searched(request, rows, {"que": ("que", "maquina"), "detalle": ("detalle",)}))

    @app.get("/auditoria")
    def audit(request: Request, session=Depends(user)):
        rows = [audit_row(e) for e in store.audit_log.last(ALL)]
        return page(request, "auditoria.html", session, tab="auditoria",
                    **searched(request, rows, {"detalle": ("detalle", "target")}))

    # --- Asistente de conexión -------------------------------------------------------------------

    @app.get("/conectar")
    def wizard(request: Request, session=Depends(user)):
        with store.lock:
            p = dict(store.settings["proxmox"])
            has_token = bool(store.secrets["proxmox_token"])
        name = request.query_params.get("almacen", "").strip() or p["storage"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*", name):
            name = ""
        filled = bool(p["host"] and p["token_id"] and has_token)
        trusted = filled and (p["tls"] == "sistema" or bool(p["cert_pem"]))
        offered = problem = None
        checks, stores = [], []
        if filled and not trusted:
            try:
                offered = proxmox.fingerprint(proxmox.fetch_certificate(p["host"], p["port"]))
            except ProxmoxError as e:
                problem = str(e)
        elif trusted:
            try:
                checks, stores = check_access()
            except ProxmoxError as e:
                problem = str(e)
        ready = any(s["ok"] for s in stores) and all(c["ok"] for c in checks)
        step = 1 if not filled else 2 if not trusted else 3 if not ready else 4 if not p["storage"] else 5
        api_user, api_token = tr(TOKEN_EXAMPLE).split("!")
        user_id = p["token_id"].split("!")[0] or api_user
        return page(request, "conectar.html", session, step=step, almacen=name, offered=offered, problem=problem,
                    checks=checks, stores=stores, commands=setup_commands(name, api_user, api_token, tr), user_id=user_id,
                    has_token=has_token, api_user=api_user, api_token=api_token, tab="ajustes")

    def check_access() -> tuple[list[dict], list[dict]]:
        """Pregunta a Proxmox qué permisos tiene de verdad el token. Solo lee."""
        api = service.client()
        api.version()
        checks = []
        for path, label, needed, role in (("/vms", "Ver las máquinas y pedir copias", ["VM.Audit", "VM.Backup"], "CopiasMaquinas"),
                                          ("/nodes", "Leer el registro de encendidos", ["Sys.Audit"], "CopiasNodos")):
            missing = api.missing(path, needed)
            checks.append({"label": label, "ok": not missing, "missing": missing, "path": path, "role": role})
        nodes = [r["node"] for r in api.resources() if r.get("type") == "node" and r.get("status") == "online"]
        found = {s["storage"]: s for n in nodes for s in api.storages(n)}
        service.storages = sorted(found.values(), key=lambda s: s["storage"])
        stores = []
        for s in service.storages:
            missing = api.missing(f"/storage/{s['storage']}", ["Datastore.Audit", "Datastore.AllocateSpace"])
            stores.append({**s, "ok": not missing, "missing": missing})
        return checks, stores

    # --- Ajustes -------------------------------------------------------------------------------

    @app.get("/ajustes")
    def settings_page(request: Request, session=Depends(user)):
        with store.lock:
            p = store.settings["proxmox"]
            pem = p["cert_pem"]
            has = {k: bool(v) for k, v in store.secrets.items()}
        offered = None
        if p["host"] and p["tls"] == "huella" and (not pem or request.query_params.get("huella")):
            try:
                offered = proxmox.fingerprint(proxmox.fetch_certificate(p["host"], p["port"]))
            except ProxmoxError as e:
                offered = f"error: {e}"
        return page(request, "ajustes.html", session, has=has, offered=offered,
                    pinned=proxmox.fingerprint(pem) if pem else None, storages=service.storages,
                    machines=service.machines, timezones=sorted(available_timezones()), tab="ajustes")

    def save(request, session, section: str, change) -> RedirectResponse:
        """Aplica `change(ajustes, claves)`; devuelve qué ha cambiado sin enseñar nunca las claves."""
        path = origin(request)
        with store.lock:
            before, secrets_before = _flat(store.settings), dict(store.secrets)
            settings, secrets = _copy(store.settings), dict(store.secrets)
            try:
                change(settings, secrets)
            except NotAllowed as e:
                store.audit(session["user"], "cambiar ajustes", section, "error", str(e), client_ip(request))
                return back(path, error=str(e))
            store.settings, store.secrets = settings, secrets
            store.save_secrets()
            store.save_settings()
            after = _flat(settings)
        def shown(k, v):
            if isinstance(v, list):
                v = ", ".join(WEEKDAYS[x].lower() if k == "schedule.weekdays" else str(x) for x in v)
            return "sí" if v is True else "no" if v is False else "nada" if v in ("", None) else v
        diff = [f"{SETTING_NAMES.get(k, k)}: {shown(k, before.get(k))} → {shown(k, after.get(k))}" for k in sorted({*before, *after})
                if before.get(k) != after.get(k) and k != "proxmox.cert_pem"]
        diff += [f"{SETTING_NAMES.get(k, k)}: cambiada" for k in secrets if secrets[k] != secrets_before[k]]
        store.audit(session["user"], "cambiar ajustes", section, detail="; ".join(diff) or "sin cambios",
                    ip=client_ip(request))
        return back(path, ok="Guardado.")

    def reread(save_it) -> RedirectResponse:
        """Guarda y, si ha cambiado algo de la conexión, lee Proxmox con los datos nuevos."""
        def now():
            with store.lock:
                return dict(store.settings["proxmox"]), store.secrets["proxmox_token"]
        before = now()
        response = save_it()
        after = now()
        if any(before[0][k] != after[0][k] for k in ("host", "port", "storage")):
            service.forget_reading()
        if before != after and service.configured():
            service.refresh(names=True)
        return response

    @app.post("/ajustes/proxmox")
    def set_proxmox(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            host = text(data, "host")
            token_id, token = text(data, "token_id"), text(data, "token")
            if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
                raise NotAllowed("La dirección de Proxmox debe ser una IP o un nombre, sin https:// ni puerto.")
            if not re.fullmatch(r"[^@!\s:]+@[A-Za-z][\w.-]*![A-Za-z][\w.-]*", token_id):
                raise NotAllowed("El identificador del token tiene esta forma: usuario@pve!nombre")
            p = s["proxmox"]
            port = number(data, "port", 1, 65535, "El puerto de Proxmox")
            tls = "sistema" if data.get("tls") == "sistema" else "huella"
            moved = (host, port) != (p["host"], p["port"])
            if (moved or tls != p["tls"]) and p["host"] and not token:
                raise NotAllowed("Al cambiar de servidor o de tipo de certificado, escribe otra vez la clave del token.")
            if not token and not k["proxmox_token"]:
                raise NotAllowed("Falta la clave del token.")
            if token and not re.fullmatch(r"[A-Za-z0-9-]{8,100}", token):
                raise NotAllowed("La clave del token no tiene el formato de Proxmox.")
            if moved:
                if store.state["current"]:
                    raise NotAllowed("Hay una copia en marcha. Espera a que termine para cambiar de servidor.")
                p["cert_pem"] = ""
                # Lo aprendido del servidor anterior no vale para este.
                for key in ("usage", "task_cursor", "log_from", "away"):
                    store.state[key] = {}
                store.save_state()
            p.update(host=host, port=port, token_id=token_id, tls=tls)
            if token:
                k["proxmox_token"] = token
        return reread(lambda: save(request, session, "conexión con Proxmox", change))

    @app.post("/ajustes/huella")
    def set_fingerprint(request: Request, session=Depends(user), data=Depends(form)):
        p = store.settings["proxmox"]
        try:
            pem = proxmox.fetch_certificate(p["host"], p["port"])
        except ProxmoxError as e:
            return back(origin(request), error=str(e))

        def change(s, k):
            if proxmox.fingerprint(pem) != data.get("fingerprint"):
                raise NotAllowed("El certificado ha cambiado mientras lo confirmabas. Compruébalo otra vez.")
            s["proxmox"]["cert_pem"] = pem
        return reread(lambda: save(request, session, "huella del certificado", change))

    @app.post("/ajustes/probar")
    def test_proxmox(request: Request, session=Depends(user), data=Depends(form)):
        def run():
            api = service.client()
            api.version()
            nodes = [r["node"] for r in api.resources() if r.get("type") == "node" and r.get("status") == "online"]
            if not nodes:
                raise NotAllowed("Conecta, pero no se ve ningún servidor: falta el permiso Sys.Audit.")
            found = {s["storage"]: s for n in nodes for s in api.storages(n)}
            service.storages = sorted(found.values(), key=lambda s: s["storage"])
            if not found:
                raise NotAllowed("Conecta, pero no se ve ningún almacenamiento para copias: revisa los permisos.")
        return act(request, session, "/ajustes", "probar conexión", "Proxmox", run,
                   "Conexión correcta. Ya puedes elegir el almacenamiento.")

    @app.post("/ajustes/almacenamiento")
    def set_storage(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            name = text(data, "storage")
            if name not in {x["storage"] for x in service.storages}:
                raise NotAllowed("Elige un almacenamiento de la lista. Si está vacía, prueba antes la conexión.")
            if store.state["current"]:
                raise NotAllowed("Hay una copia en marcha. Espera a que termine para cambiar de almacenamiento.")
            s["proxmox"]["storage"] = name
        return reread(lambda: save(request, session, "almacenamiento", change))

    @app.post("/ajustes/modo")
    def set_mode(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            mode = data.get("mode")
            if mode not in MODES:
                raise NotAllowed("Elige un modo.")
            if mode == "real" and data.get("confirm") != "1":
                raise NotAllowed("Para pasar a modo real, marca la casilla de confirmación.")
            keys = {m["key"] for m in service.machines}
            chosen = [str(v) for v in data.getlist("test_machines") if str(v) in keys]
            if mode == "prueba" and not chosen:
                raise NotAllowed("Elige al menos una máquina para el modo prueba.")
            s["mode"], s["test_machines"] = mode, chosen
            store.state["queue"] = [j for j in store.state["queue"] if mode == "real" or
                                    (mode == "prueba" and rules.key_of(j["vmid"], j["name"]) in chosen)]
            store.save_state()
        return save(request, session, "modo", change)

    @app.post("/ajustes/horario")
    def set_schedule(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            time_, tz = text(data, "time"), text(data, "timezone")
            days = sorted({int(d) for d in data.getlist("weekdays") if str(d) in "0123456" and len(str(d)) == 1})
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_):
                raise NotAllowed("La hora tiene que ser como 03:00.")
            if not days:
                raise NotAllowed("Elige al menos un día de la semana.")
            if tz not in available_timezones():
                raise NotAllowed("Esa zona horaria no existe. Ejemplo: Europe/Madrid")
            s["schedule"] = {"time": time_, "weekdays": days, "timezone": tz}
            s["frequency_days"] = number(data, "frequency_days", 1, 365, "La frecuencia en días")
            raw = [x.strip() for x in text(data, "retry_minutes").split(",") if x.strip()]
            if len(raw) > 10 or not all(x.isdigit() and 1 <= int(x) <= 1440 for x in raw):
                raise NotAllowed("Los reintentos son minutos separados por comas, como 15, 60, 240.")
            s["retry_minutes"] = [int(x) for x in raw]
            # Cambiar la hora no debe lanzar de golpe una revisión que ya habría pasado.
            store.state["last_review"] = service.clock()
            store.save_state()
        return save(request, session, "horario, frecuencia y reintentos", change)

    @app.post("/ajustes/conservar")
    def set_retention(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            s["keep_previous"] = number(data, "keep_previous", 0, 100, "El número de copias anteriores")
            s["manage_external"] = data.get("manage_external") == "1"
        return save(request, session, "qué copias se conservan", change)

    @app.post("/ajustes/telegram")
    def set_telegram(request: Request, session=Depends(user), data=Depends(form)):
        def change(s, k):
            token, chat = text(data, "token"), text(data, "chat_id")
            if token and not re.fullmatch(r"\d+:[\w-]{20,}", token):
                raise NotAllowed("La clave del bot no tiene el formato de Telegram.")
            if chat and not re.fullmatch(r"-?\d+|@\w+", chat):
                raise NotAllowed("El chat es un número, como 123456789.")
            enabled = data.get("enabled") == "1"
            if enabled and not (chat and (token or k["telegram_token"])):
                raise NotAllowed("Para activar los avisos hacen falta la clave del bot y el chat.")
            s["telegram"] = {"enabled": enabled, "chat_id": chat}
            if token:
                k["telegram_token"] = token
        return save(request, session, "Telegram", change)

    @app.post("/ajustes/telegram/probar")
    def test_telegram(request: Request, session=Depends(user), data=Depends(form)):
        def run():
            token, chat = store.secrets["telegram_token"], store.settings["telegram"]["chat_id"]
            if not (token and chat):
                raise NotAllowed("Guarda antes la clave del bot y el chat.")
            error = send_telegram(token, chat, tr("Prueba del gestor de copias: los avisos funcionan."), service.notifier.api)
            if error:
                raise NotAllowed(error)
        return act(request, session, "/ajustes", "probar aviso", "Telegram", run, "Mensaje enviado. Mira tu Telegram.")

    @app.post("/ajustes/panel")
    def set_panel(request: Request, session=Depends(user), data=Depends(form)):
        old_port = store.settings["panel"]["port"]

        def change(s, k):
            username, proxy = text(data, "username"), text(data, "trusted_proxy")
            port = number(data, "port", 1024, 65535, "El puerto del panel")
            if not re.fullmatch(r"[\w.-]{1,50}", username):
                raise NotAllowed("El usuario solo puede tener letras, números, punto y guion.")
            if proxy and not re.fullmatch(r"[0-9a-fA-F.:]{3,45}", proxy):
                raise NotAllowed("La dirección de nginx tiene que ser una IP.")
            if port != old_port and not port_free(port):
                raise NotAllowed(f"El puerto {port} está ocupado.")
            new, current = str(data.get("new_password", "")), str(data.get("current_password", ""))
            if new or username != s["panel"]["username"]:
                if not authlib.check_password(current, k["password"]):
                    raise NotAllowed("Escribe tu contraseña actual para cambiar el usuario o la contraseña.")
            if new:
                if len(new) < authlib.MIN_LENGTH:
                    raise NotAllowed(f"La contraseña nueva necesita al menos {authlib.MIN_LENGTH} caracteres.")
                if new != data.get("repeat_password"):
                    raise NotAllowed("Las dos contraseñas nuevas no coinciden.")
                k["password"] = authlib.hash_password(new)
            s["panel"] = {"username": username, "port": port, "trusted_proxy": proxy}
        secret, name = store.secrets["password"], store.settings["panel"]["username"]
        response = save(request, session, "panel", change)
        if store.secrets["password"] != secret or store.settings["panel"]["username"] != name:
            auth.close_all()
            response = RedirectResponse("/entrar", 303)
        if store.settings["panel"]["port"] != old_port:
            on_restart()
            return HTMLResponse(tr(f"Guardado. El panel se está reiniciando en el puerto {store.settings['panel']['port']}. "
                                   "Cámbialo también en tu nginx."))
        return response

    return app


async def _raw_form(request: Request):
    return await request.form()


PAGE = 200  # apuntes por página
ALL = 10 ** 9
FILTERS = ("fecha", "que", "quien", "desde", "accion", "maquina", "resultado", "detalle")


def plain(text: str) -> str:
    """Sin mayúsculas ni tildes, para buscar."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c)).lower()


def searched(request: Request, rows: list[dict], columns: dict[str, tuple]) -> dict:
    """Aplica los filtros de la dirección a todo lo guardado y devuelve la página pedida.

    `columns` dice en qué textos busca un filtro cuando no es solo el suyo."""
    asked = request.query_params
    filters = {k: asked[k].strip()[:100] for k in FILTERS if asked.get(k, "").strip()}
    options = sorted({r["resultado"] for r in rows if r["resultado"]})
    total = len(rows)
    for key, value in filters.items():
        if key == "resultado":
            rows = [r for r in rows if r["resultado"] == value]
        else:
            wanted = plain(value)
            rows = [r for r in rows if wanted in plain(" ".join(str(r.get(c, "")) for c in columns.get(key, (key,))))]
    raw = asked.get("pagina", "1")
    number_ = min(int(raw), max(1, -(-len(rows) // PAGE))) if re.fullmatch(r"[1-9][0-9]{0,4}", raw) else 1
    keep = {**filters, **({"vmid": asked["vmid"]} if asked.get("vmid", "").isdecimal() else {})}
    return {"entries": rows[(number_ - 1) * PAGE:number_ * PAGE], "page_number": number_, "more": len(rows) > number_ * PAGE,
            "filters": filters, "options": options, "found": len(rows), "total": total,
            "extra": "&" + urlencode(keep) if keep else ""}


def readable(detail: str) -> str:
    """Pasa a palabras normales los cambios de ajustes que apuntaron las primeras versiones."""
    parts = []
    for part in detail.split("; "):
        key, sep, rest = part.partition(": ")
        if sep and key in SETTING_NAMES:
            rest = re.sub(r"\bTrue\b", "sí", re.sub(r"\bFalse\b", "no", rest))
            rest = re.sub(r"[\[\]']", "", rest.replace("[]", "nada"))
            part = f"{SETTING_NAMES[key]}: {'nada ' if rest.startswith('→') else ''}{rest}"
        parts.append(part)
    return "; ".join(parts)


def setup_commands(storage: str, api_user: str, api_token: str, tr) -> str:
    """Lo que hay que pegar en la consola de Proxmox para crear el usuario con los permisos justos."""
    guests, store_, nodes = tr("CopiasMaquinas"), tr("CopiasAlmacen"), tr("CopiasNodos")
    return "\n".join([
        f'pveum role add {guests} --privs "VM.Audit VM.Backup"',
        f'pveum role add {store_} --privs "Datastore.Audit Datastore.AllocateSpace"',
        f'pveum role add {nodes} --privs "Sys.Audit"',
        f'pveum user add {api_user} --comment "{tr("Gestor de copias")}"',
        f"pveum acl modify /vms --users {api_user} --roles {guests}",
        f"pveum acl modify /storage/{storage} --users {api_user} --roles {store_}",
        f"pveum acl modify /nodes --users {api_user} --roles {nodes}",
        f"pveum user token add {api_user} {api_token} --privsep 0",
    ])


def text(data, name: str) -> str:
    return str(data.get(name, "")).strip()


def number(data, name: str, low: int, high: int, label: str) -> int:
    raw = text(data, name)
    if not (raw.isdigit() and low <= int(raw) <= high):
        raise NotAllowed(f"{label} tiene que ser un número entre {low} y {high}.")
    return int(raw)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def _copy(x):
    return {k: _copy(v) for k, v in x.items()} if isinstance(x, dict) else list(x) if isinstance(x, list) else x


def _flat(x: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in x.items():
        out.update(_flat(v, f"{prefix}{k}.") if isinstance(v, dict) else {prefix + k: v})
    return out
