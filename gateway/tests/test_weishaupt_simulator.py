"""Modbus-Simulator als Pruefling fuer den Leser: Werte aus der Tabelle, schaltbare Fehler, strenger Parser, nur Lesecodes."""
import socket
import struct
import threading
import time

import pytest
from modbus_simulator import ModbusSimulator

from smartheat_gateway.drivers.weishaupt_modbus.leser import FC_HOLDING, FC_INPUT, ModbusAusnahme, ModbusFehler, lesen

HOST = "127.0.0.1"
TABELLE = {
    (1, FC_HOLDING, 100): 11, (1, FC_HOLDING, 101): 12, (1, FC_HOLDING, 102): 13,
    (1, FC_INPUT, 100): 21, (1, FC_INPUT, 101): 22,
    (7, FC_HOLDING, 5): 65535,
    (1, FC_HOLDING, 65535): 7,
    **{(1, FC_HOLDING, r): r for r in range(1000, 1125)},
}
FRIST = 2.0


@pytest.fixture(scope="module")
def _sim_modul():
    with ModbusSimulator(TABELLE) as s:
        yield s
        # Nach allen Tests dieser Datei, die ihn nutzen: auf dem Draht kam nie ein Schreib- oder anderer Code an.
        assert s.anfragen > 0
        assert set(s.funktionscodes) <= {FC_HOLDING, FC_INPUT}


@pytest.fixture
def sim(_sim_modul):
    """Geteilter Simulator mit sauberem Fehlerzustand; nur Tests, die ihn anfordern, loesen ihn aus."""
    _sim_modul.fehler_zuruecksetzen()
    yield _sim_modul
    _sim_modul.fehler_zuruecksetzen()


@pytest.fixture
def eigen():
    with ModbusSimulator(TABELLE) as s:
        yield s


def lese(sim, fc=FC_HOLDING, start=100, anzahl=3, unit=1, frist=FRIST):
    return lesen(HOST, sim.port, unit, fc, start, anzahl, frist_s=frist)


def roh_anfrage(*, unit=1, fc=FC_HOLDING, start=100, anzahl=1, tid=1, proto=0, laenge=None, pdu=None) -> bytes:
    pdu = struct.pack(">BHH", fc, start, anzahl) if pdu is None else pdu
    return struct.pack(">HHHB", tid, proto, len(pdu) + 1 if laenge is None else laenge, unit) + pdu


def roh(sim) -> socket.socket:
    return socket.create_connection((HOST, sim.port), timeout=FRIST)


def roh_antwort(conn: socket.socket) -> tuple[int, int, int, int, bytes]:
    def genau(n: int) -> bytes:
        puffer = b""
        while len(puffer) < n:
            teil = conn.recv(n - len(puffer))
            assert teil, "Verbindung vorzeitig zu"
            puffer += teil
        return puffer
    tid, proto, laenge, unit = struct.unpack(">HHHB", genau(7))
    return tid, proto, laenge, unit, genau(laenge - 1)


def ist_zu(conn: socket.socket) -> bool:
    try:
        return conn.recv(1) == b""
    except ConnectionResetError:
        return True
    except TimeoutError:
        return False


def alles_bis_ende(conn: socket.socket) -> list[bytes]:
    stuecke = []
    while True:
        try:
            teil = conn.recv(64)
        except ConnectionResetError:
            return stuecke
        if not teil:
            return stuecke
        stuecke.append(teil)


# Werte, Ausnahmen, Zaehlung -----------------------------------------------------------------------------------------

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


def test_unbekannter_funktionscode_ist_ausnahme_1_und_wird_protokolliert(eigen):
    # Der Leser sendet keinen Schreibcode, hier prueft der Simulator selbst.
    with roh(eigen) as c:
        c.sendall(roh_anfrage(tid=9, fc=6))
        assert roh_antwort(c) == (9, 0, 3, 1, bytes([6 | 0x80, 1]))
    assert eigen.funktionscodes == [6]


# Parser (Rohsocket, je mit Gegenprobe) --------------------------------------------------------------------------------

def test_anzahl_ausserhalb_1_bis_125_ist_ausnahme_3(eigen):
    with roh(eigen) as c:
        for anzahl in (0, 126):
            c.sendall(roh_anfrage(start=1000, anzahl=anzahl))
            assert roh_antwort(c)[4] == bytes([0x83, 3])
        c.sendall(roh_anfrage(start=1000, anzahl=125))  # Gegenprobe: Obergrenze gilt
        pdu = roh_antwort(c)[4]
        assert pdu[:2] == bytes([3, 250]) and len(pdu) == 252


def test_pdu_laenge_ungleich_5_ist_ausnahme_3(eigen):
    with roh(eigen) as c:
        for pdu in (struct.pack(">BHHB", 3, 100, 1, 0), struct.pack(">BH", 3, 100)):
            c.sendall(roh_anfrage(pdu=pdu))
            assert roh_antwort(c)[4] == bytes([0x83, 3])
        c.sendall(roh_anfrage(start=100, anzahl=1))  # Gegenprobe
        assert roh_antwort(c)[4] == bytes([3, 2, 0, 11])


def test_start_plus_anzahl_ueber_65536_ist_ausnahme_2(eigen):
    with roh(eigen) as c:
        c.sendall(roh_anfrage(start=65535, anzahl=2))
        assert roh_antwort(c)[4] == bytes([0x83, 2])
        c.sendall(roh_anfrage(start=65535, anzahl=1))  # Gegenprobe: letztes Register
        assert roh_antwort(c)[4] == bytes([3, 2, 0, 7])


def test_protokoll_id_ungleich_0_beendet_die_verbindung(eigen):
    with roh(eigen) as c:
        c.sendall(roh_anfrage(proto=1))
        assert ist_zu(c)
    assert eigen.anfragen == 0
    with roh(eigen) as c:  # Gegenprobe
        c.sendall(roh_anfrage(proto=0))
        roh_antwort(c)
    assert eigen.anfragen == 1


@pytest.mark.parametrize("laenge", [0, 1, 255])
def test_laenge_ausserhalb_2_bis_254_beendet_die_verbindung(eigen, laenge):
    with roh(eigen) as c:
        c.sendall(struct.pack(">HHHB", 1, 0, laenge, 1))
        assert ist_zu(c)
    assert eigen.anfragen == 0


def test_laenge_grenzen_2_und_254_werden_bedient(eigen):
    with roh(eigen) as c:
        c.sendall(roh_anfrage(pdu=b"\x03"))  # Laenge 2
        assert roh_antwort(c)[4] == bytes([0x83, 3])
        c.sendall(roh_anfrage(pdu=b"\x03" + bytes(252)))  # Laenge 254
        assert roh_antwort(c)[4] == bytes([0x83, 3])
    assert eigen.anfragen == 2


def test_zwei_anfragen_auf_einer_verbindung(eigen):
    with roh(eigen) as c:
        c.sendall(roh_anfrage(tid=1, fc=FC_HOLDING, start=100, anzahl=1))
        c.sendall(roh_anfrage(tid=2, fc=FC_INPUT, start=100, anzahl=1))
        assert roh_antwort(c) == (1, 0, 5, 1, bytes([3, 2, 0, 11]))
        assert roh_antwort(c) == (2, 0, 5, 1, bytes([4, 2, 0, 21]))
    assert eigen.funktionscodes == [FC_HOLDING, FC_INPUT]


# Schaltbare Fehler ---------------------------------------------------------------------------------------------------

def test_ausnahmecode_schaltbar_und_standardwert_2(sim):
    sim.fehler("ausnahme", 6)
    with pytest.raises(ModbusAusnahme) as exc:
        lese(sim)
    assert exc.value.code == 6
    sim.fehler("ausnahme")
    with pytest.raises(ModbusAusnahme) as exc:
        lese(sim)
    assert exc.value.code == 2


def test_verbindungsabbruch(sim):
    sim.fehler("abbruch")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "verbindung_abgebrochen"


def test_abbruch_sendet_nichts_abgeschnitten_sendet_einen_teil(eigen):
    eigen.fehler("abbruch")
    with roh(eigen) as c:
        c.sendall(roh_anfrage())
        assert alles_bis_ende(c) == []
    eigen.fehler("abgeschnitten")
    with roh(eigen) as c:
        c.sendall(roh_anfrage())
        empfangen = b"".join(alles_bis_ende(c))
    voll = struct.pack(">HHHB", 1, 0, 5, 1) + bytes([3, 2, 0, 11])
    assert 7 <= len(empfangen) < len(voll)
    assert voll.startswith(empfangen)


def test_abgeschnittene_antwort(sim):
    sim.fehler("abgeschnitten")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim)
    assert exc.value.grund == "verbindung_abgebrochen"


@pytest.mark.parametrize("anzahl", [1, 3])
def test_kurze_antwort(sim, anzahl):
    sim.fehler("kurz")
    with pytest.raises(ModbusFehler) as exc:
        lese(sim, anzahl=anzahl)
    assert exc.value.grund == "antwort_ungueltig"


def test_kurze_antwort_bei_einem_register_hat_keine_daten(eigen):
    eigen.fehler("kurz")
    with roh(eigen) as c:
        c.sendall(roh_anfrage(anzahl=1))
        assert roh_antwort(c) == (1, 0, 3, 1, bytes([3, 0]))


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


def test_antwort_kommt_wirklich_in_stuecken_an(eigen):
    eigen.fehler("stuecke", 1)
    with roh(eigen) as c:
        c.sendall(roh_anfrage(anzahl=1))
        stuecke = []
        while sum(map(len, stuecke)) < 11:  # Kopf 7 + PDU 4
            stuecke.append(c.recv(64))
    assert b"".join(stuecke) == struct.pack(">HHHB", 1, 0, 5, 1) + bytes([3, 2, 0, 11])
    assert len(stuecke) >= 3
    eigen.fehler_zuruecksetzen()  # Gegenprobe: ohne Schalter kommt sie am Stueck
    with roh(eigen) as c:
        c.sendall(roh_anfrage(anzahl=1))
        assert len(c.recv(64)) == 11


def test_fehler_gilt_nur_fuer_angegebene_anzahl_anfragen(sim):
    sim.fehler("ausnahme", 4, anzahl=1)
    with pytest.raises(ModbusAusnahme):
        lese(sim)
    assert lese(sim) == (11, 12, 13)


@pytest.mark.parametrize(("art", "wert"), [
    ("gibtsnicht", None), ("ausnahme", 0), ("ausnahme", 256), ("stuecke", 0), ("verzoegerung", None),
    ("verzoegerung", -1),
])
def test_ungueltige_fehlerschalter_werden_abgelehnt(eigen, art, wert):
    with pytest.raises(ValueError, match=r"."):
        eigen.fehler(art, wert)
    assert lese(eigen) == (11, 12, 13)  # nichts geschaltet


# Stoppen -------------------------------------------------------------------------------------------------------------

def test_verzoegerung_bricht_beim_stoppen_ab():
    ergebnis: list[str] = []

    def versuch(sim):
        try:
            lesen(HOST, sim.port, 1, FC_HOLDING, 100, 1, frist_s=30)
        except ModbusFehler as exc:
            ergebnis.append(exc.grund)

    with ModbusSimulator(TABELLE) as eigen:
        eigen.fehler("verzoegerung", 30)
        thread = threading.Thread(target=versuch, args=(eigen,), daemon=True)
        thread.start()
        ende = time.monotonic() + FRIST
        while eigen.anfragen < 1 and time.monotonic() < ende:
            time.sleep(0.01)
        assert eigen.anfragen == 1
        handler = eigen.handler_threads()
        assert handler
        start = time.monotonic()
    assert time.monotonic() - start < 2.0
    assert not any(h.is_alive() for h in handler)
    thread.join(FRIST)
    assert ergebnis == ["verbindung_abgebrochen"]


def test_stoppen_beendet_alle_threads_und_offene_verbindungen():
    with ModbusSimulator(TABELLE) as eigen:
        offen = roh(eigen)
        offen.sendall(roh_anfrage())
        roh_antwort(offen)  # der Handler dieser Verbindung bedient sicher
        handler = eigen.handler_threads()
        assert handler
    with offen:
        assert offen.recv(1) == b""
    assert not any(h.is_alive() for h in handler)
    assert not eigen.laeuft
    assert eigen.handler_threads() == []
    with pytest.raises(ModbusFehler) as exc:
        lesen(HOST, eigen.port, 1, FC_HOLDING, 100, 1, frist_s=FRIST)
    assert exc.value.grund == "nicht_erreichbar"


def test_beendeter_handler_wird_aufgeraeumt(eigen):
    with roh(eigen) as c:
        c.sendall(roh_anfrage(proto=1))
        assert ist_zu(c)
    ende = time.monotonic() + FRIST
    while eigen.handler_threads() and time.monotonic() < ende:
        time.sleep(0.01)
    assert eigen.handler_threads() == []


def test_verbindungsgrenze_weist_die_zweite_verbindung_ab_und_gibt_sie_nach_dem_schliessen_frei():
    """Nachbildung der Waermepumpe mit einer einzigen Modbus-Verbindung: die zweite wird ohne Antwort geschlossen."""
    with ModbusSimulator(TABELLE, max_verbindungen=1) as eigen:
        belegt = roh(eigen)
        belegt.sendall(roh_anfrage())
        roh_antwort(belegt)  # die erste Verbindung ist sicher registriert
        with pytest.raises(ModbusFehler) as exc:
            lesen(HOST, eigen.port, 1, FC_HOLDING, 100, 1, frist_s=FRIST)
        assert exc.value.grund == "verbindung_abgebrochen"
        assert eigen.abgewiesen == 1 and eigen.anfragen == 1  # die abgewiesene Anfrage wurde nie bedient
        belegt.close()
        for handler in eigen.handler_threads():
            handler.join(FRIST)
        assert lesen(HOST, eigen.port, 1, FC_HOLDING, 100, 1, frist_s=FRIST) == (11,)
        assert eigen.abgewiesen == 1


@pytest.mark.parametrize("grenze", [0, -1, True, 1.5])
def test_ungueltige_verbindungsgrenze_wird_abgelehnt(grenze):
    with pytest.raises(ValueError, match="max_verbindungen"):
        ModbusSimulator(TABELLE, max_verbindungen=grenze)
