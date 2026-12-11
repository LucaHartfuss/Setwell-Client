"""Nur-Lese-Betrieb des Gateways: bei Sperre steht jeder Kreis in der Testphase ohne Setwell (Klemme des Kreiszustands),
ein ausser Betrieb genommener Kreis bleibt es. Kaelteschutz und Notfall-Boost loesen weiter aus, schreiben aber nichts und
melden das genau einmal als Meldung ohne Eingriff (nie als manuellen Eingriff). Rueckstellung und Abmelden
antworten bei Sperre, dass nichts zurueckgestellt wurde."""
from datetime import timedelta

import pytest
from configs import SENSOR, THERMOSTAT, bedienung, konfiguration
from world import GatewayWorld

from smartheat_core import kreisansicht
from smartheat_gateway import betriebsart
from smartheat_gateway.drivers.simulation import SimulationDriver
from smartheat_runtime import entitlement
from smartheat_runtime.status import KREIS_ZUSTAND_AUSSER_BETRIEB, KREIS_ZUSTAND_REGELT, KREIS_ZUSTAND_TESTPHASE

LEVERS = {"curve": 1.4, "level": 3.0, "room_setpoint": 20.0}
SCHREIB_NAMEN = ("write", "write_group", "prepare", "restore_aux")
ZUSTAENDE = (kreisansicht.IN_BETRIEB, None, kreisansicht.TESTPHASE_OHNE)  # None: das Feld fehlt


@pytest.fixture
def gesperrt(monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    yield world
    world.close()


@pytest.fixture
def schreibaufrufe(monkeypatch):
    """Jeder Schreibaufruf, der den Simulationstreiber selbst (hinter der Huelle) erreicht."""
    aufrufe: list[str] = []
    for name in SCHREIB_NAMEN:
        original = getattr(SimulationDriver, name, None)
        if original is None:
            continue

        def spion(self, *args, _name=name, _original=original, **kwargs):
            aufrufe.append(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(SimulationDriver, name, spion)
    return aufrufe


def _dokument(zustand: str | None = None, *, thermostat: bool = True) -> dict:
    dokument = konfiguration()
    kreis = dokument["kreise"][0]
    if zustand is not None:
        kreis["zustand"] = zustand
    if not thermostat:
        kreis["bindung"]["thermostat"] = None
    return dokument


def _einrichten(world: GatewayWorld, dokument: dict) -> None:
    world.start_runtime()
    world.konfiguration_senden(dokument, 1)
    world.connect()
    world.bedienung_senden(bedienung(21.0), 1)


def _viertelstunden(world: GatewayWorld, anzahl: int, temperatur: float = 20.0) -> None:
    for _ in range(anzahl):
        world.z2m.report(SENSOR, temperature=temperatur, battery=90)
        world.advance(900)


def _set_nachrichten(world: GatewayWorld) -> list:
    return [(topic, body) for topic, body in world.bus.decoded() if topic.endswith("/set")]


def _meldungen(world: GatewayWorld, code: str) -> list[dict]:
    return [item for link in world.links for body in link.of("up/notifications") for item in body["items"]
            if item.get("code") == code]


def _kaelteschutz(world: GatewayWorld) -> str:
    return world.status()["kaelteschutz"]


# --- Klemme des Kreiszustands ---

@pytest.mark.parametrize("zustand,erwartet", [
    (kreisansicht.IN_BETRIEB, kreisansicht.TESTPHASE_OHNE),
    (kreisansicht.AUSSER_BETRIEB, kreisansicht.AUSSER_BETRIEB),
    (kreisansicht.TESTPHASE_OHNE, kreisansicht.TESTPHASE_OHNE)])
def test_the_clamp_maps_the_state_when_locked(gesperrt, zustand, erwartet):
    assert betriebsart.zustand_klemmen(zustand) == erwartet


@pytest.mark.parametrize("zustand", [kreisansicht.IN_BETRIEB, kreisansicht.AUSSER_BETRIEB, kreisansicht.TESTPHASE_OHNE])
def test_the_clamp_leaves_the_state_alone_when_unlocked(monkeypatch, zustand):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert betriebsart.zustand_klemmen(zustand) == zustand


def test_the_clamp_reads_a_missing_state_as_in_operation(gesperrt):
    """Ein fehlendes Feld liest `kreisansicht.zustand` als in_betrieb; die Klemme macht daraus die Testphase."""
    assert betriebsart.zustand_klemmen(kreisansicht.zustand({"kreise": [{"kreis": 1}]}, 1)) == \
        kreisansicht.TESTPHASE_OHNE


@pytest.mark.parametrize("quelle", ["boot_info", "load"])
@pytest.mark.parametrize("zustand,erwartet", [
    (None, kreisansicht.TESTPHASE_OHNE), (kreisansicht.IN_BETRIEB, kreisansicht.TESTPHASE_OHNE),
    (kreisansicht.TESTPHASE_OHNE, kreisansicht.TESTPHASE_OHNE),
    (kreisansicht.AUSSER_BETRIEB, kreisansicht.AUSSER_BETRIEB)])
def test_both_sources_of_the_circuit_state_are_clamped(world, gesperrt, quelle, zustand, erwartet):
    """Der Kreiszustand kommt an zwei Stellen in die Laufzeit (Start und Laden): beide klemmen."""
    _einrichten(world, _dokument(zustand))
    quelle_fn = world.host.boot_info().zustand_source if quelle == "boot_info" else world.result.config.zustand_source
    assert quelle_fn() == erwartet


# --- ein simulierter Tag: nichts geht an Anlage und Bus ---

@pytest.mark.parametrize("thermostat", [True, False], ids=["mit_thermostat", "ohne_thermostat"])
@pytest.mark.parametrize("zustand", ZUSTAENDE, ids=["in_betrieb", "fehlt", "testphase_ohne"])
def test_a_day_when_locked_writes_nothing_and_still_reports(world, gesperrt, schreibaufrufe, zustand, thermostat):
    _einrichten(world, _dokument(zustand, thermostat=thermostat))
    _viertelstunden(world, 96)
    assert schreibaufrufe == []
    assert _set_nachrichten(world) == []
    assert world.status()["zustand"] == KREIS_ZUSTAND_TESTPHASE
    telemetrie = world.link.of("telemetry")
    assert telemetrie and all("raeume" in eintrag for eintrag in telemetrie)
    assert world.result.store.state.testphase_rueckgestellt  # die Runtime hat den Kreis in Ruhe genommen
    assert _meldungen(world, "meldung.manueller_eingriff") == []


def test_a_circuit_out_of_operation_stays_so_when_locked(world, gesperrt, schreibaufrufe):
    _einrichten(world, _dokument(kreisansicht.AUSSER_BETRIEB))
    _viertelstunden(world, 8)
    assert world.status()["zustand"] == KREIS_ZUSTAND_AUSSER_BETRIEB
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_unlocked_a_circuit_in_operation_regulates_as_before(world, monkeypatch):
    """Ohne Sperre bleibt der Zustand des Dokuments und die Regelung schreibt wie heute."""
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    _einrichten(world, _dokument(None))
    world.answer(LEVERS)
    assert world.status()["zustand"] == KREIS_ZUSTAND_REGELT
    assert world.status()["status"] == "regelt"
    assert any(topic.endswith("/set") for topic, _ in world.bus.decoded())


# --- Schutzfunktionen melden nur ---

KAELTESCHUTZ = "meldung.kaelteschutz_ohne_eingriff"


def _kaelteschutz_meldungen(world: GatewayWorld) -> list[dict]:
    return _meldungen(world, KAELTESCHUTZ)


def test_frost_protection_reports_once_without_intervention(world, gesperrt, schreibaufrufe):
    _einrichten(world, _dokument(None))
    _viertelstunden(world, 4, 3.0)
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    _viertelstunden(world, 12, 3.0)  # der Zustand bleibt, die Meldung wiederholt sich nicht
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _meldungen(world, "meldung.manueller_eingriff") == []
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


W100 = "0x00124b0000000003"
FUEHLER_ARTEN = {
    "sensor": f"zigbee:{SENSOR}:temperature",
    "thermostat_lokal": f"zigbee:{W100}:local_temperature",
    "thermostat_temperatur": f"zigbee:{W100}:temperature",
}


@pytest.mark.parametrize("fuehler", FUEHLER_ARTEN, ids=list(FUEHLER_ARTEN))
@pytest.mark.parametrize("thermostat", ["klima", "w100"])
def test_frost_protection_reports_once_in_a_room_with_a_thermostat_as_target_source(
        world, gesperrt, schreibaufrufe, thermostat, fuehler):
    """Der Raum hat ein Thermostat als Soll-Quelle (meldet Modus und Soll 21 Grad): der Kaelteschutz bei 4 Grad Ist meldet
    genau einmal ohne Eingriff und schreibt nichts, egal ob der Fuehler ein Sensor oder das Thermostat selbst ist."""
    if fuehler.startswith("thermostat") and thermostat != "w100":
        pytest.skip("der Fuehler am Thermostat ist nur beim W100 vorgesehen")
    dokument = _dokument(None)
    kreis = dokument["kreise"][0]
    ieee = THERMOSTAT if thermostat == "klima" else W100
    if thermostat == "w100":
        world.z2m.add_w100(W100)
        kreis["bindung"]["thermostat"] = W100
    kreis["raeume"][0]["fuehler"] = [FUEHLER_ARTEN[fuehler]]
    kreis["raeume"][0]["soll_quelle"] = True
    _einrichten(world, dokument)
    for _ in range(8):
        world.z2m.report(SENSOR, temperature=4.0 if fuehler == "sensor" else 21.0, battery=90)
        world.z2m.report(ieee, thermostat_mode="ON", system_mode="heat", occupied_heating_setpoint=21.0,
                         local_temperature=4.0 if fuehler != "sensor" else 21.0,
                         temperature=4.0 if fuehler != "sensor" else 21.0)
        world.advance(900)
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _meldungen(world, "meldung.manueller_eingriff") == []
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_the_deviation_trigger_reports_once_without_intervention(world, gesperrt, schreibaufrufe):
    _einrichten(world, _dokument(None))
    world.answer(LEVERS)
    _viertelstunden(world, 16, 17.5)  # 3,5 K unter dem Soll von 21 Grad, laenger als 3 h
    assert _kaelteschutz(world) == "soll"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _meldungen(world, "meldung.manueller_eingriff") == []
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_the_emergency_boost_reports_once_without_intervention(world, gesperrt, schreibaufrufe):
    _einrichten(world, _dokument(None))
    _viertelstunden(world, 40, 19.5)  # kein Server-Hebel: Notbetrieb mit Notfall-Boost
    assert world.status()["boost"] == "notfall"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _meldungen(world, "meldung.manueller_eingriff") == []
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_frost_protection_of_a_circuit_out_of_operation_reports_once(world, gesperrt):
    _einrichten(world, _dokument(kreisansicht.AUSSER_BETRIEB))
    _viertelstunden(world, 8, 3.0)
    assert len(_kaelteschutz_meldungen(world)) == 1


def test_no_protection_message_without_a_trigger(world, gesperrt):
    _einrichten(world, _dokument(None))
    _viertelstunden(world, 40, 20.5)
    assert _kaelteschutz_meldungen(world) == []


def _schutz_ereignis(kaelteschutz: str) -> dict:
    return {"kreise": [{"kreis": 1, "kaelteschutz": kaelteschutz, "boost": "aus"}]}


def _zustellen(world: GatewayWorld) -> None:
    world.connect()
    world.advance(5)


def test_a_protection_that_ended_while_disconnected_is_reported_once_after_connecting(world, gesperrt):
    world.start_runtime()  # Geraetekern gebunden, Server noch nicht verbunden
    geraet = world.geraet
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    geraet._schutz_beobachten(_schutz_ereignis("aus"))  # vorbei, bevor der Server erreichbar ist
    geraet._schutz_beobachten(_schutz_ereignis("aus"))
    geraet._schutz_beobachten(_schutz_ereignis("aus"))  # je Auslösung einmal, nie je Takt
    _zustellen(world)
    assert len(_kaelteschutz_meldungen(world)) == 1


def test_a_protection_active_while_disconnected_is_reported_once_after_connecting(world, gesperrt):
    world.start_runtime()
    geraet = world.geraet
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    _zustellen(world)
    assert len(_kaelteschutz_meldungen(world)) == 1


def _ausloesung_ohne_verbindung(world: GatewayWorld) -> None:
    world.start_runtime()
    world.geraet._schutz_beobachten(_schutz_ereignis("frost"))


def test_the_pending_file_stays_until_the_message_is_published(world, gesperrt):
    _ausloesung_ohne_verbindung(world)
    world.advance(5)  # Geraetekern laeuft, der Server ist nicht erreichbar
    assert world.paths.schutz_offen.exists()
    assert _kaelteschutz_meldungen(world) == []
    world.connect()
    world.advance(5)
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert not world.paths.schutz_offen.exists()


def test_a_trigger_waiting_for_the_connection_survives_a_restart_and_is_reported_once(world, gesperrt):
    _ausloesung_ohne_verbindung(world)
    world.start_runtime()  # Neustart vor dem Versand: neue Host-Instanz, gleiche Dateien
    assert world.paths.schutz_offen.exists()
    world.geraet._schutz_beobachten(_schutz_ereignis("aus"))
    _zustellen(world)
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert not world.paths.schutz_offen.exists()


def test_a_trigger_still_active_after_a_restart_is_reported_once_and_the_file_goes_after_publishing(world, gesperrt):
    _ausloesung_ohne_verbindung(world)
    world.start_runtime()
    world.geraet._schutz_beobachten(_schutz_ereignis("frost"))
    world.geraet._schutz_beobachten(_schutz_ereignis("frost"))
    assert world.paths.schutz_offen.exists()
    _zustellen(world)
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert not world.paths.schutz_offen.exists()


def test_a_delivered_trigger_is_not_reported_again_after_a_restart(world, gesperrt):
    _ausloesung_ohne_verbindung(world)
    world.start_runtime()
    world.geraet._schutz_beobachten(_schutz_ereignis("aus"))
    _zustellen(world)
    assert not world.paths.schutz_offen.exists()
    world.start_runtime()
    world.geraet._schutz_beobachten(_schutz_ereignis("aus"))
    _zustellen(world)
    assert len(_kaelteschutz_meldungen(world)) == 1


@pytest.mark.parametrize("inhalt", [None, "{kaputt", "[1, 2]", '{"kreise": "x"}',
                                    '{"kreise": [true, "a", 0, -3, 99999]}', '{"x": 1}'])
def test_a_missing_or_damaged_pending_file_means_nothing_pending(world, gesperrt, inhalt):
    world.paths.data.mkdir(parents=True, exist_ok=True)
    if inhalt is not None:
        world.paths.schutz_offen.write_text(inhalt)
    world.start_runtime()
    world.geraet._schutz_beobachten(_schutz_ereignis("aus"))
    _zustellen(world)
    assert _kaelteschutz_meldungen(world) == []


def test_each_new_protection_after_a_reported_one_reports_again_and_a_quiet_circuit_reports_nothing(
        world, gesperrt, monkeypatch):
    world.start_runtime()
    geraet = world.geraet
    gepusht: list[str] = []
    monkeypatch.setattr(geraet.notify_sink, "push", lambda schluessel, meldung: gepusht.append(schluessel))
    geraet._schutz_beobachten(_schutz_ereignis("aus"))
    assert gepusht == []
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    geraet._schutz_beobachten(_schutz_ereignis("frost"))
    assert gepusht == ["kreis-1:kaelteschutz_ohne_eingriff"]
    geraet._schutz_beobachten(_schutz_ereignis("aus"))
    geraet._schutz_beobachten(_schutz_ereignis("soll"))
    assert len(gepusht) == 2


def test_unlocked_frost_protection_sends_no_message_without_intervention(world, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    _einrichten(world, _dokument(None))
    world.answer(LEVERS)
    _viertelstunden(world, 6, 3.0)
    assert _kaelteschutz(world) == "frost"
    assert _kaelteschutz_meldungen(world) == []


# --- Pilotkombination: Schreibsperre, Kreis testphase_ohne, Abo-Abfrage und Fristende ---

FROST = 3.0


def _pilot(abo: str) -> dict:
    """Der Kreis der Pilotanlage: Testphase ohne Setwell, Abo `aktiv` oder `inaktiv` (Abo-Abfrage aus dem Dokument)."""
    dokument = _dokument(kreisansicht.TESTPHASE_OHNE)
    dokument["kreise"][0]["abo"] = abo
    return dokument


def _frist_beginnt_vor(world: GatewayWorld, *, tage: float) -> None:
    """Das Abo ist seit `tage` Tagen inaktiv gespeichert (Wanduhr der Welt); vor dem Start der Laufzeit aufrufen."""
    entitlement.mark_inactive(world.paths.entitlement(1), world.wall.now() - timedelta(days=tage))


def _kennzeichen(world: GatewayWorld) -> list:
    """`kaelteschutz`-Kennzeichen der Telemetriepakete (fehlt im Paket nur mit Raumwerten)."""
    return [eintrag.get("kaelteschutz", "fehlt") for eintrag in world.link.of("telemetry")]


def test_pilot_with_an_active_subscription_reports_and_flags_the_frost_protection(world, gesperrt, schreibaufrufe):
    _einrichten(world, _pilot("aktiv"))
    _viertelstunden(world, 4, FROST)
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _kennzeichen(world)[-1] == "frost"
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_pilot_with_an_inactive_subscription_before_the_end_reports_the_frost_protection(world, gesperrt, schreibaufrufe):
    """Abo-Abfrage `inaktiv`: Notbetrieb bis zum Fristende, der lokale Check laeuft weiter; die Telemetrie schickt nur
    Raumwerte, dazu das Kennzeichen `kaelteschutz` (wie im Lesebetrieb nach dem Ende)."""
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.store.state.abo_inactive_since is not None
    _viertelstunden(world, 4, FROST)
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert world.link.of("telemetry") and _kennzeichen(world)[-1] == "frost"
    assert "fehlt" not in _kennzeichen(world)
    assert "room_target" not in world.link.of("telemetry")[-1]  # nur Raumwerte, nicht das volle Paket
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


@pytest.mark.parametrize("zustand", ZUSTAENDE, ids=["in_betrieb", "ohne_feld", "testphase_ohne"])
def test_a_restart_when_locked_within_the_grace_period_still_sends_the_telemetry(world, gesperrt, schreibaufrufe, zustand):
    """Neustart unter Sperre, Abo inaktiv, vor dem Fristende: die MQTT-Verbindung steht, die Telemetrie schickt nur
    Raumwerte und das Kennzeichen `kaelteschutz`; geschrieben und gesetzt wird nichts."""
    _frist_beginnt_vor(world, tage=10)
    dokument = _dokument(zustand)
    dokument["kreise"][0]["abo"] = "inaktiv"
    _einrichten(world, dokument)
    world.start_runtime()  # der Neustart
    world.connect()
    rt = world.result
    assert rt.store.state.abo_inactive_since is not None and not entitlement.ist_beendet(world.paths.entitlement(1))
    assert rt.mqtt_client is not None
    vorher = len(world.link.of("telemetry"))
    _viertelstunden(world, 4, FROST)
    neu = world.link.of("telemetry")[vorher:]
    assert neu and neu[-1].get("kaelteschutz") == "frost"
    assert "room_actual" in neu[-1] and "room_target" not in neu[-1]
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_pilot_with_an_inactive_subscription_reports_the_deviation_trigger_before_the_end(world, gesperrt):
    _einrichten(world, _pilot("inaktiv"))
    _viertelstunden(world, 16, 17.5)
    assert _kaelteschutz(world) == "soll"
    assert len(_kaelteschutz_meldungen(world)) == 1


def test_pilot_after_the_end_of_the_grace_period_still_reports_the_frost_protection(world, gesperrt, schreibaufrufe):
    """Start nach dem Fristende (31 Tage inaktiv): die Runtime liest und meldet im Lesebetrieb, schreibt nie."""
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.lesebetrieb
    assert entitlement.ist_beendet(world.paths.entitlement(1))
    assert schreibaufrufe == []
    _viertelstunden(world, 8, FROST)
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_pilot_after_the_end_of_the_grace_period_flags_the_frost_protection_in_the_telemetry(world, gesperrt):
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    _viertelstunden(world, 8, FROST)
    assert world.link.of("telemetry")
    assert _kennzeichen(world)[-1] == "frost"


def test_pilot_when_the_grace_period_ends_while_running_still_reports_a_later_frost_protection(
        world, gesperrt, schreibaufrufe):
    """Die Frist laeuft waehrend des Betriebs ab (check_grace_end); danach kommt der Frost."""
    _frist_beginnt_vor(world, tage=29.9)
    _einrichten(world, _pilot("inaktiv"))
    assert not entitlement.ist_beendet(world.paths.entitlement(1))
    _viertelstunden(world, 24, 20.0)  # sechs Stunden: das Fristende (30 Tage) liegt dahinter
    assert entitlement.ist_beendet(world.paths.entitlement(1))
    assert not world.result.idle and world.result.lesebetrieb
    _viertelstunden(world, 8, FROST)
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_pilot_frost_protection_started_before_the_end_is_reported_once_and_continues_in_reading_mode(
        world, gesperrt, schreibaufrufe):
    """Ein vor dem Fristende gestarteter Lauf ist gemeldet; das Ende beendet ihn nicht mehr (Lesebetrieb): der Raum
    bleibt im Frost, das Kennzeichen steht weiter, die Meldung kommt nicht ein zweites Mal, geschrieben wird nie."""
    _frist_beginnt_vor(world, tage=29.9)
    _einrichten(world, _pilot("inaktiv"))
    _viertelstunden(world, 4, FROST)
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    _viertelstunden(world, 24, FROST)  # das Fristende faellt in diese Zeit, der Raum bleibt im Frost
    assert not world.result.idle and world.result.lesebetrieb
    assert _kaelteschutz(world) == "frost"
    assert len(_kaelteschutz_meldungen(world)) == 1
    assert _kennzeichen(world)[-1] == "frost"
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_reading_mode_after_the_end_does_not_survive_a_restart_with_an_unsure_clock_or_without_the_lock(
        world, gesperrt, schreibaufrufe, monkeypatch):
    """Das Ende ist gemerkt (mark_beendet): ein Neustart ohne Sperre geht in die Ruhe (nie in den Lesebetrieb), und
    auch bei unsicherer Uhr gilt das gemerkte Ende ohne Blick auf die Uhr. Die Laufzeit hat unter der Sperre nie
    geschrieben, es gibt nichts Eigenes zurueckzunehmen: der Start ohne Sperre schreibt nichts (weder Treiber, Vorbereitung,
    Hilfswerte noch Thermostat), das Zurueckschreiben alter Werte uebergaebe die Einstellungen des Kunden."""
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.lesebetrieb and entitlement.ist_beendet(world.paths.entitlement(1))
    assert entitlement.ohne_schreiben(world.paths.entitlement(1))
    assert schreibaufrufe == []
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    world.zeitdienst(False)
    world.start_runtime()
    assert world.result.reason == "abo_beendet"
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_a_swallowed_write_attempt_when_locked_does_not_set_the_written_marker(
        world, gesperrt, schreibaufrufe, monkeypatch):
    """Die Huelle schluckt jeden Schreibaufruf: auch ein Notfall-Boost unter der Sperre setzt den Merker nicht. Das Ende
    des Abos wird "ohne Schreiben" gemerkt, der Start ohne Sperre schreibt keine alten Ursprungswerte zurueck."""
    _frist_beginnt_vor(world, tage=29.9)
    _einrichten(world, _pilot("inaktiv"))
    _viertelstunden(world, 40, 19.5)  # Notbetrieb mit Notfall-Boost: die Pipeline versucht zu schreiben
    assert world.status()["boost"] == "notfall"
    assert not world.result.store.state.hat_geschrieben
    _frist_beginnt_vor(world, tage=31)
    world.start_runtime()
    assert world.result.lesebetrieb and entitlement.ohne_schreiben(world.paths.entitlement(1))
    assert schreibaufrufe == []
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    world.zeitdienst(False)
    world.start_runtime()
    assert world.result.reason == "abo_beendet"
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_reading_mode_after_writing_before_it_gives_the_values_back_at_a_restart_without_the_lock(
        world, gesperrt, schreibaufrufe, monkeypatch):
    """Hat die Laufzeit vor dem Lesebetrieb geschrieben (ein ungesperrter Stand lief zuerst), bleibt das normale
    Zurueckschreiben der Ursprungswerte beim spaeteren Start ohne Sperre erhalten."""
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    _frist_beginnt_vor(world, tage=29.9)
    dokument = _dokument(None)
    dokument["kreise"][0]["abo"] = "inaktiv"
    _einrichten(world, dokument)
    _viertelstunden(world, 8, FROST)  # der lokale Notfall-Boost schreibt auch ohne Abo
    assert world.result.store.state.hat_geschrieben
    assert schreibaufrufe  # der ungesperrte Stand hat an die Anlage geschrieben
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    entitlement.clear(world.paths.entitlement(1))  # die Zeit bis zum Fristende vergeht: der Beginn liegt 31 Tage zurueck
    _frist_beginnt_vor(world, tage=31)
    world.start_runtime()
    assert world.result.lesebetrieb and entitlement.ist_beendet(world.paths.entitlement(1))
    assert not entitlement.ohne_schreiben(world.paths.entitlement(1))
    vorher = len(schreibaufrufe)
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    world.zeitdienst(False)
    world.start_runtime()
    assert world.result.reason == "abo_beendet"
    assert len(schreibaufrufe) > vorher


def test_reading_mode_with_an_unwrapped_driver_is_rest(world, gesperrt, schreibaufrufe, monkeypatch):
    """Die Sperre allein genuegt nicht: ohne Huelle um den Treiber bleibt es beim Ruhezustand nach dem Fristende."""
    monkeypatch.setattr(betriebsart, "huelle", lambda treiber: treiber)
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.reason == "abo_beendet"
    assert not getattr(world.result, "lesebetrieb", False)


def test_an_active_subscription_ends_the_reading_mode_with_a_restart(world, gesperrt, schreibaufrufe):
    """Wird das Abo wieder aktiv, endet der Lesebetrieb (Dokumentwechsel startet die Laufzeit neu): das Ende ist
    aufgehoben, der Kreis laeuft wieder im vollen Betrieb (Testphase, aber ohne Abo-inaktiv-Modus)."""
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.lesebetrieb
    world.konfiguration_senden(_pilot("aktiv"), 2)
    _viertelstunden(world, 2)
    assert not entitlement.ist_beendet(world.paths.entitlement(1))
    assert not world.result.lesebetrieb and world.result.store.state.abo_inactive_since is None
    assert schreibaufrufe == [] and _set_nachrichten(world) == []


def test_unlocked_after_the_end_of_the_grace_period_the_frost_protection_does_not_act(world, monkeypatch):
    """Ohne Sperre gilt nach dem Fristende dasselbe: kein lokaler Kaelteschutz mehr (die Anlage steht auf den
    wiederhergestellten Ursprungswerten und ihrem eigenen Frostschutz)."""
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    _frist_beginnt_vor(world, tage=31)
    _einrichten(world, _pilot("inaktiv"))
    assert world.result.reason == "abo_beendet"
    _viertelstunden(world, 8, FROST)
    assert _kaelteschutz(world) == "aus"
    assert _set_nachrichten(world) == []


# --- Abmelden antwortet "nicht zurueckgestellt" ---

def _sign_off(world: GatewayWorld) -> dict:
    world.server("down/command", {"schema": 2, "command_id": "c-so", "kind": "sign_off", "payload": {},
                                  "expires_at": "2026-01-16T08:00:00+01:00"})
    world.connect()
    world.server("down/command", {"schema": 2, "command_id": "c-so", "kind": "sign_off", "payload": {},
                                  "expires_at": "2026-01-16T08:00:00+01:00"})
    world.advance(1)
    ergebnisse = [body for body in world.link.of("up/result") if body.get("command_id") == "c-so"]
    assert ergebnisse and ergebnisse[-1]["ok"] is True
    return ergebnisse[-1]["result"]


@pytest.mark.parametrize("gesperrt_an,erwartet", [(True, False), (False, True)], ids=["gesperrt", "ohne_sperre"])
def test_sign_off_answers_whether_the_plant_was_reset(world, monkeypatch, gesperrt_an, erwartet):
    monkeypatch.setattr(betriebsart, "GESPERRT", gesperrt_an)
    _einrichten(world, _dokument(None))
    world.answer(LEVERS)
    assert _sign_off(world)["zurueckgesetzt"] is erwartet

