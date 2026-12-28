#!/usr/bin/env python3
"""Mete la app dentro de install.sh y deja el instalador completo en dist/install.sh"""

import base64
import io
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def clean(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if "__pycache__" in info.name:
        return None
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
    for name in ("pbo", "requirements.txt", "instalar.py", "LICENSE"):
        tar.add(ROOT / name, arcname=name, filter=clean)

out = ROOT / "dist" / "install.sh"
out.parent.mkdir(exist_ok=True)
out.write_text((ROOT / "install.sh").read_text(encoding="utf-8") + "#__APP__\n"
               + base64.encodebytes(buffer.getvalue()).decode(), encoding="utf-8")
print("dist/install.sh")
