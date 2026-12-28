import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

from fake_proxmox import STORAGE, TOKEN, TOKEN_ID, FakeProxmox  # noqa: E402
from pbo.service import Service  # noqa: E402
from pbo.store import Store  # noqa: E402

START = 1_798_426_800.0  # 28/12/2026 03:00 UTC


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Messages:
    api = ""

    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


class World:
    def __init__(self, folder):
        self.folder = folder
        self.clock = Clock()
        self.pve = FakeProxmox(self.clock)
        self.messages = Messages()
        self.store = Store(folder)
        self.store.settings["proxmox"].update(host="127.0.0.1", port=self.pve.port, token_id=TOKEN_ID,
                                              cert_pem=self.pve.cert_pem, storage=STORAGE)
        self.store.settings["schedule"]["timezone"] = "UTC"
        self.store.settings["language"] = "es"
        self.store.settings["mode"] = "real"
        self.store.secrets["proxmox_token"] = TOKEN
        self.store.save_settings()
        self.store.save_secrets()
        self.pve.task("aptupdate", start=self.clock() - 200 * 86400)  # hay registro de sobra
        self.service = self.new_service()

    def new_service(self):
        return Service(self.store, self.clock, self.clock.advance, self.messages)

    def restart(self):
        """Como si el contenedor se hubiera reiniciado: solo queda lo que está en disco."""
        self.store = Store(self.folder)
        self.service = self.new_service()

    def decide(self, vmid):
        assert self.service.refresh(), self.store.state["connection"]
        return self.service.decision(self.service.machine(vmid))[0]

    def review(self):
        assert self.service.refresh(), self.store.state["connection"]
        return {r["vmid"]: r["action"] for r in self.service.review()}

    def work(self, limit=20):
        n = 0
        while self.service.work_once():
            n += 1
            assert n < limit
        return n

    def of(self, vmid):
        return sorted(v for v, b in self.pve.backups.items() if b["vmid"] == vmid)

    def last(self, kind="copia"):
        return self.store.history.last(1, lambda e: e["kind"] == kind)[0]


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path / "datos")
    yield world
    world.pve.close()
