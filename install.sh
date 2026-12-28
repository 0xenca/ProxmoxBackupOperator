#!/usr/bin/env bash
# Proxmox Backup Operator installer. Run it as root inside the container:
#
#   bash install.sh               installs and sets everything up, or updates an existing install
#   bash install.sh --uninstall   removes it; asks before deleting your data
#   bash install.sh --help        every option
#
# Copyright (c) 2026 0xenca. Free to use; modification and redistribution are not permitted.
# License: https://github.com/0xenca/ProxmoxBackupOperator/blob/main/LICENSE
#
# Instala Python si falta y deja el resto a instalar.py. La app va dentro de este mismo
# archivo (lo prepara construir.py); si no la lleva, usa la carpeta donde está.
#
# Si el archivo ha pasado por Windows, bash falla por sus saltos de línea. La orden que sigue los corrige
# y vuelve a empezar. Tiene que ser la primera, ir en una sola línea y acabar en almohadilla.
grep -q $'\r$' "$0" 2>/dev/null && sed -i 's/\r$//' "$0" && exec bash "$0" "$@" #
set -euo pipefail

# Español si la app ya está instalada en español o si lo está el sistema; si no, inglés.
spanish() {
  local settings=/var/lib/pbo/ajustes.json found
  if [ -f "$settings" ]; then ! grep -q '"language": "en"' "$settings"; return; fi
  found="${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}"
  case "${found%%.*}" in
    ''|C|POSIX) found=$(cat /etc/locale.conf /etc/default/locale 2>/dev/null | sed -nE 's/^ *(LC_ALL|LC_MESSAGES|LANG)="?([^"]+).*/\2/p' | head -n1) ;;
  esac
  case "$found" in es*) return 0 ;; esac
  return 1
}

# say "texto en español" "text in English"
say() { if [ "$ES" = 1 ]; then echo "$1"; else echo "$2"; fi; }

fail() { { echo; say "No se ha podido terminar. $1" "Could not finish. $2"; } >&2; exit 1; }

main() {
  local self="${BASH_SOURCE[0]:-}" folder line
  ES=0; if spanish; then ES=1; fi
  case " $* " in *" --language en "*|*" --language=en "*|*" --idioma en "*|*" --idioma=en "*) ES=0 ;; *" --language es "*|*" --language=es "*|*" --idioma es "*|*" --idioma=es "*) ES=1 ;; esac
  [ -f "$self" ] || fail "Guarda antes el archivo y ejecútalo con: bash install.sh" \
    "Save the file first and run it with: bash install.sh"
  [ "$(id -u)" -eq 0 ] || fail "Ejecútalo como root." \
    "Run it as root."
  if command -v pveversion >/dev/null || [ -d /etc/pve ]; then
    fail "Esto es tu servidor Proxmox. Ejecútalo dentro del contenedor, no aquí. No se ha cambiado nada." \
    "This is your Proxmox host. Run it inside the container, not here. Nothing was changed."
  fi
  command -v apt-get >/dev/null || fail "Este instalador es para Debian. Usa un contenedor de Debian 13." \
    "This installer is for Debian. Use a Debian 13 container."

  line=$(grep -an -m1 '^#__APP__$' "$self" | cut -d: -f1 || true)
  if [ -n "$line" ]; then
    folder=$(mktemp -d)
    trap "rm -rf '$folder'" EXIT
    tail -n "+$((line + 1))" "$self" | base64 -d 2>/dev/null | tar -xzf - -C "$folder" 2>/dev/null \
      || fail "El archivo install.sh está incompleto. Vuelve a copiarlo. No se ha cambiado nada." \
    "The install.sh file is incomplete. Copy it again. Nothing was changed."
  else
    folder=$(cd "$(dirname "$self")" && pwd)
    [ -f "$folder/instalar.py" ] || fail "Falta la app junto a install.sh. Usa el install.sh completo." \
    "The app is missing next to install.sh. Use the full install.sh."
  fi

  if ! command -v python3 >/dev/null; then
    say "Instalando Python..." "Installing Python..."
    { apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends python3; } >/dev/null \
      || fail "No se ha podido instalar Python. Comprueba que el contenedor tiene Internet." \
    "Python could not be installed. Check that the container has Internet access."
  fi
  PYTHONDONTWRITEBYTECODE=1 python3 "$folder/instalar.py" "$@"
}

main "$@"
exit
