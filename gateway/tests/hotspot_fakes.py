"""Gemeinsame Hilfen fuer die Tests der Geraeteseite im offenen Hotspot: ein Host, der den Funk meldet, ein Server mit
umgestelltem DHCP-Bereich und Clients mit gewaehlter Quelladresse. Die Quelladressen sind Loopback-Adressen (127.0.0.x);
der DHCP-Bereich des Hotspots ist dafuer auf 127.0.0.10 bis 127.0.0.50 gesetzt, 127.0.0.1 steht fuer das Hausnetz."""
import http.client
import ipaddress
import re
import socket
import urllib.parse
from contextlib import contextmanager
from typing import NamedTuple

from smartheat_gateway import diagnose
from smartheat_gateway.diagnose import start_server
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis, HostZustand

HOST = "127.0.0.1"
LAN = "127.0.0.1"  # ausserhalb des Bereichs: ein Client im Hausnetz
IM_BEREICH = "127.0.0.20"  # ein Handy im Hotspot
ZWEITER = "127.0.0.21"  # ein zweites Handy im Hotspot
AUSSERHALB = ("127.0.0.1", "127.0.0.9", "127.0.0.51", "127.0.0.200")  # unter, vor, hinter dem Bereich, Hausnetz
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}


class FakeWlan:
    """Der Host: meldet auf `zustand()` den eingestellten Funk (oder Fehler, oder wirft) und zeichnet alle Aufrufe auf."""

    def __init__(self) -> None:
        self.aufrufe: list[tuple] = []
        self.funk: str | None = "hotspot"
        self.aktiv: bool | None = True  # das Ist des Hosts (None: das Feld fehlt, die Klasse nimmt dann False)
        self.ok = True
        self.wirft = False
        self.loesch_ergebnis: Ergebnis | None = None  # Antwort auf `loeschen` (Vorgabe: der Zustand des Funks)

    def _ergebnis(self) -> Ergebnis:
        if self.ok:
            return Ergebnis(True, None, HostZustand(("Haus",), self.funk, None, False, bool(self.aktiv)))
        return Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND)

    def zustand(self) -> Ergebnis:
        self.aufrufe.append(("zustand",))
        if self.wirft:
            raise OSError("Host weg")
        return self._ergebnis()

    def scan(self) -> Ergebnis:
        self.aufrufe.append(("scan",))
        return self._ergebnis()

    def speichern(self, ssid, passwort):
        self.aufrufe.append(("speichern", ssid))
        return self._ergebnis()

    def verbinden(self) -> Ergebnis:
        self.aufrufe.append(("verbinden",))
        return self._ergebnis()

    def loeschen(self, absender):
        self.aufrufe.append(("loeschen", absender))
        return self.loesch_ergebnis if self.loesch_ergebnis is not None else self._ergebnis()

    def zustand_aufrufe(self) -> int:
        return self.aufrufe.count(("zustand",))

    def wirkungen(self) -> list[tuple]:
        """Die Aufrufe, die etwas veraendern (speichern, verbinden); Zustandsfrage und Scan lesen nur."""
        return [a for a in self.aufrufe if a[0] in ("speichern", "verbinden")]


class Laufend(NamedTuple):
    port: int
    wlan: FakeWlan
    server: object  # der ThreadingHTTPServer (`server.RequestHandlerClass` fuer die zweite Linie)


def bereich_setzen(monkeypatch) -> None:
    """DHCP-Bereich 127.0.0.10 bis .50; das Hotspot-Netz gilt fuer die Captive-Umleitung als erreicht."""
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.10"))
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.50"))
    monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: True)


@contextmanager
def hotspot_server(monkeypatch, wlan: FakeWlan | None = None, **kwargs):
    """Startet die Seite mit dem Fake-Host und dem umgestellten Bereich; liefert `Laufend(port, wlan, server)`, beendet den Server am
    Ende. `kwargs` gehen an `start_server` (z. B. `jetzt=`, `werk_pfad=`)."""
    bereich_setzen(monkeypatch)
    wlan = wlan if wlan is not None else FakeWlan()
    server = start_server(0, lambda: BASIS, wlan=wlan, **kwargs)
    try:
        yield Laufend(server.server_address[1], wlan, server)
    finally:
        server.shutdown()
        server.server_close()


def anfrage(port, methode, pfad, *, von=IM_BEREICH, cookie=None, felder=None, kopf=None, verbindung=None):
    """Eine Anfrage von der Quelladresse `von`; liefert `(status, text, kopfzeilen)`. `felder` gehen als Formular mit
    passendem Origin. Mit `verbindung` laeuft sie auf einer offenen Verbindung."""
    eigene = verbindung is None
    verbindung = verbindung or http.client.HTTPConnection(HOST, port, timeout=5, source_address=(von, 0))
    try:
        kopfzeilen = {"Host": HOST, **({"Cookie": cookie} if cookie else {})}
        body = None
        if felder is not None:
            body = urllib.parse.urlencode(felder).encode()
            kopfzeilen["Content-Type"] = "application/x-www-form-urlencoded"
            kopfzeilen["Origin"] = f"http://{HOST}"
        verbindung.request(methode, pfad, body=body, headers={**kopfzeilen, **(kopf or {})})
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode(), antwort.headers
    finally:
        if eigene:
            verbindung.close()


def lan_anfrage(port, methode, pfad, **kwargs):
    """Dieselbe Anfrage aus dem Hausnetz (Quelladresse 127.0.0.1, ausserhalb des DHCP-Bereichs)."""
    return anfrage(port, methode, pfad, von=LAN, **kwargs)


def keine_antwort(port, methode, pfad, *, von=LAN, **kwargs) -> bool:
    """Gilt fuer die Anfrage: Verbindung geschlossen, ohne dass ein Statuscode kam?"""
    try:
        anfrage(port, methode, pfad, von=von, **kwargs)
    except (ConnectionError, http.client.BadStatusLine):  # geschlossen vor oder waehrend des Sendens (auch RemoteDisconnected)
        return True
    return False


def roh(port, daten: bytes, *, von=LAN) -> bytes:
    """Sendet rohe Bytes (Fehlformat, unbekannte Methode) und liefert alles, was bis zum Schliessen zurueckkommt."""
    with socket.create_connection((HOST, port), timeout=5, source_address=(von, 0)) as s:
        empfangen = b""
        try:
            s.sendall(daten)
            while block := s.recv(4096):
                empfangen += block
        except ConnectionError:
            pass
        return empfangen


def cookie(antwort_kopf) -> str:
    """`name=wert` des Sitzungscookies einer Antwort."""
    return antwort_kopf["Set-Cookie"].split(";")[0]


def csrf(seite: str) -> str:
    """Das CSRF-Token aus dem Formular einer Seite."""
    treffer = re.search(r'name="csrf" value="([^"]+)"', seite)
    assert treffer
    return treffer.group(1)


def sitzung_holen(port, von=IM_BEREICH, pfad="/") -> str:
    """Das Cookie der Sitzung, die der GET auf eine Seite ausgibt (sie kommt mit der Seite, nie per Umleitung)."""
    status, _, kopf = anfrage(port, "GET", pfad, von=von)
    assert status == 200
    return cookie(kopf)


def wlan_wahl(port, cookie_, csrf_, *, von=IM_BEREICH, ssid="Haus", passwort="geheim") -> int:
    """Statuscode von POST /wlan mit Sitzung und Token (200: die Wahl wirkt)."""
    return anfrage(port, "POST", "/wlan", von=von, cookie=cookie_,
                   felder={"csrf": csrf_, "ssid": ssid, "passwort": passwort})[0]
