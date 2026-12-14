"""Belegtest Nur-Lese-Betrieb: Das Gateway beantwortet zigbee_devices und zigbee_permit_join auch bei Schreibsperre, in
den Zustaenden des Kreises, die dabei vorkommen (Feld fehlt = Testphase ohne Setwell, ausser Betrieb = nur Raeume). Die
Geraeteliste traegt ein W100 als Thermostat und einen Fuehler in der Form, die der Server liest (genau die Felder von
wire.ZIGBEE_DEVICE_FIELDS, art aus ZIGBEE_ARTEN, ieee in der Form von Zigbee2MQTT, Temperaturfeld in werte)."""
import re

import pytest
from configs import SENSOR, konfiguration
from world import GatewayWorld

from smartheat_core import kreisansicht
from smartheat_device import wire
from smartheat_gateway import betriebsart

W100 = "0x54ef44100140eb34"
IEEE_RE = re.compile(r"0x[0-9a-f]{16}")  # wie der Server (einrichtung/assistent.py)
SENSOR_FELDER = ("temperature", "local_temperature")  # wie der Server


@pytest.fixture
def gesperrt(monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    yield world
    world.close()


def _einrichten(world: GatewayWorld, zustand: str | None) -> None:
    dokument = konfiguration()
    if zustand is not None:
        dokument["kreise"][0]["zustand"] = zustand
    world.z2m.add_w100(W100)
    world.start_runtime()
    world.konfiguration_senden(dokument, 1)
    world.connect()
    world.z2m.report(SENSOR, temperature=20.5, battery=80)
    world.z2m.report(W100, temperature=21.0, local_temperature=21.0, occupied_heating_setpoint=20.0,
                     thermostat_mode="ON", system_mode="heat", battery=90)


def _befehl(world: GatewayWorld, command_id: str, kind: str, payload: dict) -> dict:
    world.server("down/command", {"schema": 2, "command_id": command_id, "kind": kind, "payload": payload,
                                  "expires_at": "2026-01-17T08:00:00+01:00"})
    [ergebnis] = [body for link in world.links for body in link.of("up/result") if body.get("command_id") == command_id]
    return ergebnis


def _set_nachrichten(world: GatewayWorld) -> list:
    return [(topic, body) for topic, body in world.bus.decoded() if topic.endswith("/set")]


@pytest.mark.parametrize("zustand", [None, kreisansicht.TESTPHASE_OHNE, kreisansicht.AUSSER_BETRIEB],
                         ids=["nur_lesen_feld_fehlt", "nur_lesen_testphase", "nur_raeume_ausser_betrieb"])
def test_zigbee_devices_and_permit_join_are_answered_when_locked(world, gesperrt, zustand):
    _einrichten(world, zustand)
    vorher = _set_nachrichten(world)

    # permit_join: Erfolg und genau eine Bus-Anfrage an Zigbee2MQTT (Koppeln bleibt bei Sperre erlaubt)
    antwort = _befehl(world, "c-join", "zigbee_permit_join", {"seconds": 120})
    assert antwort["ok"] is True
    assert world.z2m.permit_join_requests == [120]

    # zigbee_devices: Erfolg, ein Ergebnis mit genau den Feldern des Vertrags
    antwort = _befehl(world, "c-geraete", "zigbee_devices", {})
    assert antwort["ok"] is True
    assert set(antwort["result"]) == {"devices"}
    liste = {d["ieee"]: d for d in antwort["result"]["devices"]}
    assert {SENSOR, W100} <= set(liste)
    for eintrag in liste.values():  # was der Server pro Eintrag verlangt, sonst faellt er weg
        assert set(eintrag) == set(wire.ZIGBEE_DEVICE_FIELDS)
        assert IEEE_RE.fullmatch(eintrag["ieee"]) and eintrag["art"] in wire.ZIGBEE_ARTEN
        assert isinstance(eintrag["werte"], dict) and isinstance(eintrag["faehigkeiten"], list)

    # Fuehler: art fuehler, Temperaturfeld in werte (Kandidat als Raumfuehler), Batterie
    fuehler = liste[SENSOR]
    assert fuehler["art"] == "fuehler" and fuehler["werte"]["temperature"] == 20.5 and fuehler["batterie"] == 80
    # W100: art thermostat (Kandidat als Thermostat) und zugleich mit Temperaturfeld (Kandidat "Fuehler des Thermostats")
    w100 = liste[W100]
    assert w100["art"] == "thermostat" and w100["model"] == "TH-S04D" and w100["vendor"] == "Aqara"
    assert any(feld in w100["werte"] or feld in w100["faehigkeiten"] for feld in SENSOR_FELDER)
    assert w100["werte"]["occupied_heating_setpoint"] == 20.0 and w100["batterie"] == 90
    assert w100["last_seen"] is not None

    # Lesen und Koppeln schreiben nichts an die Geraete
    assert _set_nachrichten(world) == vorher


def test_the_lock_is_in_force_in_this_test(gesperrt):
    assert betriebsart.schreiben_gesperrt() is True
