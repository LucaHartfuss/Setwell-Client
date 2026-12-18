"""Modbus-TCP-Leser (nur Funktionscode 3 und 4): Rahmenbau, strenge Antwortpruefung, kein Schreibweg."""
import socketserver
import struct
import threading
import types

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

    def __init__(self, antwort, *, stueck=None, zeitueberschreitung=False, uhr=None, sendezeit=0.0, recvzeit=0.0,
                 close_fehler=False):
        self.antwort = antwort
        self.stueck = stueck
        self.zeitueberschreitung = zeitueberschreitung
        self.uhr = uhr
        self.sendezeit = sendezeit
        self.recvzeit = recvzeit
        self.close_fehler = close_fehler
        self.gesendet: list[bytes] = []
        self.ereignisse: list[str] = []
        self.geschlossen = False
        self.frist = None
        self._puffer = b""

    def settimeout(self, frist):
        # wie ein echter Socket: negative Fristen sind ein Fehler, 0 hiesse "nicht blockierend" und kommt nie vor
        if frist is None or frist <= 0:
            raise ValueError("Timeout value out of range")
        self.frist = frist
        self.ereignisse.append("settimeout")

    def sendall(self, daten):
        self.ereignisse.append("sendall")
        self.gesendet.append(daten)
        self._puffer = self.antwort(daten)
        if self.uhr is not None:
            self.uhr[0] += self.sendezeit

    def recv(self, n):
        if self.zeitueberschreitung:
            raise TimeoutError("zu langsam")
        if self.uhr is not None:
            self.uhr[0] += self.recvzeit
        n = min(n, self.stueck or n)
        stueck, self._puffer = self._puffer[:n], self._puffer[n:]
        return stueck

    def close(self):
        self.geschlossen = True
        if self.close_fehler:
            raise OSError("Verbindung schon weg")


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
    assert not [name for name in dir(leser) if name.lower().startswith(("schreib", "write", "fc_write"))]


def test_fester_bytevektor_aus_der_spezifikation(monkeypatch):
    # Beispiel der Modbus-Anwendungsspezifikation: Halteregister ab 0, zwei Stueck, Unit 1; Werte 10 und 65535
    monkeypatch.setattr(leser, "_transaktionen", iter([1]))
    fake = Fake(lambda a: bytes.fromhex("0001 0000 0007 01 03 04 000A FFFF"))
    assert lesen_mit(fake, funktion=FC_HOLDING, start=0, anzahl=2, unit_id=1) == (10, 65535)
    assert fake.gesendet == [bytes.fromhex("0001 0000 0006 01 03 0000 0002")]


def _ausnahme_fc_bei_laenge_7(anfrage):
    tid, _, _, unit, fc = struct.unpack(">HHHBB", anfrage[:8])
    return struct.pack(">HHHBBB", tid, 0, 7, unit, fc | 0x80, 2) + bytes(4)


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
    lambda a: antwort_bau(a, laenge=3),
    _ausnahme_fc_bei_laenge_7,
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


@pytest.fixture
def uhr(monkeypatch):
    """Steuerbare Uhr fuer den Leser; die Fakes rücken sie vor."""
    zeit = [0.0]
    monkeypatch.setattr(leser, "time", types.SimpleNamespace(monotonic=lambda: zeit[0]))
    return zeit


def test_gesamtfrist_bei_traeufelnder_antwort(uhr):
    # 13 Byte, eines je Sekunde: nach der Gesamtfrist von 5 s ist Schluss, nicht erst nach 13 Aufrufen mit je 5 s
    fake = Fake(lambda a: antwort_bau(a, (1, 2)), stueck=1, uhr=uhr, recvzeit=1.0)
    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 2, frist_s=5.0, verbindung=lambda *a: fake)
    assert fehler.value.grund == "zeitueberschreitung"
    assert fake.geschlossen
    assert uhr[0] <= 6.0


def test_restfrist_je_recv(uhr):
    fake = Fake(lambda a: antwort_bau(a, (1, 2)), stueck=1, uhr=uhr, recvzeit=0.5)
    lesen(HOST, 502, 1, FC_HOLDING, 0, 2, frist_s=100.0, verbindung=lambda *a: fake)
    assert fake.frist < 100.0 - 5.0


@pytest.mark.parametrize("wo", ["verbinden", "senden"])
def test_frist_schon_abgelaufen_vor_dem_lesen(uhr, wo):
    fake = Fake(lambda a: antwort_bau(a), uhr=uhr, sendezeit=10.0 if wo == "senden" else 0.0)

    def verbindung(host, port, frist):
        if wo == "verbinden":
            uhr[0] += 10.0
        return fake

    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 2, frist_s=2.0, verbindung=verbindung)
    assert fehler.value.grund == "zeitueberschreitung"
    assert fake.geschlossen
    assert (wo == "verbinden") == (fake.gesendet == [])


def test_senden_mit_restfrist(uhr):
    fake = Fake(lambda a: antwort_bau(a))
    lesen_mit(fake)
    assert fake.ereignisse[:2] == ["settimeout", "sendall"]


def test_verbindung_bekommt_die_frist():
    fristen = []

    def verbindung(host, port, frist):
        fristen.append(frist)
        return Fake(lambda a: antwort_bau(a))

    lesen(HOST, 502, 1, FC_HOLDING, 0, 2, frist_s=3.5, verbindung=verbindung)
    assert fristen == [3.5]


@pytest.mark.parametrize("frist", [float("nan"), float("inf"), float("-inf"), 0, -1.0, True, "2", None])
def test_frist_nur_endlich_und_positiv(frist):
    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 1, frist_s=frist, verbindung=lambda *a: Fake(antwort_bau))
    assert fehler.value.grund == "anfrage_ungueltig"


@pytest.mark.parametrize("fehler_art", [ValueError, OverflowError, UnicodeError])
def test_unzulaessiger_host_aus_dem_verbinden(fehler_art):
    def verbindung(host, port, frist):
        raise fehler_art(HOST)

    with pytest.raises(ModbusFehler) as fehler:
        lesen(HOST, 502, 1, FC_HOLDING, 0, 1, frist_s=1.0, verbindung=verbindung)
    assert fehler.value.grund == "anfrage_ungueltig"
    assert HOST not in str(fehler.value)
    assert fehler.value.__suppress_context__


def test_unzulaessiger_name_mit_echtem_socket():
    with pytest.raises(ModbusFehler) as fehler:
        lesen("a" * 300, 502, 1, FC_HOLDING, 0, 1, frist_s=1.0)
    assert fehler.value.grund == "anfrage_ungueltig"


def test_close_fehler_verdeckt_das_ergebnis_nicht():
    fake = Fake(lambda a: antwort_bau(a, (4, 5)), close_fehler=True)
    assert lesen_mit(fake) == (4, 5)
    assert fake.geschlossen


def test_close_fehler_verdeckt_den_lesefehler_nicht():
    fake = Fake(lambda a: antwort_bau(a, ausnahme=2), close_fehler=True)
    with pytest.raises(ModbusAusnahme):
        lesen_mit(fake)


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
