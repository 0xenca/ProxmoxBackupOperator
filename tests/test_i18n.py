"""La app habla los dos idiomas: ningún texto para personas se queda sin traducir."""

import ast
import json
import re
from pathlib import Path

import pytest

import instalar
from pbo import i18n
from pbo.i18n import translate

from tests.test_web import csrf, login, post, site  # noqa: F401

ROOT = Path(__file__).parent.parent
CATALOG = json.loads((ROOT / "pbo/idiomas/en.json").read_text(encoding="utf-8"))
# Funciones cuyo primer texto (o los que se indiquen) lee una persona.
SPEAK = {"NotAllowed", "ProxmoxError", "WriteBlocked", "CorruptFile", "Decision", "Stop", "say", "ask", "tr", "send",
         "back", "act", "save", "number", "audit", "add", "append", "_"}
QUIET = {"id", "vmid", "warning", "exception", "add_argument"}


def spoken(path):
    """Los textos fijos y las f-strings de las llamadas de SPEAK, con «7» en las partes variables."""
    for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(call, ast.Call) or getattr(call.func, "id", getattr(call.func, "attr", "")) not in SPEAK:
            continue
        for arg in [*call.args, *(k.value for k in call.keywords)]:
            if isinstance(arg, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "7" for v in arg.values)
            elif isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                text = arg.value
            else:
                continue
            if re.search(r"[A-Za-zÁ-ú]{3}", text) and " " in text.strip() and not text.startswith(("pveum", "import ")):
                yield text


@pytest.mark.parametrize("name", ["pbo/web.py", "pbo/service.py", "pbo/rules.py", "pbo/proxmox.py", "pbo/notify.py",
                                  "pbo/store.py", "pbo/__main__.py", "instalar.py"])
def test_every_message_has_a_translation(name):
    missing = [t for t in spoken(ROOT / name) if translate(t, "en") == t]
    assert not missing


def test_every_template_text_has_a_translation():
    for path in (ROOT / "pbo/templates").glob("*.html"):
        source = path.read_text(encoding="utf-8")
        for m in re.finditer(r"""\b_\((?:'([^']*)'|"([^"]*)")""", source):
            assert (m[1] or m[2]) in CATALOG, (path.name, m[0])


def test_translations_keep_their_variables():
    for source, target in CATALOG.items():
        assert sorted(set(re.findall(r"\{(\w+)", source))) == sorted(set(re.findall(r"\{(\w+)", target))), source


def test_every_text_comes_out_whole():
    def fill(text):
        return re.sub(r"\{\w+(:t)?\}", "7", text)
    for source, target in CATALOG.items():
        assert translate(fill(source), "en") == fill(target)


@pytest.mark.parametrize("text, english", [
    ("Copia hecha y comprobada. 4.4 GB en 1 min. No se ha borrado ninguna copia",
     "Backup made and verified. 4.4 GB in 1 min. No backup was deleted"),
    ("excluida: no → sí; frecuencia: la general → 3 días", "excluded: no → yes; frequency: the general one → 3 days"),
    ("La copia ha fallado en Proxmox: job errors. Se reintenta el 24/12/2026 a las 19:25",
     "The backup failed in Proxmox: job errors. Retrying on 2026-12-24 19:25"),
    ("días de revisión: lunes, martes → sábado", "review days: Monday, Tuesday → Saturday"),
    ("mi-servidor", "mi-servidor"), ("", "")])
def test_joined_messages(text, english):
    assert translate(text, "en") == english
    assert translate(text, "es") == text


def test_switching_language_covers_old_entries(site, w):  # noqa: F811
    w.pve.guest(100, "a")
    w.service.refresh()
    w.service.review()
    w.work()
    login(site)
    assert "Copia hecha y comprobada" in site.get("/auditoria").text
    page = post(site, "/idioma", language="en", back="/auditoria").text
    assert '<html lang="en">' in page and "Finish backup" in page and "Backup made and verified" in page
    for path in ("/", "/copias", "/historial", "/auditoria", "/analiticas", "/ajustes", "/conectar?almacen=x"):
        page = site.get(path).text  # también los textos de los atributos
        assert not re.search(r"[áéíóúñ¿¡«»]", page.replace("Español", "")), path
    assert "Finish backup" in site.get("/auditoria?accion=finish").text
    assert "pveum user add backups@pve" in site.get("/conectar?almacen=x").text
    post(site, "/idioma", language="xx", back="//malo.example")
    assert w.store.settings["language"] == "en"
    post(site, "/idioma", language="es", back="/")
    assert "Máquinas" in site.get("/").text


def test_language_before_signing_in(site, w):  # noqa: F811
    assert "Contraseña" in site.get("/entrar").text and "Password" in site.get("/entrar?idioma=en").text
    assert w.store.settings["language"] == "es", "mirar la página no cambia nada"
    assert "Wrong username" in site.post("/entrar?idioma=en", data={"username": "x", "password": "y"}).text
    from tests.test_web import PASSWORD
    site.post("/entrar?idioma=en", data={"username": "admin", "password": PASSWORD})
    assert w.store.settings["language"] == "en"


def test_language_of_new_and_older_installs(tmp_path):
    from pbo.store import Store
    assert Store(tmp_path / "nueva").settings["language"] == "en"
    (tmp_path / "vieja").mkdir()
    (tmp_path / "vieja/ajustes.json").write_text('{"mode": "real"}')
    assert Store(tmp_path / "vieja").settings["language"] == "es"


def test_telegram_speaks_the_chosen_language(w):
    from pbo.notify import Notifier
    n = Notifier.__new__(Notifier)
    import queue
    n.store, n.pending = w.store, queue.Queue()
    w.store.settings["telegram"]["enabled"] = True
    w.store.settings["language"] = "en"
    n.send("✅ a (100): copia hecha en 3 min, 4.0 GB. Copias anteriores borradas: 1.")
    assert n.pending.get() == "✅ a (100): backed up in 3 min, 4.0 GB. Older backups deleted: 1."


@pytest.mark.parametrize("env, saved, expected", [
    ({"LANG": "es_ES.UTF-8"}, None, "es"), ({"LANG": "en_US.UTF-8"}, None, "en"), ({"LANG": "de_DE.UTF-8"}, None, "en"),
    ({"LC_ALL": "es_MX.UTF-8", "LANG": "en_US.UTF-8"}, None, "es"),
    ({"LANG": "en_US.UTF-8"}, "{}", "es"), ({"LANG": "es_ES.UTF-8"}, '{"language": "en"}', "en")])
def test_installer_detects_the_language(env, saved, expected, tmp_path, monkeypatch):
    for k in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(instalar, "DATA", tmp_path)
    if saved:
        (tmp_path / "ajustes.json").write_text(saved)
    assert instalar.detect_language() == expected
