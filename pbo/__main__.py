"""Arranque: `python -m pbo` (servicio) o `python -m pbo password` (cambiar la contraseña desde la consola)."""

import getpass
import logging
import os
import sys

import uvicorn

from .auth import MIN_LENGTH, hash_password
from .i18n import translate
from .service import Service
from .store import CorruptFile, Store
from .web import create_app

DATA = os.environ.get("PBO_DATA", "/var/lib/pbo")


def set_password(store: Store) -> int:
    def tr(text: str) -> str:
        return translate(text, store.settings["language"])
    if sys.stdin.isatty():
        first = getpass.getpass(tr("Contraseña nueva del panel: "))
        if first != getpass.getpass(tr("Repítela: ")):
            print(tr("No coinciden."))
            return 1
    else:
        first = sys.stdin.readline().rstrip("\n")
    if len(first) < MIN_LENGTH:
        print(tr(f"Necesita al menos {MIN_LENGTH} caracteres."))
        return 1
    store.secrets["password"] = hash_password(first)
    store.save_secrets()
    store.audit("consola", "cambiar contraseña del panel")
    print(tr("Contraseña cambiada."))
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        store = Store(DATA)
    except CorruptFile as e:
        text = f"{e}. Recupera la carpeta de datos desde una copia de este contenedor."
        print(translate(text, "en"), text, sep="\n", file=sys.stderr)  # sin ajustes no se sabe el idioma
        return 1
    if sys.argv[1:] in (["clave"], ["password"]):
        return set_password(store)
    if not store.secrets["password"]:
        print(translate("Falta la contraseña del panel. Ejecuta: python -m pbo clave", store.settings["language"]), file=sys.stderr)
        return 1
    service = Service(store)
    server: uvicorn.Server

    def restart() -> None:
        server.should_exit = True  # systemd la vuelve a arrancar con el puerto nuevo

    app = create_app(store, service, restart)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=store.settings["panel"]["port"],
                                           access_log=False, server_header=False, proxy_headers=False,
                                           timeout_graceful_shutdown=5))
    service.start()
    try:
        server.run()
    finally:
        service.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
