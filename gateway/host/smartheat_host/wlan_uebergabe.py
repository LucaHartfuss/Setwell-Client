"""WLAN-Einrichtung am Gateway, Schicht Uebergabe: der Container schickt seine Anfragen ueber einen Unix-Socket an den Host.
Der Container gilt als nicht vertrauenswuerdig: der Host prueft jede Eingabe selbst und gibt nie einen Wert zurueck oder
ins Log. Das Passwort bleibt nur im Speicher, bis die Funk-Anbindung es als iwd-Profil schreibt (WPA3 braucht die
Passphrase, ein abgeleiteter Schluessel genuegt dort nicht).

Protokoll: eine Zeile JSON je Anfrage (hoechstens `BEFEHL_MAX_BYTES` samt Zeilenende), eine Zeile JSON als Antwort mit
`ok`, bei `ok: false` dem `grund` und immer dem `zustand` fuer die Geraeteseite (`netze` aus dem letzten Scan, `funk`,
`verbindungsfehler` (auch `funk_fehler`, wenn der Versuch am Funk nicht zustande kam), `kandidat`, `hotspot_aktiv`:
das Ist, nicht das Soll `funk`; wahr nur, wenn der Hotspot jetzt wirklich offen ist). Anfragen (`art`):
- `scan`: Netzliste auffrischen.
- `zustand`: nur den Zustand lesen; ohne Funkaktion und auch ohne offenes Fenster (immer `ok`).
- `speichern` (`ssid`, `passwort`): pruefen, die SSID mit dem letzten Scan abgleichen (`ssid_abgleichen`: genau ein
  normalisierter Treffer ersetzt sie), den Kandidaten (SSID und Passwort) nur im Speicher merken; hoechstens
  `SPEICHERN_JE_FENSTER` je Fenster des Hotspots.
- `verbinden`: den Kandidaten verwenden (Funk-Anbindung startet den Versuch). Das gespeicherte Profil ersetzt der Host erst
  nach Erfolg des Versuchs (`Entscheidung.profil_ersetzen`), sonst bleibt das alte.
- `loeschen` (`absender`): alle gespeicherten Profile samt Sicherung entfernen; der Absender (IPv4 der Anfrage an die
  Geraeteseite) muss im DHCP-Bereich des Hotspots liegen (`absender_fremd`). Der Hotspot bleibt offen.
`scan`, `speichern`, `verbinden` und `loeschen` gelten nur, solange der Hotspot offen ist (`kein_fenster`). Gruende einer
Ablehnung: `anfrage_ungueltig`, `zu_gross`, `art_unbekannt`, `kein_fenster`, `ssid_ungueltig`, `passwort_ungueltig`,
`zu_viele_anfragen`, `kein_kandidat`, `funk_fehler`, `absender_fremd`.

Nicht threadsicher: Dienstschleife und Socket laufen im selben Thread (`UebergabeServer.bedienen` je Takt).
Die Funk-Anbindung (`Funk`) ist eine schmale Schnittstelle; der Dienst setzt sie ein."""
import ipaddress
import json
import logging
import os
import socket
import stat
import struct
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from smartheat_host import wlan

log = logging.getLogger(__name__)

STANDARD_PFAD = "/run/smartheat-wlan/wlan.sock"
BEFEHL_MAX_BYTES = 1024  # eine Anfrage samt Zeilenende
SPEICHERN_JE_FENSTER = 5
NETZE_MAX = 50  # laenger wird die Netzliste an die Seite nicht
LESE_FRIST_S = 2.0  # eine Anfrage muss in dieser Zeit vollstaendig sein
SOCKET_MODUS = 0o660

ART_SCAN = "scan"
ART_ZUSTAND = "zustand"
ART_SPEICHERN = "speichern"
ART_VERBINDEN = "verbinden"
ART_LOESCHEN = "loeschen"

SSID_MAX_BYTES = 32
PASSWORT_MIN = 8
PASSWORT_MAX = 63
PMK_HEX = 64
_HEX = frozenset("0123456789abcdefABCDEF")


class UebergabeFehler(Exception):
    """Der Socket kann nicht geoeffnet werden (Altlast, fehlendes Verzeichnis); der Dienst startet nicht."""


class Funk(Protocol):
    """Schmale Schnittstelle zur Funk-Anbindung (`iwd`); im Test eine Attrappe."""

    def scan(self) -> list[str]:
        """Sichtbare Netze (SSIDs). Wirft `OSError`, wenn der Funk nicht antwortet."""
        ...

    def verbinden(self, ssid: str, passwort: str) -> None:
        """Startet den Verbindungsversuch mit der Passphrase; das Ergebnis meldet die Anbindung als `Eingabe.versuch`."""
        ...

    def profil_ersetzen(self, ssid: str, passwort: str) -> None:
        """Ersetzt das gespeicherte Profil durch dieses (erst nach erfolgreicher Verbindung)."""
        ...

    def profile_loeschen(self) -> None:
        """Entfernt alle gespeicherten Profile samt Sicherung. Wirft `OSError`, wenn ein Profil bleibt."""
        ...


def ssid_pruefen(ssid: object) -> str | None:
    """None, wenn die SSID gueltig ist (1 bis 32 Byte UTF-8, keine Steuerzeichen), sonst der Grund."""
    if not isinstance(ssid, str) or not ssid:
        return "ssid_ungueltig"
    try:
        laenge = len(ssid.encode("utf-8"))
    except UnicodeEncodeError:
        return "ssid_ungueltig"
    if laenge > SSID_MAX_BYTES or any(ord(z) < 0x20 or 0x7F <= ord(z) <= 0x9F for z in ssid):
        return "ssid_ungueltig"
    return None


_SSID_ZEICHEN = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "ʼ": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "−": "-",
    "—": "--", "…": "...",  # die iOS-Tastatur macht aus "--" und "..." einen Geviert- bzw. Auslassungspunkt
})


def _ssid_schluessel(ssid: str) -> str:
    """Vergleichsform eines Netznamens: ohne Randleerzeichen, Unicode NFC, typografische Zeichen als ASCII (Geviertstrich "--", Auslassungspunkt "..." wie die iOS-Tastatur sie aus Doppelstrich und drei Punkten bildet), ohne Gross-/Kleinschreibung."""
    text = unicodedata.normalize("NFC", ssid.strip()).translate(_SSID_ZEICHEN)
    return unicodedata.normalize("NFC", text.casefold())


def ssid_abgleichen(eingabe: str, scan: list[str]) -> str:
    """Der getippte Netzname gegen die letzte Scan-Liste: steht er exakt darin, bleibt er; trifft genau ein Scan-Name nach
    Normalisierung (siehe `_ssid_schluessel`), gilt dieser Name byte-genau; sonst (kein oder mehrdeutiger Treffer, etwa ein
    verstecktes Netz) bleibt die Eingabe unveraendert."""
    if eingabe in scan:
        return eingabe
    schluessel = _ssid_schluessel(eingabe)
    treffer = {name for name in scan if _ssid_schluessel(name) == schluessel}
    return treffer.pop() if len(treffer) == 1 else eingabe


def passwort_pruefen(passwort: object) -> str | None:
    """None, wenn das Passwort gueltig ist (8 bis 63 druckbare ASCII-Zeichen oder genau 64 Hex-Zeichen), sonst der Grund."""
    if not isinstance(passwort, str):
        return "passwort_ungueltig"
    if len(passwort) == PMK_HEX:
        return None if all(z in _HEX for z in passwort) else "passwort_ungueltig"
    if PASSWORT_MIN <= len(passwort) <= PASSWORT_MAX and all(0x20 <= ord(z) <= 0x7E for z in passwort):
        return None
    return "passwort_ungueltig"


def _absender_im_dhcp_bereich(absender: object) -> bool:
    """Der Absender (IPv4 als Text) liegt im Bereich, aus dem der Hotspot Adressen vergibt."""
    if not isinstance(absender, str):
        return False
    try:
        ip = ipaddress.IPv4Address(absender)
    except ValueError:
        return False
    netz = ipaddress.IPv4Interface(wlan.HOTSPOT_ADRESSE).network
    return netz.network_address + wlan.DHCP_VON <= ip <= netz.network_address + wlan.DHCP_BIS


class Uebergabe:
    """Zustand und Protokoll der Uebergabe, ohne Socket: `bearbeiten` macht aus einer Anfragezeile die Antwortzeile."""

    def __init__(self, funk: Funk):
        self._funk = funk
        self._netze: list[str] = []
        self._kandidat: tuple[str, str] | None = None  # (SSID, Passwort), nur im Speicher
        self._versuch: tuple[str, str] | None = None  # das Paar des laufenden Versuchs; nur es wird Profil
        self._entscheidung: wlan.Entscheidung | None = None
        self._fenster = False
        self._ausstehend: tuple[str, str] | None = None  # "verbinden" angenommen, der Takt des Dienstes fuehrt es aus
        self._versuch_gestartet = False  # angenommen, aber der erste Takt danach hat noch nicht gemeldet
        self._funk_fehler = False  # der letzte Versuch kam am Funk nicht zustande (kein eigener Grund der Entscheidung)
        self._speichern_zaehler = 0
        self._hotspot_ist: Callable[[], bool] = lambda: False  # ohne Quelle gilt der Hotspot als nicht offen

    def hotspot_ist_quelle(self, quelle: Callable[[], bool]) -> None:
        """Der Dienst nennt die Quelle des Ist: wahr nur, wenn der Hotspot jetzt wirklich offen ist. Sie wird bei jeder
        Antwort gefragt und darf weder den Funk anfassen noch blockieren."""
        self._hotspot_ist = quelle

    def entscheidung_melden(self, entscheidung: wlan.Entscheidung) -> bool:
        """Der Dienst meldet je Takt die Entscheidung der Zeitsteuerung: Zustand fuer die Seite, Zaehler je Fenster und
        das Ersetzen des Profils nach Erfolg. True, wenn das Profil in diesem Takt ersetzt wurde (ein WLAN-Wechsel)."""
        hotspot = entscheidung.funk == wlan.FUNK_HOTSPOT
        vorher = self._entscheidung.funk if self._entscheidung is not None else None
        # Der Dienst fuehrt den Versuch (`versuch_ausfuehren`) im selben Takt vor dieser Meldung aus: der erste Takt nach
        # "verbinden" traegt also schon das Ergebnis und beendet den Versuch.
        beendet, self._versuch_gestartet = self._versuch_gestartet, False
        if hotspot and (vorher != wlan.FUNK_HOTSPOT or beendet):  # neues Fenster samt Zaehler
            self._speichern_zaehler = 0
            self._versuch = None  # ein neues Fenster heisst: der letzte Versuch ist vorbei
        if hotspot and vorher != wlan.FUNK_HOTSPOT:
            # Nur ein wirklich neues Fenster macht die Liste veraltet; nach einem beendeten Versuch im selben Fenster
            # gleicht die Seite weiter gegen sie ab (z. B. Name mit Randleerzeichen nach falschem Passwort).
            self._netze = []
        versuch = self._versuch
        if beendet:
            self._versuch = None  # das Ergebnis liegt vor: nur `versuch` unten kann noch Profil werden
        self._fenster = hotspot
        if not hotspot or beendet:
            self._kandidat = None  # Fenster zu oder Versuch vorbei (auch gescheitert): das Passwort bleibt nicht im Speicher
        self._entscheidung = entscheidung
        if entscheidung.profil_ersetzen:
            self._funk_fehler = False
        if entscheidung.profil_ersetzen and versuch is not None:
            # Nur das Paar des Versuchs, der gerade gelungen ist, nie ein spaeter gespeicherter Kandidat.
            ssid, passwort = versuch
            self._versuch = None
            if self._kandidat == (ssid, passwort):
                self._kandidat = None
            try:
                self._funk.profil_ersetzen(ssid, passwort)
            except OSError:
                log.error("Profil konnte nicht ersetzt werden")
            else:
                log.info("Profil nach erfolgreicher Verbindung ersetzt")
                return True
        return False

    @property
    def versuch_steht_an(self) -> bool:
        """Ein angenommenes "verbinden" wartet auf `versuch_ausfuehren` (der Dienst stellt davor die LED um)."""
        return self._ausstehend is not None

    def _zustand(self) -> dict:
        e = self._entscheidung
        fehler = e.verbindungsfehler if e else None
        if fehler is None and self._funk_fehler:
            fehler = "funk_fehler"
        return {"netze": list(self._netze), "funk": e.funk if e else None,
                "verbindungsfehler": fehler, "kandidat": self._kandidat is not None,
                "hotspot_aktiv": self._hotspot_ist() is True}

    def _antwort(self, ok: bool, grund: str | None = None) -> bytes:
        antwort: dict = {"ok": ok}
        if grund is not None:
            antwort["grund"] = grund
        antwort["zustand"] = self._zustand()
        return json.dumps(antwort).encode("ascii") + b"\n"

    def ablehnen(self, grund: str) -> bytes:
        return self._antwort(False, grund)

    def bearbeiten(self, roh: bytes) -> bytes:
        """Eine Anfragezeile (mit oder ohne Zeilenende) -> die Antwortzeile."""
        if len(roh) > BEFEHL_MAX_BYTES:
            log.warning("Anfrage abgelehnt: zu gross")
            return self.ablehnen("zu_gross")
        try:
            anfrage = json.loads(roh.decode("utf-8"))
        except (ValueError, RecursionError):
            anfrage = None
        if not isinstance(anfrage, dict):
            log.warning("Anfrage abgelehnt: kein gueltiges JSON-Objekt")
            return self.ablehnen("anfrage_ungueltig")
        art = anfrage.get("art")
        behandlung = {ART_SCAN: self._scan, ART_ZUSTAND: self._nur_zustand, ART_SPEICHERN: self._speichern,
                      ART_VERBINDEN: self._verbinden, ART_LOESCHEN: self._loeschen}.get(art) if isinstance(art, str) else None
        if behandlung is None:
            log.warning("Anfrage abgelehnt: Art unbekannt")
            return self.ablehnen("art_unbekannt")
        grund = behandlung(anfrage)
        if grund is None:
            log.info("Anfrage %s angenommen", art)
            return self._antwort(True)
        log.warning("Anfrage %s abgelehnt: %s", art, grund)
        return self.ablehnen(grund)

    # Jede Behandlung liefert None (angenommen) oder den Grund der Ablehnung.

    def _nur_zustand(self, _anfrage: dict) -> str | None:
        return None

    def _fenster_nutzbar(self) -> bool:
        """Das Fenster ist laut Zeitsteuerung offen und der Hotspot ist jetzt wirklich offen."""
        return self._fenster and self._hotspot_ist() is True

    def _scan(self, _anfrage: dict) -> str | None:
        if not self._fenster_nutzbar():
            return "kein_fenster"
        try:
            gefunden = self._funk.scan()
        except OSError:
            return "funk_fehler"
        netze: list[str] = []
        for ssid in gefunden:
            if ssid_pruefen(ssid) is None and ssid not in netze:
                netze.append(ssid)
            if len(netze) >= NETZE_MAX:
                break
        self._netze = netze
        return None

    def _speichern(self, anfrage: dict) -> str | None:
        if not self._fenster_nutzbar():
            return "kein_fenster"
        if self._speichern_zaehler >= SPEICHERN_JE_FENSTER:
            return "zu_viele_anfragen"
        self._speichern_zaehler += 1
        ssid, passwort = anfrage.get("ssid"), anfrage.get("passwort")
        grund = ssid_pruefen(ssid) or passwort_pruefen(passwort)
        if grund is not None or not isinstance(ssid, str) or not isinstance(passwort, str):
            return grund or "ssid_ungueltig"
        self._kandidat = (ssid_abgleichen(ssid, self._netze), passwort)
        return None

    def _verbinden(self, _anfrage: dict) -> str | None:
        if not self._fenster_nutzbar():
            return "kein_fenster"
        if self._kandidat is None:
            return "kein_kandidat"
        # Der Funk-Versuch dauert bis zu 90 s: nie im Socket-Handler, sonst laeuft die Frist des Containers ab. Der Takt des
        # Dienstes fuehrt ihn aus (`versuch_ausfuehren`); bis zu dessen Meldung bleibt das Fenster zu (kein zweiter Versuch).
        self._ausstehend = self._kandidat
        self._fenster, self._versuch_gestartet, self._funk_fehler = False, True, False
        return None

    def _loeschen(self, anfrage: dict) -> str | None:
        """Alle gespeicherten Profile entfernen. Die unabhaengige Sperre des Hosts ist `_fenster_nutzbar`: der Hotspot ist
        jetzt wirklich offen (nur dann gibt es keine Verbindung, die das Geraet zum Server braucht). Der Absender kommt
        vom Container und ist hier nur eine Plausibilitaetspruefung gegen dessen Fehler (Adresse im DHCP-Bereich des
        Hotspots), kein Nachweis; einen Abgleich mit vergebenen Adressen gibt es nicht. Die Zeitsteuerung aendert sich nicht:
        bei einem uebernommenen Geraet bleibt der Hotspot nur bis 30 Minuten nach dem Start offen, danach oeffnet ihn erst
        ein Neustart wieder."""
        if not self._fenster_nutzbar():
            return "kein_fenster"
        if not _absender_im_dhcp_bereich(anfrage.get("absender")):
            return "absender_fremd"
        try:
            self._funk.profile_loeschen()
        except OSError:
            return "funk_fehler"
        self._kandidat = None
        return None

    def versuch_ausfuehren(self) -> None:
        """Fuehrt einen angenommenen Verbindungsversuch aus (Aufruf des Dienstes am Anfang des Takts, nicht im Socket-Handler).
        Ein Funk-Fehler ist hier ein Log-Eintrag und der Grund `funk_fehler` im Zustand: die Meldung des Takts oeffnet das
        Fenster wieder."""
        if self._ausstehend is None:
            return
        paar, self._ausstehend = self._ausstehend, None
        try:
            self._funk.verbinden(*paar)
        except (OSError, ValueError) as fehler:
            log.error("Verbindungsversuch nicht moeglich: %s", type(fehler).__name__)
            self._funk_fehler = True
            return
        self._versuch = paar


class UebergabeServer:
    """Unix-Socket zur Uebergabe: ein Gegenueber nach dem anderen, nur die erlaubte uid (`SO_PEERCRED`)."""

    def __init__(self, pfad: str | Path, uebergabe: Uebergabe, erlaubte_uid: int, lese_frist_s: float = LESE_FRIST_S,
                 gid: int | None = None, uhr: Callable[[], float] = time.monotonic):
        self.pfad = Path(pfad)
        self._uebergabe = uebergabe
        self._uid = erlaubte_uid
        self._gid = gid
        self._frist = lese_frist_s
        self._uhr = uhr
        self._lauscher: socket.socket | None = None
        self._kennung: tuple[int, int] | None = None  # (Geraet, Inode) des eigenen Sockets

    def oeffnen(self) -> None:
        """Entfernt einen alten Socket (nur einen echten Socket, nie eine Verknuepfung oder Datei), legt den neuen mit
        Modus 0660 an. Scheitert laut (`UebergabeFehler`), wenn der Pfad belegt oder das Verzeichnis nicht da ist."""
        try:
            alt = os.lstat(self.pfad)
        except FileNotFoundError:
            alt = None
        except OSError as fehler:
            raise UebergabeFehler(f"Pfad des Sockets nicht lesbar: {fehler.strerror}") from fehler
        if alt is not None:
            if not stat.S_ISSOCK(alt.st_mode):
                raise UebergabeFehler("Pfad des Sockets ist belegt und kein Socket; er wird nicht entfernt")
            os.unlink(self.pfad)
        lauscher = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        alte_maske = os.umask(0o777 & ~SOCKET_MODUS)
        try:
            lauscher.bind(str(self.pfad))  # die umask setzt den Modus schon beim Anlegen, kein chmod ueber den Pfad
            if self._gid is not None:
                os.chown(self.pfad, -1, self._gid, follow_symlinks=False)
            info = os.lstat(self.pfad)
            if not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != SOCKET_MODUS:
                raise OSError(0, "Pfad nach dem Anlegen kein Socket mit dem erwarteten Modus")
            lauscher.listen(8)
        except OSError as fehler:
            lauscher.close()
            raise UebergabeFehler(f"Socket nicht anlegbar: {fehler.strerror}") from fehler
        finally:
            os.umask(alte_maske)
        self._lauscher = lauscher
        self._kennung = (info.st_dev, info.st_ino)
        log.info("Uebergabe-Socket offen")

    def schliessen(self) -> None:
        """Schliesst den Lauscher und entfernt den eigenen Socket (nur wenn der Pfad noch er selbst ist)."""
        if self._lauscher is not None:
            self._lauscher.close()
            self._lauscher = None
        if self._kennung is not None:
            try:
                info = os.lstat(self.pfad)
                if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == self._kennung:
                    os.unlink(self.pfad)
            except OSError:
                pass
            self._kennung = None

    def bedienen(self, wartezeit_s: float) -> bool:
        """Wartet bis zu `wartezeit_s` auf eine Verbindung und bedient sie vollstaendig; True, wenn eine kam."""
        if self._lauscher is None:
            raise UebergabeFehler("Socket nicht geoeffnet")
        self._lauscher.settimeout(wartezeit_s)
        try:
            verbindung, _ = self._lauscher.accept()
        except (TimeoutError, BlockingIOError):
            return False
        with verbindung:
            try:
                self._bearbeiten(verbindung)
            except OSError as fehler:
                log.warning("Verbindung abgebrochen: %s", type(fehler).__name__)
        return True

    def _bearbeiten(self, verbindung: socket.socket) -> None:
        daten = verbindung.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", daten)
        if uid != self._uid:
            log.warning("Verbindung mit fremder uid abgewiesen")
            return
        zeile = self._zeile_lesen(verbindung)
        if zeile is None:
            return
        antwort = self._uebergabe.bearbeiten(zeile)
        verbindung.settimeout(self._frist)
        verbindung.sendall(antwort)
        self._abschliessen(verbindung)

    def _zeile_lesen(self, verbindung: socket.socket) -> bytes | None:
        """Eine Zeile (samt Zeilenende) in hoechstens `BEFEHL_MAX_BYTES`; zu lang liefert ein Ueberlaenge-Stueck (der
        Aufrufer lehnt ab), Frist oder Abbruch der Gegenstelle liefern None (ohne Antwort geschlossen)."""
        ende = self._uhr() + self._frist
        puffer = b""
        while b"\n" not in puffer and len(puffer) <= BEFEHL_MAX_BYTES:
            rest = ende - self._uhr()
            if rest <= 0:
                log.warning("Anfrage nicht rechtzeitig vollstaendig")
                return None
            verbindung.settimeout(rest)
            try:
                teil = verbindung.recv(BEFEHL_MAX_BYTES + 1 - len(puffer))
            except TimeoutError:
                log.warning("Anfrage nicht rechtzeitig vollstaendig")
                return None
            if not teil:
                log.warning("Gegenstelle hat vor dem Zeilenende geschlossen")
                return None
            puffer += teil
        return puffer.split(b"\n", 1)[0] + b"\n" if b"\n" in puffer else puffer

    def _abschliessen(self, verbindung: socket.socket) -> None:
        """Schliesst die Sendeseite und liest uebrige Bytes der Gegenstelle (begrenzt) weg, damit das Schliessen mit
        ungelesenen Daten die Antwort nicht verwirft."""
        verbindung.shutdown(socket.SHUT_WR)
        verbindung.settimeout(0.05)
        try:
            for _ in range(64):
                if not verbindung.recv(4096):
                    break
        except (TimeoutError, OSError):
            pass
