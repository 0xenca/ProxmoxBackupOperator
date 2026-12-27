"""Las decisiones, la cola y el borrado, contra el Proxmox de mentira."""

import threading

import pytest

from fake_proxmox import certificate
from pbo.service import NotAllowed

DAY = 86400


# --- Cuándo copiar -------------------------------------------------------------

def test_off_and_unused_is_not_copied(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    d = w.decide(100)
    assert d.action == "no", d.reason


def test_started_and_stopped_since_last_copy(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.start(100, ago=DAY, minutes=5)
    d = w.decide(100)
    assert d.action == "copiar" and "27/12/2026" in d.reason


def test_failed_start_is_not_use(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.task("qmstart", 100, w.clock() - DAY, status="no such disk")
    assert w.decide(100).action == "no"


def test_restore_counts_as_change(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.task("qmrestore", 100, w.clock() - DAY)
    assert w.decide(100).action == "copiar"


def test_config_change(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.guests[100]["config"]["memory"] = 8192
    d = w.decide(100)
    assert d.action == "copiar" and "configuración" in d.reason


def test_no_copy_with_this_name_and_id(w):
    w.pve.guest(100, "nueva")
    w.pve.backup(100, 1, name="vieja")
    assert w.decide(100).action == "copiar"


def test_running_waits_for_its_frequency(w):
    w.pve.guest(100, "a", running=True)
    w.pve.backup(100, 6, running=True)
    assert w.decide(100).action == "esperar"
    w.store.settings["machines"]["100/a"] = {"frequency_days": 2}
    assert w.decide(100).action == "copiar"


def test_daily_frequency_ignores_queue_delays(w):
    w.pve.guest(100, "a", running=True)
    w.pve.backup(100, 0.9, running=True)  # ayer empezó más tarde por la cola
    w.store.settings["frequency_days"] = 1
    assert w.decide(100).action == "copiar"


def test_copied_running_and_now_off(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 2, running=True)
    assert "encendida y ahora está apagada" in w.decide(100).reason


def test_doubt_means_copy(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 2, log=False)
    assert "duda" in w.decide(100).reason


def test_doubt_when_task_log_is_too_short(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 30)
    w.pve.tasks.clear()
    w.pve.task("aptupdate", start=w.clock() - 5 * DAY)
    assert w.decide(100).action == "copiar"


def test_excluded(w):
    w.pve.guest(100, "a")
    w.store.settings["machines"]["100/a"] = {"excluded": True}
    assert w.review() == {100: "no"}
    assert w.work() == 0


def test_being_copied_does_not_count_as_use(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.guests[100].update(running=True, lock="backup")
    w.service.refresh()
    w.pve.guests[100].update(running=False, lock="")
    assert w.decide(100).action == "no"


def test_seen_running_even_if_cloud_is_down(w):
    w.pve.guest(100, "a", running=True)
    w.pve.backup(100, 3)
    w.pve.storage_active = False
    assert not w.service.refresh()
    w.pve.storage_active = True
    w.pve.guests[100]["running"] = False
    assert w.decide(100).action == "copiar"


# --- Copiar y borrar -------------------------------------------------------------

def test_copy_then_not_needed_again(w):
    w.pve.guest(100, "a")
    assert w.review() == {100: "copiar"}
    w.work()
    assert w.last()["result"] == "correcto" and len(w.of(100)) == 1
    w.clock.advance(DAY)
    assert w.review() == {100: "no"}
    assert len(w.messages.sent) == 1 and "copia hecha" in w.messages.sent[0]


def test_previous_is_deleted_after_new_one(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    old = w.of(100)
    w.clock.advance(DAY)
    w.pve.start(100, ago=3600, minutes=5)
    w.review(), w.work()
    assert len(w.of(100)) == 1 and w.of(100) != old
    kinds = [(m, p.split("/")[-1][:6]) for m, p, _ in w.pve.wrote()]
    assert [m for m, _ in kinds] == ["POST", "POST", "DELETE"]
    assert w.last()["deleted"] == old


def test_proxmox_own_pruning_is_always_off(w):
    w.pve.guest(100, "nueva")
    w.pve.backup(100, 5, name="vieja")
    w.review(), w.work()
    assert all(q["remove"] == "0" for m, p, q in w.pve.calls if m == "POST")
    assert len(w.of(100)) == 2, "la copia con otro nombre no se toca"


def test_protected_is_kept_apart(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    w.service.refresh()
    protected = w.of(100)[0]
    w.service.protect(protected, True)
    for _ in range(2):
        w.clock.advance(DAY)
        w.pve.start(100, ago=3600, minutes=5)
        w.review(), w.work()
    assert protected in w.of(100) and len(w.of(100)) == 2


def test_other_machines_are_never_touched(w):
    for v in (100, 101):
        w.pve.guest(v, "igual")
    w.review(), w.work()
    other = w.of(101)
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.review(), w.work()
    assert w.of(101) == other


def test_failure_keeps_previous_and_retries(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    old = w.of(100)
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.pve.fail_next = ["job errors"] * 4
    w.review(), w.work()
    waits = []
    while w.store.state["queue"]:
        t = w.store.state["queue"][0]["not_before"]
        waits.append(round((t - w.clock()) / 60))
        w.clock.now = t
        w.work()
    assert waits == [15, 60, 240]
    assert w.of(100) == old
    assert w.last()["result"] == "error" and w.last()["attempt"] == 4
    assert len(w.messages.sent) == 3, "éxito inicial, primer fallo y fallo definitivo"


def test_retry_succeeds(w):
    w.pve.guest(100, "a")
    w.pve.fail_next = ["connection lost"]
    w.review(), w.work()
    w.clock.advance(15 * 60)
    w.work()
    assert w.last()["result"] == "correcto" and w.last()["attempt"] == 2


def test_queue_goes_on_while_one_waits_to_retry(w):
    w.pve.guest(100, "a")
    w.pve.guest(101, "b")
    w.pve.fail_next = ["job errors"]
    w.review(), w.work()
    assert not w.of(100) and w.of(101)


def test_ok_but_no_file_is_a_failure(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    old = w.of(100)
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.pve.missing_file = True
    w.review(), w.work()
    assert w.last()["result"] == "error" and w.of(100) == old


def test_cloud_slow_to_show_the_file(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.hide_new = 3
    w.work()
    assert w.last()["result"] == "correcto"


def test_warnings_do_not_delete_previous(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.pve.fail_next = ["WARNINGS: 1"]
    w.review(), w.work()
    assert w.last()["result"] == "aviso" and len(w.of(100)) == 2


def test_failed_delete_is_reported(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.pve.fail_delete = True
    w.review(), w.work()
    assert w.last()["result"] == "aviso" and len(w.of(100)) == 2 and "⚠️" in w.messages.sent[-1]
    w.pve.fail_delete = False  # la siguiente copia buena limpia las dos
    w.clock.advance(DAY)
    w.pve.start(100, ago=60, minutes=1)
    w.review(), w.work()
    assert len(w.of(100)) == 1


def test_cloud_offline_starts_nothing(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.storage_active = False
    w.work()
    assert w.last()["result"] == "error" and not w.pve.wrote()


def test_locked_machine_waits(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.guests[100]["lock"] = "migrate"
    w.work()
    assert "ocupada" in w.last()["detail"] and not w.pve.wrote()


def test_renamed_while_queued(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.guests[100]["name"] = "b"
    w.work()
    assert w.last()["result"] == "cancelada" and not w.pve.wrote()


# --- Copias que ya existían --------------------------------------------------------

def test_existing_copies_need_permission(w):
    w.pve.guest(100, "a")
    w.pve.start(100, ago=60, minutes=1)
    old = [w.pve.backup(100, d) for d in (10, 5)]
    w.review(), w.work()
    assert len(w.of(100)) == 3 and w.last()["result"] == "correcto"
    assert {c["volid"] for c in w.service.surplus()} == set(old)
    assert w.service.authorize([old[0]]) == [old[0]]
    w.work()
    assert old[0] not in w.of(100) and old[1] in w.of(100)


def test_general_permission(w):
    w.pve.guest(100, "a")
    w.pve.start(100, ago=60, minutes=1)
    w.pve.backup(100, 10)
    w.store.settings["manage_external"] = True
    w.review(), w.work()
    assert len(w.of(100)) == 1


def test_cannot_authorize_the_only_copy(w):
    w.pve.guest(100, "a")
    only = w.pve.backup(100, 3)
    w.service.refresh()
    assert w.service.authorize([only]) == []


def test_copy_with_unknown_name_is_kept(w):
    w.pve.guest(100, "a")
    v = w.pve.backup(100, 10)
    w.pve.backups[v]["config"] = None
    w.store.settings["manage_external"] = True
    w.review(), w.work()
    assert v in w.of(100)


def test_copies_of_deleted_machines_stay(w):
    v = w.pve.backup(110, 60, name="ya-no-existe")
    w.pve.guest(100, "a")
    w.store.settings["manage_external"] = True
    w.review(), w.work()
    assert v in w.pve.backups


# --- Simulación ------------------------------------------------------------------------

def test_simulation_never_writes(w):
    w.store.settings["mode"] = "simulacion"
    w.pve.guest(100, "a")
    old = [w.pve.backup(100, d) for d in (10, 5)]
    w.pve.start(100, ago=60, minutes=1)
    assert w.review() == {100: "copiar"}
    assert w.work() == 0
    with pytest.raises(NotAllowed):
        w.service.copy_now(100, "andre")
    with pytest.raises(NotAllowed):
        w.service.protect(old[0], True)
    with pytest.raises(NotAllowed):
        w.service.delete_by_hand(old[0])
    assert w.service.authorize(old) == []
    w.work()
    assert w.pve.wrote() == []
    assert w.last("revisión")["machines"][0]["simulated"]


def test_test_mode_only_touches_the_chosen_one(w):
    w.store.settings.update(mode="prueba", test_machines=["101/b"])
    w.pve.guest(100, "a")
    w.pve.guest(101, "b")
    assert w.review() == {100: "copiar", 101: "copiar"}
    w.work()
    assert not w.of(100) and w.of(101)


def test_back_to_simulation_with_a_job_waiting(w):
    w.pve.guest(100, "a")
    w.review()
    w.store.settings["mode"] = "simulacion"
    w.work()
    assert w.last()["result"] == "cancelada" and w.pve.wrote() == []


# --- Reinicios y cortes --------------------------------------------------------------------

def _interrupted(w):
    """La app se cierra con una copia en marcha."""
    w.pve.task_seconds = 600
    w.service.sleep = lambda s: w.service.stop.set()
    w.service.work_once()


def test_restart_resumes_the_same_backup(w):
    w.pve.guest(100, "a")
    w.review()
    _interrupted(w)
    assert w.store.state["current"]["upid"]
    w.restart()
    w.clock.advance(3600)
    w.work()
    assert w.last()["result"] == "correcto"
    assert len([c for c in w.pve.wrote() if c[0] == "POST"]) == 1


def test_restart_just_after_asking(w):
    w.pve.guest(100, "a")
    w.review()
    _interrupted(w)
    w.store.state["current"]["upid"] = None  # se cerró sin llegar a guardar la respuesta
    w.store.save_state()
    w.restart()
    w.clock.advance(3600)
    w.work()
    assert w.last()["result"] == "correcto" and len(w.of(100)) == 1
    assert len([c for c in w.pve.wrote() if c[0] == "POST"]) == 1


def test_lost_answer_does_not_launch_twice(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.lose_response = True
    w.work()
    assert w.last()["result"] == "correcto" and len([c for c in w.pve.wrote() if c[0] == "POST"]) == 1


def test_connection_drops_during_the_backup(w):
    w.pve.guest(100, "a")
    w.pve.task_seconds = 300
    w.review()
    steps = []

    def sleep(s):
        w.clock.advance(s)
        steps.append(s)
        w.pve.down = 5 < len(steps) < 40
    w.service.sleep = sleep
    w.work()
    assert w.last()["result"] == "correcto" and len(w.of(100)) == 1


def test_cancel_from_panel(w):
    w.pve.guest(100, "a")
    w.pve.task_seconds = 600
    w.review()
    calls = []

    def sleep(s):
        w.clock.advance(s)
        if not calls:
            calls.append(w.service.cancel_current())
    w.service.sleep = sleep
    w.work()
    assert w.last()["result"] == "cancelada" and not w.store.state["queue"] and not w.of(100)


def test_connection_lost_is_told_once(w):
    w.pve.guest(100, "a")
    w.service.refresh()
    w.pve.down = True
    for _ in range(3):
        w.service.refresh()
    assert len(w.messages.sent) == 1
    w.pve.down = False
    w.service.refresh()
    assert len(w.messages.sent) == 2


def test_changed_certificate_is_rejected(w):
    w.store.settings["proxmox"]["cert_pem"] = certificate(fresh=True)[0]
    assert not w.service.refresh()
    assert "certificado" in w.store.state["connection"]["error"]
    assert w.pve.calls == [], "no se llega a enviar el token"


def test_expired_token(w):
    w.store.secrets["proxmox_token"] = "caducado"
    assert not w.service.refresh()
    assert "token" in w.store.state["connection"]["error"]


# --- Horario -----------------------------------------------------------------------------------

def test_schedule(w):
    w.pve.guest(100, "a")
    w.clock.now -= 3600  # 02:00
    w.service.monitor_once()
    assert not w.store.state["queue"], "recién instalada no revisa hasta su hora"
    w.clock.now += 3600 + 30
    w.service.monitor_once()
    assert len(w.store.state["queue"]) == 1
    w.work()
    w.clock.now += 600
    w.service.monitor_once()
    assert len(w.store.history.last(9, lambda e: e["kind"] == "revisión")) == 1


def test_review_waits_until_cloud_is_back(w):
    w.pve.guest(100, "a")
    w.store.state["last_review"] = w.clock() - 3600
    w.pve.storage_active = False
    w.service.monitor_once()
    assert not w.store.history.last(9, lambda e: e["kind"] == "revisión")
    w.pve.storage_active = True
    w.clock.advance(1800)
    w.service.monitor_once()
    assert len(w.store.state["queue"]) == 1


def test_real_threads(w):
    """Con los dos hilos de verdad y el reloj parado en la hora de la revisión."""
    for v in range(100, 104):
        w.pve.guest(v, f"m{v}")
    w.store.state["last_review"] = w.clock() - 3600
    done = threading.Event()
    w.service.sleep = lambda s: w.clock.advance(1)
    w.service.start()
    for _ in range(200):
        if len(w.pve.backups) == 4 and not w.store.state["current"]:
            break
        done.wait(0.1)
    w.service.close()
    assert sorted(b["vmid"] for b in w.pve.backups.values()) == [100, 101, 102, 103]
