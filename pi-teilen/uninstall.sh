#!/bin/bash
# pi-teilen restlos entfernen: alle Freigaben beenden, Dienst, Programm, Daten und Postfächer löschen.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten: sudo bash uninstall.sh"; exit 1; }
LIB=/usr/local/lib/pi-teilen
systemctl disable --now pi-teilen.path pi-teilen.timer 2>/dev/null
systemctl stop pi-teilen.service 2>/dev/null
if [ -f "$LIB/teilen.py" ]; then
  echo "Beende alle Freigaben …"
  python3 "$LIB/teilen.py" alle-aus
  python3 "$LIB/teilen.py" konten | while IFS=$'\t' read -r name typ pf sftp; do
    [ -d "$pf" ] && rm -rf -- "$pf" && echo "  Postfach entfernt: $pf"
  done
fi
rm -f /etc/systemd/system/pi-teilen.service /etc/systemd/system/pi-teilen.path /etc/systemd/system/pi-teilen.timer
systemctl daemon-reload
rm -rf -- "$LIB" /var/lib/pi-teilen /mnt/ssd/teilen
echo "pi-teilen ist entfernt."
tailscale funnel status || true
