# pi-teilen – Dateien per Link teilen (Raspberry Pi)

Serverteil für „Mit Raspberry Pi teilen“ in HandySync (Android und Windows).
Die Apps legen Aufträge per SFTP ins Postfach ihres Kontos. Ein kleiner Root-Dienst
legt die Freigabe an und gibt sie über **Tailscale Funnel** als HTTPS-Link frei.
Der Link ist nur zum Herunterladen.

## Installieren
Per `ssh pi@192.168.0.230`:

```
cd /tmp && rm -rf pi-teilen && mkdir pi-teilen && cd pi-teilen
for f in teilen.py install.sh uninstall.sh; do curl -fsSLO https://raw.githubusercontent.com/GonamGoGo/HandySync-Releases/main/pi-teilen/$f; done
less teilen.py install.sh      # einmal durchlesen (q = beenden)
sudo bash install.sh
```

`install.sh` fragt einmal nach, bevor es alte Funnel-Freigaben beendet.
Kommt ein neues Konto dazu: `sudo bash install.sh` einfach nochmal ausführen.

## Entfernen
```
sudo bash /tmp/pi-teilen/uninstall.sh
```
(oder die Datei vorher wie oben neu laden). Beendet alle Freigaben und löscht alles unten Genannte.

## Was liegt wo
| Datei / Ordner | Zweck |
|---|---|
| `/usr/local/lib/pi-teilen/teilen.py` | der Dienst (Python, nur Standardbibliothek) |
| `/etc/systemd/system/pi-teilen.service` | führt `teilen.py run` aus |
| `/etc/systemd/system/pi-teilen.path` | startet den Dienst sofort bei neuen Aufträgen |
| `/etc/systemd/system/pi-teilen.timer` | jede Minute: Abläufe prüfen, Soll/Ist abgleichen (auch nach Neustart) |
| `/var/lib/pi-teilen/freigaben.json` | Zustand aller Freigaben (nur root) |
| `/mnt/ssd/teilen/<zufall>/` | Kopien der geteilten Dateien (nur root, außerhalb aller Chroots und Samba-Freigaben) |
| `/mnt/ssd/users/<nutzer>/teilen/` | Postfach je Nutzer, per SFTP `/teilen` (nur der Nutzer + admin) |
| `/mnt/ssd/users/teilen-admin/` | Postfach von admin, per SFTP `/teilen-admin` |

Im Postfach: `anfragen/` (Aufträge der App), `ergebnisse/` (Antworten und `liste.json` mit den aktiven und gerade abgelaufenen Freigaben).

## Passwort
Die Apps schlagen ein Passwort vor (ein einfaches Wort; Feld leeren = ohne Passwort). Der Pi packt alles in
**eine ZIP-Datei**, mit Passwort (klassische ZIP-Verschlüsselung: öffnet überall ohne Zusatzprogramm,
ist aber nur eine leichte Hürde – der lange Zufalls-Link bleibt der eigentliche Schutz).
Dateinamen in der ZIP: Umlaute umgeschrieben (ä → ae …), damit sie überall richtig ankommen.
Ist `zip` installiert, geht das schnell; sonst übernimmt Python (langsamer, ca. 1 MB/s).

## Sicherheit
- Jede Freigabe: eigener Ordner mit 26 Zufallszeichen (> 128 Bit), nur dieser Ordner wird freigegeben.
- Das Konto ergibt sich aus dem Postfach, nie aus dem Auftrag.
- Dateien werden **als das Konto** gelesen (der Kernel prüft dessen Rechte), ohne Symlinks zu folgen, und müssen im eigenen Bereich liegen.
- Abgelehnt wird nur, wenn danach weniger als 2 GB auf der SSD frei wären.
- Links stehen nur in den Ergebnisdateien des eigenen Kontos (und bei admin), nie im Systemprotokoll.
- Nach jeder Änderung wird mit `tailscale serve status --json` geprüft. Lässt sich eine Freigabe nicht beenden: `tailscale serve reset` und alle gültigen Freigaben neu setzen.

## Protokoll ansehen
```
journalctl -u pi-teilen.service --since today
```
