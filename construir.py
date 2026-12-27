#!/usr/bin/env python3
"""Junta la app y su instalador en un solo archivo: dist/instalar-pbo.pyz"""

import shutil
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent

with tempfile.TemporaryDirectory() as tmp:
    out = Path(tmp) / "app"
    shutil.copytree(ROOT / "pbo", out / "pbo", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "requirements.txt", out)
    shutil.copy(ROOT / "instalar.py", out / "__main__.py")
    (ROOT / "dist").mkdir(exist_ok=True)
    zipapp.create_archive(out, ROOT / "dist" / "instalar-pbo.pyz", "/usr/bin/env python3")
print("dist/instalar-pbo.pyz")
