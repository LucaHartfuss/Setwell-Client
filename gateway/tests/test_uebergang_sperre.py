"""Uebergang vom Nur-Lese-Betrieb zum Regeln: ein Stand mit Sperre liest nur; kommt derselbe Datenstand mit einem Release
ohne Sperre hoch und der Betreiber setzt den Kreis auf `in_betrieb`, merkt das Geraet die Ursprungswerte der Anlage neu, und
zwar bevor es zum ersten Mal schreibt (sonst stellte ein spaeterer Abbruch der Regelung Werte von vor Monaten zurueck)."""
import json

import pytest
from configs import SENSOR, bedienung, konfiguration
from world import GatewayWorld

from smartheat_core import kreisansicht
from smartheat_core.pipeline import DeviceWriteError
from smartheat_gateway import betriebsart
from smartheat_gateway.drivers.simulation import SimulationDriver
from smartheat_runtime.status import KREIS_ZUSTAND_REGELT, KREIS_ZUSTAND_TESTPHASE

# im Wertebereich, weder lokale Grenze noch Boost-Wert: sonst waere ein begrenzter oder Boost-Wert nicht zu unterscheiden
LEVERS = {"curve": 1.2, "level": 1.0, "room_setpoint": 20.0}
ORIGINALE = ("curve", "level", "room_setpoint")


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    yield world
    world.close()


def _dokument(zustand: str) -> dict:
    dokument = konfiguration()
    dokument["kreise"][0]["zustand"] = zustand
    return dokument


def _viertelstunden(world: GatewayWorld, anzahl: int) -> None:
    for _ in range(anzahl):
        world.z2m.report(SENSOR, temperature=20.0, battery=90)
        world.advance(900)


def _anlage_lesen(world: GatewayWorld) -> dict:
    return json.loads((world.paths.sim_dir / "plant.json").read_text())["hebel"]


def _anlage_von_hand_aendern(world: GatewayWorld, **hebel: float) -> None:
    datei = world.paths.sim_dir / "plant.json"
    anlage = json.loads(datei.read_text())
    anlage["hebel"].update(hebel)
    datei.write_text(json.dumps(anlage))


def _stand_mit_sperre(world: GatewayWorld, monkeypatch) -> None:
    """Ein Tag unter der Sperre: der Kreis steht in der Testphase, die Anlage wird nur gelesen."""
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    world.start_runtime()
    world.konfiguration_senden(_dokument(kreisansicht.IN_BETRIEB), 1)
    world.connect()
    world.bedienung_senden(bedienung(21.0), 1)
    _viertelstunden(world, 8)
    assert world.status()["zustand"] == KREIS_ZUSTAND_TESTPHASE


def test_the_originals_are_taken_anew_before_the_first_write_after_the_lock_ends(world, monkeypatch):
    _stand_mit_sperre(world, monkeypatch)
    # Der Eigentuemer hat die Anlage in der Zwischenzeit von Hand veraendert (ViCare-App).
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)
    heute = {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE}

    # Derselbe Datenstand, neues Release ohne Sperre, Betreiber setzt den Kreis nach in_betrieb.
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    gemerkt_beim_ersten_schreiben: list[dict] = []
    original_write = SimulationDriver.write

    def spion(self, *args, **kwargs):
        if not gemerkt_beim_ersten_schreiben:
            gemerkt_beim_ersten_schreiben.append(dict(world.result.store.state.originals))
        return original_write(self, *args, **kwargs)

    monkeypatch.setattr(SimulationDriver, "write", spion)
    world.start_runtime()  # das gespeicherte Dokument steht schon auf in_betrieb, die Klemme war nur die Sperre
    world.connect()
    world.bedienung_senden(bedienung(21.0), 2)
    _viertelstunden(world, 2)
    world.answer(LEVERS)
    _viertelstunden(world, 8)

    assert world.status()["zustand"] == KREIS_ZUSTAND_REGELT
    assert gemerkt_beim_ersten_schreiben, "die Regelung schreibt nach dem Ende der Sperre"
    assert {lever: gemerkt_beim_ersten_schreiben[0].get(lever) for lever in ORIGINALE} == heute


def test_nothing_is_written_while_the_lock_stands_and_the_originals_follow_the_plant(world, monkeypatch):
    """Gegenprobe: unter der Sperre schreibt nichts, die Anlage behaelt ihre Handwerte."""
    _stand_mit_sperre(world, monkeypatch)
    _anlage_von_hand_aendern(world, curve=0.8)
    vorher = _anlage_lesen(world)
    _viertelstunden(world, 8)
    assert _anlage_lesen(world) == vorher


def _ohne_sperre_starten(world: GatewayWorld, monkeypatch, version: int = 2) -> None:
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    world.start_runtime()
    world.connect()
    world.bedienung_senden(bedienung(21.0), version)


def _anlage_unlesbar(monkeypatch, *, hebel: str | None = None, aux: bool = False) -> None:
    """Ein Hebel (die uebrigen bleiben lesbar, der Kern bekommt Daten) und/oder die Hilfswerte sind nicht lesbar."""
    original_read, original_aux = SimulationDriver.read, SimulationDriver.read_aux

    def lesen(self, lever):
        if lever == hebel:
            raise OSError("Anlage nicht erreichbar")
        return original_read(self, lever)

    def lesen_aux(self):
        if aux:
            raise OSError("Anlage nicht erreichbar")
        return original_aux(self)

    monkeypatch.setattr(SimulationDriver, "read", lesen)
    monkeypatch.setattr(SimulationDriver, "read_aux", lesen_aux)


def _runde(world: GatewayWorld) -> None:
    _viertelstunden(world, 2)
    world.answer(LEVERS)
    _viertelstunden(world, 8)


def _schreibversuch_scheitert(world: GatewayWorld) -> None:
    """Der Server schickt Werte (eine Antwort setzt einen lesbaren Snapshot voraus): sie kommen nicht an die Anlage."""
    _viertelstunden(world, 2)
    with pytest.raises(DeviceWriteError):
        world.result.override.apply_server_values(LEVERS)


def _zustand(world: GatewayWorld) -> dict:
    return world.result.store.state


def test_without_the_marker_the_originals_stay(world, monkeypatch):
    """Nie unter der Sperre gelaufen (Handaenderung, Neustart ohne Sperre): die gemerkten Ursprungswerte gelten."""
    _stand_mit_sperre(world, monkeypatch)
    gemerkt = dict(_zustand(world).originals)
    assert gemerkt
    world.paths.ursprung_marker(1).unlink()
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)

    _ohne_sperre_starten(world, monkeypatch)
    _viertelstunden(world, 2)
    world.answer(LEVERS)
    _viertelstunden(world, 4)

    assert dict(_zustand(world).originals) == gemerkt


def test_an_unreadable_lever_after_the_lock_ends_stays_blocked_until_its_original_is_taken(world, monkeypatch):
    """Die Sperre gilt je Hebel: der nicht lesbare Hebel bleibt unberuehrt, die uebrigen schreiben; der Marker steht auch
    nach einem Neustart, bis der Ursprungswert des Hebels gemerkt ist."""
    _stand_mit_sperre(world, monkeypatch)
    marker = world.paths.ursprung_marker(1)
    assert marker.exists(), "unter der Sperre wird der Uebergang vorgemerkt"
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)
    heute = {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE}

    with monkeypatch.context() as lesefehler:
        _anlage_unlesbar(lesefehler, hebel="level")  # ein Hebel nicht lesbar
        _ohne_sperre_starten(world, monkeypatch)
        _schreibversuch_scheitert(world)
        anlage = _anlage_lesen(world)
        assert (anlage["curve"], anlage["level"]) == (heute["curve"], heute["level"]), "die Schreibgruppe bleibt gesperrt"
        assert anlage["room_setpoint"] == LEVERS["room_setpoint"], "der uebrige Hebel schreibt den Serverwert"
        assert marker.exists()
        assert _zustand(world).hat_geschrieben
        assert _zustand(world).originals.get("level") is None

        world.start_runtime()  # Neustart bei weiter unlesbarer Anlage: Marker und Sperre bleiben
        world.connect()
        _schreibversuch_scheitert(world)
        assert _anlage_lesen(world)["level"] == heute["level"]
        assert marker.exists()
        assert {lever: _zustand(world).originals.get(lever) for lever in ("curve", "room_setpoint")} == {
            lever: heute[lever] for lever in ("curve", "room_setpoint")}, "gemerkte Ursprungswerte nicht verworfen"

    # Die Anlage ist wieder lesbar: der Ursprung des Hebels wird gemerkt, erst dann faellt der Marker.
    _runde(world)
    zustand = _zustand(world)
    assert zustand.originals.get("level") == heute["level"]
    assert not marker.exists()
    assert _anlage_lesen(world)["level"] == LEVERS["level"], "der entsperrte Hebel schreibt den Serverwert"


def test_unreadable_aux_values_block_only_the_prepared_lever_until_they_are_taken(world, monkeypatch):
    _stand_mit_sperre(world, monkeypatch)
    marker = world.paths.ursprung_marker(1)
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)
    heute = {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE}

    with monkeypatch.context() as lesefehler:
        _anlage_unlesbar(lesefehler, aux=True)  # die Hebel lesbar, die Hilfswerte nicht
        _ohne_sperre_starten(world, monkeypatch)
        _schreibversuch_scheitert(world)
        assert _anlage_lesen(world)["room_setpoint"] == heute["room_setpoint"], "der prepared_lever bleibt gesperrt"
        assert marker.exists(), "der Marker faellt erst, wenn auch die Hilfswerte gemerkt sind"
        assert not _zustand(world).aux_originals

    _runde(world)
    zustand = _zustand(world)
    assert zustand.aux_originals
    assert not marker.exists()
    assert {lever: zustand.originals.get(lever) for lever in ORIGINALE} == heute
    assert _anlage_lesen(world)["room_setpoint"] == LEVERS["room_setpoint"]


def test_after_the_transition_the_restore_goes_to_the_hand_values_not_the_old_ones(world, monkeypatch):
    _stand_mit_sperre(world, monkeypatch)
    alt = dict(_zustand(world).originals)
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)
    heute = {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE}
    assert all(alt.get(lever) != heute[lever] for lever in ORIGINALE), "kein Hebel zufaellig gleich"

    _ohne_sperre_starten(world, monkeypatch)
    _viertelstunden(world, 2)
    world.answer(LEVERS)
    _viertelstunden(world, 8)
    assert {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE} == LEVERS, "die Anlage steht auf den Serverwerten"

    assert world.result.override.restore_and_clear(True)
    assert {lever: _anlage_lesen(world)[lever] for lever in ORIGINALE} == heute


def test_a_plant_that_was_written_keeps_its_originals_even_with_the_marker(world, monkeypatch):
    """Nach echtem Schreiben waeren die Live-Werte gelernte: kein Verwerfen, der Marker faellt."""
    _stand_mit_sperre(world, monkeypatch)
    gemerkt = dict(_zustand(world).originals)
    world.result.store.update(hat_geschrieben=True)
    _anlage_von_hand_aendern(world, curve=0.8, level=-2.0, room_setpoint=19.0)

    _ohne_sperre_starten(world, monkeypatch)
    _viertelstunden(world, 2)
    world.answer(LEVERS)
    _viertelstunden(world, 4)

    assert dict(_zustand(world).originals) == gemerkt
    assert not world.paths.ursprung_marker(1).exists()
