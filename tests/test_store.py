import json
import stat

import pytest

from pbo import rules
from pbo.store import CorruptFile, Store
from zoneinfo import ZoneInfo


def test_files_are_private(tmp_path):
    s = Store(tmp_path / "d")
    s.secrets["proxmox_token"] = "x"
    s.save_secrets(), s.save_settings(), s.save_state(), s.audit("a", "b")
    for f in (tmp_path / "d").iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f


def test_half_written_state_uses_previous(tmp_path):
    s = Store(tmp_path)
    for n in (1.0, 2.0):
        s.state["last_review"] = n
        s.save_state()
    (tmp_path / "estado.json").write_text('{"last_rev')
    assert Store(tmp_path).state["last_review"] == 1.0


def test_unreadable_settings_stop_the_app(tmp_path):
    (tmp_path / "ajustes.json").write_text("{")
    with pytest.raises(CorruptFile):
        Store(tmp_path)


def test_new_settings_get_defaults(tmp_path):
    (tmp_path / "ajustes.json").write_text(json.dumps({"panel": {"port": 9000}}))
    s = Store(tmp_path).settings
    assert s["panel"] == {"username": "admin", "port": 9000, "trusted_proxy": ""} and s["mode"] == "simulacion"


def test_cut_line_does_not_break_the_log(tmp_path):
    s = Store(tmp_path)
    s.audit("a", "uno")
    f = next(tmp_path.glob("auditoria-*.jsonl"))
    f.write_text(f.read_text() + '{"who": "cort')
    s.audit("a", "dos")
    assert [e["action"] for e in s.audit_log.last()] == ["dos", "uno"]


def test_clock_changes_keep_one_review_a_day():
    tz = ZoneInfo("Europe/Madrid")
    now = 1_774_500_000.0  # la semana del cambio de hora de marzo de 2026
    slots = []
    for _ in range(7):
        now = rules.next_slot(now, "02:30", list(range(7)), tz)
        slots.append(now)
    assert len(set(slots)) == 7 and all(82000 < b - a < 90001 for a, b in zip(slots, slots[1:]))
