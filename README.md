# Proxmox Backup Operator

Panel web que decide cuándo copiar cada máquina de Proxmox, como lo haría una persona: si se ha usado o ha cambiado desde su última copia, la copia; si no, no hace nada. Las copias las hace Proxmox con su propio backup.

- **[Guía](docs/GUIA.md)** para instalar, usar y restaurar.
- `bash install.sh`, dentro del contenedor, instala y configura todo.
- `python3 construir.py` crea `dist/install.sh`, el mismo instalador con la app dentro, en un solo archivo.

## Desarrollo

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/python tests/fake_proxmox.py   # un Proxmox de mentira para probar el panel
```

| Archivo | Qué hace |
| --- | --- |
| `pbo/rules.py` | Las reglas: cuándo copiar y qué sobra. Sin red ni disco |
| `pbo/service.py` | Vigilancia, cola, reintentos y borrado |
| `pbo/proxmox.py` | Llamadas a la API de Proxmox. Lo que copia, protege o borra pasa por el guardián del modo simulación |
| `pbo/store.py` | Datos en JSON |
| `pbo/web.py`, `pbo/auth.py` | Panel y acceso |
| `pbo/notify.py` | Telegram |
| `install.sh`, `instalar.py` | Instalador: el primero prepara Python y lanza el segundo |
