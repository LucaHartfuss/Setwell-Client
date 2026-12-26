"""Der Nur-Lese-Treiber (Weishaupt Modbus) im Gateway-Host: er hat keinen Hebel und keine Bedienrollen und braucht
sie auch nicht. Seine Pflicht-Rollen sind die des Lesens (Raum, Raum-Soll, Aussentemperatur); ob das gilt, entscheidet der
Treiber selbst (kein Hebel), nie Konfiguration, Hebelsatz-Name oder Server. Ein Treiber mit Hebeln verlangt weiter alle
Rollen seines Hebelsatzes, ebenso der HA-Weg (siehe heizungsbruecke/tests)."""
import pytest
from bindung_beispiele import BINDINGS, WEISHAUPT_MODBUS_BASIS
from configs import SENSOR, THERMOSTAT, dokumente_schreiben, konfiguration
from world import GatewayWorld

from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.weishaupt_modbus import registers
from smartheat_gateway.drivers.weishaupt_modbus.leser import ModbusFehler
from smartheat_gateway.host import build_manifest
from smartheat_gateway.paths import Paths
from smartheat_runtime.roles import REQUIRED_ROLES_BY_LEVER_SET, REQUIRED_ROLES_READONLY, ManifestError
from smartheat_runtime.runtime import Runtime

ADRESSE = "192.168.7.23"
ROH = {"outdoor_temp": 0xFFEC, "flow_temperature": 355, "return_temperature": 300,
       "energy_thermal_heating": 12, "energy_thermal_dhw": 3, "energy_electrical_total": 5, "generator_state": 1}
BEDIENROLLEN = {"shift_current", "mode_select", "setpoint_comfort", "setpoint_setback"}


class Leser:
    """Modbus-Leser ohne Netz: die Werte der Tabelle, je (Funktion, Register)."""

    def __init__(self) -> None:
        self.werte = {(e.funktion, e.register): ROH[e.rolle] for e in registers.REGISTER if e.rolle in ROH}
        self.stumm = False

    def __call__(self, host, port, unit_id, funktion, start, anzahl, *, frist_s):
        if self.stumm:
            raise ModbusFehler("nicht_erreichbar")
        return (self.werte[(funktion, start)],) * anzahl


@pytest.fixture
def leser():
    return Leser()


@pytest.fixture
def world(data_dir, monkeypatch, clock, leser):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    original = registry.create
    monkeypatch.setattr(registry, "create", lambda *args, **kwargs: original(*args, leser=leser, **kwargs))
    yield world
    world.close()


def _weishaupt_dokument() -> dict:
    treiber = {"id": "weishaupt_modbus", "parameter": {"adresse": ADRESSE, "heizkreis": 0}}
    return konfiguration(hebelsatz="weishaupt_wwp_basis", bindung={"treiber": treiber, "thermostat": THERMOSTAT})


def _treiber(data_dir, clock):
    treiber = registry.create("weishaupt_modbus", {"adresse": ADRESSE, "heizkreis": 0}, Paths(data_dir), clock=clock,
                              leser=Leser(), description=WEISHAUPT_MODBUS_BASIS)
    treiber.poll_once()
    return treiber


class _Attrappe:
    """Treiber mit festen Signalen; `hebel` sagt, ob er Hebel hat."""

    def __init__(self, treiber, hebel: bool, signale: dict[str, str]) -> None:
        self.description, self._hebel, self._signale = treiber.description, hebel, signale

    def has(self, hebel):
        return self._hebel

    def signals(self):
        return self._signale


def test_der_weishaupt_kreis_startet_im_lesebetrieb_und_meldet_telemetrie(world):
    dokumente_schreiben(world.paths, _weishaupt_dokument())
    result = world.start_runtime()
    assert isinstance(result, Runtime), getattr(result, "reason", None)
    world.connect()
    assert world.status()["status"] == "regelt"
    for _ in range(4):  # Ticks: Runtime und Pipeline laufen ohne Bedien- und Hebelrollen (ohne Serverantwort: Notbetrieb)
        world.z2m.report(SENSOR, temperature=20.0, battery=90)
        world.advance(900)
    assert isinstance(world.result, Runtime)
    refs = world.result.manifest.refs
    assert set(REQUIRED_ROLES_READONLY) <= set(refs) and not BEDIENROLLEN & set(refs)
    telemetrie = world.link.of("telemetry")
    assert telemetrie, "keine Telemetrie im Lesebetrieb"
    assert any(eintrag.get("outdoor_temp") is not None for eintrag in telemetrie), telemetrie[-1]
    assert any(eintrag.get("flow_temperature") is not None for eintrag in telemetrie), telemetrie[-1]


@pytest.mark.parametrize("rolle", ["flow_temperature", "return_temperature"])
def test_ein_beim_start_fehlender_wert_kommt_ohne_neustart_wieder(world, leser, rolle):
    """Das Manifest entsteht einmal beim Start: der Treiber nennt Vorlauf und Ruecklauf auch dann, wenn die Waermepumpe sie
    gerade nicht liefert, sonst fehlten sie bis zum naechsten Neustart des Gateways."""
    stelle = next((e.funktion, e.register) for e in registers.REGISTER if e.rolle == rolle)
    leser.werte[stelle] = 0x8000  # kein Fuehler
    dokumente_schreiben(world.paths, _weishaupt_dokument())
    world.start_runtime()
    world.connect()

    def letzte_telemetrie() -> dict:
        world.z2m.report(SENSOR, temperature=20.0, battery=90)
        world.advance(900)
        return world.link.of("telemetry")[-1]

    fehlt = letzte_telemetrie()
    assert fehlt.get(rolle) is None and fehlt["outdoor_temp"] == -2.0  # der Kreis laeuft, nur dieser Wert fehlt
    leser.werte[stelle] = ROH[rolle]
    assert letzte_telemetrie()[rolle] == ROH[rolle] / 10
    assert world.restarts == 1


@pytest.mark.parametrize("fall", ["ohne_aussentemperatur", "ohne_antwort"])
def test_ohne_aussentemperatur_oder_antwort_startet_der_kreis_weiter_nicht(world, leser, fall):
    if fall == "ohne_antwort":
        leser.stumm = True
    else:
        leser.werte[(registers.REGISTER[0].funktion, registers.REGISTER[0].register)] = 0x8000
    dokumente_schreiben(world.paths, _weishaupt_dokument())
    assert not isinstance(world.start_runtime(), Runtime)
    world.connect()
    assert world.status()["status"] == "konfigurationsfehler"


def test_der_nur_lese_treiber_verlangt_nur_die_lese_rollen(data_dir, clock):
    assert REQUIRED_ROLES_READONLY == ("room_actual", "room_target", "outdoor_temp")
    manifest = build_manifest(_treiber(data_dir, clock))
    assert set(REQUIRED_ROLES_READONLY) <= set(manifest.refs) and not BEDIENROLLEN & set(manifest.refs)


def test_ein_nur_lese_treiber_ohne_aussentemperatur_scheitert_weiter(data_dir, clock):
    ohne_aussen = _Attrappe(_treiber(data_dir, clock), False, {"flow_temperature": "treiber:flow_temperature"})
    with pytest.raises(ManifestError, match="outdoor_temp"):
        build_manifest(ohne_aussen)


def test_ein_treiber_mit_hebeln_braucht_weiter_alle_pflichtrollen(data_dir, clock):
    """Die Weiche hat der Treiber: hat er einen Hebel, gilt die volle Liste des Hebelsatzes (auch bei Weishaupt)."""
    mit_hebel = _Attrappe(_treiber(data_dir, clock), True, {"outdoor_temp": "treiber:outdoor_temp"})
    with pytest.raises(ManifestError) as fehler:
        build_manifest(mit_hebel)
    for rolle in BEDIENROLLEN:
        assert rolle in str(fehler.value)


def test_der_hebelsatz_name_allein_schaltet_die_lesepflicht_nicht(data_dir, clock):
    """Ein Treiber mit Hebel unter dem Namen weishaupt_wwp_basis (die Simulation) bekommt keine Erleichterung."""
    simulation = registry.create("simulation", {"lever_set": "weishaupt_wwp_basis"}, Paths(data_dir), clock=clock,
                                 writer=True, description=BINDINGS["weishaupt_wwp_basis"])
    assert simulation.has("room_setpoint")
    refs = build_manifest(simulation).refs
    assert set(REQUIRED_ROLES_BY_LEVER_SET["weishaupt_wwp_basis"]) <= set(refs)


def test_der_hebelsatz_name_allein_erleichtert_die_pflicht_nicht_auch_ohne_bedienrolle(data_dir, clock):
    """Die Simulation unter weishaupt_wwp_basis hat Hebel: fehlt ihr eine Bedienrolle (mode_select), scheitert das
    Manifest, obwohl der Hebelsatz-Name derselbe wie beim Nur-Lese-Treiber ist."""
    simulation = registry.create("simulation", {"lever_set": "weishaupt_wwp_basis"}, Paths(data_dir), clock=clock,
                                 writer=True, description=BINDINGS["weishaupt_wwp_basis"])
    signale = {rolle: ref for rolle, ref in simulation.signals().items() if rolle != "mode_select"}
    with pytest.raises(ManifestError, match="mode_select"):
        build_manifest(_Attrappe(simulation, True, signale))
