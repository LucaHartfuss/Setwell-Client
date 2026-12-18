"""Schreibsperre des Gateways: ein Literal im Stand (betriebsart.py) sperrt jedes Schreiben an Therme und Thermostate.
Gesperrt erreicht kein Schreibaufruf den Treiber, den Bus oder die API; Overlay und Schreibzaehler bleiben unveraendert,
und nichts wirft (die Telemetrie darf nie geschriebene Werte als geschrieben zeigen). Koppeln bleibt erlaubt."""
import ast
import inspect
import json
from pathlib import Path

import pytest
from bindung_beispiele import BINDINGS
from configs import konfiguration
from fake_z2m import FakeZigbee2Mqtt
from fakes import FakeBus
from test_driver_conformance import CASES
from test_host import _host

from smartheat_core.binding import PlantBinding
from smartheat_gateway import betriebsart, init
from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.base import Driver
from smartheat_gateway.drivers.vicare_cloud.driver import ViCareCloudDriver
from smartheat_gateway.paths import Paths
from smartheat_gateway.thermostat_profil import modus_setzen, profil, soll_und_heizen
from smartheat_gateway.triggers import EV_TARGET_INPUT, EV_THERMOSTAT_SOLL, BusTriggerSource
from smartheat_gateway.zigbee import ZigbeeMirror
from smartheat_runtime.runtime import EV_LOCAL_CHECK, EV_SOURCE_CONNECTED
from smartheat_runtime.soll_eingang import EV_SOLL_QUELLE
from smartheat_runtime.soll_speicher import TargetStore
from smartheat_runtime.worker import Event, RegulationWorker

W100 = "0x54ef44100140eb34"  # Testwert in der IEEE-Form von Zigbee2MQTT
SCHREIBEN = ("write", "write_group", "prepare", "restore_aux")


@pytest.fixture
def gesperrt(monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)


def test_the_repository_default_is_locked():
    """Das Literal im Quelltext (nicht der Wert, den die Testumgebung setzt): ohne Bau-Argument ist gesperrt."""
    baum = ast.parse(Path(betriebsart.__file__).read_text())
    werte = [knoten.value.value for knoten in baum.body
             if isinstance(knoten, ast.Assign) and any(isinstance(z, ast.Name) and z.id == "GESPERRT" for z in knoten.targets)
             and isinstance(knoten.value, ast.Constant)]
    assert werte == [True]


def test_the_lock_follows_the_literal(monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert betriebsart.schreiben_gesperrt() is True
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert betriebsart.schreiben_gesperrt() is False


def test_the_reading_mode_needs_the_lock_and_the_wrapped_driver(monkeypatch):
    """Lesebetrieb ohne Abo nur bei Sperre und gehuelltem Treiber, jede der beiden Bedingungen allein genuegt nicht."""
    ungehuellt = object()
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert betriebsart.lesebetrieb_moeglich(betriebsart.GesperrterTreiber(ungehuellt)) is True
    assert betriebsart.lesebetrieb_moeglich(ungehuellt) is False
    assert betriebsart.ist_gehuellt(ungehuellt) is False
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert betriebsart.lesebetrieb_moeglich(betriebsart.GesperrterTreiber(ungehuellt)) is False
    assert betriebsart.lesebetrieb_moeglich(ungehuellt) is False


# --- Huellentreiber: jeder Treiber der Registry ---

@pytest.mark.parametrize("driver_id,parameter", CASES, ids=[f"{i}-{p['lever_set']}" for i, p in CASES])
def test_locked_no_write_call_reaches_any_registered_driver(data_dir, clock, gesperrt, driver_id, parameter):
    host = _host(Paths(data_dir), konfiguration(), clock)
    beschreibung = BINDINGS[parameter["lever_set"]]
    treiber = host._create_driver({"id": driver_id, "parameter": parameter}, beschreibung)
    assert isinstance(treiber, betriebsart.GesperrterTreiber)
    innen = treiber.treiber
    aufrufe = []
    for name in SCHREIBEN:
        setattr(innen, name, lambda *args, _name=name, **kwargs: aufrufe.append(_name))
    innen.read = lambda hebel: 42.0
    innen.read_aux = lambda: {"aux": 1.0}
    vorher = innen.physical_writes
    hebel = next(iter(beschreibung.lever_set.levers))
    assert treiber.write(hebel, 21.0) is None
    assert treiber.write_group({hebel: 21.0}) is None
    assert treiber.prepare() is False
    assert treiber.restore_aux({"aux": 1.0}, {hebel: 21.0}) is None
    assert aufrufe == [] and treiber.physical_writes == vorher == innen.physical_writes
    assert treiber.read(hebel) == 42.0 and treiber.read_aux() == {"aux": 1.0}  # Lesen geht durch


def test_the_cases_cover_every_registered_driver():
    assert {i for i, _ in CASES} == set(registry.DRIVERS)


# --- Positivliste: nur Lesendes erreicht den Treiber ---

#: Mitglieder der Treiber-Basis, die die Laufzeit am gehuellten Treiber nie braucht (Anmeldung, Erkennung, Inventur und
#: Vergessen laufen in den Befehlen des Geraetekerns an einem ungehuellten Treiber); sie sind bewusst nicht lesend.
NICHT_AM_GEHUELLTEN = {"login_begin", "login_finish", "erkennung", "inventory_sample", "inventory", "forget_credentials"}
UEBERSCHRIEBEN = {name for name, wert in vars(betriebsart.GesperrterTreiber).items()
                  if callable(wert) and not name.startswith("_")}


def _oeffentlich(typ: type) -> set[str]:
    namen = {name for name in dir(typ) if not name.startswith("_")}
    for klasse in typ.__mro__:
        namen |= {name for name in inspect.get_annotations(klasse) if not name.startswith("_")}
    return namen


def test_the_positive_list_decides_every_public_member_of_the_driver_bases():
    """Ein neues Mitglied der Treiber-Basis muss bewusst eingeordnet werden: lesend (Liste), von der Huelle gesperrt oder
    ausserhalb der Laufzeit; sonst ist dieser Test rot, bevor ein Schreibweg ungeprueft durchgereicht wuerde."""
    mitglieder = _oeffentlich(Driver) | _oeffentlich(PlantBinding)
    assert mitglieder - betriebsart.LESEND - UEBERSCHRIEBEN - NICHT_AM_GEHUELLTEN == set()
    assert set() == betriebsart.LESEND & (UEBERSCHRIEBEN | NICHT_AM_GEHUELLTEN)
    assert mitglieder >= betriebsart.LESEND


@pytest.mark.parametrize("driver_id,parameter", CASES, ids=[f"{i}-{p['lever_set']}" for i, p in CASES])
def test_locked_every_listed_read_attribute_reaches_each_driver_type(data_dir, clock, gesperrt, driver_id, parameter):
    host = _host(Paths(data_dir), konfiguration(), clock)
    treiber = host._create_driver({"id": driver_id, "parameter": parameter}, BINDINGS[parameter["lever_set"]])
    innen = treiber.treiber
    for name in sorted(betriebsart.LESEND):
        assert getattr(treiber, name) == getattr(innen, name), name
    # kein oeffentliches Mitglied des Treibers bleibt unentschieden
    assert _oeffentlich(type(innen)) - betriebsart.LESEND - UEBERSCHRIEBEN - NICHT_AM_GEHUELLTEN == set()


def test_locked_a_method_outside_the_positive_list_never_reaches_the_driver(gesperrt):
    class Treiber:
        aufrufe: list[str] = []

        def setze_x(self, wert):
            self.aufrufe.append("setze_x")

        def read(self, hebel):
            return 1.0

    treiber = betriebsart.huelle(Treiber())
    assert treiber.read("curve") == 1.0
    with pytest.raises(betriebsart.SchreibenGesperrt, match="setze_x"):
        treiber.setze_x(1)
    assert Treiber.aufrufe == []
    assert not hasattr(treiber, "__deepcopy__")  # Protokoll-Abfragen von Python bleiben AttributeError


@pytest.mark.parametrize("name", ["__schreibe", "schreibe__", "_schreibe"])
def test_locked_a_name_with_underscores_but_no_protocol_name_stays_blocked_loudly(gesperrt, name):
    # Nur `__x__` ist ein Python-Protokollname; ein privater oder halb umrahmter Name ist ein moeglicher Schreibweg und
    # darf nicht als fehlendes Attribut still durchrutschen (`getattr(..., None)`).
    class Treiber:
        aufrufe: list[str] = []

    setattr(Treiber, name, lambda self, wert=None: Treiber.aufrufe.append(name))
    treiber = betriebsart.huelle(Treiber())
    with pytest.raises(betriebsart.SchreibenGesperrt, match=name):
        getattr(treiber, name)
    assert Treiber.aufrufe == []


@pytest.mark.parametrize("driver_id,parameter", CASES, ids=[f"{i}-{p['lever_set']}" for i, p in CASES])
def test_unlocked_the_driver_is_not_wrapped(data_dir, clock, monkeypatch, driver_id, parameter):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    host = _host(Paths(data_dir), konfiguration(), clock)
    treiber = host._create_driver({"id": driver_id, "parameter": parameter}, BINDINGS[parameter["lever_set"]])
    assert not isinstance(treiber, betriebsart.GesperrterTreiber) and type(treiber) is registry.DRIVERS[driver_id]


# --- letzte Schranken ---

def test_the_cloud_execute_raises_when_locked_and_never_reaches_the_api(data_dir, clock, gesperrt):
    treiber = ViCareCloudDriver({"installation_id": 1, "gateway_serial": "x", "device_id": "0", "heizkreis": 0},
                                Paths(data_dir), clock=clock, writer=True)
    aufrufe = []
    treiber._api = type("Api", (), {"execute": lambda *args: aufrufe.append(args)})()
    with pytest.raises(betriebsart.SchreibenGesperrt):
        treiber._execute("heating.circuits.0.operating.programs.normal", "setTemperature", {"targetTemperature": 20})
    assert aufrufe == []


def test_the_simulation_write_and_prepare_raise_when_locked_and_change_nothing(data_dir, clock, gesperrt):
    """Letzte Schranke auch im Simulationstreiber (Review c3b Teil 2, F3): fuehrt ein Pfad an der Huelle vorbei, aendert er die
    Simulationsdatei nicht und zaehlt kein Schreiben."""
    [(driver_id, parameter)] = [(i, p) for i, p in CASES if i == "simulation"][:1]
    host = _host(Paths(data_dir), konfiguration(), clock)
    innen = host._create_driver({"id": driver_id, "parameter": parameter}, BINDINGS[parameter["lever_set"]]).treiber
    with pytest.raises(betriebsart.SchreibenGesperrt):
        innen.write("curve", 1.2)
    with pytest.raises(betriebsart.SchreibenGesperrt):
        innen.prepare()
    assert innen.physical_writes == 0


def test_the_mirror_set_raises_when_locked_and_publishes_nothing(clock, gesperrt):
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock)
    with pytest.raises(betriebsart.SchreibenGesperrt):
        mirror.set(W100, {"occupied_heating_setpoint": 20.0})
    with pytest.raises(betriebsart.SchreibenGesperrt):
        mirror.write_setpoint(W100, 20.0)
    assert bus.published == []


def test_pairing_stays_allowed_when_locked(clock, gesperrt):
    bus = FakeBus()
    ZigbeeMirror(bus, clock).permit_join(60)
    assert [(topic, json.loads(raw)) for topic, raw, _ in bus.published] == [
        ("zigbee2mqtt/bridge/request/permit_join", {"time": 60})]


# --- MQTT-Recht der Laufzeit ---

def test_the_runtime_bus_right_shrinks_to_pairing_when_locked(gesperrt):
    zeilen = init.render_acl().splitlines()
    runtime = zeilen[zeilen.index("user runtime") + 1:zeilen.index("user zigbee2mqtt") - 1]
    assert runtime == ["topic read zigbee2mqtt/#", "topic write zigbee2mqtt/bridge/request/permit_join"]


def test_unlocked_the_runtime_bus_right_is_unchanged(monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert ("write", "zigbee2mqtt/+/set") in init.acl_regeln()["runtime"]
    assert ("write", "zigbee2mqtt/bridge/request/#") in init.acl_regeln()["runtime"]


# --- Aufrufer: kein Bus-Aufruf ---

class _Aufrufe:
    """Zeichnet jeden Schreibversuch am Spiegel auf (auch wenn die letzte Schranke ihn abweist)."""

    def __init__(self, mirror: ZigbeeMirror) -> None:
        self.liste: list[str] = []
        for name in ("set", "write_setpoint"):
            original = getattr(mirror, name)

            def spion(*args, _name=name, _original=original, **kwargs):
                self.liste.append(_name)
                return _original(*args, **kwargs)
            setattr(mirror, name, spion)


@pytest.fixture
def welt(tmp_path, clock, gesperrt):
    bus = FakeBus()
    z2m = FakeZigbee2Mqtt(bus)
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    z2m.bridge(online=True)
    z2m.add_w100(W100)
    aufrufe = _Aufrufe(mirror)
    worker = RegulationWorker(clock=clock)
    worker.register(EV_LOCAL_CHECK, lambda event: None)
    worker.register(EV_SOURCE_CONNECTED, lambda event: None)
    worker.register(EV_SOLL_QUELLE, lambda event: None)
    store = TargetStore(tmp_path / "room_target.json", 20.5, clock, lambda: "ts")
    trigger = BusTriggerSource(bus, worker, mirror, store, thermostat=W100, sensor_ieees=(), daily_trigger_time=None,
                               clock=clock, angleichen=True)
    trigger.start()
    worker.run_pending()
    return bus, z2m, mirror, worker, store, aufrufe


def _keine_set_nachricht(bus, z2m, aufrufe):
    assert aufrufe.liste == [] and z2m.set_requests == []
    assert [topic for topic, _, _ in bus.published if topic.endswith("/set")] == []


def test_the_trigger_start_does_not_put_the_thermostat_into_its_mode(welt):
    bus, z2m, _, _, _, aufrufe = welt
    _keine_set_nachricht(bus, z2m, aufrufe)


def test_a_wish_from_the_portal_is_not_written_to_the_thermostat(welt):
    bus, z2m, _, worker, _, aufrufe = welt
    z2m.report(W100, thermostat_mode="ON", system_mode="heat", occupied_heating_setpoint=19, local_temperature=20.0)
    worker.run_pending()
    worker.post(Event(EV_TARGET_INPUT, {"value": 22.5, "source": "portal"}))
    worker.run_pending()
    _keine_set_nachricht(bus, z2m, aufrufe)


@pytest.mark.parametrize("fremd", ["cool", "auto"])
def test_a_foreign_mode_is_not_switched_back_to_heat(welt, fremd):
    bus, z2m, _, worker, _, aufrufe = welt
    z2m.report(W100, system_mode=fremd)
    worker.run_pending()
    _keine_set_nachricht(bus, z2m, aufrufe)


def test_a_button_action_does_not_reset_the_thermostat_mode(welt):
    bus, z2m, _, worker, _, aufrufe = welt
    z2m.report(W100, action="single_plus")
    worker.run_pending()
    _keine_set_nachricht(bus, z2m, aufrufe)


def test_the_setup_of_a_paired_thermostat_does_not_write(welt):
    bus, z2m, _, worker, _, aufrufe = welt
    z2m.interview(W100)
    z2m.report(W100, thermostat_mode="ON", system_mode="off", occupied_heating_setpoint=15)
    worker.run_pending()
    worker.post(Event(EV_THERMOSTAT_SOLL))
    worker.run_pending()
    _keine_set_nachricht(bus, z2m, aufrufe)


def test_the_profile_functions_do_not_write_when_locked(clock, gesperrt):
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock)
    aufrufe = _Aufrufe(mirror)
    p = profil("TH-S04D")
    modus_setzen(mirror, W100, p)
    soll_und_heizen(mirror, W100, p, 21.0)
    assert aufrufe.liste == [] and bus.published == []


def test_the_profile_functions_write_when_unlocked(clock, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock)
    p = profil("TH-S04D")
    modus_setzen(mirror, W100, p)
    soll_und_heizen(mirror, W100, p, 21.0)
    assert len(bus.published) == len(p.modus) + 2


def test_the_end_of_the_target_has_nothing_to_write_when_locked(data_dir, clock, monkeypatch):
    paths = Paths(data_dir)
    pfad = paths.room_target(1)
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text(json.dumps({"value": 22.0, "source": "portal", "ts": "x"}))
    host = _host(paths, konfiguration(), clock)
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert host.soll_ende() is not None  # Gegenprobe: ohne Sperre gibt es ein Soll-Ende
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert host.soll_ende() is None  # die Konfiguration bindet ein Thermostat; allein die Sperre verneint das Schreiben
