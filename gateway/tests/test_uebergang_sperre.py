"""Uebergang vom Nur-Lese-Betrieb zum Regeln: ein Stand mit Sperre liest nur; kommt derselbe Datenstand mit einem Release
ohne Sperre hoch und der Betreiber setzt den Kreis auf `in_betrieb`, merkt das Geraet die Ursprungswerte der Anlage neu, und
zwar bevor es zum ersten Mal schreibt (sonst stellte ein spaeterer Abbruch der Regelung Werte von vor Monaten zurueck)."""
import json

import pytest
from configs import SENSOR, bedienung, konfiguration
from world import GatewayWorld

from smartheat_core import kreisansicht
from smartheat_gateway import betriebsart
from smartheat_gateway.drivers.simulation import SimulationDriver
from smartheat_runtime.status import KREIS_ZUSTAND_REGELT, KREIS_ZUSTAND_TESTPHASE

LEVERS = {"curve": 1.4, "level": 3.0, "room_setpoint": 20.0}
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


@pytest.mark.xfail(
    strict=True,
    reason="Ursprungswerte unter der Sperre gemerkt; Paket Einschalten des Schreibens (BB-16/17) behebt, "
    "blockiert das Einschalt-Release",
)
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
