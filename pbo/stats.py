"""Analíticas de los últimos 30 días, a partir del historial y del espacio ocupado cada día."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .store import LOG_DAYS


def day_of(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).date().isoformat()


def last_days(now: float, tz: ZoneInfo) -> list[str]:
    today = datetime.fromtimestamp(now, tz).date()
    return [(today - timedelta(days=n)).isoformat() for n in reversed(range(LOG_DAYS))]


def summary(entries: list[dict], space: dict[str, dict], now: float, tz: ZoneInfo) -> dict:
    """`entries`: apuntes del historial, los más recientes primero. `space`: día -> tamaño y número de copias."""
    days = {d: {"day": d, "size": 0, "seconds": 0, "done": 0, "failed": 0, "space": space.get(d, {}).get("size"),
                "count": space.get(d, {}).get("count")} for d in last_days(now, tz)}
    machines: dict[tuple, dict] = {}
    for e in entries:
        if e.get("kind") != "copia" or e.get("result") not in ("correcto", "aviso", "error"):
            continue
        day = days.get(day_of(e["ts"], tz))
        if day is None:
            continue
        m = machines.setdefault((e["vmid"], e["name"]), {
            "vmid": e["vmid"], "name": e["name"], "done": 0, "failed": 0, "size": 0, "seconds": 0, "last": 0, "first": 0})
        size = e.get("size") or 0
        for row in (day, m):
            if e["result"] == "error" or not size:
                row["failed"] += 1
            else:
                row["done"] += 1
                row["size"] += size
                row["seconds"] += max(0, e["ended"] - e["started"])
        if e["result"] != "error" and size:
            m["last"] = m["last"] or size
            m["first"] = size
    rows = sorted(machines.values(), key=lambda m: (-m["size"], m["vmid"]))
    total = {k: sum(m[k] for m in rows) for k in ("done", "failed", "size", "seconds")}
    for row in (*rows, total):
        row["mean"] = row["seconds"] / row["done"] if row["done"] else None
        row["speed"] = row["size"] / row["seconds"] if row["seconds"] else None
    for m in rows:
        m["change"] = (m["last"] - m["first"]) / m["first"] * 100 if m["done"] > 1 else None
    return {"days": list(days.values()), "machines": rows, "total": total}
