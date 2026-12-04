"""Modbus-TCP-Leser (nur Funktionscode 3 und 4): Rahmenbau, strenge Antwortpruefung, kein Schreibweg."""
import socketserver
import struct
import threading

import pytest

from smartheat_gateway.drivers.weishaupt_modbus import leser
from smartheat_gateway.drivers.weishaupt_modbus.leser import FC_HOLDING, FC_INPUT, ModbusAusnahme, ModbusFehler, lesen

HOST = "192.0.2.10"


def antwort_bau(anfrage: bytes, werte=(1, 2), *, tid=None, proto=0, unit=None, fc=None, bytezahl=None, laenge=None,
                ausnahme=None) -> bytes:
    """Antwort passend zur Anfrage; je Schluesselwort eine gezielte Verfaelschung."""
    anfrage_tid, _, _, anfrage_unit, anfrage_fc = struct.unpack(">HHHBB", anfrage[:8])
    tid = anfrage_tid if tid is None else tid
    unit = anfrage_unit if unit is None else unit
    fc = anfrage_fc if fc is None else fc
    if ausnahme is not None:
        pdu = bytes([fc | 0x80, ausnahme])
    else:
        daten = struct.pack(f">{len(werte)}H", *werte)
        pdu = bytes([fc, len(daten) if bytezahl is None else bytezahl]) + daten
    laenge = len(pdu) + 1 if laenge is None else laenge
    return struct.pack(">HHHB", tid, proto, laenge, unit) + pdu


class Fake:
    """Verbindung ohne Netz: merkt Gesendetes, liefert die Antwort stueckweise."""

    def __init__(self, antwort, *, stueck=None, zeitueberschreitung=False):
        self.antwort = antwort
        self.stueck = stueck
        self.zeitueberschreitung = zeitueberschreitung
        self.gesendet: list[bytes] = []
        self.geschlossen = False
        self.frist = None
        self._puffer = b""

    def settimeout(self, frist):
        self.frist = frist

    def sendall(self, daten):
        self.gesendet.append(daten)
        self._puffer = self.antwort(daten)

    def recv(self, n):
        if self.zeitueberschreitung:
            raise TimeoutError("zu langsam")
        n = min(n, self.stueck or n)
        stueck, self._puffer = self._puffer[:n], self._puffer[n:]
        return stueck

    def close(self):
        self.geschlossen = True


def lesen_mit(fake, *, funktion=FC_HOLDING, start=100, anzahl=2, unit_id=1, port=502):
    return lesen(HOST, port, unit_id, funktion, start, anzahl, frist_s=2.0, verbindung=lambda host, p, frist: fake)


@pytest.mark.parametrize("funktion", [FC_HOLDING, FC_INPUT])
def test_lesen_gut_und_rahmen(funktion):
    fake = Fake(lambda a: antwort_bau(a, (0x1234, 0xFFFF)))
    assert lesen_mit(fake, funktion=funktion, start=0x0102, anzahl=2, unit_id=7) == (0x1234, 0xFFFF)
    assert len(fake.gesendet) == 1
    tid, proto, laenge, unit, fc, start, anzahl = struct.unpack(">HHHBBHH", fake.gesendet[0])
    assert (proto, laenge, unit, fc, start, anzahl) == (0, 6, 7, funktion, 0x0102, 2)
    assert 0 <= tid <= 0xFFFF
    assert fake.geschlossen


def test_antwort_byteweise_gelesen():
    fake = Fake(lambda a: antwort_bau(a, (5, 6, 7)), stueck=1)
    assert lesen_mit(fake, anzahl=3) == (5, 6, 7)


def test_frist_wird_gesetzt():
    fake = Fake(lambda a: antwort_bau(a))
    lesen_mit(fake)
    assert 0 < fake.frist <= 2.0


def test_transaktionen_wechseln():
    ids = []

    def antwort(a):
        ids.append(a[:2])
        return antwort_bau(a)

    lesen_mit(Fake(antwort))
    lesen_mit(Fake(antwort))
    assert ids[0] != ids[1]


def test_jeder_andere_funktionscode_sendet_nichts():
    geoeffnet = []
    for fc in range(-3, 300):
        if fc in (FC_HOLDING, FC_INPUT):
            continue
        fake = Fake(lambda a: antwort_bau(a))

        def verbindung(host, port, frist, fake=fake, fc=fc):
            geoeffnet.append(fc)
            return fake

        with pytest.raises(ModbusFehler) as fehler:
            lesen(HOST, 502, 1, fc, 0, 1, frist_s=1.0, verbindung=verbindung)
        assert fehler.value.grund == "anfrage_ungueltig"
        assert fake.gesendet == []
    assert geoeffnet == []


def test_nur_zwei_funktionscodes_im_modul():
    assert (FC_HOLDING, FC_INPUT) == (3, 4)
    assert sorted(leser.ERLAUBTE_FUNKTIONEN) == [3, 4]
    assert not [name for name in dir(leser) if name.startswith(("schreib", "write", "FC_WRITE"))]


@pytest.mark.parametrize("kwargs", [
    {"anzahl": 0}, {"anzahl": 126}, {"anzahl": -1}, {"start": -1}, {"start": 65536}, {"start": 65535, "anzahl": 2},
    {"start": 65500, "anzahl": 100}, {"unit_id": -1}, {"unit_id": 256}, {"port": 0}, {"port": 65536},
])
def test_grenzen_vor_dem_senden(kwargs):
    fake = Fake(lambda a: antwort_bau(a))
    with pytest.raises(ModbusFehler) as fehler:
        lesen_mit(fake, **kwargs)
    assert fehler.value.grund == "anfrage_ungueltig"
    assert fake.gesendet == []


def test_grenzwerte_gehen():
    fake = Fake(lambda a: antwort_bau(a, tuple(range(125))))
    assert lesen_mit(fake, start=65411, anzahl=125, unit_id=255) == tuple(range(125))
    fake = Fake(lambda a: antwort_bau(a, (9,)))
    assert lesen_mit(fake, start=65535, anzahl=1, unit_id=0) == (9,)


@pytest.mark.parametrize("bau", [
    lambda a: antwort_bau(a, tid=struct.unpack(">H", a[:2])[0] ^ 1),
    lambda a: antwort_bau(a, proto=1),
    lambda a: antwort_bau(a, unit=9),
    lambda a: antwort_bau(a, fc=4 if a[7] == 3 else 3),
    lambda a: antwort_bau(a, fc=0x10),
    lambda a: antwort_bau(a, bytezahl=2),
    lambda a: antwort_bau(a, bytezahl=6),
    lambda a: antwort_bau(a, werte=(1,)),
    lambda a: antwort_bau(a, werte=(1, 2, 3)),
    lambda a: antwort_bau(a, laenge=2),
    lambda a: antwort_bau(a, laenge=254),
    lambda a: antwort_bau(a, laenge=65535),
    lambda a: antwort_bau(a, ausnahme=2, laenge=9),
])
def test_ungueltige_antwort(bau):
    fake = Fake(bau)
    with pytest.raises(ModbusFehler) as fehler:
        lesen_mit(fake)
    assert fehler.value.grund == "antwort_ungueltig"
    assert fake.geschlossen


def test_ausnahmeantwort():
    fake = Fake(lambda a: antwort_bau(a, ausnahme=2))
    with pytest.raises(ModbusAusnahme) as fehler:
        lesen_mit(fake)
    assert fehler.value.code == 2
    assert fehler.value.grund == "ausnahme"
    assert HOST not in str(fehler.value)
    assert fake.geschlossen


def test_ausnahme_eines_anderen_funktionscodes_ist_ungueltig():
    fake = Fake(lambda a: antwort_bau(a, ausnahme=2, fc=4 if a[7] == 3 else 3))
    with pytest.raises(ModbusFehler) as fehler:
        lesen_mit(fake)
    assert fehler.value.grund == "antwort_ungueltig"


@pytest.mark.parametrize("kuerzen", [0, 3, 7, 8, 9, 11])
def test_abbruch_mitten_in_der_antwort(kuerzen):
    fake = Fake(lambda a: antwort_bau(a, (1, 2))[:kuerzen])
    with pytest.raises(ModbusFehler) as fehler:
        lesen_mit(fake)
    assert fehler.value.grund == "verbindung_abgebrochen"
    assert fake.geschlossen


def test_zeitueberschreitung():
    fake = Fake(lambda a: antwort_bau(a), zeitueberschreitung=True)
    with pytest.raises(ModbusFehler) as fehler:
        lesen_mit(fake)
    assert fehler.value.grund == "zeitueberschreitung"
    assert fake.geschlossen


def test_verbindungsfehler_ohne_adresse_im_text():
    def verbindung(host, port, frist):
        raise ConnectionRefusedError(f"{host}:{port}")

    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 1, frist_s=1.0, verbindung=verbindung)
    assert fehler.value.grund == "nicht_erreichbar"
    assert HOST not in str(fehler.value) and "502" not in str(fehler.value)
    assert fehler.value.__cause__ is None and fehler.value.__suppress_context__


def test_verbindungsaufbau_zu_langsam():
    def verbindung(host, port, frist):
        raise TimeoutError

    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 1, frist_s=1.0, verbindung=verbindung)
    assert fehler.value.grund == "zeitueberschreitung"


def test_frist_muss_positiv_sein():
    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 1, frist_s=0, verbindung=lambda *a: Fake(antwort_bau))
    assert fehler.value.grund == "anfrage_ungueltig"


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        anfrage = b""
        while len(anfrage) < 12:
            teil = self.request.recv(12 - len(anfrage))
            if not teil:
                return
            anfrage += teil
        self.server.anfragen.append(anfrage)
        self.request.sendall(antwort_bau(anfrage, (21, 22, 23)))


def test_echter_socket_ende_zu_ende():
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as server:
        server.anfragen = []
        threading.Thread(target=server.handle_request, daemon=True).start()
        port = server.server_address[1]
        assert lesen("127.0.0.1", port, 3, FC_INPUT, 40, 3, frist_s=3.0) == (21, 22, 23)
        assert len(server.anfragen) == 1
        assert struct.unpack(">BBHH", server.anfragen[0][6:]) == (3, FC_INPUT, 40, 3)


def test_echter_socket_nichts_offen():
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as server:
        port = server.server_address[1]
    with pytest.raises(ModbusFehler) as fehler:
        lesen("127.0.0.1", port, 1, FC_HOLDING, 0, 1, frist_s=1.0)
    assert fehler.value.grund == "nicht_erreichbar"
