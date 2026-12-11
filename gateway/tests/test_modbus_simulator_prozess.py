"""Der Modbus-Simulator als eigener Prozess: Einstieg per Kommandozeile, Lesen, Ablehnung und Zaehlung von
Schreibversuchen, sauberes Ende auf SIGTERM."""
import json
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

SIMULATOR = Path(__file__).with_name("modbus_simulator.py")
_FRIST_S = 10.0


def _freier_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _anfrage(port: int, pdu: bytes, unit: int = 1) -> bytes:
    """Sendet eine Anfrage und liefert die Antwort-PDU."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(struct.pack(">HHHB", 7, 0, len(pdu) + 1, unit) + pdu)
        kopf = _genau(conn, 7)
        tid, protokoll, laenge, antwort_unit = struct.unpack(">HHHB", kopf)
        assert (tid, protokoll, antwort_unit) == (7, 0, unit)
        return _genau(conn, laenge - 1)


def _genau(conn: socket.socket, n: int) -> bytes:
    puffer = b""
    while len(puffer) < n:
        teil = conn.recv(n - len(puffer))
        assert teil, "Verbindung vorzeitig geschlossen"
        puffer += teil
    return puffer


def _warten(bedingung, was: str) -> None:
    ende = time.monotonic() + _FRIST_S
    while time.monotonic() < ende:
        if bedingung():
            return
        time.sleep(0.02)
    pytest.fail(f"Frist abgelaufen: {was}")


def _erreichbar(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        return False
    return True


@pytest.fixture
def prozess(tmp_path):
    tabelle = tmp_path / "tabelle.json"
    tabelle.write_text(json.dumps([
        {"unit": 1, "fc": 3, "register": 100, "wert": 4242},
        {"unit": 1, "fc": 4, "register": 200, "wert": 77},
    ]))
    zaehler = tmp_path / "zaehler.txt"
    port = _freier_port()
    proc = subprocess.Popen([sys.executable, str(SIMULATOR), "--host", "127.0.0.1", "--port", str(port),
                             "--tabelle", str(tabelle), "--zaehler", str(zaehler)])
    try:
        _warten(lambda: proc.poll() is not None or _erreichbar(port), "Simulator erreichbar")
        assert proc.poll() is None, f"Simulator endete frueh mit {proc.returncode}"
        yield proc, port, zaehler
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_liest_register_beider_funktionscodes(prozess):
    _proc, port, _zaehler = prozess
    assert _anfrage(port, struct.pack(">BHH", 3, 100, 1)) == bytes([3, 2]) + struct.pack(">H", 4242)
    assert _anfrage(port, struct.pack(">BHH", 4, 200, 1)) == bytes([4, 2]) + struct.pack(">H", 77)
    assert _anfrage(port, struct.pack(">BHH", 3, 101, 1)) == bytes([0x83, 2])


def test_schreibversuch_wird_abgelehnt_und_gezaehlt(prozess):
    _proc, port, zaehler = prozess
    assert zaehler.read_text() == "0"
    assert _anfrage(port, struct.pack(">BHH", 6, 100, 5)) == bytes([0x86, 1])
    _warten(lambda: zaehler.read_text() == "1", "Zaehlerdatei zeigt 1")
    assert _anfrage(port, struct.pack(">BHH", 5, 1, 0xFF00)) == bytes([0x85, 1])
    _warten(lambda: zaehler.read_text() == "2", "Zaehlerdatei zeigt 2")
    # Lesen zaehlt nicht.
    _anfrage(port, struct.pack(">BHH", 3, 100, 1))
    assert zaehler.read_text() == "2"


@pytest.mark.parametrize("fc", [15, 16, 22, 23, 0x41])
def test_jeder_nicht_lese_code_wird_abgelehnt_und_gezaehlt(prozess, fc):
    _proc, port, zaehler = prozess
    assert _anfrage(port, struct.pack(">BHH", fc, 100, 1)) == bytes([fc | 0x80, 1])
    _warten(lambda: zaehler.read_text() == "1", f"Zaehlerdatei zeigt 1 nach Funktionscode {fc}")


def test_zaehler_ueberlebt_neustart(prozess):
    proc, port, zaehler = prozess
    _anfrage(port, struct.pack(">BHH", 6, 100, 5))
    _warten(lambda: zaehler.read_text() == "1", "Zaehlerdatei zeigt 1")
    proc.kill()
    proc.wait(timeout=5)
    neu_port = _freier_port()
    neu = subprocess.Popen([sys.executable, str(SIMULATOR), "--host", "127.0.0.1", "--port", str(neu_port),
                            "--tabelle", str(zaehler.with_name("tabelle.json")), "--zaehler", str(zaehler)])
    try:
        _warten(lambda: neu.poll() is not None or _erreichbar(neu_port), "Simulator erreichbar")
        assert zaehler.read_text() == "1"
        _anfrage(neu_port, struct.pack(">BHH", 6, 100, 5))
        _warten(lambda: zaehler.read_text() == "2", "Zaehlerdatei zeigt 2")
    finally:
        if neu.poll() is None:
            neu.kill()
        neu.wait(timeout=5)


def test_sigterm_beendet_mit_code_null(prozess):
    proc, _port, _zaehler = prozess
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5) == 0


def test_sigint_beendet_mit_code_null(prozess):
    proc, _port, _zaehler = prozess
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=5) == 0
