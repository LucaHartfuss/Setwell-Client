"""Treiber `weishaupt_modbus`: nur Lesen ueber den Modbus-Leser; Cache und Altersgrenze wie bei den Cloud-Treibern,
Wert ausserhalb der Plausibilitaet = kein Signal, jeder Schreibversuch scheitert, der Leser sieht nur die Lesecodes."""
import logging
import threading
import time

import pytest
from bindung_beispiele import WEISHAUPT_MODBUS_BASIS
from modbus_simulator import ModbusSimulator

from smartheat_core.pipeline import DeviceWriteError, LeverPipeline
from smartheat_core.safety import resolve_local_safety
from smartheat_device import wire
from smartheat_gateway.drivers.base import CACHE_MAX_POLLS, DRIVER_ERROR_TEXTE, DriverError
from smartheat_gateway.drivers.weishaupt_modbus import registers
from smartheat_gateway.drivers.weishaupt_modbus.driver import (
    ERREICHBAR,
    KEIN_WEISHAUPT,
    NICHT_ERREICHBAR,
    WeishauptModbusDriver,
    _roh_zu_wert,
)
from smartheat_gateway.drivers.weishaupt_modbus.leser import FC_HOLDING, FC_INPUT, ModbusAusnahme, ModbusFehler, lesen
from smartheat_gateway.paths import Paths

ADRESSE = "192.168.7.23"
POLL = 30.0
MINDESTPAUSE_S = 30.0
TABELLE = (
    registers.Eintrag("outdoor_temp", FC_INPUT, 100, "s16", 0.1, "degC", -40.0, 60.0),
    registers.Eintrag("flow_temperature", FC_INPUT, 101, "u16", 0.1, "degC", 0.0, 90.0),
    registers.Eintrag("return_temperature", FC_HOLDING, 7, "u16", 0.5, "degC", 0.0, 90.0),
    registers.Eintrag("generator_state", FC_HOLDING, 33101, registers.UNBEKANNT, None, "", None, None),
)
WERTE = {(FC_INPUT, 100): 0xFFEC, (FC_INPUT, 101): 355, (FC_HOLDING, 7): 80}  # -2,0 / 35,5 / 40,0


class Attrappe:
    """Leser ohne Netz: Werte je (Funktion, Register); eine Ausnahme als Wert wird ausgeloest."""

    def __init__(self, werte=None) -> None:
        self.werte = dict(WERTE if werte is None else werte)
        self.aufrufe: list[tuple] = []

    def __call__(self, host, port, unit_id, funktion, start, anzahl, *, frist_s):
        self.aufrufe.append((host, port, unit_id, funktion, start, anzahl, frist_s))
        wert = self.werte[(funktion, start)]
        if isinstance(wert, Exception):
            raise wert
        return (wert,) * anzahl

    @property
    def funktionen(self) -> set[int]:
        return {aufruf[3] for aufruf in self.aufrufe}


def bau(data_dir, clock, leser, *, parameter=None, tabelle=TABELLE) -> WeishauptModbusDriver:
    parameter = {"adresse": ADRESSE, "heizkreis": 0, "poll_seconds": POLL} if parameter is None else parameter
    return WeishauptModbusDriver(parameter, Paths(data_dir), clock=clock, leser=leser, tabelle=tabelle)


@pytest.fixture
def leser():
    return Attrappe()


@pytest.fixture
def treiber(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    return instanz


def test_klasse_beschreibt_einen_lokalen_treiber_ohne_anmeldung():
    assert (WeishauptModbusDriver.driver_id, WeishauptModbusDriver.kind, WeishauptModbusDriver.login_kind) == (
        "weishaupt_modbus", "local", None)
    assert WeishauptModbusDriver.IDENTITY_PARAMETERS == ("adresse", "heizkreis")


def test_signale_aus_der_tabelle_skaliert_mit_vorzeichen(treiber):
    assert treiber.signals() == {rolle: f"treiber:{rolle}"
                                 for rolle in ("outdoor_temp", "flow_temperature", "return_temperature")}
    assert treiber.read_signal("outdoor_temp") == -2.0
    assert treiber.read_signal("flow_temperature") == 35.5
    assert treiber.read_signal("return_temperature") == 40.0


def test_unbelegter_eintrag_wird_nie_gelesen(treiber, leser):
    assert (FC_HOLDING, 33101) not in {(aufruf[3], aufruf[4]) for aufruf in leser.aufrufe}
    with pytest.raises(ValueError, match="fehlt"):
        treiber.read_signal("generator_state")


def test_aufruf_an_den_leser_feste_adresse_port_und_nur_lesecodes(treiber, leser):
    assert {aufruf[:2] for aufruf in leser.aufrufe} == {(ADRESSE, 502)}
    assert leser.funktionen == {FC_HOLDING, FC_INPUT}
    assert all(aufruf[5] == 1 and aufruf[6] > 0 for aufruf in leser.aufrufe)


def test_mitgelieferte_belegung_ist_vorlaeufig_und_belegt_die_messwerte():
    assert registers.BELEGUNG_VORLAEUFIG is True and registers.UNIT_ID == 1
    belegt = {e.rolle for e in registers.REGISTER if e.belegt}
    assert belegt == {"outdoor_temp", "flow_temperature", "return_temperature", "energy_thermal_heating",
                      "energy_thermal_dhw", "energy_electrical_total"}
    assert {e.rolle for e in registers.REGISTER if not e.belegt} == {"generator_state"}  # Zuordnung der Betriebswerte offen
    je_rolle = {e.rolle: e for e in registers.REGISTER}
    assert (je_rolle["outdoor_temp"].register, je_rolle["outdoor_temp"].funktion) == (30001, FC_INPUT)
    assert je_rolle["flow_temperature"].register == 33104 and je_rolle["return_temperature"].register == 33105
    assert [je_rolle[r].register for r in ("energy_thermal_heating", "energy_thermal_dhw", "energy_electrical_total")] == [
        36201, 36301, 36701]
    for rolle in ("outdoor_temp", "flow_temperature", "return_temperature"):
        assert (je_rolle[rolle].datentyp, je_rolle[rolle].faktor) == ("s16", 0.1)
        assert je_rolle[rolle].ungueltig == {0x8000, 0x8001}
    for rolle in ("energy_thermal_heating", "energy_thermal_dhw", "energy_electrical_total"):
        assert (je_rolle[rolle].datentyp, je_rolle[rolle].faktor, je_rolle[rolle].ungueltig) == ("u16", 1.0, frozenset())


def test_funktionscode_folgt_dem_adressbereich_fuer_alle_belegten_eintraege():
    belegt = [e for e in registers.REGISTER if e.belegt]
    assert belegt
    for eintrag in belegt:
        assert 30000 <= eintrag.register < 50000, eintrag.rolle
        assert eintrag.funktion == (FC_INPUT if eintrag.register < 40000 else FC_HOLDING), eintrag.rolle


def test_dekodierung_s16_zweierkomplement_und_faktor():
    eintrag = registers.Eintrag("outdoor_temp", FC_INPUT, 30001, "s16", 0.1, "degC", -1000.0, 1000.0)
    assert _roh_zu_wert(eintrag, 0xFFEC) == -2.0
    assert _roh_zu_wert(eintrag, 0x8002) == -3276.6
    assert _roh_zu_wert(eintrag, 0x7FFF) == 3276.7
    assert _roh_zu_wert(eintrag, 215) == 21.5
    unsigned = registers.Eintrag("energy", FC_INPUT, 36201, "u16", 1.0, "kWh", 0.0, 1e5)
    assert _roh_zu_wert(unsigned, 0xFFFE) == 65534.0


@pytest.mark.parametrize("roh", [0x8000, 0x8001])
def test_sonderwert_ist_kein_wert_auch_ohne_enge_plausibilitaetsgrenze(roh):
    eintrag = registers.Eintrag("outdoor_temp", FC_INPUT, 30001, "s16", 0.1, "degC", -1e6, 1e6,
                                ungueltig=frozenset({0x8000, 0x8001}))
    assert _roh_zu_wert(eintrag, roh) is None  # nie 0, nie der Rohwert
    assert _roh_zu_wert(eintrag, 0x8002) == -3276.6  # der Nachbar bleibt ein Wert


@pytest.mark.parametrize("ungueltig", [{0x8000}, (0x8000,), frozenset({-1}), frozenset({65536}), frozenset({True}),
                                       frozenset({"a"})])
def test_ungueltig_ist_eine_menge_gueltiger_rohwerte(ungueltig):
    with pytest.raises(ValueError):
        registers.Eintrag("outdoor_temp", FC_INPUT, 30001, "s16", 0.1, "degC", -1.0, 1.0, ungueltig=ungueltig)


def _echte_tabelle(**abweichung):
    je_rolle = {e.rolle: e for e in registers.REGISTER}
    werte = {"outdoor_temp": 0xFFEC, "flow_temperature": 355, "return_temperature": 300,
             "energy_thermal_heating": 12, "energy_thermal_dhw": 3, "energy_electrical_total": 5}
    werte.update(abweichung)
    return {(registers.UNIT_ID, je_rolle[r].funktion, je_rolle[r].register): w for r, w in werte.items()}


def _echter_treiber(sim, data_dir, clock):
    return WeishauptModbusDriver({"adresse": ADRESSE, "heizkreis": 0, "poll_seconds": POLL}, Paths(data_dir),
                                 clock=clock, leser=_gegen(sim))


def test_mitgelieferte_belegung_gegen_den_simulator_mit_den_echten_adressen(data_dir, clock):
    with ModbusSimulator(_echte_tabelle()) as sim:
        instanz = _echter_treiber(sim, data_dir, clock)
        instanz.poll_once()
        assert {r: instanz.read_signal(r) for r in instanz.signals()} == {
            "outdoor_temp": -2.0, "flow_temperature": 35.5, "return_temperature": 30.0, "energy_thermal_heating": 12.0,
            "energy_thermal_dhw": 3.0, "energy_electrical_total": 5.0}
        assert set(sim.funktionscodes) == {FC_INPUT} and sim.anfragen == 7  # Pruefung des Kennungsregisters, dann 6 Werte


@pytest.mark.parametrize("roh", [0x8000, 0x8001])
def test_sonderwert_am_geraet_ergibt_keinen_wert_und_stoert_die_anderen_nicht(data_dir, clock, roh):
    with ModbusSimulator(_echte_tabelle(return_temperature=roh, outdoor_temp=roh)) as sim:
        instanz = _echter_treiber(sim, data_dir, clock)
        instanz.poll_once()
        assert "outdoor_temp" not in instanz.signals()  # Pflichtrolle: ohne Wert startet der Kreis nicht
        with pytest.raises(ValueError, match="return_temperature"):
            instanz.read_signal("return_temperature")
        assert instanz.read_signal("flow_temperature") == 35.5
        assert instanz.read_signal("energy_thermal_dhw") == 3.0


@pytest.mark.parametrize("roh", [0x8000, 901], ids=["sonderwert", "unplausibel"])
def test_ein_wert_der_dauernd_fehlt_warnt_beim_ausfall_und_einmal_am_tag(data_dir, clock, caplog, roh):
    tabelle = (TABELLE[0], registers.Eintrag("flow_temperature", FC_INPUT, 101, "s16", 0.1, "degC", 0.0, 90.0))
    leser = Attrappe({**WERTE, (FC_INPUT, 101): roh})
    instanz = bau(data_dir, clock, leser, tabelle=tabelle)

    def abrufe(anzahl, pause=POLL):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="smartheat_gateway.drivers.weishaupt_modbus.driver"):
            for _ in range(anzahl):
                clock.advance(pause)
                instanz.poll_once()
        return [(satz.levelname, "flow_temperature" in satz.getMessage()) for satz in caplog.records]

    assert abrufe(100) == [("WARNING", True)]
    assert abrufe(1, 86400) == [("WARNING", True)]  # Erinnerung
    leser.werte[(FC_INPUT, 101)] = 355
    assert abrufe(1) == [] and abrufe(1, 3600) == [("INFO", True)] and abrufe(5) == []


def test_ein_eintrag_mit_schreibcode_ist_nicht_darstellbar():
    for funktion in (5, 6, 15, 16, 22, 23, 0, None):
        with pytest.raises(ValueError):
            registers.Eintrag("outdoor_temp", funktion, 100, "u16", 1.0, "degC", 0.0, 1.0)


@pytest.mark.parametrize(("roh", "erscheint"), [(900, True), (901, False), (0, True)])
def test_grenzwerte_sind_inklusive_und_ausserhalb_gibt_es_keinen_wert(data_dir, clock, roh, erscheint):
    instanz = bau(data_dir, clock, Attrappe({**WERTE, (FC_INPUT, 101): roh}))
    instanz.poll_once()
    if erscheint:
        assert instanz.read_signal("flow_temperature") == pytest.approx(roh * 0.1)
    else:
        with pytest.raises(ValueError, match="fehlt"):
            instanz.read_signal("flow_temperature")
    assert instanz.read_signal("outdoor_temp") == -2.0  # die anderen Signale bleiben


@pytest.mark.parametrize("roh", [0xFE70, 600])  # -40,0 und 60,0: die Grenzen sind inklusive, auch am Kennungsregister
def test_kennungsregister_an_der_grenze_ist_noch_ein_signal(data_dir, clock, roh):
    instanz = bau(data_dir, clock, Attrappe({**WERTE, (FC_INPUT, 100): roh}))
    instanz.poll_once()
    assert instanz.read_signal("outdoor_temp") == pytest.approx((roh - (0x10000 if roh > 0x7FFF else 0)) * 0.1)


@pytest.mark.parametrize("roh", [0xFE6F, 601])  # knapp ausserhalb am Kennungsregister: kein Weishaupt-Muster, nichts gelesen
def test_kennungsregister_ausserhalb_der_grenzen_sperrt_das_lesen(data_dir, clock, roh):
    leser = Attrappe({**WERTE, (FC_INPUT, 100): roh})
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    assert instanz.signals() == {} and len(leser.aufrufe) == 1


def test_ausfall_der_cache_altert_und_die_wiederkehr_stellt_ihn_her(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    leser.werte[(FC_INPUT, 101)] = ModbusFehler("nicht_erreichbar")
    clock.advance(POLL)
    instanz.poll_once()  # scheitert leise, der alte Stand bleibt stehen
    assert instanz.read_signal("flow_temperature") == 35.5
    clock.advance(CACHE_MAX_POLLS * POLL)
    with pytest.raises(ValueError, match="veraltet"):
        instanz.read_signal("flow_temperature")
    leser.werte[(FC_INPUT, 101)] = 400
    instanz.poll_once()
    assert instanz.read_signal("flow_temperature") == 40.0


def test_ein_halber_stand_ersetzt_den_cache_nicht(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    leser.werte[(FC_HOLDING, 7)] = ModbusFehler("ausnahme")  # das letzte Register der Tabelle faellt aus
    leser.werte[(FC_INPUT, 100)] = 100
    instanz.poll_once()
    assert instanz.read_signal("outdoor_temp") == -2.0


def test_altersgrenze_genau_bei_dem_dreifachen_des_taktes(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    with pytest.raises(ValueError, match="veraltet"):  # vor der ersten Abfrage
        instanz.read_signal("outdoor_temp")
    instanz.poll_once()
    clock.advance(CACHE_MAX_POLLS * POLL)
    assert instanz.read_signal("outdoor_temp") == -2.0
    clock.advance(0.001)
    with pytest.raises(ValueError, match="veraltet"):
        instanz.read_signal("outdoor_temp")


def test_kontingent_gibt_es_nicht(treiber):
    assert treiber.kontingent_erschoepft() is False


def test_ausfall_im_log_ohne_adresse(data_dir, clock, leser, caplog):
    leser.werte[(FC_INPUT, 100)] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    with caplog.at_level(logging.DEBUG):
        instanz.poll_once()
    assert caplog.records and ADRESSE not in caplog.text and "nicht_erreichbar" in caplog.text


def test_jeder_schreibweg_scheitert_und_beruehrt_das_geraet_nicht(treiber, leser):
    vorher = len(leser.aufrufe)
    for aufruf in (lambda: treiber.write("room_setpoint", 20.0), lambda: treiber.write_group({"curve": 1.0}),
                   treiber.prepare, lambda: treiber.restore_aux({"mode_select": "normal"}),
                   lambda: treiber.restore_aux({}, {"curve": 1.0})):
        with pytest.raises(RuntimeError, match="^Der Treiber kann nur lesen$") as fehler:
            aufruf()
        assert type(fehler.value) is RuntimeError
    assert treiber.physical_writes == 0 and len(leser.aufrufe) == vorher
    assert treiber.has("room_setpoint") is False and treiber.needs_preparation() is False
    assert treiber.is_prepared() is False and treiber.read_aux() == {}
    assert treiber.aux_zulaessig("mode_select", "normal") is False and treiber.limits("curve") is None
    assert treiber.read_or("curve", 1.5) == 1.5


def _pipeline(data_dir, clock, leser, make_store):
    treiber = WeishauptModbusDriver({"adresse": ADRESSE, "heizkreis": 0, "poll_seconds": POLL}, Paths(data_dir),
                                    clock=clock, leser=leser, tabelle=TABELLE, description=WEISHAUPT_MODBUS_BASIS)
    treiber.poll_once()
    return treiber, LeverPipeline(make_store(), treiber, resolve_local_safety("weishaupt_wwp_basis", "Heizkoerper"),
                                  clock=clock)


def test_serverwerte_erreichen_den_treiber_nie_als_schreibversuch(data_dir, clock, leser, make_store, monkeypatch):
    """Auch eine Antwort mit Hebelwerten fuehrt an der Anlage nichts aus: der Treiber hat keine Hebel, der Lauf schreibt
    nicht und wiederholt nichts."""
    treiber, pipeline = _pipeline(data_dir, clock, leser, make_store)
    versuche = []
    monkeypatch.setattr(treiber, "write", lambda hebel, wert: versuche.append(hebel))
    monkeypatch.setattr(treiber, "write_group", lambda werte: versuche.append(tuple(werte)))
    vorher = len(leser.aufrufe)
    pipeline.apply_server_values({"room_setpoint": 21.0})
    pipeline.write_deferred()
    assert versuche == [] and treiber.physical_writes == 0 and len(leser.aufrufe) == vorher


def test_erzwungener_schreibversuch_endet_als_geraetefehler(data_dir, clock, leser, make_store):
    """Ginge ein Schreibversuch doch bis zum Treiber, wird er zum DeviceWriteError der Laufzeit, nicht zu einem fremden
    Fehler aus der Fehlerbehandlung (die das Ziel des Hebels erfragt)."""
    treiber, pipeline = _pipeline(data_dir, clock, leser, make_store)
    with pytest.raises(DeviceWriteError, match="nur lesen") as fehler:
        pipeline._write_lever("room_setpoint", 21.0, force=True, exempt=True)
    assert isinstance(fehler.value.__cause__, RuntimeError) and treiber.physical_writes == 0


def test_ohne_adresse_loggt_festen_text_ohne_wert(data_dir, clock, leser, caplog):
    instanz = bau(data_dir, clock, leser, parameter={"heizkreis": 0})
    with caplog.at_level(logging.WARNING):
        instanz.poll_once()
    assert [satz.getMessage() for satz in caplog.records] == ["weishaupt_modbus: keine Adresse konfiguriert, keine Abfrage"]
    assert leser.aufrufe == [] and instanz.signals() == {}


def test_unerwarteter_fehler_in_der_schleife_beendet_den_thread_nicht(data_dir, clock):
    erster, zweiter = threading.Event(), threading.Event()
    stand = {"n": 0}

    def leser(host, port, unit_id, funktion, start, anzahl, *, frist_s):
        stand["n"] += 1
        clock.advance(MINDESTPAUSE_S)  # die Uhr steht still; der kurze Takt dieses Tests soll nicht an der Mindestpause haengen
        if stand["n"] == 1:
            erster.set()
            raise RuntimeError("unerwartet")
        zweiter.set()
        return (100,) * anzahl

    instanz = bau(data_dir, clock, leser, tabelle=TABELLE[:1])
    instanz.poll_seconds = 0.01
    instanz.start()
    try:
        assert erster.wait(5) and zweiter.wait(5)  # der Takt nach dem Fehler liest wieder
        assert instanz._thread.is_alive()
    finally:
        instanz.stop()
        instanz._thread.join(5)


def _poll_threads() -> list:
    return [t for t in threading.enumerate() if t.name == "weishaupt-poll" and t.is_alive()]


def test_start_stop_beendet_den_thread_und_startet_nur_einen(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_seconds = 0.01
    vorher = len(_poll_threads())
    instanz.start()
    instanz.start()  # doppelter Start: kein zweiter Thread
    thread = instanz._thread
    assert len(_poll_threads()) == vorher + 1
    instanz.stop()
    thread.join(5)
    assert not thread.is_alive() and len(_poll_threads()) == vorher


def test_start_fragt_nicht_selbst_vor_dem_ersten_takt(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)  # POLL 30 s: der erste Takt kommt in der Testzeit nie
    instanz.start()
    instanz.stop()
    instanz._thread.join(5)
    assert leser.aufrufe == []


def test_abfragen_zweier_instanzen_laufen_nie_gleichzeitig(data_dir, clock):
    laufend, hoechst, schloss = [0], [0], threading.Lock()

    def leser(host, port, unit_id, funktion, start, anzahl, *, frist_s):
        with schloss:
            laufend[0] += 1
            hoechst[0] = max(hoechst[0], laufend[0])
        time.sleep(0.01)
        with schloss:
            laufend[0] -= 1
        return (100,) * anzahl

    instanzen = [bau(data_dir, clock, leser, tabelle=TABELLE[:2]) for _ in range(2)]
    threads = [threading.Thread(target=i.erkennung) for i in instanzen]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert hoechst[0] == 1


def test_erkennung_liest_nur_und_haelt_den_vertrag_ohne_adresse(treiber, leser):
    daten = treiber.erkennung()
    assert tuple(daten) == wire.INVENTUR_GATEWAY_FIELDS and daten["treiber"] == "weishaupt_modbus"
    assert tuple(daten["anlagen"][0]) == wire.INVENTUR_ANLAGE_FIELDS
    assert daten["anlagen"][0]["kennung"] == {"poll_seconds": POLL}
    feature = daten["features"][0]
    assert tuple(feature) == wire.INVENTUR_FEATURE_FIELDS and feature["commands"] == {}
    assert feature["properties"]["schreibbar"] == {"value": False}
    assert feature["properties"]["signale"] == {"value": sorted(treiber.signals())}
    assert ADRESSE not in repr(daten)
    assert leser.funktionen <= {FC_HOLDING, FC_INPUT}


def test_erkennung_bei_ausfall_ist_anlage_nicht_erreichbar_mit_festem_text(data_dir, clock, leser):
    leser.werte[(FC_INPUT, 100)] = ModbusFehler("zeitueberschreitung")
    with pytest.raises(DriverError) as fehler:
        bau(data_dir, clock, leser).erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar"
    assert str(fehler.value) == DRIVER_ERROR_TEXTE["anlage_nicht_erreichbar"] and ADRESSE not in str(fehler.value)


def test_erkennung_ohne_adresse_ist_anlage_nicht_erreichbar(data_dir, clock, leser):
    with pytest.raises(DriverError) as fehler:
        bau(data_dir, clock, leser, parameter={}).erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar" and leser.aufrufe == []


def test_login_ist_nicht_noetig(treiber):
    for aufruf in (lambda: treiber.login_begin({}), lambda: treiber.login_finish({})):
        with pytest.raises(DriverError) as fehler:
            aufruf()
        assert fehler.value.grund == "login_nicht_noetig"
    treiber.forget_credentials()


@pytest.mark.parametrize("parameter", [
    {"adresse": ADRESSE, "poll_seconds": 29.9}, {"adresse": ADRESSE, "poll_seconds": float("nan")},
    {"adresse": ADRESSE, "poll_seconds": 86401}, {"adresse": ADRESSE, "poll_seconds": True},
    {"adresse": 5}, {"adresse": ""}, {"adresse": None}, {"adresse": ADRESSE, "heizkreis": -1},
    {"adresse": ADRESSE, "heizkreis": True}, {"adresse": ADRESSE, "heizkreis": 1.5},
])
def test_parameter_werden_auf_typ_und_bereich_geprueft(data_dir, clock, leser, parameter):
    with pytest.raises(ValueError):
        bau(data_dir, clock, leser, parameter=parameter)


UNZULAESSIG = ("8.8.8.8", "wp.local", "127.0.0.1", "172.30.0.5")


@pytest.mark.parametrize("adresse", UNZULAESSIG)
def test_bau_lehnt_unzulaessige_adresse_ab_ohne_wert_und_ohne_verbindung(data_dir, clock, leser, adresse):
    with pytest.raises(ValueError) as fehler:
        bau(data_dir, clock, leser, parameter={"adresse": adresse, "heizkreis": 0})
    assert adresse not in str(fehler.value) and leser.aufrufe == []


@pytest.mark.parametrize("adresse", UNZULAESSIG)
def test_jede_verbindung_prueft_die_adresse_erneut(data_dir, clock, leser, adresse, caplog):
    """Auch eine nach dem Bau veraenderte Adresse fuehrt nie zu einem Verbindungsversuch, nicht ueber poll_once, die
    Erkennung oder die Inventur; Grund und Log nennen den Wert nicht."""
    instanz = bau(data_dir, clock, leser)
    instanz._p["adresse"] = adresse
    instanz.poll_once()
    for aufruf in (instanz.erkennung, instanz.inventory_sample):
        with pytest.raises(DriverError) as fehler:
            aufruf()
        assert fehler.value.grund == "anlage_nicht_erreichbar" and adresse not in str(fehler.value)
    assert leser.aufrufe == [] and adresse not in caplog.text


def test_zulaessige_adresse_wird_gelesen(data_dir, clock, leser):
    bau(data_dir, clock, leser, parameter={"adresse": "192.168.1.10", "heizkreis": 0}).poll_once()
    assert leser.aufrufe and {aufruf[0] for aufruf in leser.aufrufe} == {"192.168.1.10"}


def test_takt_mindestens_30_s_auch_ohne_angabe(data_dir, clock, leser):
    assert bau(data_dir, clock, leser, parameter={"adresse": ADRESSE}).poll_seconds >= 30.0


def test_erkennung_inventur_und_vergessen_ohne_schreiben(treiber):
    assert treiber.inventory_sample()["werte"] == {"outdoor_temp": -2.0, "flow_temperature": 35.5,
                                                   "return_temperature": 40.0}
    assert treiber.inventory(1, [])["driver_id"] == "weishaupt_modbus"


# --- gegen den Modbus-Simulator (er sah nur Lesecodes) ---

def _gegen(sim):
    def leser(host, port, *args, **kwargs):
        assert port == 502  # der Treiber nennt den festen Port; der Test lenkt auf den Simulator um
        return lesen("127.0.0.1", sim.port, *args, **kwargs)
    return leser


def test_gegen_den_simulator_werte_aus_der_tabelle_und_nur_lesecodes(data_dir, clock):
    tabelle = {(registers.UNIT_ID, FC_INPUT, 100): 0xFFEC, (registers.UNIT_ID, FC_INPUT, 101): 355,
               (registers.UNIT_ID, FC_HOLDING, 7): 80}
    with ModbusSimulator(tabelle) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        instanz.poll_once()
        assert instanz.read_signal("outdoor_temp") == -2.0
        assert instanz.read_signal("flow_temperature") == 35.5
        assert instanz.read_signal("return_temperature") == 40.0
        clock.advance(MINDESTPAUSE_S)
        assert instanz.erkennung()["features"][0]["properties"]["signale"]["value"] == sorted(instanz.signals())
        assert sim.anfragen >= 6 and set(sim.funktionscodes) == {FC_HOLDING, FC_INPUT}


def test_gegen_den_simulator_ausfall_und_wiederkehr(data_dir, clock):
    tabelle = {(registers.UNIT_ID, FC_INPUT, 100): 100, (registers.UNIT_ID, FC_INPUT, 101): 200,
               (registers.UNIT_ID, FC_HOLDING, 7): 60}
    with ModbusSimulator(tabelle) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        instanz.poll_once()
        sim.fehler("abbruch")
        clock.advance(CACHE_MAX_POLLS * POLL + 1)
        instanz.poll_once()
        with pytest.raises(ValueError, match="veraltet"):
            instanz.read_signal("outdoor_temp")
        with pytest.raises(DriverError) as fehler:
            instanz.erkennung()
        assert fehler.value.grund == "anlage_nicht_erreichbar"
        sim.fehler_zuruecksetzen()
        clock.advance(2 * POLL)  # zwei Fehlschlaege (Abfrage, Erkennung): erst nach 60 s wieder ein Versuch
        instanz.poll_once()
        assert instanz.read_signal("outdoor_temp") == 10.0
        assert set(sim.funktionscodes) <= {FC_HOLDING, FC_INPUT}


# --- Erreichbarkeitspruefung vor dem Lesen: Verbindung und Kennungsregister ---

KENNUNG = (FC_INPUT, 100)  # in TABELLE die Aussentemperatur (Kennungsregister des Treibers)


def _kennung_aufrufe(leser) -> int:
    return sum(1 for aufruf in leser.aufrufe if (aufruf[3], aufruf[4]) == KENNUNG)


@pytest.mark.parametrize("grund", ["nicht_erreichbar", "zeitueberschreitung", "verbindung_abgebrochen"])
def test_pruefen_waermepumpe_aus_ist_nicht_erreichbar(data_dir, clock, leser, grund):
    leser.werte[KENNUNG] = ModbusFehler(grund)
    assert bau(data_dir, clock, leser)._pruefen() == NICHT_ERREICHBAR
    assert len(leser.aufrufe) == 1  # nur das Kennungsregister, sonst nichts


@pytest.mark.parametrize("fehler", [ModbusAusnahme(2), ModbusFehler("antwort_ungueltig")])
def test_pruefen_antwort_ohne_weishaupt_muster(data_dir, clock, leser, fehler):
    leser.werte[KENNUNG] = fehler
    assert bau(data_dir, clock, leser)._pruefen() == KEIN_WEISHAUPT


def test_pruefen_wert_ausserhalb_der_plausibilitaet_ist_kein_weishaupt_muster(data_dir, clock, leser):
    leser.werte[KENNUNG] = 0x3000  # 1228,8 Grad
    assert bau(data_dir, clock, leser)._pruefen() == KEIN_WEISHAUPT


@pytest.mark.parametrize("roh", [0x8000, 0x8001])
def test_pruefen_sonderwert_kein_fuehler_ist_noch_die_waermepumpe(data_dir, clock, leser, roh):
    tabelle = (registers.Eintrag("outdoor_temp", FC_INPUT, 100, "s16", 0.1, "degC", -40.0, 60.0,
                                 ungueltig=frozenset({0x8000, 0x8001})), *TABELLE[1:])
    leser.werte[KENNUNG] = roh
    instanz = bau(data_dir, clock, leser, tabelle=tabelle)
    assert instanz._pruefen() == ERREICHBAR
    instanz.poll_once()
    assert "outdoor_temp" not in instanz.signals() and instanz.read_signal("flow_temperature") == 35.5


def test_pruefen_gut_liest_nur_das_kennungsregister_mit_lesecode(data_dir, clock, leser):
    assert bau(data_dir, clock, leser)._pruefen() == ERREICHBAR
    assert [(a[1], a[2], a[3], a[4], a[5]) for a in leser.aufrufe] == [(502, registers.UNIT_ID, FC_INPUT, 100, 1)]


@pytest.mark.parametrize("adresse", [None, *UNZULAESSIG])
def test_pruefen_ohne_zulaessige_adresse_ohne_verbindung(data_dir, clock, leser, adresse):
    instanz = bau(data_dir, clock, leser)
    if adresse is None:
        del instanz._p["adresse"]
    else:
        instanz._p["adresse"] = adresse
    assert instanz._pruefen() == NICHT_ERREICHBAR and leser.aufrufe == []


def test_ausfall_der_pruefung_gibt_kein_signal_und_liest_nichts_weiter(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    assert len(leser.aufrufe) == 1 and instanz.signals() == {}
    with pytest.raises(DriverError) as fehler:
        instanz.erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar"


@pytest.mark.parametrize("fehler", [ModbusAusnahme(2), ModbusFehler("antwort_ungueltig")])
def test_kein_weishaupt_muster_gibt_kein_signal_und_denselben_grund(data_dir, clock, leser, fehler):
    leser.werte[KENNUNG] = fehler
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    assert len(leser.aufrufe) == 1 and instanz.signals() == {}
    with pytest.raises(DriverError) as geworfen:
        instanz.erkennung()
    assert geworfen.value.grund == "anlage_nicht_erreichbar"  # kein neuer Vertragsgrund


def test_geprueft_wird_einmal_je_sitzung_nicht_je_abfrage(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    assert _kennung_aufrufe(leser) == 2  # Pruefung und der Messwert selbst
    clock.advance(POLL)
    instanz.poll_once()
    assert _kennung_aufrufe(leser) == 3  # nur noch der Messwert


def test_wiederholung_nach_ausfall_ist_gedrosselt_und_waechst_bis_zur_obergrenze(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    versuche = 1
    for wartezeit in (30.0, 60.0, 120.0, 240.0, 300.0, 300.0):
        clock.advance(wartezeit - 0.001)
        instanz.poll_once()
        assert len(leser.aufrufe) == versuche, f"vor {wartezeit} s kein Versuch"
        clock.advance(0.001)
        instanz.poll_once()
        versuche += 1
        assert len(leser.aufrufe) == versuche, f"nach {wartezeit} s ein Versuch"


def test_wiederkehr_wird_erkannt_und_die_drosselung_beginnt_danach_neu(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("zeitueberschreitung")
    instanz = bau(data_dir, clock, leser)
    for wartezeit in (0.0, 30.0, 60.0):
        clock.advance(wartezeit)
        instanz.poll_once()
    assert instanz.signals() == {}
    leser.werte[KENNUNG] = 0xFFEC
    clock.advance(120.0)
    instanz.poll_once()
    assert instanz.read_signal("outdoor_temp") == -2.0 and instanz.read_signal("flow_temperature") == 35.5
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")  # neuer Ausfall: wieder mit der kurzen Wartezeit
    clock.advance(POLL)
    instanz.poll_once()
    anzahl = len(leser.aufrufe)
    clock.advance(POLL)
    instanz.poll_once()
    assert len(leser.aufrufe) == anzahl + 1


def test_ausfall_beim_lesen_verlangt_eine_neue_pruefung(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    leser.werte[(FC_INPUT, 101)] = ModbusFehler("zeitueberschreitung")
    clock.advance(POLL)
    instanz.poll_once()
    leser.werte[(FC_INPUT, 101)] = 355
    vorher = _kennung_aufrufe(leser)
    clock.advance(POLL)
    instanz.poll_once()
    assert _kennung_aufrufe(leser) == vorher + 2 and instanz.read_signal("flow_temperature") == 35.5


def test_adresswechsel_verlangt_eine_neue_pruefung_an_der_neuen_adresse(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    instanz._p["adresse"] = "192.168.9.9"
    clock.advance(POLL)
    instanz.poll_once()
    neue = [aufruf for aufruf in leser.aufrufe if aufruf[0] == "192.168.9.9"]
    assert (neue[0][3], neue[0][4]) == KENNUNG and len(neue) == 4  # Pruefung, dann die drei belegten Eintraege


def test_adresswechsel_hebt_die_drosselung_nicht_auf(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    clock.advance(POLL)
    instanz.poll_once()  # zweiter Ausfall: Wartezeit jetzt 60 s
    anzahl = len(leser.aufrufe)
    instanz._p["adresse"] = "192.168.9.9"
    clock.advance(POLL)
    instanz.poll_once()
    assert len(leser.aufrufe) == anzahl


def test_erkennung_prueft_sofort_auch_waehrend_der_drosselung(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    leser.werte[KENNUNG] = 0xFFEC
    clock.advance(MINDESTPAUSE_S)
    assert instanz.erkennung()["features"][0]["properties"]["signale"]["value"]
    instanz.poll_once()  # die Drosselung ist mit der gelungenen Pruefung vorbei
    assert instanz.read_signal("outdoor_temp") == -2.0


def test_pruefung_loggt_festen_text_ohne_adresse(data_dir, clock, leser, caplog):
    leser.werte[KENNUNG] = ModbusAusnahme(2)
    with caplog.at_level(logging.WARNING):
        bau(data_dir, clock, leser).poll_once()
    assert caplog.records and ADRESSE not in caplog.text and "ohne Weishaupt-Muster" in caplog.text


def test_gegen_den_simulator_waermepumpe_aus_und_wiederkehr(data_dir, clock):
    tabelle = {(registers.UNIT_ID, FC_INPUT, 100): 0xFFEC, (registers.UNIT_ID, FC_INPUT, 101): 355,
               (registers.UNIT_ID, FC_HOLDING, 7): 80}
    with ModbusSimulator(tabelle) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        sim.fehler("abbruch", anzahl=1)
        assert instanz._pruefen() == NICHT_ERREICHBAR
        assert instanz._pruefen() == ERREICHBAR
        port = sim.port

    def leser_auf_beendeten_simulator(host, _port, *args, **kwargs):
        return lesen("127.0.0.1", port, *args, **kwargs)  # nichts hoert mehr zu: Verbindung abgelehnt

    aus = bau(data_dir, clock, leser_auf_beendeten_simulator)
    aus.poll_once()
    assert aus.signals() == {} and aus._pruefen() == NICHT_ERREICHBAR


@pytest.mark.parametrize("art", ["unit", "ausnahme"])
def test_gegen_den_simulator_falsche_unit_id_oder_ausnahme_ist_kein_weishaupt_muster(data_dir, clock, art):
    with ModbusSimulator({(registers.UNIT_ID, FC_INPUT, 100): 0xFFEC}) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        sim.fehler(art, anzahl=1)
        assert instanz._pruefen() == KEIN_WEISHAUPT
        assert instanz._pruefen() == ERREICHBAR


def test_gegen_den_simulator_andere_unit_id_am_geraet(data_dir, clock):
    with ModbusSimulator({(registers.UNIT_ID + 1, FC_INPUT, 100): 0xFFEC}) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        instanz.poll_once()
        assert instanz.signals() == {} and instanz._pruefen() == KEIN_WEISHAUPT
        assert set(sim.funktionscodes) <= {FC_INPUT}


# --- optionale Register: ein Modul, das nicht jedes Modell hat, laesst nicht den ganzen Stand fallen ---

OPTIONAL = ("energy_thermal_heating", "energy_thermal_dhw", "energy_electrical_total")
PFLICHT = ("outdoor_temp", "flow_temperature", "return_temperature")
_JE_ROLLE = {e.rolle: e for e in registers.REGISTER}


def _echte_tabelle_ohne(*rollen):
    fehlt = {_JE_ROLLE[r].register for r in rollen}
    return {schluessel: wert for schluessel, wert in _echte_tabelle().items() if schluessel[2] not in fehlt}


def _meldungen(caplog) -> int:
    return sum("nicht verfuegbar" in r.getMessage() for r in caplog.records)


def _leser_mit_fehler(rolle, fehler):
    ziel = _JE_ROLLE[rolle].register

    def leser(host, port, unit, funktion, start, anzahl, *, frist_s):
        if start == ziel:
            raise fehler
        return (300,) * anzahl

    return leser


def test_optional_ist_genau_bei_den_drei_energiezaehlern_gesetzt():
    assert {e.rolle for e in registers.REGISTER if e.optional} == set(OPTIONAL)
    assert registers.Eintrag("x", FC_INPUT, 1, "u16", 1.0, "", 0.0, 1.0).optional is False


def test_simulator_ohne_elektrische_energie_liefert_den_uebrigen_stand(data_dir, clock, caplog):
    with ModbusSimulator(_echte_tabelle_ohne("energy_electrical_total")) as sim:
        instanz = _echter_treiber(sim, data_dir, clock)
        with caplog.at_level(logging.WARNING):
            instanz.poll_once()
        assert set(instanz.signals()) == set(PFLICHT) | {"energy_thermal_heating", "energy_thermal_dhw"}
        assert instanz.read_signal("energy_thermal_dhw") == 3.0
        assert instanz._ausfaelle == 0 and instanz._naechster_versuch is None  # keine Drosselung
        assert instanz._geprueft_adresse == ADRESSE  # keine neue Pruefung verlangt
        assert sim.anfragen == 7 and set(sim.funktionscodes) == {FC_INPUT}
        assert _meldungen(caplog) == 1
        assert str(_JE_ROLLE["energy_electrical_total"].register) not in caplog.text and ADRESSE not in caplog.text


def test_ohne_alle_optionalen_register_bleiben_die_pflichtsignale_und_die_pruefung_haelt(data_dir, clock):
    with ModbusSimulator(_echte_tabelle_ohne(*OPTIONAL)) as sim:
        instanz = _echter_treiber(sim, data_dir, clock)
        instanz.poll_once()
        clock.advance(POLL)
        instanz.poll_once()
        assert set(instanz.signals()) == set(PFLICHT)
        assert instanz._ausfaelle == 0 and instanz._geprueft_adresse == ADRESSE
        assert sim.anfragen == 1 + 6 + 6  # eine Pruefung, danach je Abfrage sechs Register


@pytest.mark.parametrize("code", [2, 3])
def test_ausnahme_2_oder_3_am_optionalen_register_nur_dieses_signal_fehlt(data_dir, clock, code):
    instanz = bau(data_dir, clock, _leser_mit_fehler("energy_thermal_dhw", ModbusAusnahme(code)),
                  tabelle=registers.REGISTER)
    instanz.poll_once()
    assert set(instanz.signals()) == set(PFLICHT) | {"energy_thermal_heating", "energy_electrical_total"}
    assert instanz._ausfaelle == 0 and instanz._geprueft_adresse == ADRESSE


def test_log_einmal_je_sitzung_und_register_nach_neuer_pruefung_wieder(data_dir, clock, caplog):
    with ModbusSimulator(_echte_tabelle_ohne("energy_electrical_total")) as sim:
        instanz = _echter_treiber(sim, data_dir, clock)
        with caplog.at_level(logging.WARNING):
            instanz.poll_once()
            clock.advance(POLL)
            instanz.poll_once()
            assert _meldungen(caplog) == 1
            instanz._geprueft_adresse = None  # neue Sitzung (nach Ausfall oder Adresswechsel)
            clock.advance(POLL)
            instanz.poll_once()
            assert _meldungen(caplog) == 2


@pytest.mark.parametrize("rolle", ["flow_temperature", "return_temperature"])
def test_ausnahme_an_pflichtregister_laesst_den_ganzen_stand_fallen(data_dir, clock, rolle):
    with ModbusSimulator(_echte_tabelle_ohne(rolle)) as sim:  # Simulator antwortet mit Ausnahme 2
        instanz = _echter_treiber(sim, data_dir, clock)
        instanz.poll_once()
        assert instanz._cache == {} and instanz._ausfaelle == 1
        assert instanz._geprueft_adresse is None and instanz._naechster_versuch is not None


@pytest.mark.parametrize("grund", ["zeitueberschreitung", "verbindung_abgebrochen", "antwort_ungueltig",
                                   "nicht_erreichbar"])
def test_anderer_fehler_an_optionalem_register_laesst_den_ganzen_stand_fallen(data_dir, clock, grund):
    instanz = bau(data_dir, clock, _leser_mit_fehler("energy_electrical_total", ModbusFehler(grund)),
                  tabelle=registers.REGISTER)
    instanz.poll_once()
    assert instanz._cache == {} and instanz._ausfaelle == 1 and instanz._geprueft_adresse is None


def test_andere_ausnahme_an_optionalem_register_laesst_den_ganzen_stand_fallen(data_dir, clock):
    instanz = bau(data_dir, clock, _leser_mit_fehler("energy_electrical_total", ModbusAusnahme(4)),
                  tabelle=registers.REGISTER)
    instanz.poll_once()
    assert instanz._cache == {} and instanz._ausfaelle == 1


# --- Mindestpause zwischen zwei Verbindungsaufbauten ---

def test_erkennung_zweimal_in_5_s_baut_nur_eine_verbindung_auf_und_nach_30_s_wieder(data_dir, clock):
    tabelle = {(registers.UNIT_ID, FC_INPUT, 100): 0xFFEC, (registers.UNIT_ID, FC_INPUT, 101): 355,
               (registers.UNIT_ID, FC_HOLDING, 7): 80}
    with ModbusSimulator(tabelle) as sim:
        instanz = bau(data_dir, clock, _gegen(sim))
        erste = instanz.erkennung()
        anfragen = sim.anfragen
        assert anfragen > 0
        clock.advance(5)
        assert instanz.erkennung() == erste and sim.anfragen == anfragen  # letztes Ergebnis, keine Verbindung
        clock.advance(MINDESTPAUSE_S - 5)
        assert instanz.erkennung() == erste and sim.anfragen == 2 * anfragen


def test_erkennung_in_der_pause_nach_fehlschlag_nennt_den_bisherigen_grund_ohne_verbindung(data_dir, clock, leser):
    leser.werte[KENNUNG] = ModbusFehler("nicht_erreichbar")
    instanz = bau(data_dir, clock, leser)
    with pytest.raises(DriverError):
        instanz.erkennung()
    anzahl = len(leser.aufrufe)
    clock.advance(5)
    leser.werte[KENNUNG] = 0xFFEC  # das Geraet ist wieder da, die Pause gilt trotzdem
    with pytest.raises(DriverError) as fehler:
        instanz.erkennung()
    assert fehler.value.grund == "anlage_nicht_erreichbar" and len(leser.aufrufe) == anzahl
    clock.advance(MINDESTPAUSE_S)
    assert instanz.erkennung()["features"] and len(leser.aufrufe) > anzahl


def test_erkennung_nach_dem_regulaeren_lesen_haelt_die_pause_ein(treiber, leser):
    anzahl = len(leser.aufrufe)
    treiber.erkennung()
    assert len(leser.aufrufe) == anzahl


def test_regulaeres_lesen_bleibt_im_takt(data_dir, clock, leser):
    instanz = bau(data_dir, clock, leser)
    instanz.poll_once()
    anzahl = len(leser.aufrufe)
    clock.advance(POLL)
    instanz.poll_once()
    assert len(leser.aufrufe) == anzahl + 3  # Takt = Mindestpause: gelesen wird, ohne neue Pruefung
