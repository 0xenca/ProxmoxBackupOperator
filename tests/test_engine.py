"""Las decisiones, la cola y el borrado, contra el Proxmox de mentira."""

import threading

import pytest

from fake_proxmox import certificate
from pbo import rules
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


WINDOWS = {"agent": 1, "boot": "order=scsi0;ide2", "bios": "ovmf", "ostype": "win11",
           "efidisk0": "local-lvm:vm-100-disk-0,efitype=4m,pre-enrolled-keys=1,size=4M",
           "scsi0": "local-lvm:vm-100-disk-1,discard=on,iothread=1,size=1T",
           "ide2": "local:iso/virtio.iso,media=cdrom,size=709474K", "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0"}


def test_windows_off_and_untouched_is_not_copied(w):
    """La configuración es la misma, aunque Proxmox la escriba de otra forma en la copia y en su API."""
    w.pve.guest(100, "win", **WINDOWS)
    w.pve.guests[100]["pending"] = {"memory": 8192, "ide2": "none,media=cdrom"}  # sin aplicar: tampoco está en la copia
    w.pve.backup(100, 2, config={
        "agent": "yes", "efidisk0": "file=local-lvm:vm-100-disk-0,size=4096K,pre-enrolled-keys=1,efitype=4m,ms-cert=2023",
        "scsi0": "local-lvm:vm-100-disk-1,size=1024G,iothread=1,discard=1", "ide2": "local:iso/virtio.iso,media=cdrom",
        "vmgenid": "otro", "meta": "creation-qemu=9.0.2"})
    assert w.decide(100).action == "no", w.decide(100).reason


def test_a_real_change_is_named_without_showing_secrets(w):
    w.pve.guest(100, "win", **{**WINDOWS, "scsi0": "local-lvm:vm-100-disk-1,discard=on,iothread=1,size=2T"}, args="-clave s3creta")
    w.pve.backup(100, 2, config={"scsi0": WINDOWS["scsi0"], "args": "-clave antigua"})
    d = w.decide(100)
    assert d.action == "copiar" and "args, scsi0 size" in d.reason
    _, copy = w.service.decision(w.service.machine(100))
    shown = rules.config_changes(copy["config"], w.service.machine(100)["config"])
    assert {"option": "scsi0 size", "before": "1T", "after": "2T"} in shown
    assert "antigua" not in str(shown) + str(w.store.state) and "s3creta" not in str(shown)


def test_copies_known_by_an_older_version_are_compared_again(w):
    w.pve.guest(100, "win", **WINDOWS)
    volid = w.pve.backup(100, 2)
    w.decide(100)
    info = w.store.state["copies"][volid]
    del info["config"]
    info.update(config_hash="viejo", ours=True)
    assert w.decide(100).action == "no" and info is not None
    assert w.store.state["copies"][volid]["ours"]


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
    assert [m for m, _ in kinds] == ["POST", "PUT", "POST", "PUT", "DELETE"]
    assert w.last()["deleted"] == old


def test_keeps_as_many_previous_copies_as_asked(w):
    w.store.settings["keep_previous"] = 2
    w.pve.guest(100, "a")
    protected = w.pve.backup(100, 9, protected=True)
    made = []
    for _ in range(5):
        w.pve.start(100, ago=60, minutes=1)
        w.review(), w.work()
        made += [v for v in w.of(100) if v not in made and v != protected]
        w.clock.advance(DAY)
    assert set(w.of(100)) == {protected, *made[-3:]}
    w.store.settings["keep_previous"] = 0
    w.pve.start(100, ago=60, minutes=1)
    w.review(), w.work()
    assert len(w.of(100)) == 2 and protected in w.of(100)


def test_a_copy_with_warnings_does_not_take_the_place_of_a_good_one():
    def copy(day, **extra):
        return {"volid": f"v{day}", "vmid": 1, "name": "a", "time": day, "size": 1, "protected": False, **extra}
    copies = [copy(1), copy(2), copy(3, warned=True), copy(4)]
    assert [c["volid"] for c in rules.superseded(copies, copies[3], 1)] == ["v1", "v3"]


def test_kept_previous_copies_cannot_be_authorized_as_surplus(w):
    w.store.settings["keep_previous"] = 1
    w.pve.guest(100, "a")
    volids = [w.pve.backup(100, d) for d in (1, 2, 3)]
    w.decide(100)
    assert w.service.authorize(volids) == [volids[2]]
    w.service.clean_authorized()
    assert set(w.of(100)) == set(volids[:2])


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


@pytest.mark.parametrize("kind, shared", [("dir", 0), ("nfs", 1), ("cifs", 1)])
def test_any_storage_registered_in_proxmox(w, kind, shared):
    w.pve.storage_type, w.pve.storage_shared = kind, shared
    w.pve.guest(100, "a")
    w.review(), w.work()
    _used(w)
    w.review(), w.work()
    assert len(w.of(100)) == 1 and w.last()["result"] == "correcto"
    assert {q["storage"] for m, p, q in w.pve.calls if m == "POST"} == {"nube"}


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
    w.clock.advance(600)
    w.pve.guests[100]["name"] = w.pve.guests[100]["config"]["name"] = "b"
    w.work()
    assert w.last()["name"] == "b" and w.last()["result"] == "correcto"
    assert w.service.machine(100)["name"] == "b"
    assert w.service.copies[0]["name"] == "b"


def test_trial_mode_does_not_follow_a_new_name(w):
    w.store.settings.update(mode="prueba", test_machines=["100/a"])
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
        w.service.copy_now(100, "admin")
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


# --- Fallos encontrados en la revisión independiente --------------------------------------------

def _used(w, vmid=100):
    w.clock.advance(DAY)
    w.pve.start(vmid, ago=60, minutes=1)


def test_permission_for_one_machine_does_not_reach_another(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    good = w.of(100)[0]
    _used(w)
    w.pve.fail_next = ["WARNINGS: 1"]
    w.review(), w.work()
    w.pve.guest(101, "b")
    old, _ = w.pve.backup(101, 9), w.pve.backup(101, 1)
    w.service.refresh()
    assert w.service.authorize([]) == [] and w.work() == 0
    w.service.authorize([old])
    w.work()
    assert old not in w.pve.backups and good in w.of(100)


def test_own_copies_of_a_removed_machine_stay(w):
    w.pve.guest(100, "a")
    w.pve.guest(101, "b")
    old = [w.pve.backup(100, d) for d in (9, 5, 1)]
    other, _ = w.pve.backup(101, 9), w.pve.backup(101, 1)
    w.store.settings["manage_external"] = True
    del w.pve.guests[100]
    w.service.refresh()
    w.service.authorize([other, *old])
    w.work()
    assert w.of(100) == sorted(old) and other not in w.pve.backups


def test_a_protected_copy_does_not_replace_the_normal_one(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    normal = w.of(100)[0]
    w.clock.advance(DAY)
    w.service.refresh()
    w.service.copy_now(100, "admin", protected=True)
    w.work()
    assert normal in w.of(100) and len(w.of(100)) == 2 and w.service.surplus() == []


def test_certificate_renewed_during_a_backup(w):
    w.pve.guest(100, "a")
    w.pve.task_seconds = 300
    w.review()
    good, bad = w.pve.cert_pem, certificate(fresh=True)[0]
    p = w.store.settings["proxmox"]

    def sleep(s):
        w.clock.advance(s)
        p["cert_pem"] = bad if 50 < w.clock() - w.store.state["current"]["started"] < 200 else good
    w.service.sleep = sleep
    w.work()
    assert w.last()["result"] == "correcto"


def test_stale_running_status_after_a_backup(w):
    w.pve.guest(100, "a")
    for expected in ("copiar", "no", "no"):
        assert w.review()[100] == expected
        w.work()
        w.service.refresh()
        w.clock.advance(DAY)


def test_daily_copy_delayed_past_midnight(w):
    w.store.settings["frequency_days"] = 1
    w.pve.guest(100, "a", running=True)
    w.clock.now -= 4 * 3600  # 23:00
    w.review()
    w.clock.advance(5400)
    w.work()
    w.clock.advance(DAY - 5400)
    assert w.review()[100] == "copiar"


@pytest.mark.parametrize("seconds", [60, 1500])
def test_cut_when_the_backup_ends(w, seconds):
    """Un corte breve se espera; uno largo acaba en reintento, que reconoce la copia ya hecha."""
    w.pve.guest(100, "a")
    w.review()
    until = w.clock() + seconds
    w.pve.break_paths = ["/log"]

    def sleep(s):
        w.clock.advance(s)
        if w.clock() >= until:
            w.pve.break_paths = []
    w.service.sleep = sleep
    w.work()
    if w.store.state["queue"]:
        w.pve.break_paths = []
        w.clock.advance(15 * 60)
        w.work()
    assert w.last()["result"] == "correcto"
    assert len(w.of(100)) == 1 and w.service.copies[0]["ours"]


def test_lost_answer_and_long_cut(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.lose_response = True
    w.service.sleep = lambda s: (w.clock.advance(s), setattr(w.pve, "down", True))
    w.work()
    assert w.last()["result"] == "error"
    w.pve.down = False
    w.clock.advance(15 * 60)
    w.work()
    assert w.last()["result"] == "correcto" and len(w.of(100)) == 1


def test_missing_file_is_copied_again_later(w):
    w.pve.guest(100, "a")
    w.review()
    w.pve.missing_file = True
    w.work()
    w.pve.missing_file = False
    w.clock.advance(15 * 60)
    w.work()
    assert w.last()["result"] == "correcto" and len(w.of(100)) == 1


def test_one_unreadable_copy_does_not_stop_the_review(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.break_paths = ["extractconfig"]
    assert w.review() == {100: "copiar"}


def test_copy_finished_while_reading_the_list(w):
    w.pve.guest(100, "a")
    w.review()
    real = w.service._learn_copies

    def slow(api, copies):  # el trabajador termina justo después de que el vigilante lea la lista
        w.service._learn_copies = real
        cur = w.service.take_job()
        w.service.refresh = lambda: True
        w.service.run_job(cur)
        del w.service.refresh
        real(api, copies)
    w.service._learn_copies = slow
    w.service._refresh()
    assert {r["vmid"]: r["action"] for r in w.service.review()} == {100: "no"}


def test_brief_empty_listing_keeps_the_memory(w):
    w.pve.guest(100, "a")
    w.review(), w.work()
    w.clock.advance(3 * DAY)
    saved, w.pve.backups = w.pve.backups, {}
    w.service.refresh()
    w.pve.backups = saved
    w.service.refresh()
    assert w.service.copies[0]["ours"]


def test_authorized_delete_is_tried_again(w):
    w.pve.guest(100, "a")
    old, _ = w.pve.backup(100, 9), w.pve.backup(100, 1)
    w.service.refresh()
    w.service.authorize([old])
    w.pve.fail_delete = True
    w.work()
    assert old in w.pve.backups and w.work() == 0
    w.pve.fail_delete = False
    w.clock.advance(3600)
    w.work()
    assert old not in w.pve.backups and not w.store.state["to_delete"]


def test_overdue_review_after_a_long_outage(w):
    w.pve.guest(100, "a")
    w.clock.now -= 600
    w.service.started_at = w.clock()
    w.service.monitor_once()
    w.pve.down = True
    w.clock.advance(5 * 3600)
    w.service.monitor_once()
    w.pve.down = False
    w.service.monitor_once()
    assert len(w.store.state["queue"]) == 1


def test_renamed_while_waiting_to_retry(w):
    w.pve.guest(100, "a")
    w.pve.fail_next = ["job errors"]
    w.review(), w.work()
    w.pve.guests[100]["name"] = w.pve.guests[100]["config"]["name"] = "b"
    w.review(), w.work()
    assert w.last()["name"] == "b" and w.last()["result"] == "correcto"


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


def test_name_that_could_not_be_read_is_asked_again(w):
    w.pve.guest(100, "a")
    old = w.pve.backup(100, 2)
    w.pve.break_paths = ["extractconfig"]
    w.service.refresh()
    c = w.service.copy_by_volid(old)
    assert c["name"] is None and "No hay conexión" in c["problem"]
    w.pve.break_paths = []
    w.service.refresh()
    assert w.service.copy_by_volid(old)["name"] is None, "espera un poco antes de insistir"
    w.service.refresh(names=True)
    assert w.service.copy_by_volid(old)["name"] == "a"


def test_old_logs_are_removed_every_day(w):
    done = []
    w.store.prune_logs = lambda: done.append(1)
    w.service._monitor_step()
    w.clock.advance(DAY)
    w.service._monitor_step(), w.service._monitor_step()
    assert done == [1]


# --- Sin lecturas de fondo ---------------------------------------------------------------------

def quiet(w, hours):
    """Deja pasar el tiempo como los dos hilos y devuelve lo que se le ha pedido a Proxmox."""
    w.pve.calls.clear()
    for _ in range(int(hours * 60)):
        w.clock.advance(60)
        w.service._monitor_step(), w.service.work_once()
    return list(w.pve.calls)


def test_nothing_is_read_without_pending_work(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 1)
    w.clock.now += 3600  # pasada la hora de revisar
    assert quiet(w, 20) == []
    assert quiet(w, 5) and w.service.refreshed_at > w.clock() - 5 * 3600, "a la hora de revisar sí se lee"
    assert w.last("revisión")["who"] == "automático"
    w.pve.down = True
    w.service.refresh()
    w.pve.down = False
    assert quiet(w, 10) == [], "tampoco para ver si ha vuelto la conexión"


def test_last_reading_survives_a_restart_without_asking(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 1)
    w.clock.now += 3600
    w.service.refresh()
    before = (w.service.machines, w.service.copies, w.service.refreshed_at)
    w.pve.calls.clear()
    w.restart()
    assert (w.service.machines, w.service.copies, w.service.refreshed_at) == before
    assert w.service.surplus() == [] and quiet(w, 2) == []


def test_reads_just_before_a_queued_copy(w):
    w.pve.guest(100, "a")
    w.service.refresh()
    w.service.copy_now(100, "admin")
    w.clock.advance(3600)
    w.pve.guest(101, "nueva")
    w.work()
    assert w.last()["result"] == "correcto" and w.service.machine(101)


def test_retries_keep_their_time(w):
    w.pve.guest(100, "a")
    w.pve.fail_next = ["job errors"]
    w.review(), w.work()
    w.clock.advance(15 * 60)
    w.work()
    assert w.last()["attempt"] == 2 and w.last()["result"] == "correcto"


def test_approved_deletions_wait_for_the_connection(w):
    w.pve.guest(100, "a")
    old, _ = w.pve.backup(100, 5), w.pve.backup(100, 1)
    w.service.refresh()
    w.service.authorize([old])
    w.clock.advance(600)
    w.pve.down = True
    w.work()
    assert w.store.state["to_delete"] == {old: 0}, "sin conexión no gasta intentos"
    w.pve.down = False
    w.clock.advance(300)
    w.work()
    assert old not in w.of(100) and not w.store.state["to_delete"]


# --- Saber si se usó, solo con el registro de Proxmox ------------------------------------------

def test_use_between_weekly_reviews_is_seen(w):
    w.pve.guest(100, "a"), w.pve.guest(101, "b")
    w.pve.backup(100, 1), w.pve.backup(101, 1)
    assert w.decide(100).action == w.decide(101).action == rules.SKIP
    w.clock.advance(2 * DAY)
    w.pve.start(100, minutes=5)  # encendida y apagada entre dos lecturas
    w.clock.advance(5 * DAY)
    assert w.decide(100).action == rules.COPY
    assert w.decide(101).action == rules.SKIP


def test_shut_down_from_inside_after_the_copy(w):
    w.pve.guest(100, "a", running=True)
    w.review(), w.work()
    w.clock.advance(3 * DAY)
    w.pve.guests[100]["running"] = False  # apagada desde dentro: no deja tarea
    assert w.decide(100).action == rules.COPY


@pytest.mark.parametrize("status,action", [("start failed: got timeout", rules.COPY), ("unexpected status", rules.COPY),
                                           ("no such disk", rules.SKIP)])
def test_start_that_may_have_worked_counts_as_use(w, status, action):
    w.pve.guest(100, "a")
    w.pve.backup(100, 3)
    w.pve.task("qmstart", 100, w.clock() - DAY, status=status)
    assert w.decide(100).action == action


def test_log_lost_between_readings_means_copy(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 1)
    assert w.decide(100).action == rules.SKIP
    w.clock.advance(7 * DAY)
    w.pve.tasks.clear()  # Proxmox ha rotado el registro
    w.pve.task("aptupdate", start=w.clock() - DAY)
    d = w.decide(100)
    assert d.action == rules.COPY and "Ante la duda" in d.reason


def test_node_that_is_off_leaves_doubt_until_it_is_copied(w):
    w.pve.guest(100, "a")
    w.pve.backup(100, 1)
    w.decide(100)
    w.store.state["task_cursor"]["otro"] = w.clock()
    w.clock.advance(DAY)
    assert w.decide(100).action == rules.COPY
    w.review(), w.work()
    w.clock.advance(DAY)
    assert w.decide(100).action == rules.SKIP, "no se repite cada día mientras siga apagado"


def test_note_has_name_id_and_the_time_proxmox_recorded(w):
    w.store.settings["schedule"]["timezone"] = "Europe/Madrid"
    w.pve.guest(105, "de13-axxxx")
    w.pve.start_delay = 95  # Proxmox tarda en empezarla desde que se le pide
    w.service.refresh()
    w.service.copy_now(105, "admin")
    w.work()
    copy = w.pve.backups[w.of(105)[0]]
    assert copy["notes"] == "de13-axxxx, 105, 2026-12-28 04:01:35"


def test_backup_is_good_even_if_its_note_cannot_be_dated(w):
    w.pve.guest(105, "a")
    w.pve.fail_notes = True
    w.review(), w.work()
    assert w.last()["result"] == "correcto" and len(w.of(105)) == 1
    assert w.pve.backups[w.of(105)[0]]["notes"] == "a, 105"
