"""Socket-Client des Containers zur WLAN-Einrichtung: schickt Anfragen an den Host-Dienst (Unix-Socket), der sie prueft und
umsetzt. Eine Zeile JSON je Verbindung, eine Zeile JSON als Antwort (`ok`, bei Ablehnung `grund`, immer `zustand`).

Der Client wirft nie: ein fehlender Socket, eine fehlende, zu lange oder kaputte Antwort ergeben `ok=False` mit dem Grund
`host_nicht_erreichbar`. Das Passwort steht weder im Log noch im Ergebnis. Nur die Geraeteseite und der Rueckruf bei einem
Fehler der Uebernahme rufen den Client auf; kein Befehl des Servers erreicht ihn.

Die Konstanten sind eine Kopie der Gegenstelle (`smartheat_host.wlan_uebergabe`); das Container-Paket importiert das
Host-Paket nicht, ein Vertragstest im Host-Testordner haelt beide gleich."""
import json
import logging
import socket
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# Kopie, Vertragstest (host/tests/test_vertrag_im_host.py)
STANDARD_PFAD = "/run/smartheat-wlan/wlan.sock"
BEFEHL_MAX_BYTES = 1024  # eine Anfrage samt Zeilenende
NETZE_MAX = 50
ART_SCAN = "scan"
ART_ZUSTAND = "zustand"
ART_SPEICHERN = "speichern"
ART_VERBINDEN = "verbinden"
ART_UEBERNAHME_FEHLER = "uebernahme_fehler"
UEBERNAHME_GRUENDE = ("abgelehnt", "frist_abgelaufen")

ANTWORT_MAX_BYTES = 64 * 1024  # 50 SSIDs zu je 32 Byte passen mit grosser Reserve
FRIST_KURZ_S = 5.0  # Verbindung, Senden und Antwort zusammen; der Host antwortet auf diese Arten sofort
FRIST_SCAN_S = 25.0  # der Scan unter hostapd dauert bis 20 s (Host: BEFEHL_FRIST_S), dazu Reserve
FRIST_ZUSTAND_S = 2.0  # nur den Zustand lesen: der Host antwortet sofort, die Seite soll nie lange darauf warten
# Frist je Art. `verbinden` kehrt sofort zurueck (der Versuch laeuft danach im Host, bis ~90 s, und waehrenddessen bedient
# er den Socket nicht): eine lange Frist dort liesse die Seite haengen, statt `host_nicht_erreichbar` zu zeigen.
FRISTEN_S = {ART_SCAN: FRIST_SCAN_S, ART_ZUSTAND: FRIST_ZUSTAND_S, ART_SPEICHERN: FRIST_KURZ_S,
             ART_VERBINDEN: FRIST_KURZ_S, ART_UEBERNAHME_FEHLER: FRIST_KURZ_S}
HOST_NICHT_ERREICHBAR = "host_nicht_erreichbar"
_GRUND_MAX = 64


@dataclass(frozen=True)
class HostZustand:
    """Der Zustand, den der Host in jeder Antwort mitgibt (fuer die Geraeteseite)."""

    netze: tuple[str, ...]  # SSIDs aus dem letzten Scan
    funk: str | None  # Soll-Zustand des Funks (hotspot, ...)
    verbindungsfehler: str | None  # Grund des letzten gescheiterten Versuchs, solange er gilt
    kandidat: bool  # ein Netz (ohne Passwort) ist zum Verbinden vorgemerkt
    hotspot_aktiv: bool = False  # Ist: der Hotspot ist jetzt wirklich offen (Prozesse laufen, Absender-Sperre geladen); fehlt es, False


@dataclass(frozen=True)
class Ergebnis:
    ok: bool
    grund: str | None  # bei ok=False der Grund (Host-Ablehnung oder `host_nicht_erreichbar`), sonst None
    zustand: HostZustand


LEERER_ZUSTAND = HostZustand((), None, None, False)


def _nicht_erreichbar(was: str) -> Ergebnis:
    log.warning("WLAN-Uebergabe an den Host nicht moeglich: %s", was)
    return Ergebnis(False, HOST_NICHT_ERREICHBAR, LEERER_ZUSTAND)


def _text_oder_none(wert: object) -> bool:
    return wert is None or (isinstance(wert, str) and len(wert) <= _GRUND_MAX)


def _zustand_lesen(roh: object) -> HostZustand | None:
    if not isinstance(roh, dict):
        return None
    netze, funk, fehler, kandidat = (roh.get("netze"), roh.get("funk"), roh.get("verbindungsfehler"),
                                     roh.get("kandidat"))
    aktiv = roh.get("hotspot_aktiv", False)  # ein fehlendes Feld heisst: nicht offen
    if (not isinstance(netze, list) or len(netze) > NETZE_MAX or not all(isinstance(n, str) for n in netze)
            or not _text_oder_none(funk) or not _text_oder_none(fehler) or not isinstance(kandidat, bool)
            or not isinstance(aktiv, bool)):
        return None
    return HostZustand(tuple(netze), funk, fehler, kandidat, aktiv)


def _antwort_lesen(zeile: bytes) -> Ergebnis | None:
    try:
        roh = json.loads(zeile.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(roh, dict) or not isinstance(roh.get("ok"), bool):
        return None
    zustand = _zustand_lesen(roh.get("zustand"))
    grund = roh.get("grund")
    if zustand is None or not _text_oder_none(grund) or (roh["ok"] is False and grund is None):
        return None
    return Ergebnis(roh["ok"], None if roh["ok"] else grund, zustand)


class WlanUebergabe:
    """Anfragen an den Host-Dienst; je Aufruf eine neue Verbindung, threadsicher, weil ohne gemeinsamen Zustand."""

    def __init__(self, pfad: str | Path = STANDARD_PFAD, frist_s: float | None = None) -> None:
        """`frist_s` (Tests) ersetzt die Frist je Art (`FRISTEN_S`) fuer alle Arten."""
        self._pfad = str(pfad)
        self._frist_fest = frist_s

    def scan(self) -> Ergebnis:
        """Netzliste auffrischen; das Ergebnis traegt sie im Zustand."""
        return self._anfrage({"art": ART_SCAN})

    def zustand(self) -> Ergebnis:
        """Nur den Zustand des Hosts lesen (ohne Funkaktion, auch bei geschlossenem Fenster)."""
        return self._anfrage({"art": ART_ZUSTAND})

    def speichern(self, ssid: str, passwort: str) -> Ergebnis:
        """Netz und Passwort an den Host geben; er prueft sie und merkt nur den Kandidaten."""
        return self._anfrage({"art": ART_SPEICHERN, "ssid": ssid, "passwort": passwort})

    def verbinden(self) -> Ergebnis:
        """Den gemerkten Kandidaten verwenden."""
        return self._anfrage({"art": ART_VERBINDEN})

    def uebernahme_fehler(self, grund: str) -> Ergebnis:
        """Meldet den Fehler der Uebernahme (`abgelehnt`, `frist_abgelaufen`) an die Zeitsteuerung des Hotspots."""
        if grund not in UEBERNAHME_GRUENDE:
            return Ergebnis(False, "grund_ungueltig", LEERER_ZUSTAND)
        return self._anfrage({"art": ART_UEBERNAHME_FEHLER, "grund": grund})

    def _anfrage(self, inhalt: dict) -> Ergebnis:
        try:
            zeile = json.dumps(inhalt).encode("ascii") + b"\n"
            if len(zeile) > BEFEHL_MAX_BYTES:
                return Ergebnis(False, "zu_gross", LEERER_ZUSTAND)
            frist = self._frist_fest if self._frist_fest is not None else FRISTEN_S[inhalt["art"]]
            antwort = self._austauschen(zeile, frist)
            ergebnis = _antwort_lesen(antwort) if antwort is not None else None
            return ergebnis if ergebnis is not None else _nicht_erreichbar("Antwort fehlt oder ist ungueltig")
        except Exception as fehler:  # OSError und alles andere: nie nach oben (Geraeteseite, Takt der Anzeige); nur die Art
            return _nicht_erreichbar(type(fehler).__name__)

    def _austauschen(self, zeile: bytes, frist: float) -> bytes | None:
        """Sendet die Zeile und liest die Antwortzeile; None bei Frist, Abbruch, fehlendem Zeilenende oder Ueberlaenge."""
        ende = time.monotonic() + frist
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as verbindung:
            verbindung.settimeout(frist)
            verbindung.connect(self._pfad)
            verbindung.sendall(zeile)
            puffer = b""
            while b"\n" not in puffer:
                rest = ende - time.monotonic()
                if rest <= 0:
                    return None
                verbindung.settimeout(rest)
                try:
                    teil = verbindung.recv(ANTWORT_MAX_BYTES + 1 - len(puffer))
                except TimeoutError:
                    return None
                if not teil:
                    return None  # geschlossen, bevor die Zeile vollstaendig war
                puffer += teil
                if len(puffer) > ANTWORT_MAX_BYTES:
                    return None
            return puffer.split(b"\n", 1)[0]
