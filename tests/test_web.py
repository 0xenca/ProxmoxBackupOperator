import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from fake_proxmox import TOKEN
from pbo import stats
from pbo.auth import hash_password
from pbo.web import create_app

PASSWORD = "una clave larga"
BOT = "123456:" + "A" * 35


@pytest.fixture
def site(w):
    w.store.secrets["password"] = hash_password(PASSWORD)
    app = create_app(w.store, w.service)
    w.app = app
    with TestClient(app, follow_redirects=True) as c:
        yield c


def login(c, password=PASSWORD, **kw):
    return c.post("/entrar", data={"username": "admin", "password": password}, **kw)


def csrf(c, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text)[1]


def post(c, path, **data):
    return c.post(path, data={"csrf": csrf(c), **data})


def test_everything_needs_login(site, w):
    for r in w.app.routes:
        path = getattr(r, "path", "")
        if path in ("/entrar", "/static"):
            continue
        path = path.replace("{vmid}", "100").replace("{job_id}", "x")
        for method in r.methods - {"HEAD"}:
            resp = site.request(method, path, follow_redirects=False)
            assert resp.status_code in (303, 401), (method, path, resp.status_code)
            assert resp.status_code == 401 or resp.headers["location"] == "/entrar"


def test_posts_need_the_page_token(site, w):
    login(site)
    for r in w.app.routes:
        if "POST" in (getattr(r, "methods", None) or ()) and r.path != "/entrar":
            path = r.path.replace("{vmid}", "100").replace("{job_id}", "x")
            assert site.post(path, data={}).status_code == 403, path


def test_lock_after_five_failures(site, w):
    for _ in range(5):
        assert login(site, "mala").status_code == 401
    assert login(site).status_code == 429
    w.app.state.auth.clock = lambda: __import__("time").time() + 16 * 60
    assert login(site).status_code == 200


def test_pages_render_and_hide_secrets(site, w):
    w.store.secrets["telegram_token"] = BOT
    w.pve.guest(100, "<b>web</b>", running=True)
    w.pve.backup(100, 3), w.pve.backup(100, 5)
    w.service.refresh(), w.service.review(), w.work()
    login(site)
    for path in ("/", "/copias", "/historial", "/historial?vmid=100", "/auditoria", "/ajustes", "/ajustes?huella=1"):
        r = site.get(path)
        assert r.status_code == 200, path
        assert TOKEN not in r.text and BOT not in r.text and "scrypt$" not in r.text and "BEGIN CERT" not in r.text
        assert "<b>web" not in r.text
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_secrets_never_reach_the_audit(site, w):
    login(site)
    new = "99999999-aaaa-bbbb-cccc-dddddddddddd"
    p = w.store.settings["proxmox"]
    post(site, "/ajustes/proxmox", host=p["host"], port=str(p["port"]), token_id=p["token_id"], token=new, tls="huella")
    post(site, "/ajustes/telegram", token=BOT, chat_id="5", enabled="1")
    assert w.store.secrets["proxmox_token"] == new and w.store.secrets["telegram_token"] == BOT
    for f in w.folder.glob("*"):
        if not f.name.startswith("claves.json"):
            assert new not in f.read_text() and BOT not in f.read_text(), f


def test_token_is_not_sent_to_another_server(site, w):
    login(site)
    r = post(site, "/ajustes/proxmox", host="otro.example", port="8006", token_id="copias@pve!app", token="", tls="huella")
    assert "escribe otra vez la clave" in r.text and w.store.settings["proxmox"]["host"] == "127.0.0.1"


def test_first_setup_from_the_panel(site, w):
    p = w.store.settings["proxmox"]
    port = p["port"]
    p.update(host="", cert_pem="", storage="", token_id="")
    w.store.secrets["proxmox_token"] = ""
    w.pve.guest(100, "a")
    login(site)
    post(site, "/ajustes/proxmox", host="127.0.0.1", port=str(port), token_id="copias@pve!app", token=TOKEN, tls="huella")
    page = site.get("/ajustes").text
    print_ = re.search(r'name="fingerprint" value="([^"]+)"', page)[1]
    assert "Guardado" in post(site, "/ajustes/huella", fingerprint=print_).text
    assert "Conexión correcta" in post(site, "/ajustes/probar").text
    assert "Guardado" in post(site, "/ajustes/almacenamiento", storage="nube").text
    post(site, "/actualizar")
    assert "Se copiar" in site.get("/").text


def test_wizard_from_start_to_end(site, w):
    p = w.store.settings["proxmox"]
    port = p["port"]
    p.update(host="", cert_pem="", storage="", token_id="")
    w.store.secrets["proxmox_token"] = ""
    w.pve.guest(100, "a")
    login(site)
    assert "/conectar" in site.get("/").text
    assert "pveum" not in site.get("/conectar?almacen=x;rm -rf").text, "un nombre raro no llega a las órdenes"
    page = site.get("/conectar?almacen=nube").text
    assert "pveum acl modify /storage/nube --users copias@pve --roles CopiasAlmacen" in page
    assert "pveum user token add copias@pve app --privsep 0" in page

    r = post(site, "/ajustes/proxmox?desde=asistente", host="127.0.0.1", port=str(port), token_id="copias@pve!app",
             token=TOKEN, tls="huella")
    assert r.url.path == "/conectar" and w.pve.calls == [], "la clave no sale hasta confirmar la huella"
    print_ = re.search(r'name="fingerprint" value="([^"]+)"', r.text)[1]

    w.pve.privs["/vms"] = ["VM.Audit"]
    r = post(site, "/ajustes/huella?desde=asistente", fingerprint=print_)
    assert "VM.Backup" in r.text and "pveum acl modify /vms --users copias@pve --roles CopiasMaquinas" in r.text
    assert "Guardar y terminar" not in r.text
    w.pve.privs["/vms"].append("VM.Backup")
    assert "Guardar y terminar" in site.get("/conectar").text

    r = post(site, "/ajustes/almacenamiento?desde=asistente", storage="nube")
    assert "Conectado" in r.text and TOKEN not in r.text
    assert w.pve.wrote() == [] and w.service.configured()


def test_wizard_explains_a_wrong_key(site, w):
    w.store.secrets["proxmox_token"] = "00000000-0000"
    login(site)
    assert "rechaza el token" in site.get("/conectar").text


def test_saving_a_machine_never_starts_a_copy(site, w):
    """Excluir una máquina que esperaba en la cola y volver a incluirla la copiaba fuera de su hora."""
    w.pve.guest(100, "a")
    w.pve.guest(101, "b")
    login(site)
    w.service.refresh()
    assert "a (100), b (101)" in post(site, "/revisar").text
    assert "quitado de la cola" in post(site, "/maquinas/101/ajustes", excluded="1").text
    assert "No se copia nada ahora" in post(site, "/maquinas/101/ajustes").text
    w.service._monitor_step()
    w.work()
    assert w.of(100) and not w.of(101)
    w.clock.advance(86400)
    w.service.monitor_once(), w.work()
    assert w.of(101), "en la revisión programada sí se copia"


def test_excluding_keeps_a_copy_asked_by_hand(site, w):
    w.pve.guest(100, "a")
    login(site)
    w.service.refresh()
    post(site, "/maquinas/100/copiar")
    post(site, "/maquinas/100/ajustes", excluded="1")
    assert w.work() and w.of(100)


def test_audit_names_the_machine_and_the_cause(site, w):
    w.pve.guest(100, "contabilidad")
    login(site)
    w.service.refresh()
    w.store.audit("admin", "pedir copia", "100")  # como lo apuntaban las versiones anteriores
    post(site, "/maquinas/100/ajustes", excluded="1", frequency_days="3")
    post(site, "/maquinas/100/ajustes")
    post(site, "/maquinas/100/copiar")
    w.work()
    post(site, "/copias/proteger", volid=w.of(100)[0], protected="1")
    entries = {e["action"]: e for e in w.store.audit_log.last()}
    assert entries["empezar copia"]["name"] == "contabilidad" and "pulsado por admin" in entries["empezar copia"]["detail"]
    assert "4.0 GB" in entries["terminar copia"]["detail"]
    page = site.get("/auditoria").text
    assert page.count("<strong>contabilidad</strong>") == 7
    assert "excluida: no → sí; frecuencia: la general → 3 días" in page


def test_old_audit_entries_read_in_plain_words(site, w):
    login(site)
    w.store.audit("admin", "cambiar ajustes", "modo", detail="mode: simulacion → prueba; test_machines: [] → ['118/w11', '119/b']")
    w.store.audit("admin", "cambiar ajustes", "x", detail="manage_external: False → True; proxmox.storage:  → nube")
    page = site.get("/auditoria").text
    assert "máquinas de prueba: nada → 118/w11, 119/b" in page
    assert "borrar también las que no hizo la app: no → sí" in page and "test_machines" not in page


def test_filters_search_everything_kept(site, w):
    login(site)
    w.store.audit("admin", "acción rara", "118", "error", "Falló el Túnel", vmid=118, name="win-plantilla")
    for i in range(250):
        w.store.audit("admin", "otra")
    assert "Acción rara" not in site.get("/auditoria").text
    for q in ("detalle=tunel", "maquina=118", "accion=RARA", "resultado=error"):
        page = site.get("/auditoria?" + q).text
        assert "Acción rara" in page and "Filtro: 1 de" in page and ">Otra<" not in page, q
    assert "Nada coincide" in site.get("/auditoria?detalle=zzz").text
    assert "<b>" not in site.get("/auditoria?detalle=%22%3E%3Cb%3E").text
    w.store.history.add({"kind": "copia", "vmid": 118, "name": "win-plantilla", "result": "correcto", "detail": "x",
                         "started": 1, "ended": 2, "size": 5})
    assert "win-plantilla" in site.get("/historial?que=118").text
    assert "win-plantilla" in site.get("/historial?que=copia+de+win").text
    assert "Nada coincide" in site.get("/historial?que=119").text


def test_analytics(site, w):
    login(site)
    assert "aún no ha hecho ninguna copia" in site.get("/analiticas").text
    now = w.clock()
    base = {"kind": "copia", "vmid": 100, "name": "a", "detail": "", "started": 0, "ended": 100}
    entries = [{**base, "ts": now, "result": "correcto", "size": 30e9}, {**base, "ts": now, "result": "error"},
               {**base, "ts": now, "result": "cancelada"},
               {**base, "ts": now - 86400, "result": "aviso", "size": 20e9},
               {**base, "ts": now - 40 * 86400, "result": "correcto", "size": 1e9}]
    s = stats.summary(entries, {}, now, w.service.tz)
    assert len(s["days"]) == 30 and s["days"][-1]["size"] == 30e9 and s["days"][-2]["size"] == 20e9
    m = s["machines"][0]
    assert (m["done"], m["failed"], m["size"], m["change"], m["mean"]) == (2, 1, 50e9, 50, 100)
    for i in range(35):
        w.store.note_space(f"2020-01-{i:02}", 1, 1, stats.last_days(now, w.service.tz))
    assert not any(d.startswith("2020") for d in w.store.space["days"])


def test_long_logs_are_paged(site, w):
    login(site)
    for i in range(205):
        w.store.audit("admin", f"acción{i:03}")
    first, second = site.get("/auditoria").text, site.get("/auditoria?pagina=2").text
    assert "Acción204" in first and "Acción000" not in first and "Más antiguos" in first
    assert "Acción000" in second and "Más antiguos" not in second and "Más recientes" in second
    assert site.get("/auditoria?pagina=x").status_code == 200


def test_the_panel_has_no_colours():
    css = (Path(__file__).parent.parent / "pbo/static/estilo.css").read_text()
    for c in re.findall(r"#([0-9a-fA-F]{3,6})\b", css):
        c = c if len(c) == 6 else "".join(x * 2 for x in c)
        assert c[:2] == c[2:4] == c[4:], c


def test_how_many_previous_copies_to_keep(site, w):
    login(site)
    for bad in ("", "-1", "x", "101"):
        assert 'role="alert"' in post(site, "/ajustes/conservar", keep_previous=bad).text
    assert "Guardado" in post(site, "/ajustes/conservar", keep_previous="3").text
    assert w.store.settings["keep_previous"] == 3 and not w.store.settings["manage_external"]


def test_manual_copy_and_machine_settings(site, w):
    w.pve.guest(100, "a")
    w.service.refresh()
    login(site)
    assert "añadida a la cola" in post(site, "/maquinas/100/copiar", protected="1").text
    w.work()
    assert w.pve.backups[w.of(100)[0]]["protected"]
    assert "protegida" in site.get("/copias").text
    assert "Quítale antes" in post(site, "/copias/borrar", volid=w.of(100)[0]).text
    post(site, "/copias/proteger", volid=w.of(100)[0], protected="0")
    assert "Copia borrada" in post(site, "/copias/borrar", volid=w.of(100)[0]).text
    assert not w.of(100)
    post(site, "/maquinas/100/ajustes", excluded="1", frequency_days="2")
    assert w.store.settings["machines"]["100/a"] == {"excluded": True, "frequency_days": 2}
    who = {e["action"]: e["who"] for e in w.store.audit_log.last()}
    assert who["pedir copia protegida"] == who["borrar copia a mano"] == "admin"


def test_real_mode_needs_confirmation(site, w):
    w.store.settings["mode"] = "simulacion"
    login(site)
    assert "marca la casilla" in post(site, "/ajustes/modo", mode="real").text
    assert w.store.settings["mode"] == "simulacion"
    post(site, "/ajustes/modo", mode="real", confirm="1")
    assert w.store.settings["mode"] == "real"


def test_bad_values_are_explained(site, w):
    login(site)
    good = dict(time="04:00", timezone="Europe/Madrid", weekdays="1", frequency_days="3", retry_minutes="5, 10")
    for bad in ({"time": "25:00"}, {"timezone": "Marte"}, {"frequency_days": "0"}, {"retry_minutes": "a"}, {"weekdays": "9"}):
        assert 'role="alert"' in post(site, "/ajustes/horario", **{**good, **bad}).text, bad
    assert "Guardado" in post(site, "/ajustes/horario", **good).text
    assert w.store.settings["schedule"] == {"time": "04:00", "weekdays": [1], "timezone": "Europe/Madrid"}


def test_password_change_closes_sessions(site, w):
    login(site)
    base = dict(username="admin", port="8080", trusted_proxy="")
    r = post(site, "/ajustes/panel", **base, current_password="no", new_password="otra clave larga", repeat_password="otra clave larga")
    assert "contraseña actual" in r.text
    post(site, "/ajustes/panel", **base, current_password=PASSWORD, new_password="otra clave larga", repeat_password="otra clave larga")
    assert site.get("/", follow_redirects=False).status_code == 303
    assert login(site, "otra clave larga").status_code == 200


def test_many_logins_at_once_do_not_skip_the_lock(w):
    from concurrent.futures import ThreadPoolExecutor
    from pbo.auth import Auth
    a = Auth()
    with ThreadPoolExecutor(20) as pool:
        assert list(pool.map(lambda _: a.attempt("x"), range(60))).count(0) == 5


def test_changing_server_forgets_its_task_log(site, w):
    w.pve.guest(100, "a")
    w.service.refresh()
    login(site)
    post(site, "/ajustes/proxmox", host="otro.example", port="8006", token_id="copias@pve!app", token=TOKEN, tls="huella")
    assert w.store.state["log_from"] == {} and w.store.settings["proxmox"]["cert_pem"] == ""


def test_forged_address_is_ignored(site, w):
    login(site, "mala", headers={"X-Forwarded-For": "1.2.3.4"})
    assert w.store.audit_log.last(1)[0]["ip"] == "testclient"
    w.store.settings["panel"]["trusted_proxy"] = "testclient"
    login(site, "mala", headers={"X-Forwarded-For": "9.9.9.9, 1.2.3.4"})
    assert w.store.audit_log.last(1)[0]["ip"] == "1.2.3.4"


def test_telegram_failure_hides_the_key_and_blocks_nothing(w):
    from pbo.notify import Notifier
    w.store.settings["telegram"] = {"enabled": True, "chat_id": "5"}
    w.store.secrets["telegram_token"] = BOT
    n = Notifier(w.store, api="http://127.0.0.1:9")
    n.send("hola")
    n.pending.join()
    e = w.last("aviso")
    assert "No se envió" in e["detail"] and BOT not in str(e)


def test_status_says_what_is_being_read(site, w):
    login(site)
    assert site.get("/estado").json()["phase"] == ""
    w.service.phase = "Leyendo las máquinas: 3 de 12"
    assert site.get("/estado").json()["phase"] == "Leyendo las máquinas: 3 de 12"
    assert "Leyendo las máquinas: 3 de 12" in site.get("/").text
    w.store.settings["language"] = "en"
    assert site.get("/estado").json()["phase"] == "Reading machines: 3 of 12"


def test_changing_the_storage_reads_again_and_forgets_the_old_one(site, w):
    w.pve.guest(100, "a")
    login(site)
    w.service.refresh()
    w.service.storages.append({"storage": "otro", "type": "nfs", "active": 0})
    post(site, "/ajustes/almacenamiento", storage="otro")
    assert not w.service.machines and w.service.refreshed_at is None
    assert w.store.state["connection"]["ok"] is False
    w.service.storages.append({"storage": "nube", "type": "cifs", "active": 1})
    from fake_proxmox import STORAGE
    w.service.storages.append({"storage": STORAGE, "type": "cifs", "active": 1})
    post(site, "/ajustes/almacenamiento", storage=STORAGE)
    assert w.service.machine(100) and w.service.refreshed_at


def test_opening_pages_does_not_read_proxmox(site, w):
    w.pve.guest(100, "a")
    login(site)
    w.service.refresh()
    w.pve.calls.clear()
    for path in ("/", "/copias", "/historial", "/auditoria", "/analiticas", "/ajustes", "/estado"):
        assert site.get(path).status_code == 200
    assert not w.pve.calls
