"""Testhilfe: kleiner Server auf einem echten Unix-Socket in einem kurzen Verzeichnis unter TMPDIR (Pfadlaenge von
AF_UNIX) als Gegenstelle des WLAN-Clients (test_wlan_uebergabe.py, test_geraet_host_code.py)."""
import json
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

GUTER_ZUSTAND = {"netze": ["Eins", "Zwei"], "funk": "hotspot", "verbindungsfehler": None, "kandidat": False,
                 "hotspot_aktiv": True}


class TestServer:
    """Nimmt Verbindungen an, liest die Anfragezeile und antwortet mit dem, was `antwort(zeile)` liefert (None: ohne
    Antwort schliessen; `warten`: die Anfrage lesen und nie antworten). Der Thread ist daemon und wird mit `ende`
    gejoint."""

    __test__ = False

    def __init__(self, pfad: Path, antwort, warten: bool = False) -> None:
        self.anfragen: list[bytes] = []
        self._antwort, self._warten = antwort, warten
        self._stopp = threading.Event()
        self._lauscher = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._lauscher.bind(str(pfad))
        self._lauscher.listen(4)
        self._lauscher.settimeout(0.05)
        self._thread = threading.Thread(target=self._lauf, daemon=True)
        self._thread.start()

    def _lauf(self) -> None:
        try:
            while not self._stopp.is_set():
                try:
                    verbindung, _ = self._lauscher.accept()
                except TimeoutError:
                    continue  # kurzer Takt, damit `ende` den Thread zuegig beendet
                with verbindung:
                    verbindung.settimeout(2.0)
                    puffer = b""
                    while b"\n" not in puffer:
                        teil = verbindung.recv(4096)
                        if not teil:
                            break
                        puffer += teil
                    self.anfragen.append(puffer)
                    if self._warten:
                        self._stopp.wait(5.0)
                        return
                    antwort = self._antwort(puffer)
                    if antwort is not None:
                        verbindung.sendall(antwort)
        except OSError:
            return

    def ende(self) -> None:
        self._stopp.set()
        self._lauscher.close()
        self._thread.join(timeout=10)


def gut(**zustand):
    """Antwortfunktion mit einer guten Antwort (`ok`, Zustand mit den angegebenen Abweichungen)."""
    antwort = json.dumps({"ok": True, "zustand": {**GUTER_ZUSTAND, **zustand}}).encode() + b"\n"
    return lambda _zeile: antwort


@pytest.fixture
def ordner():
    pfad = Path(tempfile.mkdtemp(prefix="w"))
    yield pfad
    shutil.rmtree(pfad, ignore_errors=True)


@pytest.fixture
def wlan_host(ordner):
    """Fabrik: `wlan_host(antwort, warten=False)` startet den Test-Server auf `ordner/w.sock`; Aufraeumen am Ende."""
    gestartet: list[TestServer] = []

    def start(antwort, warten=False) -> TestServer:
        neu = TestServer(ordner / "w.sock", antwort, warten)
        gestartet.append(neu)
        return neu

    yield start
    for s in gestartet:
        s.ende()
