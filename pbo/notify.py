"""Avisos por Telegram. Nunca frenan las copias: se envían desde su propio hilo."""

import logging
import queue
import threading

import httpx

from .i18n import translate

# httpx anota las direcciones a las que llama, y la de Telegram lleva la clave dentro.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

API = "https://api.telegram.org"


def send_telegram(token: str, chat_id: str, text: str, api: str = API) -> str | None:
    """Envía un mensaje. Devuelve None si va bien, o el motivo del fallo sin la clave."""
    try:
        r = httpx.post(f"{api}/bot{token}/sendMessage",
                       json={"chat_id": chat_id, "text": text[:4000]}, timeout=15)
        if r.status_code == 200:
            return None
        try:
            detail = str(r.json().get("description", ""))
        except (ValueError, AttributeError):
            detail = ""
        return f"Telegram responde {r.status_code} {detail}".replace(token, "***").strip()
    except Exception as e:  # cualquier fallo de red o de datos: el aviso se pierde, la copia no
        return f"No se pudo contactar con Telegram ({type(e).__name__})"


class Notifier:
    def __init__(self, store, api: str = API):
        self.store = store
        self.api = api
        self.pending: queue.Queue = queue.Queue(maxsize=200)
        threading.Thread(target=self._run, daemon=True, name="telegram").start()

    def send(self, text: str) -> None:
        with self.store.lock:
            if not self.store.settings["telegram"]["enabled"]:
                return
            text = translate(text, self.store.settings["language"])
        try:
            self.pending.put_nowait(text)
        except queue.Full:
            pass

    def _run(self) -> None:
        while True:
            text = self.pending.get()
            try:
                with self.store.lock:
                    chat = self.store.settings["telegram"]["chat_id"]
                    token = self.store.secrets["telegram_token"]
                error = send_telegram(token, chat, text, self.api) if token and chat else "Falta la clave o el chat"
                if error:
                    self.store.history.add({"kind": "aviso", "result": "error",
                                            "detail": f"No se envió un aviso: {error}"})
            except Exception:
                logging.exception("Fallo al enviar un aviso")
            finally:
                self.pending.task_done()
