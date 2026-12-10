"""Handgriffe an der Diagnoseseite der Welt (Hotspot-Weg): ein fester freier Port statt des Zufallsports, ein Fake der
Host-Uebergabe, der den offenen Hotspot meldet, ein Hotspot-Bereich auf Loopback-Adressen, Absender mit eigener
Quelladresse, WLAN-Eingaben und ein uebergrosser Kopf ueber echte Sockets auf 127.0.0.1.
Gemischt in `welt.Welt` ein (braucht `_monkeypatch`)."""
import gc
import ipaddress
import re
import socket
import threading
import urllib.parse
from http.server import ThreadingHTTPServer

from smartheat_gateway import diagnose, runtime_main
from smartheat_gateway.wlan_uebergabe import Ergebnis, HostZustand

FRIST = 20.0  # Sekunden je Socket-Vorgang: ein haengender Server soll den Test nicht festhalten
HOTSPOT_ABSENDER = "127.0.0.20"  # ein Handy im Hotspot-Bereich (Loopback, damit der Test ohne Netz auskommt)
LAN_ABSENDER = "127.0.0.1"  # ein Rechner im Hausnetz: ausserhalb des Hotspot-Bereichs


class FakeWlan:
    """Die Uebergabe an den Host, wie die Laufzeit sie sieht: der Hotspot ist offen; Eingaben werden nur notiert."""

    def __init__(self) -> None:
        self.gespeichert: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def _ergebnis(self) -> Ergebnis:
        return Ergebnis(True, None, HostZustand(("Haus",), "hotspot", None, False, True))

    def zustand(self) -> Ergebnis:
        return self._ergebnis()

    def scan(self) -> Ergebnis:
        return self._ergebnis()

    def speichern(self, ssid: str, passwort: str) -> Ergebnis:
        with self._lock:
            self.gespeichert.append((ssid, passwort))
        return self._ergebnis()

    def verbinden(self) -> Ergebnis:
        return self._ergebnis()


def freier_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _antwort_lesen(sock: socket.socket) -> bytes:
    roh = b""
    try:
        while teil := sock.recv(65536):
            roh += teil
    except OSError:
        pass  # zurueckgesetzt: der Server hat die Verbindung ohne Antwort geschlossen
    return roh


def _roh_senden(port: int, absender: str, anfrage: str) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=FRIST, source_address=(absender, 0)) as sock:
        try:
            sock.sendall(anfrage.encode())
        except OSError:
            return b""
        return _antwort_lesen(sock)


def _auswerten(roh: bytes) -> tuple[int, dict, str]:
    kopf, _, koerper = roh.partition(b"\r\n\r\n")
    zeilen = kopf.decode().split("\r\n")
    kopfzeilen = {zeile.partition(":")[0].lower(): zeile.partition(":")[2].strip() for zeile in zeilen[1:]}
    return int(zeilen[0].split()[1]), kopfzeilen, koerper.decode(errors="replace")


def seite_holen(port: int, absender: str, cookie: str | None = None) -> tuple[int, dict, str]:
    """GET /wlan wie ein Browser im Hotspot; Status, Kopfzeilen und Koerper (bei Verbindung ohne Antwort schlaegt es fehl)."""
    kopf = f"Cookie: {cookie}\r\n" if cookie else ""
    return _auswerten(_roh_senden(port, absender, (f"GET /wlan HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{kopf}"
                                                   "Connection: close\r\n\r\n")))


def sitzung_aus(kopf: dict, koerper: str) -> tuple[str, str]:
    """(Cookie, CSRF-Token) aus der Antwort der WLAN-Seite."""
    cookie = kopf["set-cookie"].split(";")[0]
    return cookie, re.search(r'name="csrf" value="([^"]+)"', koerper).group(1)


def wlan_senden(port: int, absender: str, cookie: str, csrf: str, ssid: str, passwort: str) -> int:
    """POST /wlan mit Origin des eigenen Hosts; der Status der Antwort."""
    koerper = urllib.parse.urlencode({"csrf": csrf, "ssid": ssid, "passwort": passwort})
    roh = _roh_senden(port, absender, (
        f"POST /wlan HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\nCookie: {cookie}\r\n"
        f"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {len(koerper)}\r\n"
        f"Connection: close\r\n\r\n{koerper}"))
    return _auswerten(roh)[0]


def grosser_kopf(port: int, megabyte: int, absender: str = HOTSPOT_ABSENDER) -> bytes:
    """Eine Anfrage, deren Kopf `megabyte` MB gross ist; die Bytes, die der Server zurueckschickt (leer: ohne Antwort)."""
    with socket.create_connection(("127.0.0.1", port), timeout=FRIST, source_address=(absender, 0)) as sock:
        try:
            sock.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Fuell: ".encode())
            for _ in range(megabyte * 16):
                sock.sendall(b"a" * 65536)
            sock.sendall(b"\r\n\r\n")
        except OSError:
            pass  # der Server hat schon geschlossen
        return _antwort_lesen(sock)


def lan_anfrage(port: int) -> bytes:
    """GET /wlan aus dem Hausnetz: das Tor bleibt zu, die Bytes der Antwort sind leer."""
    return _roh_senden(port, LAN_ABSENDER, f"GET /wlan HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n")


class Flut:
    """`anzahl` parallele Aufrufe der WLAN-Seite aus dem Hotspot (alle zugleich losgelassen), je eine Anfrage und ein
    uebergrosser Kopf aus dem Hotspot und eine Anfrage aus dem Hausnetz, im Hintergrund; `warten` sammelt sie ein.
    `antworten` sind Status und Sitzung (Cookie, CSRF) der Aufrufe, `kopf_antwort` und `lan_antwort` die Bytes."""

    def __init__(self, port: int, anzahl: int) -> None:
        self.antworten: list[tuple[int, str | None]] = []  # (Status, Cookie) je Aufruf
        self.kopf_antwort: bytes | None = None
        self.lan_antwort: bytes | None = None
        start = threading.Barrier(anzahl)

        def aufruf() -> None:
            start.wait(FRIST)
            code, kopf, _ = seite_holen(port, HOTSPOT_ABSENDER)
            self.antworten.append((code, kopf.get("set-cookie")))

        def kopf() -> None:
            self.kopf_antwort = grosser_kopf(port, 6)

        def lan() -> None:
            self.lan_antwort = lan_anfrage(port)

        self._faeden = ([threading.Thread(target=aufruf) for _ in range(anzahl)]
                        + [threading.Thread(target=kopf), threading.Thread(target=lan)])
        for faden in self._faeden:
            faden.start()

    def laeuft(self) -> bool:
        return any(faden.is_alive() for faden in self._faeden)

    def warten(self) -> None:
        for faden in self._faeden:
            faden.join(FRIST * 2)
            assert not faden.is_alive(), "ein Faden der Flut haengt"


class Diagnose:
    def diagnose_vorbereiten(self) -> tuple[int, FakeWlan]:
        """Die Diagnoseseite auf einen festen freien Port legen, den Hotspot-Bereich auf Loopback-Adressen (.10 bis .50)
        und den Host als offenen Hotspot melden (vor starten()); gibt Port und den Fake der Uebergabe zurueck."""
        self.diagnose_port = freier_port()
        wlan = FakeWlan()
        setzen = self._monkeypatch.setattr
        setzen(runtime_main, "DIAG_PORT", self.diagnose_port, raising=True)
        setzen(runtime_main, "WlanUebergabe", lambda: wlan, raising=True)
        setzen(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.10"), raising=True)
        setzen(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.50"), raising=True)
        setzen(diagnose, "im_hotspot_netz", lambda adresse: True, raising=True)
        return self.diagnose_port, wlan

    def diagnose_schliessen(self) -> None:
        """Teardown: den Server der Diagnoseseite beenden (der Aufrufer von start_server verwirft ihn)."""
        for objekt in gc.get_objects():
            if (isinstance(objekt, ThreadingHTTPServer) and objekt.server_address[1] == self.diagnose_port
                    and objekt.socket.fileno() != -1):  # ein Server, dessen Bind scheiterte, hat keinen Faden
                objekt.shutdown()
                objekt.server_close()
