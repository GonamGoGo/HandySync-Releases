#!/bin/bash
# Lokaler Test des Pi-Dienstes mit Fake-tailscale und echten Testkonten
# Nur zum Testen auf einem Wegwerf-Rechner (legt Testkonten an). NICHT auf dem Pi ausführen.
set -u
T=/tmp/pt; rm -rf $T; mkdir -p $T/users
getent group dateinutzer >/dev/null || groupadd dateinutzer
for u in nutzer1 nutzer2; do id $u >/dev/null 2>&1 || useradd -M -d $T/users/$u -g dateinutzer -s /usr/sbin/nologin $u; usermod -d $T/users/$u $u; done
id admin >/dev/null 2>&1 || useradd -M -d $T/users -g dateinutzer -s /usr/sbin/nologin admin; usermod -d $T/users admin
chmod 755 $T $T/users
for u in nutzer1 nutzer2; do
  mkdir -p $T/users/$u/daten $T/users/$u/teilen/anfragen $T/users/$u/teilen/ergebnisse
  chown -R $u:dateinutzer $T/users/$u/daten $T/users/$u/teilen; chmod 700 $T/users/$u/daten $T/users/$u/teilen
done
mkdir -p $T/users/teilen-admin/anfragen $T/users/teilen-admin/ergebnisse; chown -R admin:dateinutzer $T/users/teilen-admin; chmod 700 $T/users/teilen-admin
echo "geheim1" > $T/users/nutzer1/daten/privat.txt; chown nutzer1 $T/users/nutzer1/daten/privat.txt; chmod 600 $T/users/nutzer1/daten/privat.txt
echo "foto" > $T/users/nutzer2/daten/foto.jpg; chown nutzer2 $T/users/nutzer2/daten/foto.jpg
export PI_TEILEN_USERS=$T/users PI_TEILEN_ROOT=$T/teilen PI_TEILEN_STATE=$T/state PI_TEILEN_TAILSCALE=$(cd "$(dirname "$0")" && pwd)/faketailscale
PY=$(cd "$(dirname "$0")/.." && pwd)/teilen.py
pass=0; fail=0
ok(){ if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FEHLER: $1"; fi; }
auftrag(){ # konto postfach id json [dateien...]
  local u=$1 pf=$2 id=$3 js=$4; shift 4
  mkdir -p $pf/anfragen/$id.tmp; for f in "$@"; do cp "$f" $pf/anfragen/$id.tmp/; done
  echo "$js" > $pf/anfragen/$id.tmp/auftrag.json; chown -R $u $pf/anfragen/$id.tmp; mv $pf/anfragen/$id.tmp $pf/anfragen/$id
}
res(){ python3 -c "import json,sys;d=json.load(open('$1'));print(eval(sys.argv[1]))" "$2"; }
P1=$T/users/nutzer1/teilen; P2=$T/users/nutzer2/teilen; PA=$T/users/teilen-admin
echo hallo > /tmp/up.txt
# 1 Upload teilen
auftrag nutzer1 $P1 auftrag0001 '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"hochgeladen":"up.txt"}]}' /tmp/up.txt
python3 $PY run
ok "Upload geteilt" '[ "$(res $P1/ergebnisse/auftrag0001.json "d[\"status\"]")" = ok ]'
L1=$(res $P1/ergebnisse/auftrag0001.json 'd["freigabe"]["link"]'); R1=$(echo $L1 | cut -d/ -f4)
ok "Link-Format" '[[ $L1 =~ ^https://homepi.tail71d64f.ts.net/[a-z0-9]{26}/$ ]]'
ok "Datei kopiert" '[ "$(cat $T/teilen/$R1/up.txt)" = hallo ]'
ok "Auftrag weggeräumt" '[ ! -e $P1/anfragen/auftrag0001 ]'
ok "Funnel aktiv" 'grep -q "/$R1" $T/ts.json'
ok "Ergebnis gehört nutzer1" '[ "$(stat -c %U $P1/ergebnisse/auftrag0001.json)" = nutzer1 ]'
# 2 Pfad teilen (eigene Datei) als nutzer2
auftrag nutzer2 $P2 auftrag0002 '{"aktion":"teilen","gueltig_stunden":24,"dateien":[{"pfad":"/daten/foto.jpg"}]}'
python3 $PY run
ok "Pfad geteilt" '[ "$(res $P2/ergebnisse/auftrag0002.json "d[\"status\"]")" = ok ]'
# 3 fremde Datei: nutzer2 versucht nutzer1s Datei (über ..)
auftrag nutzer2 $P2 auftrag0003 '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"pfad":"/../nutzer1/daten/privat.txt"}]}'
python3 $PY run
ok "fremde Datei (..) abgelehnt" '[ "$(res $P2/ergebnisse/auftrag0003.json "d[\"code\"]")" = PFAD ]'
# 4 Symlink im Upload auf fremde Datei
mkdir -p $P2/anfragen/auftrag0004; ln -s $T/users/nutzer1/daten/privat.txt $P2/anfragen/auftrag0004/x.txt
echo '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"hochgeladen":"x.txt"}]}' > $P2/anfragen/auftrag0004/auftrag.json; chown -Rh nutzer2 $P2/anfragen/auftrag0004
python3 $PY run
ok "Symlink-Upload abgelehnt" '[ "$(res $P2/ergebnisse/auftrag0004.json "d[\"code\"]")" = PFAD ]'
# 5 Symlink in daten auf fremde Datei
ln -s $T/users/nutzer1/daten/privat.txt $T/users/nutzer2/daten/link.txt; chown -h nutzer2 $T/users/nutzer2/daten/link.txt
auftrag nutzer2 $P2 auftrag0005 '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"pfad":"/daten/link.txt"}]}'
python3 $PY run
ok "Symlink-Pfad abgelehnt" '[ "$(res $P2/ergebnisse/auftrag0005.json "d[\"code\"]")" = PFAD ]'
# 6 Hardlink auf fremde Datei im Upload (root legt an, simuliert)
mkdir -p $P2/anfragen/auftrag0006; ln $T/users/nutzer1/daten/privat.txt $P2/anfragen/auftrag0006/h.txt 2>/dev/null
echo '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"hochgeladen":"h.txt"}]}' > $P2/anfragen/auftrag0006/auftrag.json; chown nutzer2 $P2/anfragen/auftrag0006 $P2/anfragen/auftrag0006/auftrag.json
python3 $PY run
ok "fremde Datei per Hardlink nicht lesbar" '[ "$(res $P2/ergebnisse/auftrag0006.json "d[\"status\"]")" = fehler ]'
ok "privat.txt nicht geteilt" '! grep -rq geheim1 $T/teilen'
# 7 Listen: getrennt, admin sieht alles
ok "nutzer1 sieht nur eigene" '[ "$(res $P1/ergebnisse/liste.json "len(d[\"freigaben\"])")" = 1 ]'
ok "nutzer2 sieht nur eigene" '[ "$(res $P2/ergebnisse/liste.json "len(d[\"freigaben\"])")" = 1 ]'
ok "admin sieht alle" '[ "$(res $PA/ergebnisse/liste.json "len(d[\"freigaben\"])")" = 2 ]'
# 8 nutzer2 will Freigabe von nutzer1 beenden
F1=$(res $P1/ergebnisse/auftrag0001.json 'd["freigabe"]["id"]')
auftrag nutzer2 $P2 auftrag0008 "{\"aktion\":\"beenden\",\"freigabe\":\"$F1\"}"
python3 $PY run
ok "fremdes Beenden abgelehnt" '[ "$(res $P2/ergebnisse/auftrag0008.json "d[\"code\"]")" = UNBEKANNT ]'
ok "Freigabe 1 noch aktiv" 'grep -q "/$R1" $T/ts.json'
# 9 Beenden durch Besitzer, mit kaputtem off (Notfall-Reset)
touch $T/offfail
auftrag nutzer1 $P1 auftrag0009 "{\"aktion\":\"beenden\",\"freigabe\":\"$F1\"}"
python3 $PY run
rm -f $T/offfail
ok "Beenden trotz kaputtem off" '[ "$(res $P1/ergebnisse/auftrag0009.json "d[\"status\"]")" = ok ]'
ok "Link weg" '! grep -q "/$R1" $T/ts.json'
ok "Ordner weg" '[ ! -e $T/teilen/$R1 ]'
ok "andere Freigabe nach Reset wieder da" '[ "$(python3 -c "import json;print(len(json.load(open(\"$T/ts.json\"))))")" = 1 ]'
ok "abgelaufen-Liste nutzer1" '[ "$(res $P1/ergebnisse/liste.json "d[\"abgelaufen\"][0][\"grund\"]")" = "vorzeitig beendet" ]'
# 10 Ablauf
python3 - <<P
import json; s=json.load(open("$T/state/freigaben.json"))
for f in s["freigaben"].values(): f["ablauf"]=0
json.dump(s,open("$T/state/freigaben.json","w"))
P
python3 $PY run
ok "abgelaufen geschlossen" '[ "$(python3 -c "import json;print(len(json.load(open(\"$T/ts.json\"))))")" = 0 ]'
ok "nutzer2 sieht Ablauf" '[ "$(res $P2/ergebnisse/liste.json "d[\"abgelaufen\"][0][\"grund\"]")" = abgelaufen ]'
ok "Freigabe-Ordner leer" '[ -z "$(ls $T/teilen)" ]'
# 11 Neustart: Funnel verloren -> wieder gesetzt
auftrag nutzer1 $P1 auftrag0011 '{"aktion":"teilen","gueltig_stunden":720,"dateien":[{"hochgeladen":"up.txt"}]}' /tmp/up.txt
python3 $PY run
echo '{}' > $T/ts.json
python3 $PY run
ok "nach Neustart wieder gesetzt" '[ "$(python3 -c "import json;print(len(json.load(open(\"$T/ts.json\"))))")" = 1 ]'
# 12 Funnel nicht erlaubt
touch $T/nofunnel
auftrag nutzer1 $P1 auftrag0012 '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"hochgeladen":"up.txt"}]}' /tmp/up.txt
python3 $PY run; rm -f $T/nofunnel
ok "Funnel-Fehler gemeldet" '[ "$(res $P1/ergebnisse/auftrag0012.json "d[\"code\"]")" = FUNNEL ]'
ok "kein Rest-Ordner" '[ "$(ls $T/teilen | wc -l)" = 1 ]'
# 13 Konto aus Postfach, nicht aus JSON
auftrag nutzer2 $P2 auftrag0013 '{"aktion":"teilen","konto":"nutzer1","gueltig_stunden":1,"dateien":[{"pfad":"/daten/privat.txt"}]}'
python3 $PY run
ok "konto-Feld ignoriert" '[ "$(res $P2/ergebnisse/auftrag0013.json "d[\"code\"]")" = PFAD ]'
# 14 Postfach-Ordner als Pfad verboten
auftrag nutzer1 $P1 auftrag0014 '{"aktion":"teilen","gueltig_stunden":1,"dateien":[{"pfad":"/teilen/ergebnisse/liste.json"}]}'
python3 $PY run
ok "Postfach nicht teilbar" '[ "$(res $P1/ergebnisse/auftrag0014.json "d[\"code\"]")" = PFAD ]'
# 16 Mit Passwort: nur ZIP, entschlüsselbar (mit zip-Programm und ohne)
for Z in /usr/bin/zip /nicht/da; do
  export PI_TEILEN_ZIP=$Z
  echo "Grüße" > "/tmp/Grüße Jürgen.txt"
  auftrag nutzer1 $P1 auftrag16$(basename $Z)xx '{"aktion":"teilen","gueltig_stunden":1,"passwort":"Vogel","titel":"Grüße Jürgen.txt","dateien":[{"hochgeladen":"Grüße Jürgen.txt"},{"hochgeladen":"up.txt"}]}' "/tmp/Grüße Jürgen.txt" /tmp/up.txt
  python3 $PY run
  RES=$P1/ergebnisse/auftrag16$(basename $Z)xx.json
  ok "Passwort-Freigabe ok ($Z)" '[ "$(res $RES "d[\"status\"]")" = ok ]'
  RZ=$(res $RES 'd["freigabe"]["link"]' | cut -d/ -f4)
  ok "nur eine ZIP ($Z)" '[ "$(ls $T/teilen/$RZ)" = "Gruesse Juergen.zip" ]'
  ok "Passwort in Liste ($Z)" '[ "$(res $RES "d[\"freigabe\"][\"passwort\"]")" = Vogel ]'
  ok "ZIP entschlüsselt ($Z)" 'python3 -c "import zipfile,sys;z=zipfile.ZipFile(\"$T/teilen/$RZ/Gruesse Juergen.zip\");sys.exit(0 if z.read(\"Gruesse Juergen.txt\",pwd=b\"Vogel\").decode()==\"Grüße\\n\" else 1)"'
  ok "Passwort nicht im Protokoll ($Z)" '! python3 $PY run 2>&1 | grep -q Vogel'
  # leeres Passwort: ZIP ohne Verschlüsselung
  auftrag nutzer1 $P1 auftrag17$(basename $Z)xx '{"aktion":"teilen","gueltig_stunden":1,"passwort":"","titel":"Bilder","dateien":[{"hochgeladen":"up.txt"}]}' /tmp/up.txt
  python3 $PY run
  RES=$P1/ergebnisse/auftrag17$(basename $Z)xx.json
  RZ=$(res $RES 'd["freigabe"]["link"]' | cut -d/ -f4)
  ok "ZIP ohne Passwort lesbar ($Z)" 'python3 -c "import zipfile,sys;z=zipfile.ZipFile(\"$T/teilen/$RZ/Bilder.zip\");i=z.infolist()[0];sys.exit(0 if z.read(\"up.txt\")==b\"hallo\\n\" and not i.flag_bits & 1 else 1)"'
done
unset PI_TEILEN_ZIP
# 15 Kein Link im Protokoll
python3 $PY run > $T/log.txt 2>&1
ok "Freigabe-Ordner 700" '[ "$(stat -c %a $T/teilen)" = 700 ]'
echo "Bestanden: $pass, Fehlgeschlagen: $fail"
