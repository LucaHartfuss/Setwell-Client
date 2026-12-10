"""Ferndiagnose im Geraet: `rechner` und `diagnose` im up/status, `startbericht` im ersten up/hello eines Starts. Die Felder
sind optional und nachrangig: ein Rueckruf, der wirft, oder ein Wert ausserhalb des Vertrags laesst nur das Feld weg."""
import json
from datetime import UTC, datetime

import pytest
from device_helpers import World, _bedienung

from smartheat_device import device, nachrichten, wire

RECHNER = {"neustarts": 3}
DIAGNOSE = {"wlan_versuche": 4, "wlan_fehlschlaege": 1, "stick": "ok", "netzweg": "kabel", "led": "regelt"}
STARTBERICHT = {"phasen": [], "start_grund": "geordnet"}


def _status_nach_takt(world):
    world.clock.now += device.STATUS_MIN_SECONDS
    world.device.schritt()
    return world.link.of("up/status")


def test_status_und_hello_tragen_die_felder_der_ferndiagnose(tmp_path):
    world = World(tmp_path)
    world.host.rechner_wert, world.host.diagnose_wert = RECHNER, DIAGNOSE
    world.host.startbericht_wert = STARTBERICHT
    world.verbinden()
    status = world.link.of("up/status")[-1]
    assert status["rechner"] == RECHNER and status["diagnose"] == DIAGNOSE
    assert world.link.of("up/hello")[-1]["startbericht"] == STARTBERICHT
    assert set(status) <= set(wire.STATUS_FIELDS) | set(wire.STATUS_OPTIONAL)


def test_ohne_angabe_des_hosts_fehlen_die_felder(tmp_path):
    world = World(tmp_path)
    world.verbinden()
    status, hello = world.link.of("up/status")[-1], world.link.of("up/hello")[-1]
    assert not {"rechner", "diagnose"} & set(status) and "startbericht" not in hello


def test_der_startbericht_geht_nur_im_ersten_hello_eines_starts(tmp_path):
    world = World(tmp_path)
    world.host.startbericht_wert = STARTBERICHT
    world.verbinden()
    world.link.trennen()
    world.device.schritt()
    world.link.verbinden()
    world.device.schritt()
    hellos = world.link.of("up/hello")
    assert len(hellos) == 2 and "startbericht" in hellos[0] and "startbericht" not in hellos[1]


def test_aenderung_nur_an_rechner_oder_diagnose_loest_keinen_neuen_status_aus(tmp_path):
    world = World(tmp_path)
    world.host.rechner_wert, world.host.diagnose_wert = RECHNER, DIAGNOSE
    world.verbinden()
    world.host.rechner_wert = {"neustarts": 4}
    world.host.diagnose_wert = {**DIAGNOSE, "wlan_versuche": 5}
    assert len(_status_nach_takt(world)) == 1  # nichts Neues im Status der Regelung
    world.host.status = {"status": "frost"}
    letzter = _status_nach_takt(world)[-1]
    assert len(world.link.of("up/status")) == 2
    assert letzter["rechner"] == {"neustarts": 4} and letzter["diagnose"]["wlan_versuche"] == 5


@pytest.mark.parametrize("feld", ["rechner", "diagnose", "startbericht"])
def test_ein_werfender_rueckruf_laesst_nur_das_feld_weg(tmp_path, feld):
    world = World(tmp_path)
    for name, wert in (("rechner", RECHNER), ("diagnose", DIAGNOSE), ("startbericht", STARTBERICHT)):
        setattr(world.host, f"{name}_wert", RuntimeError("geheim") if name == feld else wert)
    world.verbinden()
    status, hello = world.link.of("up/status")[-1], world.link.of("up/hello")[-1]
    assert feld not in status and feld not in hello
    assert {"rechner", "diagnose"} - {feld} <= set(status)
    assert "startbericht" in hello or feld == "startbericht"


@pytest.mark.parametrize("feld, wert", [
    ("rechner", {}), ("rechner", {"neustarts": -1}), ("rechner", {"neustarts": True}),
    ("rechner", {"neustarts": 1, "fremd": 1}), ("rechner", {"temperatur_c": 200}), ("rechner", "text"),
    ("diagnose", {}), ("diagnose", {"led": "gibt_es_nicht"}), ("diagnose", {"stick": "ok", "x": 1}),
    ("diagnose", {"wlan_versuche": 100_001}), ("diagnose", {"wlan_versuche": 1.5}),
    ("startbericht", {}), ("startbericht", {"phasen": [], "start_grund": "gibt_es_nicht"}),
    ("startbericht", {"phasen": [{"phase": "docker", "dauer_s": -1}]}), ("startbericht", [])])
def test_ein_wert_ausserhalb_des_vertrags_wird_nicht_gesendet_die_nachricht_gilt(tmp_path, feld, wert, caplog):
    world = World(tmp_path)
    setattr(world.host, f"{feld}_wert", wert)
    world.verbinden()
    assert world.link.of("up/hello") and world.link.of("up/status")
    assert feld not in world.link.of("up/status")[-1] and feld not in world.link.of("up/hello")[-1]
    assert "geheim" not in caplog.text


def test_das_geraet_laeuft_mit_kaputter_diagnose_weiter(tmp_path):
    world = World(tmp_path)
    world.host.rechner_wert = RuntimeError("x")
    world.host.diagnose_wert = {"led": "unsinn"}
    world.host.startbericht_wert = ValueError("y")
    world.verbinden()
    for _ in range(3):
        world.host.status = {"status": f"s{_}"}
        _status_nach_takt(world)
    statuses = world.link.of("up/status")
    assert len(statuses) == 4 and all("rechner" not in s and "diagnose" not in s for s in statuses)
    assert statuses[-1]["runtime_status"] == {"status": "s2"}
    world.host.rechner_wert = RECHNER  # der Host erholt sich: das Feld kommt mit der naechsten Meldung
    world.host.status = {"status": "s3"}
    assert _status_nach_takt(world)[-1]["rechner"] == RECHNER


def test_scheitert_der_status_dauerhaft_laufen_takt_und_wunsch_weiter(tmp_path):
    """Q4: die Ferndiagnose haengt am Status; scheitert dessen Senden (auch mit kaputten Feldern), bleibt der Takt
    unberuehrt und ein Bedienwunsch geht trotzdem hinaus."""
    world = World(tmp_path)
    world.host.rechner_wert, world.host.diagnose_wert = RuntimeError("x"), DIAGNOSE
    world.verbinden()
    kreis = {"kreis": 1, "modus": "manuell", "raum_soll": 21.0, "wochenplan": None, "abwesend": None, "leerstand": None,
             "uebersteuerung": None, "abwesend_temp_standard": None}
    world.empfangen("down/operation", _bedienung(version=3, kreise=[kreis]))
    echt = world.link.publish
    world.link.publish = lambda name, payload: None if name == "up/status" else echt(name, payload)
    for zaehler in range(5):
        world.host.status = {"status": f"s{zaehler}"}
        world.clock.now += device.STATUS_MIN_SECONDS
        world.device.schritt()
    assert len(world.link.of("up/status")) == 1  # nur der erste, vor dem Ausfall
    assert world.device.abwesend_setzen(1, datetime(2027, 1, 20, 18, 0, tzinfo=UTC), 16.0, "nutzer") is None
    world.device.schritt()
    assert len(world.link.of("up/wish")) == 1


def test_bausteine_pruefen_die_felder_gegen_den_vertrag():
    assert nachrichten.rechner({"neustarts": wire.RECHNER_NEUSTARTS_MAX}) == {"neustarts": wire.RECHNER_NEUSTARTS_MAX}
    voll = {"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX, "temperatur_c": wire.RECHNER_TEMPERATUR_C[0],
            "unterspannung": True, "neustarts": 0, "leiter_stufe": wire.LEITER_STUFEN[1]}
    assert nachrichten.rechner(voll) == voll and tuple(voll) == wire.RECHNER_FIELDS
    for schlecht in ({"leiter_stufe": 5}, {"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX + 1}, {"unterspannung": 1}):
        with pytest.raises(nachrichten.Vertragsfehler):
            nachrichten.rechner(schlecht)
    for feld, codes in wire.DIAGNOSE_CODES.items():
        for code in codes:
            assert nachrichten.diagnose({feld: code}) == {feld: code}
    for feld, grenze in wire.DIAGNOSE_ZAEHLER_MAX.items():
        assert nachrichten.diagnose({feld: grenze}) == {feld: grenze}
        with pytest.raises(nachrichten.Vertragsfehler):
            nachrichten.diagnose({feld: grenze + 1})
    voll_bericht = {"phasen": [{"phase": p, "dauer_s": wire.PHASE_DAUER_S[1]} for p in wire.STARTPHASEN],
                    "heilung": {"stufe": wire.HEILUNG_STUFEN[1], "at": 1_800_000_000}, "start_grund": "update"}
    assert nachrichten.startbericht(voll_bericht) == voll_bericht
    for schlecht in ({"phasen": [{"phase": "docker", "dauer_s": 1}] * 2}, {"phasen": ["x"]},
                     {"phasen": [], "heilung": {"stufe": 9, "at": 1_800_000_000}}, {"start_grund": "strom"}):
        with pytest.raises(nachrichten.Vertragsfehler):
            nachrichten.startbericht(schlecht)


def test_die_groesse_bleibt_bei_hoechstwerten_unter_der_nachrichtengrenze():
    status = nachrichten.status(
        zustand=wire.ZUSTAENDE[0], runtime_status={}, kreise=[{"kreis": 1, "raum": None}], ts="2027-01-15T07:00:00+00:00",
        rechner_werte={"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX, "temperatur_c": 125, "unterspannung": True,
                       "neustarts": wire.RECHNER_NEUSTARTS_MAX, "leiter_stufe": 4},
        diagnose_werte={**wire.DIAGNOSE_ZAEHLER_MAX, **{feld: max(codes, key=len) for feld, codes in wire.DIAGNOSE_CODES.items()}})
    assert len(json.dumps(status)) <= wire.MAX_MESSAGE_BYTES
