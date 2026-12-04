"""Modbus-Simulator als Prueflinge fuer den Leser: Werte aus der Tabelle, schaltbare Fehler, nur Lesecodes auf dem Draht."""
import socket
import struct
import time

import pytest
from modbus_simulator import ModbusSimulator

from smartheat_gateway.drivers.weishaupt_modbus.leser import FC_HOLDING, FC_INPUT, ModbusAusnahme, ModbusFehler, lesen

HOST = "127.0.0.1"
TABELLE = {
    (1, FC_HOLDING, 100): 11, (1, FC_HOLDING, 101): 12, (1, FC_HOLDING, 102): 13,
    (1, FC_INPUT, 100): 21, (1, FC_INPUT, 101): 22,
    (7, FC_HOLDING, 5): 65535,
}
FRIST = 2.0


@pytest.fixture(scope="module")
def sim():
    with ModbusSimulator(TABELLE) as s:
        yield s
        # Nach allen Tests dieser Datei: auf dem Draht kam nie ein Schreib- oder anderer Code an.
        assert s.anfragen > 0
        assert set(s.funktionscodes) <= {FC_HOLDING, FC_INPUT}


@pytest.fixture(autouse=True)
def _sauber(sim):
    sim.fehler_zuruecksetzen()
    yield
    sim.fehler_zuruecksetzen()


def lese(sim, fc=FC_HOLDING, start=100, anzahl=3, unit=1, frist=FRIST):
    return lesen(HOST, sim.port, unit, fc, start, anzahl, frist_s=frist)


def test_holding_und_input_liefern_tabellenwerte(sim):
    assert lese(sim, FC_HOLDING, 100, 3) == (11, 12, 13)
    assert lese(sim, FC_INPUT, 100, 2) == (21, 22)
    assert lese(sim, FC_HOLDING, 5, 1, unit=7) == (65535,)


def test_anfragen_werden_gezaehlt_und_protokolliert(sim):
    vorher = sim.anfragen
    lese(sim, FC_INPUT, 101, 1)
    assert sim.anfragen == vorher + 1
    assert sim.funktionscodes[-1] == FC_INPUT


def test_unbekanntes_register_ist_ausnahme_2(sim):
    with pytest.raises(ModbusAusnahme) as exc:
        lese(sim, FC_HOLDING, 100, 4)  # 103 fehlt
    assert exc.value.code == 2
    with pytest.raises(ModbusAusnahme) as exc:
        lese(sim, FC_HOLDING, 100, 1, unit=9)
    assert exc.value.code == 2


def test_ausnahmecode_schaltbar(sim):
    sim.fehler("ausnahme", 6)
    with pytest.raises(ModbusAusnahme) as exc:
        lese(sim)
    assert exc.value.code == 6


def test_verbindungsabbruch(sim):
    sim.fehler("abbruch")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "verbindung_abgebrochen"


def test_abgeschnittene_antwort(sim):
    sim.fehler("abgeschnitten")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "verbindung_abgebrochen"


def test_kurze_antwort(sim):
    sim.fehler("kurz")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "antwort_ungueltig"


def test_falsche_transaktions_id(sim):
    sim.fehler("transaktion")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "antwort_ungueltig"


def test_falsche_unit_id(sim):
    sim.fehler("unit")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "antwort_ungueltig"


def test_verzoegerung_ueber_die_frist(sim):
    sim.fehler("verzoegerung", 5.0)
    start = time.monotonic()
    with pytest.raises(ModbusFehler) as exc:
        lese(sim, frist=0.3)
    assert exc.value.grund == "zeitueberschreitung"
    assert time.monotonic() - start < 2.0


def test_gestueckelte_antwort_wird_gelesen(sim):
    sim.fehler("stuecke", 1)  # Byte fuer Byte
    assert lese(sim, FC_HOLDING, 100, 3) == (11, 12, 13)
    sim.fehler("stuecke", 3)
    assert lese(sim, FC_INPUT, 100, 2) == (21, 22)


def test_fehler_gilt_nur_fuer_angegebene_anzahl_anfragen(sim):
    sim.fehler("ausnahme", 4, anzahl=1)
    with pytest.raises(ModbusAusnahme):
        lese(sim)
    assert lese(sim) == (11, 12, 13)


def test_unbekannter_funktionscode_ist_ausnahme_1_und_wird_protokolliert():
    # Eigene Instanz: der Leser sendet keinen Schreibcode, hier prueft der Simulator selbst.
    with ModbusSimulator(TABELLE) as eigen, socket.create_connection((HOST, eigen.port), timeout=FRIST) as c:
        c.sendall(struct.pack(">HHHBBHH", 9, 0, 6, 1, 6, 100, 1))
        antwort = c.recv(32)
        assert struct.unpack(">HHHBBB", antwort) == (9, 0, 3, 1, 6 | 0x80, 1)
        assert eigen.funktionscodes == [6]


def test_stoppen_beendet_alle_threads():
    with ModbusSimulator(TABELLE) as eigen:
        offen = socket.create_connection((HOST, eigen.port), timeout=FRIST)
        try:
            lesen(HOST, eigen.port, 1, FC_HOLDING, 100, 1, frist_s=FRIST)
        finally:
            pass
    offen.close()
    assert not eigen.laeuft
    with pytest.raises(ModbusFehler) as exc:
        lesen(HOST, eigen.port, 1, FC_HOLDING, 100, 1, frist_s=FRIST)
    assert exc.value.grund == "nicht_erreichbar"
