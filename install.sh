#!/usr/bin/env bash
# Instalador del gestor de copias. Se ejecuta como root dentro del contenedor:
#
#   bash install.sh                 instala y configura todo, o actualiza si ya estaba
#   bash install.sh --desinstalar   lo quita; pregunta antes de borrar los datos
#   bash install.sh --help          todas las opciones
#
# Instala Python si falta y deja el resto a instalar.py. La app va dentro de este mismo
# archivo (lo prepara construir.py); si no la lleva, usa la carpeta donde está.
#
# Si el archivo ha pasado por Windows, bash falla por sus saltos de línea. La orden que sigue los corrige
# y vuelve a empezar. Tiene que ser la primera, ir en una sola línea y acabar en almohadilla.
grep -q $'\r$' "$0" 2>/dev/null && sed -i 's/\r$//' "$0" && exec bash "$0" "$@" #
set -euo pipefail

fail() { printf '\nNo se ha podido terminar. %s\n' "$1" >&2; exit 1; }

main() {
  local self="${BASH_SOURCE[0]:-}" folder line
  [ -f "$self" ] || fail "Guarda antes el archivo y ejecútalo con: bash install.sh"
  [ "$(id -u)" -eq 0 ] || fail "Ejecútalo como root."
  if command -v pveversion >/dev/null || [ -d /etc/pve ]; then
    fail "Esto es tu servidor Proxmox. Ejecútalo dentro del contenedor, no aquí. No se ha cambiado nada."
  fi
  command -v apt-get >/dev/null || fail "Este instalador es para Debian. Usa un contenedor de Debian 13."

  line=$(grep -an -m1 '^#__APP__$' "$self" | cut -d: -f1 || true)
  if [ -n "$line" ]; then
    folder=$(mktemp -d)
    trap "rm -rf '$folder'" EXIT
    tail -n "+$((line + 1))" "$self" | base64 -d 2>/dev/null | tar -xzf - -C "$folder" 2>/dev/null \
      || fail "El archivo install.sh está incompleto. Vuelve a copiarlo. No se ha cambiado nada."
  else
    folder=$(cd "$(dirname "$self")" && pwd)
    [ -f "$folder/instalar.py" ] || fail "Falta la app junto a install.sh. Usa el install.sh completo."
  fi

  if ! command -v python3 >/dev/null; then
    echo "Instalando Python..."
    { apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends python3; } >/dev/null \
      || fail "No se ha podido instalar Python. Comprueba que el contenedor tiene Internet."
  fi
  PYTHONDONTWRITEBYTECODE=1 python3 "$folder/instalar.py" "$@"
}

main "$@"
exit
