#!/usr/bin/env python3
"""Instala, actualiza o quita el gestor de copias. Lo lanza install.sh, como root y dentro del contenedor.

Solo usa lo que trae Python, para poder arrancar en un Debian recién creado.
"""

import argparse
import getpass
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pbo.i18n import LANGUAGES, translate

APP = Path("/opt/pbo")
NEW = Path("/opt/pbo.nuevo")
OLD = Path("/opt/pbo.anterior")
DATA = Path("/var/lib/pbo")
UNIT = Path("/etc/systemd/system/pbo.service")
COMMAND = Path("/usr/local/bin/pbo")
USER = "pbo"
MIN_LENGTH = 10
language = "en"

UNIT_TEXT = f"""[Unit]
Description=Proxmox Backup Operator
After=network-online.target
Wants=network-online.target

[Service]
User={USER}
Group={USER}
WorkingDirectory={APP}
Environment=PBO_DATA={DATA}
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart={APP}/venv/bin/python -m pbo
Restart=always
RestartSec=3
TimeoutStopSec=20
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
"""

COMMAND_TEXT = f"""#!/bin/sh
# Órdenes del gestor de copias, en inglés y en español.
case "$1" in
  status|estado) exec systemctl status pbo --no-pager ;;
  log|registro) exec journalctl -u pbo -n 100 --no-pager ;;
  restart|reiniciar) exec systemctl restart pbo ;;
  password|clave)
    systemctl stop pbo
    cd {APP} && runuser -u {USER} -- env PBO_DATA={DATA} venv/bin/python -m pbo password
    r=$?
    systemctl start pbo
    exit $r ;;
  *) echo "pbo status | log | restart | password"; echo "pbo estado | registro | reiniciar | clave"; exit 1 ;;
esac
"""


class Stop(Exception):
    """Algo impide seguir. El texto es para la persona."""


def tr(text: str) -> str:
    return translate(text, language)


def detect_language() -> str:
    """El de la app si ya está instalada; si no, el del sistema. Si no es ninguno de los que hay, inglés."""
    try:
        return json.loads((DATA / "ajustes.json").read_text(encoding="utf-8")).get("language", "es")
    except (OSError, ValueError, AttributeError):
        pass
    found = next((os.environ[k] for k in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(k)), "")
    if found.split(".")[0] in ("", "C", "POSIX"):
        # Al entrar con `pct enter` puede no haber idioma en el entorno, aunque el sistema lo tenga puesto.
        for name in ("/etc/locale.conf", "/etc/default/locale"):
            try:
                m = re.search(r'^\s*(?:LC_ALL|LC_MESSAGES|LANG)="?([^"\n]+)', Path(name).read_text(), re.M)
            except OSError:
                continue
            if m:
                found = m[1]
                break
    return found[:2] if found[:2] in LANGUAGES else "en"


def say(text: str) -> None:
    print(tr(text), flush=True)


def run(*args, **kw) -> subprocess.CompletedProcess:
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True, **kw)
    if r.returncode:
        raise Stop(f"Ha fallado: {' '.join(str(a) for a in args[:4])}\n{(r.stderr or r.stdout).strip()[-1500:]}")
    return r


def ask(question: str, default: str) -> str:
    question = tr(question)
    return input(f"{question} [{default}]: " if default else f"{question}: ").strip() or default


def ask_password() -> str:
    while True:
        first = getpass.getpass(tr(f"Contraseña para entrar en el panel (mínimo {MIN_LENGTH} caracteres): "))
        if len(first) < MIN_LENGTH:
            say("Es demasiado corta.")
        elif first != getpass.getpass(tr("Repítela: ")):
            say("No coinciden.")
        else:
            return first


def check_port(raw) -> int:
    if not str(raw).isdigit() or not 1024 <= int(raw) <= 65535:
        raise Stop("El puerto tiene que ser un número entre 1024 y 65535.")
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", int(raw)))
        except OSError:
            raise Stop(f"El puerto {raw} ya lo usa otro programa. Elige otro.") from None
    return int(raw)


def system_timezone() -> str:
    link = os.path.realpath("/etc/localtime")
    return link.split("/zoneinfo/", 1)[1] if "/zoneinfo/" in link else "UTC"


def check_system() -> None:
    if os.geteuid() != 0:
        raise Stop("Ejecútalo como root.")
    if sys.version_info < (3, 11):
        raise Stop("Hace falta Python 3.11 o más nuevo, como el de Debian 12 o 13.")
    if not Path("/run/systemd/system").exists():
        raise Stop("Este sistema no usa systemd. Usa un contenedor de Debian 13.")
    if not shutil.which("apt-get"):
        raise Stop("Este instalador es para Debian. Usa un contenedor de Debian 13.")


def build(src: Path) -> None:
    """Prepara la versión nueva aparte, sin tocar la que esté funcionando."""
    say("Instalando lo que necesita Python (puede tardar un par de minutos)...")
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    run("apt-get", "update", "-q", env=env)
    run("apt-get", "install", "-y", "-q", "--no-install-recommends", "python3-venv", "ca-certificates", "tzdata", env=env)
    shutil.rmtree(NEW, ignore_errors=True)
    NEW.mkdir(parents=True)
    shutil.copytree(src / "pbo", NEW / "pbo", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(src / "requirements.txt", NEW)
    run(sys.executable, "-m", "venv", NEW / "venv")
    run(NEW / "venv/bin/python", "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-cache-dir",
        "-r", NEW / "requirements.txt")
    run("chmod", "-R", "a+rX,go-w", NEW)


def as_app(*args, stdin: str | None = None) -> None:
    run("runuser", "-u", USER, "--", "env", f"PBO_DATA={DATA}", "PYTHONDONTWRITEBYTECODE=1",
        APP / "venv/bin/python", *args, cwd=APP, input=stdin)


def healthy(port: int) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(30):
        try:
            with opener.open(f"http://127.0.0.1:{port}/entrar", timeout=3) as r:
                if b"/static/estilo.css" in r.read():
                    return True
        except OSError:
            pass
        time.sleep(1)
    return False


def current_port() -> int:
    for name in ("ajustes.json", "ajustes.json.bak"):
        try:
            return int(json.loads((DATA / name).read_text(encoding="utf-8"))["panel"]["port"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    raise Stop(f"No se pueden leer los ajustes de {DATA}. No se ha cambiado nada.")


def swap(first: Path, second: Path) -> None:
    """Pone `first` en marcha y guarda la que había en `second`."""
    subprocess.run(["systemctl", "stop", "pbo"], capture_output=True)
    shutil.rmtree(second, ignore_errors=True)
    if APP.exists():
        APP.rename(second)
    first.rename(APP)


def address() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # no envía nada: solo pregunta por qué interfaz saldría
            return s.getsockname()[0]
        except OSError:
            return tr("IP-del-contenedor")


def install(args) -> None:
    check_system()
    update = (DATA / "ajustes.json").exists() and (DATA / "claves.json").exists()
    if update:
        port = current_port()
        say("Ya está instalado: lo actualizo y conservo tus ajustes y tu historial.")
    else:
        say("Instalación nueva.")
        port = check_port(args.puerto or ask("Puerto del panel", "8080"))
        user = args.usuario or ask("Usuario del panel", "admin")
        if not user.replace(".", "").replace("-", "").replace("_", "").isalnum() or len(user) > 50:
            raise Stop("El usuario solo puede tener letras, números, punto y guion.")
        # Los contenedores vienen en UTC: ofrecerlo como respuesta por defecto hace que se acepte sin querer.
        guess = "" if system_timezone() in ("UTC", "Etc/UTC") else system_timezone()
        zones = Path("/usr/share/zoneinfo")
        while True:
            zone = args.zona or ask("Tu zona horaria, por ejemplo Europe/Madrid", guess)
            if re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", zone) and (not zones.exists() or (zones / zone).is_file()):
                break
            if args.zona:
                raise Stop(f"No existe la zona horaria {zone}. Ejemplo: Europe/Madrid")
            say("No existe esa zona horaria. Escríbela así: Europe/Madrid")
        if not args.zona and zones.exists():
            say(f"Hora en {zone}: {datetime.now(ZoneInfo(zone)):%H:%M}. Se puede cambiar después en Ajustes.")
        proxy = args.nginx if args.nginx is not None else ask("IP de tu nginx (Intro si no usas)", "")
        if proxy and not re.fullmatch(r"[0-9a-fA-F.:]{3,45}", proxy):
            raise Stop("La dirección de nginx tiene que ser una IP.")
        password = sys.stdin.readline().rstrip("\n") if args.clave_por_entrada else ask_password()
        if len(password) < MIN_LENGTH:
            raise Stop(f"La contraseña necesita al menos {MIN_LENGTH} caracteres.")

    build(Path(__file__).resolve().parent)
    try:
        pwd.getpwnam(USER)
    except KeyError:
        run("useradd", "--system", "--home-dir", DATA, "--no-create-home", "--shell", "/usr/sbin/nologin", USER)
    DATA.mkdir(parents=True, exist_ok=True)
    shutil.chown(DATA, USER, USER)
    DATA.chmod(0o700)

    old_files = {f: f.read_text() for f in (UNIT, COMMAND) if f.exists()}
    can_go_back = update and APP.exists()
    try:
        swap(NEW, OLD)
        UNIT.write_text(UNIT_TEXT)
        COMMAND.write_text(COMMAND_TEXT)
        COMMAND.chmod(0o755)
        if not update:
            as_app("-c", "import sys; from pbo.store import Store; s = Store(sys.argv[1]); "
                         "s.settings['panel'].update(port=int(sys.argv[2]), username=sys.argv[3], "
                         "trusted_proxy=sys.argv[5]); s.settings['language'] = sys.argv[6]; "
                         "s.settings['schedule']['timezone'] = sys.argv[4]; s.save_settings()",
                   DATA, port, user, zone, proxy, language)
            as_app("-m", "pbo", "password", stdin=password + "\n")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "pbo")
        run("systemctl", "restart", "pbo")
        say("Comprobando que el panel responde...")
        if not healthy(port):
            log = subprocess.run(["journalctl", "-u", "pbo", "-n", "20", "--no-pager"], capture_output=True, text=True)
            raise Stop(f"El panel no responde.\n{log.stdout}")
    except (Stop, OSError) as e:
        if not (can_go_back and OLD.exists()):
            raise Stop(str(e)) from None
        say("La versión nueva no funciona. Vuelvo a poner la anterior...")
        swap(OLD, NEW)
        for f, text in old_files.items():
            f.write_text(text)
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["systemctl", "restart", "pbo"], capture_output=True)
        state = "La anterior vuelve a funcionar." if healthy(port) else "La anterior tampoco responde: mira «pbo registro»."
        raise Stop(f"{state}\n{e}") from None
    shutil.rmtree(OLD, ignore_errors=True)
    say(f"\nListo. Panel: http://{address()}:{port}")
    if not update:
        say(f"Usuario: {user}. La app está en modo simulación: no copia ni borra nada hasta que tú lo cambies.")
        say("Siguiente paso: entra y abre el asistente, que te guía para conectar con Proxmox.")
    say("Órdenes útiles: pbo estado, pbo registro, pbo reiniciar, pbo clave")


def uninstall(args) -> None:
    if os.geteuid() != 0:
        raise Stop("Ejecútalo como root.")
    if not args.si and input(
            tr("¿Quitar el gestor de copias? Las copias que ya hay en Proxmox no se tocan. (si/no): ")).strip().lower() not in ("si", "sí", "yes"):
        raise Stop("No se ha quitado nada.")
    subprocess.run(["systemctl", "disable", "--now", "pbo"], capture_output=True)
    UNIT.unlink(missing_ok=True)
    COMMAND.unlink(missing_ok=True)
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    for folder in (APP, NEW, OLD):
        shutil.rmtree(folder, ignore_errors=True)
    erase = args.borrar_datos or (not args.si and DATA.exists() and input(
        tr("¿Borrar también tus ajustes, claves, historial y auditoría? Escribe BORRAR para hacerlo: ")).strip() in ("BORRAR", "DELETE"))
    if erase:
        shutil.rmtree(DATA, ignore_errors=True)
        subprocess.run(["userdel", USER], capture_output=True)
        say("Quitado, con sus datos.")
    else:
        say(f"Quitado. Tus datos siguen en {DATA}; si lo vuelves a instalar, los usará.")


def main() -> int:
    global language
    given = next((sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a in ("--language", "--idioma")), None) \
        or next((a.split("=", 1)[1] for a in sys.argv if a.startswith(("--language=", "--idioma="))), None)
    language = given if given in LANGUAGES else detect_language()
    p = argparse.ArgumentParser(prog="bash install.sh", description=tr("Instala, actualiza o quita el gestor de copias de Proxmox."))
    p.add_argument("--language", "--idioma", choices=sorted(LANGUAGES), help=tr("idioma de la app y del instalador: es o en"))
    p.add_argument("--port", "--puerto", dest="puerto", help=tr("puerto del panel (8080 si no se dice)"))
    p.add_argument("--user", "--usuario", dest="usuario", help=tr("usuario del panel"))
    p.add_argument("--timezone", "--zona", dest="zona", help=tr("zona horaria, como Europe/Madrid"))
    p.add_argument("--nginx", help=tr("IP de tu nginx, para saber desde dónde entra cada uno"))
    p.add_argument("--password-stdin", "--clave-por-entrada", dest="clave_por_entrada", action="store_true",
                   help=tr("lee la contraseña de la entrada estándar"))
    p.add_argument("--uninstall", "--desinstalar", dest="desinstalar", action="store_true", help=tr("quita la app"))
    p.add_argument("--delete-data", "--borrar-datos", dest="borrar_datos", action="store_true",
                   help=tr("con --desinstalar, borra también los datos"))
    p.add_argument("--yes", "--si", dest="si", action="store_true",
                   help=tr("con --desinstalar, no pregunta y conserva los datos"))
    args = p.parse_args()
    try:
        uninstall(args) if args.desinstalar else install(args)
    except Stop as e:
        print(tr(f"\nNo se ha podido terminar. {e}"), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print(tr("\nInterrumpido."), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
