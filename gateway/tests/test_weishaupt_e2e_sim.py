"""Weishaupt-Lesepfad Ende zu Ende gegen den Modbus-Simulator (echter TCP-Socket auf 127.0.0.1).

Der Treiber entsteht wie im Gateway ueber `registry.create` mit den Parametern des Konfigurationsdokuments; nur der feste
Port 502 und die Heimnetz-Adresse werden im Leser auf den Simulator umgelenkt. Die Uhr des Treibers ist eine Test-Uhr
(Takt, Drosselung, Alterung des Caches); die Fristen des Lesers laufen echt. Jeder Test prueft zum Schluss, dass am
Simulator nie ein anderer Code als der Lesecode 4 ankam (Schreibcodes 5, 6, 15, 16: keiner)."""
import socket
import struct

import pytest
from modbus_simulator import ModbusSimulator

from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.base import CACHE_MAX_POLLS, DriverError
from smartheat_gateway.drivers.weishaupt_modbus import registers
from smartheat_gateway.drivers.weishaupt_modbus.driver import BACKOFF_MAX_S, MINDESTPAUSE_S
from smartheat_gateway.drivers.weishaupt_modbus.leser import FC_INPUT, lesen
from smartheat_gateway.paths import Paths

ADRESSE = "192.168.7.23"
POLL = 30.0
SCHREIBCODES = {5, 6, 15, 16}
# So steht der Treiber im Konfigurationsdokument des Geraets.
SPEC = {"id": "weishaupt_modbus", "parameter": {"adresse": ADRESSE, "heizkreis": 0, "poll_seconds": POLL}}
JE_ROLLE = {e.rolle: e for e in registers.REGISTER}
ALLE_ROLLEN = {"outdoor_temp", "flow_temperature", "return_temperature", "energy_thermal_heating",
               "energy_thermal_dhw", "energy_electrical_total"}
ROH = {"outdoor_temp": 0xFFEC, "flow_temperature": 355, "return_temperature": 300,
       "energy_thermal_heating": 12, "energy_thermal_dhw": 3, "energy_electrical_total": 5}
WERTE = {"outdoor_temp": -2.0, "flow_temperature": 35.5, "return_temperature": 30.0, "energy_thermal_heating": 12.0,
         "energy_thermal_dhw": 3.0, "energy_electrical_total": 5.0}


def _schluessel(rolle: str) -> tuple[int, int, int]:
    return registers.UNIT_ID, JE_ROLLE[rolle].funktion, JE_ROLLE[rolle].register


def _tabelle(**roh) -> dict[tuple[int, int, int], int]:
    return {_schluessel(rolle): wert for rolle, wert in {**ROH, **roh}.items()}


class Strecke:
    """Leser des Treibers: lenkt auf den Simulator um und kann vor dem n-ten Aufruf eine Aktion ausloesen."""

    def __init__(self, sim: ModbusSimulator) -> None:
        self.sim = sim
        self.aufrufe: list[tuple] = []
        self._aktion = None

    def bei(self, nr: int, aktion) -> None:
        """Fuehrt aktion vor dem nr-ten Leseaufruf ab jetzt aus (1 = der naechste)."""
        self._aktion = (len(self.aufrufe) + nr, aktion)

    def __call__(self, host, port, *args, **kwargs):
        assert (host, port) == (ADRESSE, registers.PORT)
        self.aufrufe.append(args)
        if self._aktion and self._aktion[0] == len(self.aufrufe):
            self._aktion[1]()
        return lesen("127.0.0.1", self.sim.port, *args, **kwargs)


class Anlage:
    def __init__(self, sim, treiber, strecke, uhr) -> None:
        self.sim, self.treiber, self.strecke, self.uhr = sim, treiber, strecke, uhr

    def abfrage(self, nach: float = 0.0) -> None:
        self.uhr.advance(nach)
        self.treiber.poll_once()

    def signale(self) -> dict[str, float]:
        return {rolle: self.treiber.read_signal(rolle) for rolle in self.treiber.signals()}

    def fehlend(self) -> set[str]:
        """Gemeldete Signale, die gerade keinen Wert haben."""
        fehlend = set()
        for rolle in self.treiber.signals():
            try:
                self.treiber.read_signal(rolle)
            except ValueError as fehler:
                assert str(fehler) == f"Feature fehlt: {rolle}"
                fehlend.add(rolle)
        return fehlend

    def werte(self) -> dict[str, float]:
        return {rolle: self.treiber.read_signal(rolle) for rolle in set(self.treiber.signals()) - self.fehlend()}


def _anlage(data_dir, clock, sim, spec=SPEC) -> Anlage:
    strecke = Strecke(sim)
    treiber = registry.create(spec["id"], dict(spec["parameter"]), Paths(data_dir), clock=clock, leser=strecke)
    return Anlage(sim, treiber, strecke, clock)


@pytest.fixture
def sim():
    with ModbusSimulator(_tabelle()) as s:
        yield s
        assert s.anfragen > 0
        assert not set(s.funktionscodes) & SCHREIBCODES  # Schreibcodes (5, 6, 15, 16) kamen nie an
        assert set(s.funktionscodes) == {FC_INPUT}  # und kein anderer Code als der Lesecode 4


@pytest.fixture
def anlage(data_dir, clock, sim):
    return _anlage(data_dir, clock, sim)


# --- Normalbetrieb ---

def test_normalbetrieb_alle_rollen_skaliert_und_erkennung(anlage, sim):
    anlage.abfrage()
    assert anlage.signale() == WERTE  # Vorzeichen (s16), Faktor 0,1 und Zaehler in kWh
    assert set(anlage.treiber.signals()) == ALLE_ROLLEN
    assert anlage.treiber.signals()["outdoor_temp"] == "treiber:outdoor_temp"
    assert sim.anfragen == 7  # Pruefung des Kennungsregisters, dann sechs Werte, je Register eine Verbindung
    anlage.uhr.advance(MINDESTPAUSE_S)
    merkmal = anlage.treiber.erkennung()["features"][0]
    assert merkmal["feature"] == "weishaupt_modbus.heizkreis.0"
    assert merkmal["properties"]["schreibbar"]["value"] is False
    assert merkmal["properties"]["signale"]["value"] == sorted(ALLE_ROLLEN)
    assert ADRESSE not in str(anlage.treiber.erkennung())


def test_nachfolgende_abfragen_pruefen_nicht_erneut(anlage, sim):
    anlage.abfrage()
    vorher = sim.anfragen
    sim.tabelle[_schluessel("flow_temperature")] = 400
    anlage.abfrage(POLL)
    assert sim.anfragen - vorher == 6  # ohne Kennungsregister
    assert anlage.treiber.read_signal("flow_temperature") == 40.0


@pytest.mark.parametrize("rolle", ["outdoor_temp", "flow_temperature", "return_temperature"])
@pytest.mark.parametrize("roh", [0x8000, 0x8001])
def test_sonderwert_kein_fuehler_ist_kein_wert_und_stoert_den_rest_nicht(anlage, sim, rolle, roh):
    sim.tabelle[_schluessel(rolle)] = roh
    anlage.abfrage()
    assert anlage.werte() == {r: w for r, w in WERTE.items() if r != rolle}
    assert anlage.fehlend() == {rolle} & {"flow_temperature", "return_temperature"}  # gemeldet, damit er wiederkommen kann
    assert sim.anfragen == 7  # kein Fehler: weder neue Pruefung noch Drosselung
    anlage.abfrage(POLL)
    assert sim.anfragen == 13


def test_wert_ausserhalb_der_plausibilitaet_ergibt_keinen_wert_nur_fuer_dieses_register(anlage, sim):
    sim.tabelle[_schluessel("flow_temperature")] = 1500  # 150 degC, Grenze 90
    sim.tabelle[_schluessel("energy_thermal_dhw")] = 65535  # 65535 kWh, Grenze 1e5: noch plausibel
    anlage.abfrage()
    erwartet = {r: w for r, w in WERTE.items() if r != "flow_temperature"}
    erwartet["energy_thermal_dhw"] = 65535.0
    assert anlage.werte() == erwartet and anlage.fehlend() == {"flow_temperature"}


def test_kennungsregister_ausserhalb_der_plausibilitaet_ist_kein_weishaupt_und_liest_nichts_weiter(anlage, sim):
    sim.tabelle[_schluessel("outdoor_temp")] = 700  # 70 degC, Grenze 60
    anlage.abfrage()
    assert sim.anfragen == 1  # nur das Kennungsregister
    assert anlage.treiber.signals() == {}
    with pytest.raises(ValueError, match="veraltet"):
        anlage.treiber.read_signal("flow_temperature")
    anlage.uhr.advance(MINDESTPAUSE_S)
    with pytest.raises(DriverError) as fehler:
        anlage.treiber.erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar"


# --- Register fehlen: Ausnahme 2 ---

def test_optionale_zaehler_fehlen_einzeln_und_der_rest_gilt(anlage, sim, caplog):
    del sim.tabelle[_schluessel("energy_thermal_dhw")]
    anlage.abfrage()
    assert anlage.signale() == {r: w for r, w in WERTE.items() if r != "energy_thermal_dhw"}
    assert sim.anfragen == 7
    anlage.abfrage(POLL)  # keine neue Pruefung, keine Drosselung
    assert sim.anfragen == 13
    assert sum("energy_thermal_dhw" in m for m in caplog.messages) == 1  # einmal je Sitzung gemeldet
    del sim.tabelle[_schluessel("energy_electrical_total")]
    del sim.tabelle[_schluessel("energy_thermal_heating")]
    anlage.abfrage(POLL)
    assert set(anlage.signale()) == {"outdoor_temp", "flow_temperature", "return_temperature"}
    sim.tabelle.update(_tabelle())  # Modul wird aktiv: die Zaehler erscheinen wieder
    anlage.abfrage(POLL)
    assert anlage.signale() == WERTE


@pytest.mark.parametrize("rolle", ["flow_temperature", "return_temperature"])
def test_pflichtregister_fehlt_ist_ein_fehler_und_laesst_den_stand_fallen(anlage, sim, rolle):
    anlage.abfrage()
    assert anlage.signale() == WERTE
    del sim.tabelle[_schluessel(rolle)]
    anlage.abfrage(POLL)
    assert anlage.signale() == WERTE  # der alte, noch frische Cache bleibt, es gibt keinen halben Stand
    anlage.uhr.advance(CACHE_MAX_POLLS * POLL)
    with pytest.raises(ValueError, match="veraltet"):
        anlage.treiber.read_signal("outdoor_temp")
    anlage.uhr.advance(MINDESTPAUSE_S)
    with pytest.raises(DriverError) as fehler:
        anlage.treiber.erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar"


def test_kennungsregister_fehlt_ist_kein_weishaupt(anlage, sim):
    del sim.tabelle[_schluessel("outdoor_temp")]
    anlage.abfrage()
    assert sim.anfragen == 1 and anlage.treiber.signals() == {}


# --- Verbindung weg ---

def test_verbindung_weg_mitten_im_lesen_stand_faellt_und_wiederkehr_stellt_ihn_her(anlage, sim):
    anlage.abfrage()
    sim.tabelle.update(_tabelle(flow_temperature=400, return_temperature=350))
    anlage.strecke.bei(3, lambda: sim.fehler("abbruch", anzahl=1))  # drittes Register der naechsten Abfrage
    vorher = sim.anfragen
    anlage.abfrage(POLL)
    assert sim.anfragen - vorher == 3
    assert anlage.signale() == WERTE  # nie ein Mischstand aus alt und neu
    anlage.abfrage(POLL - 1)  # gedrosselt (30 s): keine Verbindung
    assert sim.anfragen - vorher == 3
    anlage.abfrage(1)  # Wiederholung mit frischer Pruefung
    assert sim.anfragen - vorher == 3 + 7
    assert anlage.signale() == {**WERTE, "flow_temperature": 40.0, "return_temperature": 35.0}


def test_ohne_vorherigen_stand_gibt_es_nach_dem_abbruch_keine_signale_und_erkennung_scheitert(anlage, sim):
    anlage.strecke.bei(4, lambda: sim.fehler("abbruch", anzahl=1))
    anlage.abfrage()
    assert anlage.treiber.signals() == {}
    with pytest.raises(ValueError, match="veraltet"):
        anlage.treiber.read_signal("outdoor_temp")
    anlage.uhr.advance(MINDESTPAUSE_S)
    assert anlage.treiber.erkennung()["features"][0]["properties"]["signale"]["value"] == sorted(ALLE_ROLLEN)


@pytest.mark.parametrize("art", ["abbruch", "abgeschnitten", "kurz", "transaktion", "unit"])
def test_gestoerte_antworten_sind_ein_ausfall_und_die_wiederkehr_ist_vollstaendig(anlage, sim, art):
    sim.fehler(art)
    anlage.abfrage()
    assert anlage.treiber.signals() == {}
    sim.fehler_zuruecksetzen()
    anlage.abfrage(POLL)
    assert anlage.signale() == WERTE


def test_ausfall_erkennung_prueft_sofort_auch_waehrend_der_drosselung(anlage, sim):
    sim.fehler("abbruch")
    anlage.abfrage()
    sim.fehler_zuruecksetzen()
    anlage.uhr.advance(MINDESTPAUSE_S)
    assert anlage.treiber.erkennung()["features"][0]["properties"]["signale"]["value"] == sorted(ALLE_ROLLEN)


def test_backoff_verdoppelt_bis_zur_obergrenze_und_die_wiederkehr_beginnt_neu(anlage, sim):
    sim.fehler("abbruch")
    anlage.abfrage()
    assert sim.anfragen == 1
    for wartezeit in (30.0, 60.0, 120.0, 240.0, BACKOFF_MAX_S, BACKOFF_MAX_S):
        vorher = sim.anfragen
        anlage.abfrage(wartezeit - 1)
        assert sim.anfragen == vorher, f"vor Ablauf von {wartezeit:g} s darf keine Verbindung entstehen"
        anlage.abfrage(1)
        assert sim.anfragen == vorher + 1, f"nach {wartezeit:g} s genau ein Versuch"
    sim.fehler_zuruecksetzen()
    anlage.abfrage(BACKOFF_MAX_S - 1)
    assert anlage.treiber.signals() == {}
    anlage.abfrage(1)
    assert anlage.signale() == WERTE
    sim.fehler("abbruch")  # nach der Wiederkehr beginnt die Wartezeit wieder beim Takt
    anlage.abfrage(POLL)
    sim.fehler_zuruecksetzen()
    vorher = sim.anfragen
    anlage.abfrage(POLL - 1)
    assert sim.anfragen == vorher
    anlage.abfrage(1)
    assert anlage.signale() == WERTE


def test_cache_altert_ueber_das_dreifache_des_taktes_und_die_wiederkehr_ist_sofort_frisch(anlage, sim):
    anlage.abfrage()
    sim.fehler("abbruch")
    anlage.abfrage(POLL)
    anlage.uhr.advance(CACHE_MAX_POLLS * POLL)
    with pytest.raises(ValueError, match="veraltet"):
        anlage.treiber.read_signal("outdoor_temp")
    sim.fehler_zuruecksetzen()
    anlage.abfrage(2 * POLL)
    assert anlage.signale() == WERTE


def test_simulator_nicht_mehr_da_ist_nicht_erreichbar(data_dir, clock):
    with ModbusSimulator(_tabelle()) as tot:
        pass  # Port frei, nichts lauscht mehr
    anlage = _anlage(data_dir, clock, tot)
    anlage.abfrage()
    assert anlage.treiber.signals() == {}
    with pytest.raises(DriverError) as fehler:
        anlage.treiber.erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar"
    assert tot.anfragen == 0


# --- eine einzige Modbus-Verbindung: die der HA-Integration ---

def _anfrage(rolle: str) -> bytes:
    pdu = struct.pack(">BHH", FC_INPUT, JE_ROLLE[rolle].register, 1)
    return struct.pack(">HHHB", 1, 0, len(pdu) + 1, registers.UNIT_ID) + pdu


def test_zweite_verbindung_belegt_ist_ein_ausfall_ohne_wert_und_die_freigabe_stellt_den_lesepfad_her(data_dir, clock):
    with ModbusSimulator(_tabelle(), max_verbindungen=1) as sim:
        anlage = _anlage(data_dir, clock, sim)
        anlage.abfrage()
        assert anlage.signale() == WERTE  # die Verbindungen des Gateways bleiben nie offen: alle sieben gingen durch
        with socket.create_connection(("127.0.0.1", sim.port), timeout=5) as ha:  # HA-Integration haelt die Verbindung
            ha.sendall(_anfrage("outdoor_temp"))
            assert len(ha.recv(64)) == 11  # bedient und damit sicher angemeldet
            anlage.abfrage(POLL)
            assert sim.abgewiesen >= 1
            assert anlage.signale() == WERTE  # nur der alte, frische Cache
            anlage.uhr.advance(CACHE_MAX_POLLS * POLL)
            with pytest.raises(ValueError, match="veraltet"):
                anlage.treiber.read_signal("outdoor_temp")
            anlage.uhr.advance(MINDESTPAUSE_S)
            with pytest.raises(DriverError) as fehler:
                anlage.treiber.erkennung()
            assert fehler.value.grund == "anlage_nicht_erreichbar"
        for handler in sim.handler_threads():
            handler.join(5)
        anlage.abfrage(BACKOFF_MAX_S)
        assert anlage.signale() == WERTE
        assert not set(sim.funktionscodes) & SCHREIBCODES


# --- nie ein Schreibweg ---

def test_kein_schreibaufruf_erreicht_den_simulator(anlage, sim):
    anlage.abfrage()
    vorher = list(sim.funktionscodes)
    for versuch in (lambda: anlage.treiber.write("curve", 1.0), lambda: anlage.treiber.write_group({"curve": 1.0}),
                    anlage.treiber.prepare, lambda: anlage.treiber.restore_aux({"modus": "x"})):
        with pytest.raises(RuntimeError):
            versuch()
    assert sim.funktionscodes == vorher
