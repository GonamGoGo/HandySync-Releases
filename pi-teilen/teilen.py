#!/usr/bin/python3
"""
pi-teilen: Dateien per Tailscale Funnel als Link teilen.

Die Apps (HandySync) legen Aufträge per SFTP in das Postfach ihres Kontos:
    <postfach>/anfragen/<auftrags-id>/auftrag.json  (+ hochgeladene Dateien)
Dieser Dienst (läuft als root) erledigt sie und schreibt das Ergebnis nach
    <postfach>/ergebnisse/<auftrags-id>.json
und hält pro Konto eine Übersicht in
    <postfach>/ergebnisse/liste.json

Postfach:  nutzerX -> /mnt/ssd/users/nutzerX/teilen   (per SFTP: /teilen)
           admin   -> /mnt/ssd/users/teilen-admin      (per SFTP: /teilen-admin)
Das Konto ergibt sich IMMER aus dem Postfach, nie aus dem Inhalt des Auftrags.

Aufrufe:
    teilen.py run           Aufträge erledigen, Abläufe prüfen, Soll/Ist abgleichen (systemd)
    teilen.py konten        Konten und Postfächer anzeigen (für install.sh)
    teilen.py altlasten     alle Funnel-Freigaben anzeigen, die nicht von pi-teilen sind
    teilen.py altlasten-aus diese beenden
    teilen.py alle-aus      alle Freigaben von pi-teilen beenden (für uninstall.sh)
    teilen.py _lesen ...    intern: Datei als Konto lesen

Links und Zufallspfade werden nie ins Systemprotokoll geschrieben.
"""

import fcntl
import grp
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import zlib

USERS = os.environ.get("PI_TEILEN_USERS", "/mnt/ssd/users")
SHARE_ROOT = os.environ.get("PI_TEILEN_ROOT", "/mnt/ssd/teilen")
STATE_DIR = os.environ.get("PI_TEILEN_STATE", "/var/lib/pi-teilen")
GROUP = os.environ.get("PI_TEILEN_GROUP", "dateinutzer")
TAILSCALE = os.environ.get("PI_TEILEN_TAILSCALE", "tailscale")
RESERVE = 2 * 1024 ** 3            # so viel muss nach dem Anlegen frei bleiben
KEEP_EXPIRED = 7 * 24 * 3600       # abgelaufene Freigaben so lange in liste.json zeigen
STALE_REQUEST = 24 * 3600          # unfertige Uploads danach wegräumen
GUELTIG = {1, 24, 720}             # Stunden: 1 h, 24 h, 30 Tage
ZIP_BIN = os.environ.get("PI_TEILEN_ZIP", "/usr/bin/zip")  # wenn vorhanden: schneller
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
STATE = os.path.join(STATE_DIR, "freigaben.json")


def log(msg):
    """Ins Systemprotokoll (journald). Nie Links oder Zufallspfade übergeben."""
    print(msg, flush=True)


# ---------------------------------------------------------------- Konten

class Konto:
    def __init__(self, name):
        pw = pwd.getpwnam(name)
        self.name = name
        self.uid = pw.pw_uid
        self.gid = pw.pw_gid
        self.home = os.path.normpath(pw.pw_dir)  # = Chroot
        self.is_admin = self.home == os.path.normpath(USERS)
        if self.is_admin:
            self.postfach = os.path.join(USERS, "teilen-admin")
            self.sftp_postfach = "/teilen-admin"
        else:
            self.postfach = os.path.join(self.home, "teilen")
            self.sftp_postfach = "/teilen"


def konten():
    g = grp.getgrnam(GROUP)
    names = set(g.gr_mem)
    for p in pwd.getpwall():
        if p.pw_gid == g.gr_gid:
            names.add(p.pw_name)
    out = []
    for n in sorted(names):
        try:
            k = Konto(n)
        except KeyError:
            continue
        if k.home == "/" or not k.home.startswith(os.path.normpath(USERS)):
            continue  # nur Konten unter /mnt/ssd/users
        out.append(k)
    return out


def alle_postfaecher():
    return [os.path.join(USERS, "teilen-admin")] + [
        os.path.join(USERS, d, "teilen") for d in os.listdir(USERS)
        if os.path.isdir(os.path.join(USERS, d, "teilen"))
    ]


# ---------------------------------------------------------------- Zustand

def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"freigaben": {}, "abgelaufen": []}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE)


def write_json_for(konto, path, data):
    """Ergebnis atomar schreiben: gehört dem Konto, 640 (admin liest über ACL mit)."""
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.chown(tmp, konto.uid, konto.gid)
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


# ---------------------------------------------------------------- Tailscale

def ts(*args):
    return subprocess.run([TAILSCALE, *args], capture_output=True, text=True, timeout=60)


def serve_status():
    """{pfad: ordner} aller Web-Handler auf Port 443 und ob Funnel an ist."""
    r = ts("serve", "status", "--json")
    if r.returncode != 0:
        raise RuntimeError("FUNNEL")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        data = {}
    handlers, host, funnel = {}, None, False
    for hostport, web in (data.get("Web") or {}).items():
        if not hostport.endswith(":443"):
            continue
        host = hostport.rsplit(":", 1)[0]
        for path, h in (web.get("Handlers") or {}).items():
            handlers[path.rstrip("/") or "/"] = (h or {}).get("Path", "")
    for hostport, on in (data.get("AllowFunnel") or {}).items():
        if hostport.endswith(":443") and on:
            funnel = True
    return handlers, host, funnel


def host_name():
    _, host, _ = serve_status()
    if host:
        return host
    r = ts("status", "--json")
    try:
        return json.loads(r.stdout)["Self"]["DNSName"].rstrip(".")
    except Exception:
        raise RuntimeError("FUNNEL")


def funnel_on(rand, folder):
    r = ts("funnel", "--bg", "--https=443", "--set-path=/" + rand, folder)
    handlers, _, funnel = serve_status()
    if r.returncode != 0 or handlers.get("/" + rand) != folder or not funnel:
        raise RuntimeError("FUNNEL")


def funnel_off(rand):
    ts("funnel", "--https=443", "--set-path=/" + rand, "off")
    handlers, _, _ = serve_status()
    return ("/" + rand) not in handlers


def funnel_rebuild(st):
    """Notfall: alles zurücksetzen und die noch gültigen Freigaben neu setzen."""
    log("Notfall: tailscale serve reset und Freigaben neu setzen")
    ts("serve", "reset")
    for f in st["freigaben"].values():
        try:
            funnel_on(f["rand"], os.path.join(SHARE_ROOT, f["rand"]))
        except RuntimeError:
            log("Freigabe %s konnte nicht neu gesetzt werden" % f["id"])


# ---------------------------------------------------------------- Dateien lesen (als Konto)

def lesen_als_konto(konto, path, erlaubt, verboten, ziel):
    """
    Datei als das Konto lesen (Kernel prüft dessen Rechte und ACLs) und nach [ziel] schreiben.
    Der Kindprozess öffnet ohne Symlink-Folgen und prüft, wo die geöffnete Datei wirklich liegt.
    """
    groups = os.getgrouplist(konto.name, konto.gid)
    with open(os.open(ziel, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), "wb") as out:
        r = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "_lesen", path, erlaubt, verboten],
            user=konto.uid, group=konto.gid, extra_groups=groups,
            stdout=out, stderr=subprocess.PIPE, cwd="/", env={"PATH": "/usr/bin:/bin"},
        )
    if r.returncode != 0:
        try:
            os.unlink(ziel)
        except FileNotFoundError:
            pass
        code = (r.stderr or b"").decode(errors="replace").strip().splitlines()[-1:] or ["LESEN"]
        if code[0] not in ("PFAD", "LESEN") and b"No space" in (r.stderr or b""):
            code = ["SPEICHER"]
        raise RuntimeError(code[0] if code[0] in ("PFAD", "LESEN", "SPEICHER") else "LESEN")


def _lesen(path, erlaubt, verboten):
    """Läuft als Konto. Gibt die Datei auf stdout aus oder endet mit Code."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        sys.stderr.write("PFAD\n"); sys.exit(2)
    st = os.fstat(fd)
    echt = os.readlink("/proc/self/fd/%d" % fd)
    erlaubt = os.path.normpath(erlaubt) + "/"
    verboten = os.path.normpath(verboten) + "/"
    if not stat.S_ISREG(st.st_mode) or not echt.startswith(erlaubt) or (echt + "/").startswith(verboten):
        sys.stderr.write("PFAD\n"); sys.exit(2)
    os.set_blocking(fd, True)
    try:
        with os.fdopen(fd, "rb") as f:
            shutil.copyfileobj(f, sys.stdout.buffer, 1024 * 1024)
    except OSError:
        sys.stderr.write("LESEN\n"); sys.exit(3)


# ---------------------------------------------------------------- ZIP mit Passwort

_CRC = [0] * 256
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _CRC[_i] = _c


class _ZipCrypto:
    """Klassische ZIP-Verschlüsselung (PKWARE). Öffnet überall, ist aber nur eine leichte Hürde."""

    def __init__(self, pw):
        self.k0, self.k1, self.k2 = 0x12345678, 0x23456789, 0x34567890
        for b in pw:
            self._upd(b)

    def _upd(self, b):
        self.k0 = (self.k0 >> 8) ^ _CRC[(self.k0 ^ b) & 0xFF]
        self.k1 = ((self.k1 + (self.k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        self.k2 = (self.k2 >> 8) ^ _CRC[(self.k2 ^ (self.k1 >> 24)) & 0xFF]

    def encrypt(self, data):
        k0, k1, k2, crc = self.k0, self.k1, self.k2, _CRC
        out = bytearray(len(data))
        for i, p in enumerate(data):
            t = (k2 | 2) & 0xFFFF
            out[i] = p ^ (((t * (t ^ 1)) >> 8) & 0xFF)
            k0 = (k0 >> 8) ^ crc[(k0 ^ p) & 0xFF]
            k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
            k2 = (k2 >> 8) ^ crc[(k2 ^ (k1 >> 24)) & 0xFF]
        self.k0, self.k1, self.k2 = k0, k1, k2
        return bytes(out)


def _dos_time(ts):
    t = time.localtime(max(ts, 315532800))
    return ((t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2),
            ((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday)


def zip_python(ziel, dateien, passwort):
    """Unkomprimierte ZIP (Fotos lassen sich nicht weiter verkleinern) mit Passwort, ZIP64-fähig."""
    import struct
    pw = passwort.encode("utf-8")
    zentral = []
    with open(ziel, "wb") as out:
        for pfad, name in dateien:
            st = os.stat(pfad)
            crc = 0
            with open(pfad, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    crc = zlib.crc32(block, crc)
            size = st.st_size
            csize = size + (12 if pw else 0)
            dtime, ddate = _dos_time(st.st_mtime)
            fname = name.encode("utf-8")
            flags = 0x0801 if pw else 0x0800
            z64 = size >= 0xFFFFFFFF or out.tell() >= 0xFFFFFFFF
            offset = out.tell()
            extra = struct.pack("<HHQQ", 1, 16, size, csize) if z64 else b""
            out.write(struct.pack("<IHHHHHIIIHH", 0x04034B50, 45 if z64 else 20, flags, 0, dtime, ddate, crc,
                                  0xFFFFFFFF if z64 else csize, 0xFFFFFFFF if z64 else size, len(fname), len(extra)))
            out.write(fname + extra)
            if pw:
                zc = _ZipCrypto(pw)
                out.write(zc.encrypt(secrets.token_bytes(11) + bytes([(crc >> 24) & 0xFF])))
            with open(pfad, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    out.write(zc.encrypt(block) if pw else block)
            zentral.append((fname, crc, size, csize, offset, dtime, ddate, flags))
        cd_start = out.tell()
        for fname, crc, size, csize, offset, dtime, ddate, flags in zentral:
            z64 = size >= 0xFFFFFFFF or offset >= 0xFFFFFFFF
            extra = struct.pack("<HHQQQ", 1, 24, size, csize, offset) if z64 else b""
            out.write(struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 0x0300 | (45 if z64 else 20), 45 if z64 else 20, flags, 0,
                                  dtime, ddate, crc, 0xFFFFFFFF if z64 else csize, 0xFFFFFFFF if z64 else size,
                                  len(fname), len(extra), 0, 0, 0, 0o100644 << 16, 0xFFFFFFFF if z64 else offset))
            out.write(fname + extra)
        cd_end = out.tell()
        n = len(zentral)
        if n >= 0xFFFF or cd_start >= 0xFFFFFFFF or cd_end - cd_start >= 0xFFFFFFFF:
            out.write(struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0, n, n, cd_end - cd_start, cd_start))
            out.write(struct.pack("<IIQI", 0x07064B50, 0, cd_end, 1))
            out.write(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0))
        else:
            out.write(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, n, n, cd_end - cd_start, cd_start, 0))


def ascii_name(name):
    """Umlaute umschreiben, Rest-Sonderzeichen ersetzen: so zeigt jedes Entpack-Programm die Namen richtig."""
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        name = name.replace(a, b)
    import unicodedata
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode() or "datei"
    return name


def zip_erstellen(folder, namen, passwort, zipname):
    """Alle Dateien in [folder] zu [zipname] (mit Passwort) packen, danach die Einzeldateien löschen."""
    # Namen in der ZIP nur ASCII (Umlaute umgeschrieben): Windows und Android zeigen sie dann immer richtig
    neu = []
    for n in namen:
        a = eindeutig(folder, ascii_name(n)) if ascii_name(n) != n else n
        if a != n:
            os.rename(os.path.join(folder, n), os.path.join(folder, a))
        neu.append(a)
    namen = neu
    zipname = ascii_name(zipname)
    ziel = os.path.join(folder, zipname)
    if os.path.isfile(ZIP_BIN) and os.access(ZIP_BIN, os.X_OK):
        # zip liest das Passwort hier über die Kommandozeile; die läuft nur als root und nur kurz
        # -0 ungepackt (Fotos sind schon klein), -X ohne Zusatzinfos, -nw keine Platzhalter in Namen;
        # UTF-8-Umgebung, damit Umlaute in Dateinamen unter Windows richtig ankommen
        r = subprocess.run([ZIP_BIN, "-q", "-0", "-X", "-nw"] + (["-P", passwort] if passwort else []) + [ziel] + ["./" + n for n in namen], cwd=folder,
                           capture_output=True, timeout=24 * 3600, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"})
        if r.returncode != 0:
            raise RuntimeError("SPEICHER" if b"No space" in r.stderr or b"write error" in r.stderr else "ZIP")
    else:
        try:
            zip_python(ziel, [(os.path.join(folder, n), n) for n in namen], passwort)
        except OSError:
            raise RuntimeError("SPEICHER")
    for n in namen:
        os.unlink(os.path.join(folder, n))
    return zipname


# ---------------------------------------------------------------- Aufträge

def saubere_namen(name):
    name = os.path.basename(name.replace("\\", "/"))
    name = "".join(c for c in name if ord(c) >= 32 and c not in '/\\\x7f').strip()
    if name in ("", ".", ".."):
        name = "datei"
    return name[:200]


def eindeutig(folder, name):
    base, ext = os.path.splitext(name)
    n, cand = 1, name
    while os.path.lexists(os.path.join(folder, cand)):
        n += 1
        cand = "%s (%d)%s" % (base, n, ext)
    return cand


def chroot_pfad(konto, sftp_pfad):
    """SFTP-Pfad (wie das Konto ihn sieht) -> echter Pfad. None bei verbotenen Pfaden."""
    if not sftp_pfad.startswith("/") or "\x00" in sftp_pfad:
        return None
    teile = sftp_pfad.split("/")
    if any(t in ("..", ".") for t in teile):
        return None
    echt = os.path.normpath(konto.home + sftp_pfad)
    if not echt.startswith(konto.home.rstrip("/") + "/"):
        return None
    if os.path.realpath(echt) != echt:   # Symlink irgendwo im Pfad
        return None
    return echt


def ist_postfach(echt):
    for p in alle_postfaecher():
        if (echt + "/").startswith(p.rstrip("/") + "/"):
            return True
    return False


def teilen(konto, adir, auftrag, st):
    stunden = int(auftrag.get("gueltig_stunden", 0))
    if stunden not in GUELTIG:
        raise RuntimeError("AUFTRAG")
    # passwort: Wort = ZIP mit Passwort · "" = ZIP ohne Passwort · fehlt (alte Apps) = Einzeldateien
    passwort = auftrag.get("passwort")
    if passwort is not None:
        passwort = str(passwort)
        if len(passwort) > 64 or any(ord(c) < 32 for c in passwort):
            raise RuntimeError("AUFTRAG")
    dateien = auftrag.get("dateien") or []
    if not isinstance(dateien, list) or not dateien:
        raise RuntimeError("AUFTRAG")

    # Quellen bestimmen (Größe nur für die Platzprüfung)
    quellen, gesamt = [], 0
    for d in dateien:
        if not isinstance(d, dict):
            raise RuntimeError("AUFTRAG")
        if "hochgeladen" in d:
            name = saubere_namen(str(d["hochgeladen"]))
            src = os.path.join(adir, name)
            if os.path.dirname(os.path.normpath(src)) != os.path.normpath(adir):
                raise RuntimeError("PFAD")
            quellen.append((src, adir, os.path.join(USERS, "__nie__"), name))
        elif "pfad" in d:
            echt = chroot_pfad(konto, str(d["pfad"]))
            if echt is None or ist_postfach(echt):
                raise RuntimeError("PFAD")
            quellen.append((echt, konto.home, konto.postfach, saubere_namen(echt)))
        else:
            raise RuntimeError("AUFTRAG")
        try:
            s = os.lstat(quellen[-1][0])
        except OSError:
            raise RuntimeError("PFAD")
        if not stat.S_ISREG(s.st_mode):
            raise RuntimeError("PFAD")
        gesamt += s.st_size

    os.makedirs(SHARE_ROOT, mode=0o700, exist_ok=True)
    vfs = os.statvfs(SHARE_ROOT)
    # mit Passwort: Kopien + ZIP liegen kurz doppelt da
    if vfs.f_bavail * vfs.f_frsize - gesamt * (2 if passwort is not None else 1) < RESERVE:
        raise RuntimeError("SPEICHER")

    rand = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(26))
    folder = os.path.join(SHARE_ROOT, rand)
    os.mkdir(folder, 0o755)
    namen = []
    try:
        for src, erlaubt, verboten, name in quellen:
            name = eindeutig(folder, name)
            lesen_als_konto(konto, src, erlaubt, verboten, os.path.join(folder, name))
            namen.append(name)
        if passwort is not None:
            titel = str(auftrag.get("titel") or "Dateien")
            zipname = saubere_namen(os.path.splitext(titel)[0])[:80] + ".zip"
            namen = [zip_erstellen(folder, namen, passwort, zipname)]
        funnel_on(rand, folder)
    except Exception:
        try:
            funnel_off(rand)
        except Exception:
            pass
        shutil.rmtree(folder, ignore_errors=True)
        raise

    fid = secrets.token_hex(4)
    jetzt = int(time.time())
    eintrag = {
        "id": fid, "konto": konto.name, "rand": rand, "dateien": namen,
        "bytes": sum(os.path.getsize(os.path.join(folder, n)) for n in namen),
        "titel": str(auftrag.get("titel") or (namen[0] if len(namen) == 1 else "%d Dateien" % len(namen)))[:120],
        "erstellt": jetzt, "ablauf": jetzt + stunden * 3600,
        "passwort": passwort or "",
    }
    st["freigaben"][fid] = eintrag
    save_state(st)
    log("Freigabe %s (%s) angelegt: %d Datei(en), %d h" % (fid, konto.name, len(namen), stunden))
    return eintrag


def beenden(fid, st, grund="beendet"):
    f = st["freigaben"].get(fid)
    if not f:
        return False
    ok = False
    try:
        ok = funnel_off(f["rand"])
    except RuntimeError:
        pass
    if not ok:
        st["freigaben"].pop(fid)
        funnel_rebuild(st)
        st["freigaben"][fid] = f
        try:
            ok = ("/" + f["rand"]) not in serve_status()[0]
        except RuntimeError:
            ok = False
    if not ok:
        log("Freigabe %s: Funnel ließ sich nicht abschalten" % fid)
        raise RuntimeError("FUNNEL")
    shutil.rmtree(os.path.join(SHARE_ROOT, f["rand"]), ignore_errors=True)
    del st["freigaben"][fid]
    st["abgelaufen"].append({k: f[k] for k in ("id", "konto", "titel", "dateien", "ablauf")} | {"ende": int(time.time()), "grund": grund})
    save_state(st)
    log("Freigabe %s (%s) %s" % (fid, f["konto"], grund))
    return True


def oeffentlich(f, host):
    d = {k: f[k] for k in ("id", "konto", "titel", "dateien", "bytes", "erstellt", "ablauf")}
    d["passwort"] = f.get("passwort", "")
    d["link"] = "https://%s/%s/" % (host, f["rand"])
    return d


def liste_schreiben(st):
    try:
        host = host_name()
    except RuntimeError:
        host = "?"
    grenze = time.time() - KEEP_EXPIRED
    st["abgelaufen"] = [a for a in st["abgelaufen"] if a["ende"] > grenze]
    for k in konten():
        if not os.path.isdir(os.path.join(k.postfach, "ergebnisse")):
            continue
        sichtbar = lambda f: k.is_admin or f["konto"] == k.name
        data = {
            "aktualisiert": int(time.time()),
            "konto": k.name,
            "admin": k.is_admin,
            "freigaben": sorted((oeffentlich(f, host) for f in st["freigaben"].values() if sichtbar(f)), key=lambda f: -f["erstellt"]),
            "abgelaufen": [a for a in st["abgelaufen"] if sichtbar(a)],
        }
        try:
            write_json_for(k, os.path.join(k.postfach, "ergebnisse", "liste.json"), data)
        except OSError as e:
            log("liste.json für %s: %s" % (k.name, e))


def auftraege(st):
    for k in konten():
        anf = os.path.join(k.postfach, "anfragen")
        erg = os.path.join(k.postfach, "ergebnisse")
        if not os.path.isdir(anf):
            continue
        for aid in sorted(os.listdir(anf)):
            adir = os.path.join(anf, aid)
            if not ID_RE.match(aid) or os.path.islink(adir) or not os.path.isdir(adir):
                # Unfertige Uploads (".tmp") nach einem Tag wegräumen
                try:
                    if time.time() - os.lstat(adir).st_mtime > STALE_REQUEST:
                        if os.path.isdir(adir) and not os.path.islink(adir):
                            shutil.rmtree(adir, ignore_errors=True)
                        else:
                            os.unlink(adir)
                except OSError:
                    pass
                continue
            ergebnis = {"auftrag": aid, "status": "fehler", "code": "AUFTRAG"}
            try:
                jf = os.path.join(adir, "auftrag.json")
                fd = os.open(jf, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, encoding="utf-8") as f:
                    if os.fstat(f.fileno()).st_size > 1_000_000:
                        raise RuntimeError("AUFTRAG")
                    auftrag = json.load(f)
                aktion = auftrag.get("aktion")
                if aktion == "teilen":
                    e = teilen(k, adir, auftrag, st)
                    ergebnis = {"auftrag": aid, "status": "ok", "freigabe": oeffentlich(e, host_name())}
                elif aktion == "beenden":
                    fid = str(auftrag.get("freigabe", ""))
                    f = st["freigaben"].get(fid)
                    if not f or not (k.is_admin or f["konto"] == k.name):
                        raise RuntimeError("UNBEKANNT")
                    beenden(fid, st, "vorzeitig beendet")
                    ergebnis = {"auftrag": aid, "status": "ok"}
                elif aktion == "liste":
                    ergebnis = {"auftrag": aid, "status": "ok"}
                else:
                    raise RuntimeError("AUFTRAG")
            except RuntimeError as e:
                ergebnis["code"] = str(e)
                log("Auftrag von %s abgelehnt: %s" % (k.name, e))
            except (OSError, ValueError) as e:
                ergebnis["code"] = "AUFTRAG"
                log("Auftrag von %s fehlerhaft: %s" % (k.name, type(e).__name__))
                if os.environ.get("PI_TEILEN_DEBUG"): import traceback; traceback.print_exc()
            shutil.rmtree(adir, ignore_errors=True)
            if os.path.isdir(erg):
                write_json_for(k, os.path.join(erg, aid + ".json"), ergebnis)
            # alte Ergebnisse aufräumen
        if os.path.isdir(erg):
            for n in os.listdir(erg):
                p = os.path.join(erg, n)
                if n != "liste.json" and n.endswith(".json"):
                    try:
                        if time.time() - os.lstat(p).st_mtime > 7 * 24 * 3600:
                            os.unlink(p)
                    except OSError:
                        pass


def ablaeufe(st):
    jetzt = time.time()
    for fid, f in list(st["freigaben"].items()):
        if f["ablauf"] <= jetzt:
            try:
                beenden(fid, st, "abgelaufen")
            except RuntimeError:
                pass


def abgleich(st):
    """Nach Neustart/Störung: Soll (Zustand) und Ist (Funnel) angleichen."""
    try:
        handlers, _, _ = serve_status()
    except RuntimeError:
        return
    root = os.path.normpath(SHARE_ROOT) + "/"
    soll = {"/" + f["rand"]: f for f in st["freigaben"].values()}
    for path, folder in handlers.items():
        if (folder or "").startswith(root) and path not in soll:
            ts("funnel", "--https=443", "--set-path=" + path, "off")
            log("Verwaiste Freigabe entfernt")
    for path, f in soll.items():
        folder = os.path.join(SHARE_ROOT, f["rand"])
        if not os.path.isdir(folder):
            st["freigaben"].pop(f["id"], None)
            ts("funnel", "--https=443", "--set-path=" + path, "off")
            save_state(st)
            log("Freigabe %s: Ordner fehlte, entfernt" % f["id"])
        elif handlers.get(path) != folder:
            try:
                funnel_on(f["rand"], folder)
                log("Freigabe %s neu gesetzt" % f["id"])
            except RuntimeError:
                log("Freigabe %s ließ sich nicht neu setzen" % f["id"])
    # Ordner ohne Eintrag
    if os.path.isdir(SHARE_ROOT):
        bekannt = {f["rand"] for f in st["freigaben"].values()}
        for d in os.listdir(SHARE_ROOT):
            if d not in bekannt:
                shutil.rmtree(os.path.join(SHARE_ROOT, d), ignore_errors=True)


def run():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = load_state()
        auftraege(st)
        ablaeufe(st)
        abgleich(st)
        liste_schreiben(st)
        save_state(st)


def altlasten(aus):
    handlers, _, _ = serve_status()
    root = os.path.normpath(SHARE_ROOT) + "/"
    fremd = {p: f for p, f in handlers.items() if not (f or "").startswith(root)}
    if not fremd:
        print("Keine fremden Funnel-Freigaben.")
    for p, f in fremd.items():
        print(("Beende: " if aus else "Gefunden: ") + "%s -> %s" % (p, f or "(kein Ordner)"))
        if aus:
            ts("funnel", "--https=443", "--set-path=" + p, "off")
    if aus and fremd:
        rest = {p for p in serve_status()[0] if p in fremd}
        if rest:
            print("Ließen sich nicht einzeln beenden: tailscale serve reset")
            ts("serve", "reset")


def alle_aus():
    st = load_state()
    for fid in list(st["freigaben"]):
        try:
            beenden(fid, st, "deinstalliert")
        except RuntimeError:
            pass
    root = os.path.normpath(SHARE_ROOT) + "/"
    for p, f in serve_status()[0].items():
        if (f or "").startswith(root):
            ts("funnel", "--https=443", "--set-path=" + p, "off")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "_lesen":
        _lesen(sys.argv[2], sys.argv[3], sys.argv[4])
    elif os.geteuid() != 0:
        sys.exit("Bitte als root ausführen (sudo).")
    elif cmd == "run":
        run()
    elif cmd == "konten":
        for k in konten():
            print("%s\t%s\t%s\t%s" % (k.name, "admin" if k.is_admin else "nutzer", k.postfach, k.sftp_postfach))
    elif cmd == "altlasten":
        altlasten(False)
    elif cmd == "altlasten-aus":
        altlasten(True)
    elif cmd == "alle-aus":
        alle_aus()
    else:
        sys.exit("Unbekannt: " + cmd)
