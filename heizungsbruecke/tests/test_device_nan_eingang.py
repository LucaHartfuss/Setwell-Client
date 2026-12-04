"""Nicht endliche Zahlen (NaN, Infinity, -Infinity) in einer Nachricht des Servers: was das Geraet heute tut.

Der Lesepfad (`Device._nachricht`) nimmt JSON mit diesen Woertern an; es gibt keine Strenge am Eingang. Die Tests halten
den heutigen Stand fest; was die Strenge kuenftig verlangt (die ganze Nachricht verwerfen, nichts speichern, nichts
beantworten), steht als strikter Erwartungsfehler daneben.
"""
import json

import pytest
from device_helpers import World, _anzeige, _bedienung, _konfiguration
from test_ticks import _rt_mit_offenem_tick

from smartheat_device import documents as docs
from smartheat_runtime import ticks
from smartheat_runtime.runtime import EV_MQTT_CONNECTED, EV_SETPOINTS
from smartheat_runtime.worker import RegulationWorker

NICHT_ENDLICH = [float("nan"), float("inf"), float("-inf")]
KUNDE = pytest.mark.parametrize("wert", NICHT_ENDLICH, ids=["nan", "inf", "minus_inf"])
KUENFTIG = pytest.mark.xfail(strict=True, reason="NaN-Plan A2")


def _push(wert):
    return _konfiguration(version=2, push_regeln={"ruhe_von": 22, "ruhe_bis": 7, "tageslimit": wert})


def _gespeichert(tmp_path, art: str):
    """Das Dokument, wie es nach einem Neustart aus dem Datentraeger kommt (None: nichts gespeichert)."""
    return docs.DocumentStore(tmp_path, host="gateway", software_version="0.6.0").inhalt(art)


# --- Eingang: ein Feld, das der Leser heute nie ablehnt (push_regeln) ---

@KUNDE
def test_heute_wird_eine_konfiguration_mit_nicht_endlichem_push_limit_angenommen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _push(wert))
    [ergebnis] = world.link.of("up/result")
    assert ergebnis["ok"] is True and ergebnis["version"] == 2
    assert world.device.documents.version("konfiguration") == 2


@KUNDE
def test_heute_steht_das_nicht_endliche_wort_im_gespeicherten_dokument(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _push(wert))
    [datei] = tmp_path.rglob(docs.DATEIEN["konfiguration"])
    wort = {"nan": "NaN", "inf": "Infinity", "-inf": "-Infinity"}[repr(wert)]
    text = datei.read_text()
    assert f'"tageslimit": {wort}' in text or f'"tageslimit":{wort}' in text


@KUENFTIG
@KUNDE
def test_kuenftig_wird_eine_konfiguration_mit_nicht_endlichem_wert_ganz_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _push(wert))
    assert world.link.of("up/result") == []
    assert world.device.documents.version("konfiguration") == 0


# --- Eingang: ein Feld, das der Leser pruefen kann (ursprungswerte) ---

@KUNDE
def test_heute_lehnt_die_pruefung_ein_nicht_endliches_ursprungsfeld_mit_ergebnis_ab(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _konfiguration(version=2, ursprungswerte={"heat_limit": wert}))
    [ergebnis] = world.link.of("up/result")
    assert ergebnis["ok"] is False and ergebnis["version"] == 2
    assert world.device.documents.version("konfiguration") == 0
    assert all(w not in json.dumps(ergebnis) for w in ("NaN", "Infinity"))


@KUENFTIG
@KUNDE
def test_kuenftig_wird_auch_ein_pruefbares_feld_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/config", _konfiguration(version=2, ursprungswerte={"heat_limit": wert}))
    assert world.link.of("up/result") == []


# --- Eingang: Bedienung und Anzeige ---

@KUNDE
def test_heute_lehnt_die_pruefung_eine_bedienung_mit_nicht_endlichem_soll_ab(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/operation", _bedienung(version=2, raum_soll=wert))
    [ergebnis] = world.link.of("up/result")
    assert ergebnis["ok"] is False and ergebnis["version"] == 2
    assert world.device.documents.version("bedienung") == 0


@KUENFTIG
@KUNDE
def test_kuenftig_wird_eine_bedienung_mit_nicht_endlichem_soll_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/operation", _bedienung(version=2, raum_soll=wert))
    assert world.link.of("up/result") == []


@KUNDE
def test_heute_wird_eine_anzeige_mit_nicht_endlicher_kennzahl_angenommen(tmp_path, wert):
    """Die Pruefung der Anzeige kennt den Wert nicht (die Kennzahlen sind frei); er wird gespeichert."""
    world = World(tmp_path)
    world.verbinden()
    anzeige = _anzeige(version=2)
    anzeige["kreise"][0]["kennzahlen"] = {"x": wert}
    world.empfangen("down/display", anzeige)
    [ergebnis] = world.link.of("up/result")
    assert ergebnis["ok"] is True and world.device.documents.version("anzeige") == 2


@KUENFTIG
@KUNDE
def test_kuenftig_wird_eine_anzeige_mit_nicht_endlicher_kennzahl_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    anzeige = _anzeige(version=2)
    anzeige["kreise"][0]["kennzahlen"] = {"x": wert}
    world.empfangen("down/display", anzeige)
    assert world.link.of("up/result") == []


# --- Eingang: Sollwert-Antwort und Befehl ---

def _kreis_worker(world):
    worker, gesehen = RegulationWorker(clock=world.clock), []
    worker.register(EV_SETPOINTS, gesehen.append)
    worker.register(EV_MQTT_CONNECTED, lambda event: None)
    return worker, gesehen


@KUNDE
def test_heute_reicht_das_geraet_eine_antwort_mit_nicht_endlichem_soll_an_die_laufzeit_weiter(tmp_path, wert):
    """Das Geraet liest die Antwort nicht; ob die Regelung sie annimmt, entscheidet die lokale Grenze der Laufzeit."""
    world = World(tmp_path)
    worker, gesehen = _kreis_worker(world)
    world.device.laufzeit_kanal(worker, 1)
    world.verbinden()
    world.empfangen("down/setpoints", {"kreis": 1, "seq": "s1", "room_target": wert})
    worker.run_pending()
    assert len(gesehen) == 1
    assert repr(gesehen[0].data["payload"]["room_target"]) == repr(wert)


@KUENFTIG
@KUNDE
def test_kuenftig_erreicht_eine_antwort_mit_nicht_endlichem_wert_die_laufzeit_nicht(tmp_path, wert):
    world = World(tmp_path)
    worker, gesehen = _kreis_worker(world)
    world.device.laufzeit_kanal(worker, 1)
    world.verbinden()
    world.empfangen("down/setpoints", {"kreis": 1, "seq": "s1", "room_target": wert})
    worker.run_pending()
    assert gesehen == []


def _befehl(payload):
    return {"schema": 2, "command_id": "c-nan", "kind": "diagnostics", "payload": payload,
            "expires_at": "2027-01-15T09:00:00+00:00"}


@KUNDE
def test_heute_fuehrt_das_geraet_einen_befehl_mit_nicht_endlicher_nutzlast_aus(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/command", _befehl({"x": wert}))
    ergebnisse = [r for r in world.link.of("up/result") if r.get("command_id") == "c-nan"]
    assert len(ergebnisse) == 1


@KUENFTIG
@KUNDE
def test_kuenftig_wird_ein_befehl_mit_nicht_endlicher_nutzlast_ohne_ergebnis_verworfen(tmp_path, wert):
    world = World(tmp_path)
    world.verbinden()
    world.empfangen("down/command", _befehl({"x": wert}))
    assert [r for r in world.link.of("up/result") if r.get("command_id") == "c-nan"] == []


# --- Sicherheit: was die Laufzeit mit `levers` aus nicht endlichen Zahlen tut ---
# Das Geraet reicht die Antwort unveraendert weiter; die Laufzeit liest nur `levers` (nicht `room_target`), prueft jeden
# Hebel auf eine endliche Zahl (`ticks._valid_levers`) und begrenzt danach lokal (`clamp` der Pipeline).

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
