"""Notbetrieb heisst: der Server schuldet eine Antwort und schweigt. Einem Kreis, dessen Treiber keinen Hebel hat (Weishaupt
Modbus), antwortet der Server nie; sein Schweigen ist dort kein Fehler. Jeder Kreis mit Hebel geht ohne Antwort weiter in
den Notbetrieb, auch unter der Schreibsperre. Das entscheidet allein der Host am Treiber, nie Dokument oder Server."""
from types import SimpleNamespace

import pytest
from configs import SENSOR, bedienung, dokumente_schreiben, konfiguration
from test_vicare_driver import BINDING, PARAMETER
from test_weishaupt_lesebetrieb import Leser, _weishaupt_dokument
from world import GatewayWorld

from smartheat_gateway import betriebsart
from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.vicare_cloud.driver import ViCareCloudDriver
from smartheat_gateway.host import GatewayHost
from smartheat_gateway.paths import Paths
from smartheat_runtime import delivery, ticks

LEVERS = {"curve": 1.4, "level": 3.0, "room_setpoint": 20.0}
FELDER_DES_SERVERS = {"nur_lesend": True, "readonly": True, "antwort_erwartet": False}


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    """Gateway-Welt fuer beide Arten: nur der Weishaupt-Treiber bekommt den Modbus-Leser ohne Netz."""
    original = registry.create

    def create(driver_id, *args, **kwargs):
        extra = {"leser": Leser()} if driver_id == "weishaupt_modbus" else {}
        return original(driver_id, *args, **extra, **kwargs)

    monkeypatch.setattr(registry, "create", create)
    welt = GatewayWorld(data_dir, monkeypatch, clock)
    yield welt
    welt.close()


@pytest.fixture(params=[True, False], ids=["gesperrt", "ohne_sperre"])
def sperre(request, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", request.param)


def _start(world, dokument, *, verbinden=True):
    dokumente_schreiben(world.paths, dokument)
    world.start_runtime()
    if verbinden:
        world.connect()


def _warten(world, minuten, temperatur=20.0):
    """Minutentakt: jede Antwortfrist (30 s) laeuft ab, der Fuehler bleibt frisch."""
    for i in range(minuten):
        if i % 15 == 0:
            world.z2m.report(SENSOR, temperature=temperatur + (i // 15 % 2) * 0.1, battery=90)
        world.advance(60)


def _zustand(world):
    d = world.result.store.state.delivery
    return world.status()["status"], d.notbetrieb, d.datenfehler


def _meldung_offen(world, schluessel):
    """Letzter gemeldeter Stand des Schluessels (up/notifications); nie gemeldet gilt als nicht offen."""
    staende = [item["offen"] for body in world.link.of("up/notifications") for item in body["items"]
               if item["key"] == schluessel]
    return bool(staende) and staende[-1]


# --- Leseanlage ------------------------------------------------------------------------------------------------------

@pytest.mark.usefixtures("sperre")
def test_eine_leseanlage_ohne_serverantwort_meldet_keinen_notbetrieb(world):
    _start(world, _weishaupt_dokument())
    _warten(world, 26 * 60)  # ein Tag und der naechste Tagestick
    assert _zustand(world) == ("regelt", False, None)
    assert len({s["seq"] for s in world.link.of("up/snapshot")}) >= 2, "der Snapshot je Tick geht weiter hinaus"
    assert all(t["failsafe_active"] is False for t in world.link.of("telemetry"))
    assert not _meldung_offen(world, "notbetrieb")


def test_eine_leseanlage_sendet_je_tick_einen_snapshot_und_keine_wiederholung(world):
    _start(world, _weishaupt_dokument())
    _warten(world, 6 * 60)
    seqs = [s["seq"] for s in world.link.of("up/snapshot")]
    assert seqs and len(seqs) == len(set(seqs))
    assert world.result.store.state.delivery.pending is None


def test_eine_leseanlage_im_alten_notbetrieb_wird_nach_dem_update_entwarnt(world):
    """Mit 1.2.0 steht der Notbetrieb samt offenem Tick auf dem Datentraeger; der Start mit 1.2.1 beendet ihn von selbst."""
    _start(world, _weishaupt_dokument())
    alt = delivery.DeliveryState(pending=delivery.PendingTick(seq="alt", trigger="daily"), notbetrieb=True)
    world.result.store.set_delivery(alt)
    world.start_runtime()
    world.connect()
    _warten(world, 5)
    assert _zustand(world) == ("regelt", False, None)
    assert not _meldung_offen(world, "notbetrieb")


def test_eine_leseanlage_ohne_verbindung_holt_den_snapshot_nach_und_bleibt_ohne_notbetrieb(world):
    _start(world, _weishaupt_dokument(), verbinden=False)
    _warten(world, 60)
    assert not world.link.of("up/snapshot") and not world.result.store.state.delivery.notbetrieb
    world.connect()
    _warten(world, 5)
    assert len(world.link.of("up/snapshot")) == 1
    assert _zustand(world) == ("regelt", False, None)


def _senden_stoeren(world, monkeypatch, art):
    """`ausnahme`: der Versuch wirft; `verschluckt`: der Link nimmt den Snapshot nicht an und meldet nur None."""
    if art == "ausnahme":
        def kaputt(*args, **kwargs):
            raise RuntimeError("publish")
        monkeypatch.setattr(ticks, "publish_snapshot", kaputt)
        return
    echt = world.link.publish
    monkeypatch.setattr(world.link, "publish",
                        lambda name, payload: None if name == "up/snapshot" else echt(name, payload))


@pytest.mark.parametrize("art", ["ausnahme", "verschluckt"])
def test_ein_gescheitertes_senden_an_einer_leseanlage_bleibt_offen_und_geht_beim_verbinden_hinaus(world, monkeypatch, art):
    """Kein Notbetrieb und keine Entwarnung, solange nichts hinausging; das naechste Verbinden sendet denselben Tick."""
    _start(world, _weishaupt_dokument(), verbinden=False)
    with monkeypatch.context() as stoerung:
        _senden_stoeren(world, stoerung, art)
        world.connect()
        _warten(world, 10)
        offen = world.result.store.state.delivery.pending
        assert offen is not None and not world.link.of("up/snapshot")
        assert _zustand(world) == ("regelt", False, None)
    world.connect()
    _warten(world, 1)
    assert [s["seq"] for s in world.link.of("up/snapshot")] == [offen.seq]
    assert world.result.store.state.delivery.pending is None


@pytest.mark.parametrize("art", ["ausnahme", "verschluckt"])
def test_ein_gescheitertes_senden_an_einer_regelnden_anlage_endet_im_notbetrieb_mit_notfall_boost(world, monkeypatch, art):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    _start(world, konfiguration(), verbinden=False)
    _senden_stoeren(world, monkeypatch, art)
    world.connect()
    _warten(world, 20, temperatur=15.0)
    assert not world.link.of("up/snapshot")
    assert _zustand(world)[:2] == ("notbetrieb", True)
    assert world.result.store.state.emergency_boost_active


@pytest.mark.usefixtures("sperre")
def test_der_echte_vicare_treiber_erwartet_immer_eine_antwort(tmp_path, clock):
    """Auch ungemeldet und ohne Daten, gehuellt wie ungehuellt."""
    treiber = ViCareCloudDriver(PARAMETER, Paths(tmp_path), clock=clock, description=BINDING)
    host = GatewayHost.__new__(GatewayHost)  # die Methode nutzt nur den Treiber
    assert host.antwort_erwartet(betriebsart.huelle(treiber)) is True


class _Treiber:
    def __init__(self, antworten):
        self.description = SimpleNamespace(lever_set=SimpleNamespace(levers=tuple(antworten)))
        self._antworten = antworten

    def has(self, lever):
        if isinstance(self._antworten[lever], Exception):
            raise self._antworten[lever]
        return self._antworten[lever]


@pytest.mark.parametrize("antworten, erwartet", [
    ({"curve": False, "level": False}, False),
    ({"curve": False, "level": True}, True),
    ({"curve": True, "level": True}, True),
    ({"curve": False, "level": None}, True),
    ({"curve": False, "level": RuntimeError("Bus")}, True),
    ({}, True),
], ids=["kein_hebel", "ein_hebel", "alle_hebel", "unklar", "fehler", "leerer_hebelsatz"])
def test_nur_ein_treiber_nachweislich_ohne_hebel_erwartet_keine_antwort(antworten, erwartet):
    host = GatewayHost.__new__(GatewayHost)  # die Methode nutzt nur den Treiber
    assert host.antwort_erwartet(_Treiber(antworten)) is erwartet


# --- Regelnde und gesperrte Anlagen: unveraendert (gruen vor und nach dem Bau) -----------------------------------------

@pytest.mark.usefixtures("sperre")
def test_eine_anlage_mit_hebeln_geht_ohne_antwort_weiter_in_den_notbetrieb(world):
    _start(world, konfiguration())
    _warten(world, 3)
    assert _zustand(world)[:2] == ("notbetrieb", True)
    assert _meldung_offen(world, "notbetrieb")
    _warten(world, 20)  # die naechste Telemetrie meldet ihn dem Server
    assert world.link.of("telemetry")[-1]["failsafe_active"] is True


@pytest.mark.usefixtures("sperre")
def test_eine_anlage_mit_hebeln_verlaesst_den_notbetrieb_mit_der_antwort(world):
    """client3: Schreibsperre, aber der Server antwortet."""
    _start(world, konfiguration())
    world.bedienung_senden(bedienung(21.0), 1)
    _warten(world, 3)
    assert _zustand(world)[1]
    world.answer(LEVERS)
    world.advance(1)
    assert _zustand(world)[:2] == ("regelt", False)


@pytest.mark.parametrize("ort", ["wurzel", "kreis"])
def test_kein_feld_im_dokument_schaltet_den_notbetrieb_einer_anlage_mit_hebeln_ab(world, ort):
    dokument = konfiguration()
    (dokument if ort == "wurzel" else dokument["kreise"][0]).update(FELDER_DES_SERVERS)
    _start(world, dokument)
    _warten(world, 3)
    assert _zustand(world)[:2] == ("notbetrieb", True)


@pytest.mark.parametrize("status", ["skipped", "rejected"])
def test_keine_serverantwort_schaltet_den_notbetrieb_einer_anlage_mit_hebeln_ab(world, status):
    _start(world, konfiguration())
    world.answer({}, status=status, code="nur_lesend")
    _warten(world, 26 * 60)  # danach schweigt der Server, der naechste Tagestick bleibt unbeantwortet
    assert _zustand(world)[:2] == ("notbetrieb", True)
