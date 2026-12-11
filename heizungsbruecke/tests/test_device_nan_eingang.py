"""Nicht endliche Zahlen (NaN, Infinity, -Infinity) in einer Nachricht des Servers: das Geraet liest streng.

Jede `down/*`-Nachricht mit einem dieser Woerter an irgendeiner Stelle wird ganz verworfen (`Device._nachricht` liest mit
`json_strikt.loads_strikt`): nichts gespeichert, nichts beantwortet (kein Ergebnis-Code), nichts an die Laufzeit, die
Warnung im Log ohne Wert. Gueltige Nachrichten davor und danach laufen unveraendert.
"""
import json
import logging

import pytest
from device_helpers import World, _anzeige, _bedienung, _konfiguration
from test_ticks import _rt_mit_offenem_tick

from smartheat_device import documents as docs
from smartheat_runtime import ticks
from smartheat_runtime.runtime import EV_MQTT_CONNECTED, EV_SETPOINTS
from smartheat_runtime.worker import RegulationWorker

NICHT_ENDLICH = [float("nan"), float("inf"), float("-inf")]
KUNDE = pytest.mark.parametrize("wert", NICHT_ENDLICH, ids=["nan", "inf", "minus_inf"])
#: Stellen im Dokument: oberste Ebene, in einer Liste, in einem Objekt, tief verschachtelt
FORMEN = pytest.mark.parametrize(
    "form", [lambda zahl: zahl, lambda zahl: [zahl], lambda zahl: {"x": zahl}, lambda zahl: {"x": [{"y": [zahl]}]}],
    ids=["direkt", "liste", "objekt", "tief"])


def _push(wert):
    return _konfiguration(version=2, push_regeln={"ruhe_von": 22, "ruhe_bis": 7, "tageslimit": wert})


def _gespeichert(tmp_path, art: str) -> str:
    """Der Text der gespeicherten Datei des Dokuments auf dem Datentraeger."""
    [datei] = tmp_path.rglob(docs.DATEIEN[art])
    return datei.read_text()


def _ergebnisse(world):
    return world.link.of("up/result")


# --- Eingang: Dokumente (down/config, down/operation, down/display) ---

@KUNDE
def test_eine_konfiguration_mit_nicht_endlichem_push_limit_wird_ganz_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _push(wert))
    assert _ergebnisse(world) == []
    assert world.device.documents.version("konfiguration") == 0
    assert list(tmp_path.rglob(docs.DATEIEN["konfiguration"])) == []  # nichts gespeichert, auch kein Wort im Dokument


@KUNDE
def test_eine_verworfene_konfiguration_laesst_version_und_inhalt_des_vorigen_dokuments_unveraendert(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _konfiguration(version=1))
    [erstes] = _ergebnisse(world)
    assert erstes["ok"] is True and world.device.documents.version("konfiguration") == 1
    vorher = _gespeichert(tmp_path, "konfiguration")
    world.empfangen("down/config", _push(wert))
    assert len(_ergebnisse(world)) == 1
    assert world.device.documents.version("konfiguration") == 1
    assert _gespeichert(tmp_path, "konfiguration") == vorher
    world.empfangen("down/config", _konfiguration(version=3))  # das Geraet liest danach weiter
    assert _ergebnisse(world)[-1]["ok"] is True and world.device.documents.version("konfiguration") == 3


@KUNDE
def test_ein_nicht_endliches_ursprungsfeld_wird_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _konfiguration(version=2, ursprungswerte={"heat_limit": wert}))
    assert _ergebnisse(world) == []
    assert world.device.documents.version("konfiguration") == 0


@FORMEN
@KUNDE
def test_eine_konfiguration_mit_nicht_endlicher_zahl_an_jeder_form_wird_verworfen(tmp_path, wert, form):
    world = World(tmp_path)
    world.verbinden()
    dokument = _konfiguration(version=2)
    dokument["unbekannt"] = form(wert)  # auch ein Feld, das kein Leser kennt
    world.empfangen("down/config", dokument)
    assert _ergebnisse(world) == [] and world.device.documents.version("konfiguration") == 0


@KUNDE
def test_eine_bedienung_mit_nicht_endlichem_soll_wird_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/operation", _bedienung(version=2, raum_soll=wert))
    assert _ergebnisse(world) == []
    assert world.device.documents.version("bedienung") == 0


@KUNDE
def test_eine_anzeige_mit_nicht_endlicher_kennzahl_wird_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    anzeige = _anzeige(version=2)
    anzeige["kreise"][0]["kennzahlen"] = {"x": wert}
    world.empfangen("down/display", anzeige)
    assert _ergebnisse(world) == []
    assert world.device.documents.version("anzeige") == 0


# --- Eingang: Sollwert-Antwort und Befehl ---

def _kreis_worker(world):
    worker, gesehen = RegulationWorker(clock=world.clock), []
    worker.register(EV_SETPOINTS, gesehen.append)
    worker.register(EV_MQTT_CONNECTED, lambda event: None)
    return worker, gesehen


@KUNDE
def test_eine_antwort_mit_nicht_endlichem_wert_erreicht_die_laufzeit_nicht(tmp_path, wert):
    world = World(tmp_path)
    worker, gesehen = _kreis_worker(world)
    world.device.laufzeit_kanal(worker, 1)
    world.verbinden()
    world.empfangen("down/setpoints", {"kreis": 1, "seq": "s1", "room_target": wert})
    worker.run_pending()
    assert gesehen == []


@KUNDE
def test_eine_antwort_mit_nicht_endlichem_hebel_erreicht_die_laufzeit_nicht(tmp_path, wert):
    """Die Strenge liegt vor dem Lesepfad der Antwort: auch ein Feld, das die Laufzeit gar nicht liest, verwirft sie."""
    world = World(tmp_path)
    worker, gesehen = _kreis_worker(world)
    world.device.laufzeit_kanal(worker, 1)
    world.verbinden()
    world.empfangen("down/setpoints", {**_antwort(), "levers": _hebel(curve=wert)})
    world.empfangen("down/setpoints", {**_antwort(), "weiteres": {"x": [wert]}})
    worker.run_pending()
    assert gesehen == []
    world.empfangen("down/setpoints", _antwort())  # Gegenprobe: dieselbe Antwort ohne nicht endliche Zahl kommt an
    worker.run_pending()
    assert len(gesehen) == 1


def _befehl(payload):
    return {"schema": 2, "command_id": "c-nan", "kind": "diagnostics", "payload": payload,
            "expires_at": "2027-01-15T09:00:00+00:00"}


@KUNDE
def test_ein_befehl_mit_nicht_endlicher_nutzlast_wird_ohne_ergebnis_verworfen(tmp_path, wert):
    """Die Antwort ist hier die Frist (`expires_at`): kein Ergebnis-Code fuer eine verworfene Nachricht."""
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/command", _befehl({"x": wert}))
    assert [r for r in _ergebnisse(world) if r.get("command_id") == "c-nan"] == []


def test_kontrolle_derselbe_befehl_ohne_nicht_endliche_zahl_wird_ausgefuehrt(tmp_path):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/command", _befehl({"x": 1}))
    assert len([r for r in _ergebnisse(world) if r.get("command_id") == "c-nan"]) == 1


# --- Log: Warnung ohne Wert (S-12) ---

@KUNDE
@pytest.mark.parametrize("topic", ["down/config", "down/operation", "down/display", "down/command", "down/setpoints"])
def test_die_warnung_nennt_das_topic_aber_weder_wort_noch_andere_werte(tmp_path, caplog, wert, topic):
    world = World(tmp_path)
    world.verbinden()
    with caplog.at_level(logging.DEBUG):
        world.empfangen(topic, {"kreis": 1, "geheim": "GEHEIM-4711", "x": [wert]})
    warnungen = [r for r in caplog.records if r.levelno == logging.WARNING and topic in r.getMessage()]
    assert len(warnungen) == 1
    for datensatz in caplog.records:
        text = datensatz.getMessage()
        assert "GEHEIM-4711" not in text
        assert all(w not in text for w in ("NaN", "Infinity"))
        assert datensatz.exc_info is None  # kein Traceback mit dem Wort der Ausnahme


# --- Eingang: Ueberlauf-Zahl (1e400 liest json.loads als inf), roher Text je down/*-Topic ---

DOWN_TOPICS = ["down/config", "down/operation", "down/display", "down/command", "down/setpoints"]


@pytest.mark.parametrize("literal", ["1e400", "-1e400"])
@pytest.mark.parametrize("topic", DOWN_TOPICS)
def test_eine_ueberlauf_zahl_verwirft_die_nachricht_ohne_den_wert_im_log(tmp_path, caplog, topic, literal):
    world = World(tmp_path)
    world.verbinden()
    roh = f'{{"kreis": 1, "geheim": "GEHEIM-4711", "x": [{{"y": {literal}}}]}}'.encode()
    with caplog.at_level(logging.DEBUG):
        world.link.ereignis("nachricht", topic, roh)
        world.device.schritt()
    warnungen = [r for r in caplog.records if r.levelno == logging.WARNING and topic in r.getMessage()]
    assert len(warnungen) == 1
    for datensatz in caplog.records:
        text = datensatz.getMessage()
        assert "GEHEIM-4711" not in text and "1e400" not in text
        assert datensatz.exc_info is None
    assert _ergebnisse(world) == []
    for art in ("konfiguration", "bedienung", "anzeige"):
        assert world.device.documents.version(art) == 0


def test_eine_konfiguration_mit_ueberlauf_zahl_wird_nicht_gespeichert_und_die_naechste_gilt(tmp_path):
    world = World(tmp_path)
    world.verbinden()
    roh = json.dumps(_push(0)).replace('"tageslimit": 0', '"tageslimit": 1e400').encode()
    assert b"1e400" in roh
    world.link.ereignis("nachricht", "down/config", roh)
    world.device.schritt()
    assert _ergebnisse(world) == []
    assert world.device.documents.version("konfiguration") == 0
    assert list(tmp_path.rglob(docs.DATEIEN["konfiguration"])) == []
    world.empfangen("down/config", _konfiguration(version=3))
    assert _ergebnisse(world)[-1]["ok"] is True and world.device.documents.version("konfiguration") == 3


# --- Sicherheit: was die Laufzeit mit `levers` aus nicht endlichen Zahlen tut ---
# Das Geraet verwirft solche Antworten schon vor der Laufzeit (siehe oben). Die Laufzeit prueft trotzdem jeden Hebel auf
# eine endliche Zahl (`ticks._valid_levers`) und begrenzt danach lokal (`clamp` der Pipeline): zweite und dritte Linie.

HEBEL = ("curve", "room_setpoint", "heat_limit", "min_flow")


def _hebel(**ersatz):
    return {"curve": 1.0, "room_setpoint": 20.0, "heat_limit": 15.0, "min_flow": 25.0, **ersatz}


def _antwort(**felder):
    return {"seq": "s1", "schema": 5, "kreis": 1, "status": "ok", "levers": _hebel(), **felder}


def test_kontrolle_eine_gueltige_antwort_wird_auf_die_anlage_geschrieben(make_store, clock):
    """Ohne diese Gegenprobe sagte `writes == []` unten nichts: der Fake-Erzeuger zaehlt Schreibvorgaenge wirklich."""
    rt, _ = _rt_mit_offenem_tick(make_store, clock)
    ticks.handle_setpoints(rt, _antwort())
    assert rt.signals.writes != []


@pytest.mark.parametrize("hebel", HEBEL)
@KUNDE
def test_heute_schreibt_die_laufzeit_bei_nicht_endlichem_hebel_nichts_an_den_erzeuger(make_store, clock, hebel, wert):
    rt, _ = _rt_mit_offenem_tick(make_store, clock)
    ticks.handle_setpoints(rt, _antwort(levers=_hebel(**{hebel: wert})))
    assert rt.signals.writes == []
    assert rt.store.state.delivery.datenfehler.detail[0] == "antwort_ungueltig"
    assert rt.store.state.restore_point == {}  # auch kein Wiederherstellungspunkt mit dem Wert


@KUNDE
def test_heute_liest_die_laufzeit_ein_nicht_endliches_room_target_der_antwort_nie(make_store, clock, wert):
    """`room_target` steht nicht im Lesepfad der Antwort: die Hebel gelten, das Feld bleibt ohne Wirkung."""
    rt, _ = _rt_mit_offenem_tick(make_store, clock)
    ticks.handle_setpoints(rt, _antwort(room_target=wert))
    writes = rt.signals.writes
    assert writes != [] and all(w == w and abs(w[1]) != float("inf") for w in writes)


@pytest.mark.parametrize("wert", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "minus_inf"])
def test_heute_haelt_auch_der_lokale_clamp_der_pipeline_nicht_endliche_hebel_auf(make_store, clock, wert):
    """Zweite Linie hinter `_valid_levers`: ruft jemand die Pipeline direkt, ist NaN ein Fehler, +-Inf wird begrenzt.
    Geschrieben wird nie NaN oder Inf."""
    rt, _ = _rt_mit_offenem_tick(make_store, clock)
    if wert != wert:
        with pytest.raises(ValueError):
            rt.override.apply_server_values(_hebel(curve=wert))
        assert rt.signals.writes == []
        return
    rt.override.apply_server_values(_hebel(curve=wert))
    assert all(abs(w[1]) != float("inf") and w[1] == w[1] for w in rt.signals.writes)
    assert all(abs(v) != float("inf") for v in rt.store.state.restore_point.values())
