#!/bin/bash
# pi-teilen installieren (oder nach neuen Konten erneut ausführen). Aufruf: sudo bash install.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten: sudo bash install.sh"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
LIB=/usr/local/lib/pi-teilen
PY="python3 $LIB/teilen.py"

echo "== 1. Voraussetzungen"
python3 --version
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "python3 ab 3.9 nötig"; exit 1; }
tailscale version | head -1
command -v setfacl >/dev/null || { echo "setfacl fehlt (Paket acl)"; exit 1; }
if command -v zip >/dev/null; then echo "zip: vorhanden (Passwort-ZIPs gehen schnell)"; else echo "zip: fehlt – Passwort-ZIPs gehen trotzdem, nur langsamer (ca. 1 MB/s)"; fi
[ -d /mnt/ssd/users ] || { echo "/mnt/ssd/users fehlt"; exit 1; }

echo "== 2. Programm"
install -d -m 755 "$LIB"
install -m 755 "$HERE/teilen.py" "$LIB/teilen.py"
install -d -m 700 -o root -g root /var/lib/pi-teilen
install -d -m 700 -o root -g root /mnt/ssd/teilen

echo "== 3. Altlasten"
if [ -e /usr/local/sbin/freigabe ]; then rm -f /usr/local/sbin/freigabe; echo "  /usr/local/sbin/freigabe entfernt"; else echo "  /usr/local/sbin/freigabe nicht vorhanden"; fi
$PY altlasten
read -rp "  Diese fremden Funnel-Freigaben jetzt beenden? [j/N] " a
if [ "${a:-n}" = "j" ]; then $PY altlasten-aus; fi

echo "== 4. Postfächer"
ADMIN=$($PY konten | awk -F'\t' '$2=="admin"{print $1; exit}')
[ -n "$ADMIN" ] || { echo "Kein admin-Konto mit Heimatordner /mnt/ssd/users gefunden"; exit 1; }
WATCH=""
while IFS=$'\t' read -r name typ pf sftp; do
  grp=$(id -gn "$name")
  install -d -m 700 -o "$name" -g "$grp" "$pf" "$pf/anfragen" "$pf/ergebnisse"
  for d in "$pf" "$pf/anfragen" "$pf/ergebnisse"; do
    setfacl -m "u:$ADMIN:rwx,m::rwx" "$d"
    setfacl -d -m "u:$ADMIN:rwx,u:$name:rwx" "$d"
  done
  echo "  $name: per SFTP $sftp"
  WATCH="${WATCH}PathChanged=$pf/anfragen"$'\n'
done < <($PY konten)

echo "== 5. Dienst"
cat > /etc/systemd/system/pi-teilen.service <<U
[Unit]
Description=pi-teilen: Freigabe-Aufträge erledigen, Abläufe prüfen
After=tailscaled.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $LIB/teilen.py run
U
cat > /etc/systemd/system/pi-teilen.path <<U
[Unit]
Description=pi-teilen: neue Aufträge sofort erledigen

[Path]
${WATCH}Unit=pi-teilen.service

[Install]
WantedBy=multi-user.target
U
cat > /etc/systemd/system/pi-teilen.timer <<U
[Unit]
Description=pi-teilen: jede Minute Abläufe prüfen (auch nach Neustart)

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=10s
Unit=pi-teilen.service

[Install]
WantedBy=timers.target
U
systemctl daemon-reload
systemctl enable --now pi-teilen.path pi-teilen.timer
systemctl start pi-teilen.service

echo "== Fertig. Status:"
systemctl --no-pager --lines=0 status pi-teilen.path pi-teilen.timer | grep -E "Active|Loaded" || true
tailscale funnel status || true
