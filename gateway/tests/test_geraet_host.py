"""Der Gateway als Host des Geraetekerns - Faehigkeiten, Uhr, Status und Raum im
Prozess, Meldungen, Neustart bei neuer Konfiguration, Aufraeumen nach dem Entfernen, Software-Bruecke, LED-Datei."""
import errno
import json
import logging
import os
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from befehle_sicht import registrierte_befehle
from configs import bedienung, dokumente_schreiben, konfiguration, leer
from fakes import FakeBus
from geraet_fakes import werk_ablegen
from geraet_welt import WALL, FakeDevice, Welt
from rastung_beispiele import rastung_aus
from world import GatewayWorld

from smartheat_core import dateien, meldungen, rastung
from smartheat_device import nachrichten, programm, wire
from smartheat_device.documents import DocumentStore
from smartheat_device.geraet_host_basis import EV_RELOAD
from smartheat_device.host import Anzeige
from smartheat_gateway import anmeldung, betriebsart, runtime_main
from smartheat_gateway import geraet_host as gh
from smartheat_gateway.drivers import registry
from smartheat_gateway.triggers import EV_TARGET_INPUT
from smartheat_gateway.version import GATEWAY_VERSION
from smartheat_gateway.zigbee import ZigbeeMirror
from smartheat_runtime import dokument_config, entitlement
from smartheat_runtime.runtime import Runtime
from smartheat_runtime.soll_speicher import SOURCE_PORTAL
from smartheat_runtime.worker import RegulationWorker

LEER = leer()


@pytest.fixture
def welt(tmp_path, clock):
    return Welt(tmp_path, clock)


def _anzeige(zustand="regelt", **changes):
    values = dict(zustand=zustand, server_ok=True, device_state="uebernommen", eingerichtet=True, hinweise=(),
                  meldungen=(), konfiguration_abgelehnt=None)
    values.update(changes)
    return Anzeige(**values)


def test_capabilities_and_version(welt):
    assert (welt.host.host, welt.host.version) == ("gateway", GATEWAY_VERSION)
    assert welt.host.faehigkeiten() == {"drivers": ["simulation", "vicare_cloud", "weishaupt_modbus"], "zigbee": True,
                                         "updater": True, "testphase": True, "kaelteschutz": True, "programm": True}


def test_programm_nur_mit_zonendaten_uhr_port_und_thermostat(welt, monkeypatch):
    assert welt.host.faehigkeiten()["programm"] is True
    welt.device.konf = konfiguration()
    welt.device.konf["kreise"][0]["bindung"]["thermostat"] = None  # kein Soll-Ziel: nichts, was das Soll schreibt
    assert "programm" not in welt.host.faehigkeiten()
    welt.device.konf = konfiguration()
    monkeypatch.setattr(programm, "zonendaten_vorhanden", lambda: False)
    assert "programm" not in welt.host.faehigkeiten()
    monkeypatch.undo()
    monkeypatch.setattr(gh.GatewayDeviceHost, "uhr_synchron", None)
    assert "programm" not in welt.host.faehigkeiten()


def test_programm_ohne_konfiguration_meldet_der_host_es_nicht(welt):
    welt.device.konf = None  # Registrierung vor der ersten Konfiguration: kein Soll-Ziel bekannt
    assert "programm" not in welt.host.faehigkeiten()
    welt.device.konf = leer()
    assert "programm" not in welt.host.faehigkeiten()


def test_locked_the_hello_carries_nur_lesen_and_denies_kaelteschutz_and_programm(welt, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert welt.host.faehigkeiten() == {"drivers": ["simulation", "vicare_cloud", "weishaupt_modbus"], "zigbee": True,
                                         "updater": True, "testphase": True, "nur_lesen": True}


def test_unlocked_the_hello_has_no_nur_lesen_and_the_rest_unchanged(welt):
    faehigkeiten = welt.host.faehigkeiten()
    assert "nur_lesen" not in faehigkeiten
    assert faehigkeiten["kaelteschutz"] is True and faehigkeiten["programm"] is True


def test_nur_lesen_follows_only_the_constant(welt, monkeypatch):
    """Weder die Konfiguration noch ein Feld der Bindungsparameter gleichen Namens beeinflussen die Faehigkeit."""
    welt.device.konf = konfiguration()
    for kreis in welt.device.konf["kreise"]:
        kreis["bindung"]["parameter"] = {**(kreis["bindung"].get("parameter") or {}), "nur_lesen": True}
    assert "nur_lesen" not in welt.host.faehigkeiten()
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert welt.host.faehigkeiten()["nur_lesen"] is True


def test_locked_the_info_goes_once_per_start_to_the_device(welt, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    welt.host.anzeigen(_anzeige("regelt"))
    welt.host.anzeigen(_anzeige("regelt"))
    welt.host.anzeigen(_anzeige("update_noetig"))
    assert [eintrag for eintrag in welt.device.meldungen if eintrag[0] == "nur_lesen"] == [
        ("nur_lesen", meldungen.neu("meldung.nur_lesen"), False)]


def test_unlocked_no_info_goes_to_the_device(welt):
    welt.host.anzeigen(_anzeige("regelt"))
    assert [eintrag for eintrag in welt.device.meldungen if eintrag[0] == "nur_lesen"] == []


def test_the_table_knows_the_two_codes_of_the_read_only_mode():
    nur_lesen = meldungen.TABELLE["meldung.nur_lesen"]
    ohne_eingriff = meldungen.TABELLE["meldung.kaelteschutz_ohne_eingriff"]
    assert (nur_lesen.stufe, nur_lesen.params, nur_lesen.optional, nur_lesen.lokal) == ("gelb", (), (), ())
    assert (ohne_eingriff.stufe, ohne_eingriff.params, ohne_eingriff.optional, ohne_eingriff.lokal) == (
        "rot", (), (), ())


def test_capabilities_are_built_against_the_contract(welt, monkeypatch):
    monkeypatch.setattr(wire, "CAPABILITY_OPTIONAL", ("programm",))  # updater kennt der Vertrag dann nicht
    with pytest.raises(nachrichten.Vertragsfehler, match="faehigkeiten"):
        welt.host.faehigkeiten()


def test_clock_sync_comes_from_the_host_status(welt):
    assert welt.host.uhr_synchron() is None
    status = {"netz": True, "dns": True, "zeit_synchron": True, "ts": datetime.fromtimestamp(WALL, UTC).isoformat()}
    dateien.schreiben_json(welt.host_dir / "status.json", status, modus=dateien.LESBAR)
    assert welt.host.uhr_synchron() is True
    dateien.schreiben_json(welt.host_dir / "status.json", {**status, "zeit_synchron": False}, modus=dateien.LESBAR)
    assert welt.host.uhr_synchron() is False
    welt.wall["t"] = WALL + gh.UHR_MAX_ALTER_SECONDS + 1
    assert welt.host.uhr_synchron() is None  # veraltet
    dateien.schreiben_json(welt.host_dir / "status.json", {**status, "ts": "gestern"}, modus=dateien.LESBAR)
    assert welt.host.uhr_synchron() is None


def test_the_gateway_sends_its_serial_number_from_the_factory_file_and_none_of_the_ha_fields(welt):
    werk_ablegen(welt.host_dir, "SHG-0001")
    assert welt.host.hello_felder() == {"seriennummer": "SHG-0001"}


@pytest.mark.parametrize("zustand", ["fehlt", "ungueltig", "zusatzfeld"])
def test_without_a_valid_factory_file_the_gateway_has_no_hello_fields(welt, zustand):
    if zustand == "ungueltig":
        welt.host_dir.mkdir(parents=True, exist_ok=True)
        (welt.host_dir / anmeldung.WERK_DATEI).write_text("kein json")
    elif zustand == "zusatzfeld":
        werk_ablegen(welt.host_dir, pilot="x")
    assert welt.host.hello_felder() == {}


def test_the_gateway_registers_serial_number_and_hash_from_the_factory_file(welt):
    werk_ablegen(welt.host_dir, "P-0003")
    assert welt.host.register_felder() == {
        "seriennummer": "P-0003",
        "claim_code_hash": "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a"}
    assert welt.host.code_am_geraet is False


@pytest.mark.parametrize("zustand", ["fehlt", "ungueltig", "zusatzfeld"])
def test_without_a_valid_factory_file_the_gateway_has_no_register_fields(welt, zustand):
    if zustand == "ungueltig":
        welt.host_dir.mkdir(parents=True, exist_ok=True)
        (welt.host_dir / anmeldung.WERK_DATEI).write_text("kein json")
    elif zustand == "zusatzfeld":
        werk_ablegen(welt.host_dir, pilot="x")
    assert welt.host.register_felder() == {}


def test_status_and_room_stay_in_the_process(welt):
    welt.host.status_sink.publish({"schema": 2, "status": "regelt"})
    welt.host.raum_merken(1, {"ist": 20.0, "soll": 21.0, "soll_quelle": "portal", "ts": "t"})
    assert welt.host.runtime_status() == {"schema": 2, "status": "regelt"}
    assert welt.host.raum()["soll"] == 21.0


def test_runtime_messages_become_notifications(welt):
    sink = welt.host.notify_sink
    notbetrieb = meldungen.neu("meldung.notbetrieb")
    batterie = meldungen.neu("meldung.batterie_schwach", bezeichnung="Bad")
    sink.show("notbetrieb", notbetrieb)
    sink.push("notbetrieb", notbetrieb)
    sink.push("batterie:0x1", batterie)
    sink.withdraw("notbetrieb")
    assert welt.device.meldungen == [
        ("notbetrieb", notbetrieb, True), ("notbetrieb", notbetrieb, True),
        ("batterie:0x1", batterie, False), ("notbetrieb", notbetrieb, False)]


def test_the_critical_minimum_version_goes_to_the_device_as_a_red_message_with_the_date(welt):
    """Unter update_noetig geht die rote Meldung mit dem Datum der Ursprungswerte ueber den Geraetekern an den Server
    (die Gateway-Kunden sehen sie nur dort); beim Verlassen des Zustands wird sie zurueckgenommen."""
    welt.device.update_noetig_kritisch = lambda: True
    pfad = welt.paths.entitlement(1)
    pfad.parent.mkdir(parents=True, exist_ok=True)
    mez = timezone(timedelta(hours=1))
    entitlement.mark_inactive(pfad, datetime(2026, 1, 1, tzinfo=mez), kritisch=True)
    welt.host.anzeigen(_anzeige("update_noetig"))
    welt.host.anzeigen(_anzeige("update_noetig"))
    assert welt.device.meldungen == [("update_noetig", meldungen.neu("meldung.update_noetig", ende="2026-01-31"), True)]
    welt.host.anzeigen(_anzeige("regelt"))
    assert welt.device.meldungen[-1] == ("update_noetig", None, False)
    assert len(welt.device.meldungen) == 2


def test_the_datentraeger_message_goes_to_the_device_as_a_code(welt):
    """Auf dem Draht steht der Code; den Wortlaut bildet der Server, kein Text und kein Gateway-Name geht mit."""
    welt.host.notify_sink.show("datentraeger", meldungen.neu("meldung.datentraeger_nicht_beschreibbar"))
    (_, meldung, _) = welt.device.meldungen[-1]
    assert meldung.code == "meldung.datentraeger_nicht_beschreibbar"


def test_the_gateway_reports_the_ways_of_its_drivers(welt):
    """Jeder Treiber der Registry hat einen Weg; gemeldet werden die Weg-IDs des Servers, sortiert und einmalig."""
    assert set(registry.driver_ids()) <= set(gh.WEG_JE_TREIBER)
    assert welt.host.wege() == sorted({gh.WEG_JE_TREIBER[t] for t in registry.driver_ids()})
    assert all(isinstance(weg, str) and weg for weg in welt.host.wege())
    assert welt.host.wege() == ["simulation", "viessmann_vicare", "weishaupt_modbus"]


def test_a_runtime_relevant_configuration_requests_a_restart(welt):
    welt.host.worker_binden(welt.worker)
    welt.host.konfiguration_uebernommen(konfiguration(), konfiguration(software={"version": "0.6.1"}))
    assert welt.kinds() == []
    welt.host.konfiguration_uebernommen(konfiguration(), konfiguration(abo="inaktiv"))
    assert welt.kinds() == [EV_RELOAD]


def test_remembered_originals_are_handed_to_the_device_as_a_copy(welt):
    assert welt.host.ursprungswerte() == {}
    werte = {"heat_limit": 16.0}
    welt.host.ursprungswerte_merken(werte)
    werte["mode_select"] = "x"  # die Laufzeit aendert ihr Woerterbuch weiter
    gelesen = welt.host.ursprungswerte()
    assert gelesen == {"heat_limit": 16.0}
    gelesen["x"] = 1.0
    assert welt.host.ursprungswerte() == {"heat_limit": 16.0}


def test_a_restart_requested_before_the_worker_exists_is_posted_on_binding(welt):
    welt.host.neustart_anfordern()
    welt.host.worker_binden(welt.worker)
    assert welt.kinds() == [EV_RELOAD]


def test_an_empty_configuration_after_a_setup_marks_the_cleanup(welt):
    """Die Markierung schreibt konfiguration_vorbereiten (vor dem Speichern), den Neustart fordert
    konfiguration_uebernommen an."""
    welt.host.konfiguration_vorbereiten(konfiguration(), LEER)
    assert json.loads(welt.paths.aufraeumen.read_text()) == {
        "anlage": "test-tenant", "konfiguration": konfiguration(), "zurueckgesetzt": False}
    assert stat.S_IMODE(welt.paths.aufraeumen.stat().st_mode) == 0o600
    welt.host.worker_binden(welt.worker)
    assert welt.kinds() == []
    welt.host.konfiguration_uebernommen(konfiguration(), LEER)
    assert welt.kinds() == [EV_RELOAD]


def test_the_first_empty_configuration_marks_nothing(welt):
    welt.host.konfiguration_vorbereiten(None, LEER)
    welt.host.konfiguration_uebernommen(None, LEER)
    assert not welt.paths.aufraeumen.exists()


def test_vergessen_removes_the_plant_state_but_keeps_device_and_simulation(welt):
    for path in (welt.paths.backup(1), welt.paths.failsafe(1), welt.paths.abgemeldet, welt.paths.room_target(1),
                 welt.paths.inventur, welt.paths.schutz_offen, welt.paths.driver_secrets_dir / "vicare.json",
                 welt.paths.device_dir / "konfiguration.json", welt.paths.sim_dir / "plant.json"):
        dateien.schreiben_json(path, {"x": 1}, modus=dateien.LESBAR)
    assert gh.vergessen(welt.paths) is True
    assert not welt.paths.runtime_dir.exists() and not welt.paths.inventur.exists()
    assert not welt.paths.schutz_offen.exists()
    assert not (welt.paths.driver_secrets_dir / "vicare.json").exists()
    assert (welt.paths.device_dir / "konfiguration.json").exists() and (welt.paths.sim_dir / "plant.json").exists()


def test_vergessen_removes_the_migration_backups_but_keeps_the_lock_and_its_backup(welt):
    """Die Sicherungen `*.pre-<Release>` der Migrationen (device/, Kreisordner, runtime/) gehoeren zur alten Anlage und
    fallen mit; die Rastung und ihre Sicherung bleiben wie die Rastung selbst."""
    device_dir = welt.paths.device_dir
    weg = [device_dir / "konfiguration.json.pre-0.0.2", welt.paths.backup(1).with_name("backup.json.pre-0.0.2"),
           welt.paths.runtime_dir / "room_target.json.pre-0.0.2"]
    bleibt = [welt.paths.rastung, device_dir / "sicherheitssatz.json.pre-0.0.2", device_dir / "konfiguration.json"]
    for path in weg + bleibt + [welt.paths.backup(1)]:
        dateien.schreiben_json(path, {"x": 1}, modus=dateien.LESBAR)
    verzeichnis = device_dir / "ordner.pre-1"  # nur Dateien sind Sicherungen: ein Verzeichnis mit dem Muster bleibt
    verzeichnis.mkdir()
    assert gh.vergessen(welt.paths) is True
    assert not any(path.exists() for path in weg)
    assert all(path.exists() for path in bleibt) and verzeichnis.is_dir()
    assert not welt.paths.runtime_dir.exists()


def test_a_device_migration_backup_that_cannot_be_deleted_keeps_the_backup_json(welt, monkeypatch):
    """Scheitert das Loeschen einer Sicherung in device/, meldet vergessen keinen Erfolg: die Sicherung und backup.json
    (der Wiederherstellungspunkt, der zuletzt faellt) bleiben."""
    sicherung = welt.paths.device_dir / "konfiguration.json.pre-0.0.2"
    for path in (sicherung, welt.paths.backup(1)):
        dateien.schreiben_json(path, {"x": 1}, modus=dateien.LESBAR)
    _unlink_scheitert_fuer(monkeypatch, sicherung, errno.EIO)
    assert gh.vergessen(welt.paths) is False
    assert sicherung.exists() and welt.paths.backup(1).exists()


def _dokument(inhalt: dict, version: int) -> dict:
    return {"schema": 2, "version": version, **inhalt}


@pytest.mark.parametrize("anders", [{"verteilsystem": "Fussbodenheizung"}, {"hebelsatz": "vaillant_vrc720"}])
def test_vergessen_keeps_the_lever_set_lock(welt, anders):
    """G-1, Angriff (ck F-client-kern-47): das Aufraeumen nach "leer ohne sign_off" (runtime_main._vergessen) loescht
    den anlagengebundenen Zustand, aber nicht device/sicherheitssatz.json; ein neuer Dokumentspeicher lehnt ein anderes
    Paar weiter ab, dasselbe Paar nimmt er an."""
    store = DocumentStore(welt.paths.device_dir, host="gateway", software_version=GATEWAY_VERSION)
    assert store.empfangen("konfiguration", _dokument(konfiguration(), 1)).uebernommen
    assert store.empfangen("konfiguration", _dokument(LEER, 2)).uebernommen
    dateien.schreiben_json(welt.paths.backup(1), {"x": 1}, modus=dateien.LESBAR)
    assert runtime_main._vergessen(welt.paths)
    assert not welt.paths.runtime_dir.exists()  # das Aufraeumen lief
    store = DocumentStore(welt.paths.device_dir, host="gateway", software_version=GATEWAY_VERSION)
    ergebnis = store.empfangen("konfiguration", _dokument(konfiguration(**anders), 3))
    assert (ergebnis.ok, ergebnis.grund) == (False, "hebelsatz_eingerastet")
    assert store.empfangen("konfiguration", _dokument(konfiguration(), 4)).uebernommen


def _unlink_scheitert_fuer(monkeypatch, pfad, fehler):
    """Fehlerinjektion: Path.unlink scheitert fuer pfad mit fehler (per monkeypatch, nie per chmod)."""
    echt = Path.unlink

    def unlink(self, missing_ok=False):
        if self == pfad:
            raise OSError(fehler, os.strerror(fehler))
        echt(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    return echt


def _entfernt_vorbereiten(paths) -> bytes:
    """Eingerichtet, dann leer (Rastung liegt), Zustand der Anlage, Markierung wie nach "leer ohne sign_off" nach dem
    Zuruecksetzen; gibt den Inhalt der Rastung zurueck."""
    store = DocumentStore(paths.device_dir, host="gateway", software_version=GATEWAY_VERSION)
    assert store.empfangen("konfiguration", _dokument(konfiguration(), 1)).uebernommen
    assert store.empfangen("konfiguration", _dokument(LEER, 2)).uebernommen
    for path in (paths.backup(1), paths.failsafe(1), paths.entitlement(1), paths.room_target(1), paths.abgemeldet,
                 paths.inventur, paths.driver_secrets_dir / "vicare.json"):
        dateien.schreiben_json(path, {"x": 1}, modus=dateien.LESBAR)
    dateien.schreiben_json(paths.aufraeumen, {"anlage": "test-tenant"}, modus=dateien.LESBAR)
    return paths.rastung.read_bytes()


def _alles_weg(paths) -> bool:
    return (not paths.runtime_dir.exists() and not paths.inventur.exists()
            and not (paths.driver_secrets_dir / "vicare.json").exists() and not paths.aufraeumen.exists())


@pytest.mark.parametrize("fehler, art", [(errno.EACCES, "PermissionError"), (errno.EIO, "OSError")])
def test_a_state_file_that_cannot_be_deleted_keeps_the_marker_and_the_binding_and_the_start_goes_on(
        world, monkeypatch, caplog, fehler, art):
    """Wie im Add-on: scheitert das Loeschen einer Zustandsdatei, startet das Gateway trotzdem; die Datei,
    die Markierung und runtime/backup.json (der Bindungsanker, zuletzt und nur nach allem anderen geloescht) bleiben,
    der uebrige Zustand ist weg, im Log Datei und Fehlerart, keine Erfolgsmeldung. Der naechste Start loescht den Rest
    samt Markierung. Die Rastung bleibt in jedem Fall (G-1)."""
    rastung = _entfernt_vorbereiten(world.paths)
    echt = _unlink_scheitert_fuer(monkeypatch, world.paths.failsafe(1), fehler)
    with caplog.at_level(logging.INFO):
        world.start_runtime()  # wirft nicht
    assert world.result is not None
    assert world.paths.failsafe(1).exists() and world.paths.backup(1).exists() and world.paths.aufraeumen.exists()
    assert not world.paths.entitlement(1).exists() and not world.paths.room_target(1).exists()
    assert not world.paths.abgemeldet.exists() and not world.paths.inventur.exists()
    assert not (world.paths.driver_secrets_dir / "vicare.json").exists()
    assert f"{world.paths.failsafe(1).name} nicht geloescht ({art})" in caplog.text
    assert "Anlagengebundener Zustand geloescht" not in caplog.text
    assert world.paths.rastung.read_bytes() == rastung

    monkeypatch.setattr(Path, "unlink", echt)
    world.start_runtime()
    assert _alles_weg(world.paths)
    assert world.paths.rastung.read_bytes() == rastung


@pytest.mark.parametrize("pfad", ["inventur", "zugang"])
def test_leftover_inventory_or_driver_login_keeps_the_marker_and_the_binding(welt, monkeypatch, caplog, pfad):
    """Inventur-Proben und Treiber-Anmeldung der alten Anlage zaehlen mit: bleiben sie liegen, meldet vergessen keinen
    Erfolg, backup.json und die Markierung bleiben; ohne Fehler raeumt der naechste Start alles weg."""
    rastung = _entfernt_vorbereiten(welt.paths)
    ziel = welt.paths.inventur if pfad == "inventur" else welt.paths.driver_secrets_dir / "vicare.json"
    echt = _unlink_scheitert_fuer(monkeypatch, ziel, errno.EIO)
    with caplog.at_level(logging.INFO):
        assert runtime_main._vergessen(welt.paths) is False
        runtime_main.aufraeumen(welt.paths)
    assert ziel.exists() and welt.paths.backup(1).exists() and welt.paths.aufraeumen.exists()
    assert not welt.paths.failsafe(1).exists() and not welt.paths.entitlement(1).exists()
    assert not welt.paths.room_target(1).exists() and not welt.paths.abgemeldet.exists()
    assert "Anlagengebundener Zustand geloescht" not in caplog.text
    if pfad == "inventur":
        # Zwei Aufrufe (vergessen, aufraeumen), je Aufruf genau eine Zeile zur Datei: bisher ERROR und WARNING
        fehler = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [r.levelno for r in fehler] == [logging.ERROR] * 2, [r.getMessage() for r in fehler]
        assert all(ziel.name in r.getMessage() for r in fehler)
    monkeypatch.setattr(Path, "unlink", echt)
    with caplog.at_level(logging.INFO):
        runtime_main.aufraeumen(welt.paths)
    assert _alles_weg(welt.paths) and welt.paths.rastung.read_bytes() == rastung
    assert "Anlagengebundener Zustand geloescht" in caplog.text  # Gegenprobe: bei vollem Erfolg steht die Zeile da


def test_a_binding_that_cannot_be_deleted_keeps_the_marker(welt, monkeypatch, caplog):
    """Scheitert nur das Loeschen von backup.json, ist der uebrige Zustand weg und die Markierung bleibt."""
    rastung = _entfernt_vorbereiten(welt.paths)
    _unlink_scheitert_fuer(monkeypatch, welt.paths.backup(1), errno.EIO)
    runtime_main.aufraeumen(welt.paths)
    assert welt.paths.backup(1).exists() and welt.paths.aufraeumen.exists()
    assert not welt.paths.failsafe(1).exists() and not welt.paths.inventur.exists()
    assert not (welt.paths.driver_secrets_dir / "vicare.json").exists()
    assert f"{welt.paths.backup(1).name} nicht geloescht (OSError)" in caplog.text
    assert welt.paths.rastung.read_bytes() == rastung


def test_a_runtime_folder_that_cannot_be_removed_keeps_the_marker(welt, monkeypatch, caplog):
    """Laesst sich der Laufzeit-Ordner zuletzt nicht entfernen (EACCES), bleibt die Markierung: der naechste Start
    versucht es erneut, statt den Ordner fuer immer liegen zu lassen."""
    _entfernt_vorbereiten(welt.paths)
    echt = gh.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if path == welt.paths.runtime_dir:
            raise PermissionError(errno.EACCES, "verweigert")
        echt(path, *args, **kwargs)

    monkeypatch.setattr(gh.shutil, "rmtree", rmtree)
    runtime_main.aufraeumen(welt.paths)
    assert welt.paths.runtime_dir.exists() and welt.paths.aufraeumen.exists()
    assert f"{welt.paths.runtime_dir.name} nicht geloescht (PermissionError)" in caplog.text
    monkeypatch.setattr(gh.shutil, "rmtree", echt)
    runtime_main.aufraeumen(welt.paths)
    assert _alles_weg(welt.paths)


def test_an_unreadable_runtime_folder_keeps_the_marker_and_the_binding(welt, monkeypatch, caplog):
    """Ist der Laufzeit-Ordner nicht lesbar (EIO beim Auflisten), wird dort nichts geloescht und kein Erfolg
    gemeldet."""
    _entfernt_vorbereiten(welt.paths)
    echt = Path.iterdir

    def iterdir(self):
        if self == welt.paths.runtime_dir:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return echt(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    runtime_main.aufraeumen(welt.paths)
    assert welt.paths.failsafe(1).exists() and welt.paths.backup(1).exists() and welt.paths.aufraeumen.exists()
    assert f"{welt.paths.runtime_dir.name} nicht geloescht (OSError)" in caplog.text
    monkeypatch.setattr(Path, "iterdir", echt)
    runtime_main.aufraeumen(welt.paths)
    assert _alles_weg(welt.paths)


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    yield world
    world.close()


def test_the_sign_off_ends_only_with_a_new_version_of_the_same_plant(world):
    """Ganzer Weg (Geraetekern, Dokumentspeicher, Host): abgemeldet bleibt bei erneuter
    Zustellung derselben Version (kein Neustart); eine neue Version mit gleichem Inhalt hebt die Markierung auf, und der
    Neustart regelt wieder."""
    dokumente_schreiben(world.paths, konfiguration(), version=1)
    # die Rastung gehoert zur gespeicherten Konfiguration (ohne sie lehnt der Speicher jede neue Konfiguration ab)
    rastung.schreiben(world.paths.rastung, rastung_aus(konfiguration()), "2026-11-01T00:00:00")
    dokument_config.abmelden(world.paths.abgemeldet, "test-tenant")
    world.start_runtime()
    world.connect()
    assert world.status()["status"] == "abgemeldet"

    world.konfiguration_senden(konfiguration(), 1)  # erneute Zustellung nach dem Neuverbinden
    assert world.restarts == 1 and world.status()["status"] == "abgemeldet"
    assert json.loads(world.paths.abgemeldet.read_text()) == {"anlage": "test-tenant"}

    world.konfiguration_senden(konfiguration(), 2)
    assert not world.paths.abgemeldet.exists()
    assert world.restarts == 2 and isinstance(world.result, Runtime)
    world.connect()
    assert world.status()["status"] == "regelt" and world.status()["tenant_id"] == "test-tenant"


def test_an_operation_goes_to_the_worker_as_target_input(welt):
    welt.host.worker_binden(welt.worker)
    welt.host.bedienung_uebernommen(bedienung(22.5))
    welt.worker.run_pending()
    (event,) = welt.events
    assert (event.kind, event.data) == (EV_TARGET_INPUT, {"value": 22.5, "source": SOURCE_PORTAL})


def test_an_operation_before_the_worker_exists_is_posted_on_binding(welt):
    # main(): der Geraete-Thread laeuft vor dem Worker; eine Bedienung gleich nach hello geht nicht verloren
    welt.host.bedienung_uebernommen(bedienung(21.0))
    welt.host.bedienung_uebernommen(bedienung(22.5))
    welt.host.worker_binden(welt.worker)
    welt.worker.run_pending()
    (event,) = welt.events  # nur die letzte
    assert (event.kind, event.data) == (EV_TARGET_INPUT, {"value": 22.5, "source": SOURCE_PORTAL})


def test_operation_and_abo_for_the_runtime_host(welt):
    assert welt.host.bedienung() == (None, False)
    welt.device.bed, welt.device.dirty = bedienung(21.0), True
    assert welt.host.bedienung() == (bedienung(21.0), True)
    assert welt.host.abo_status() == "active" and welt.host.konfiguration()["anlage"] == "test-tenant"


def test_the_software_target_is_written_for_the_updater(welt):
    software = {"version": "0.6.1", "manifest_url": "https://example.test/m.json", "manifest_sha256": "a" * 64,
                "signature": "sig", "einmalig": False}
    welt.host.software_soll(software)
    assert json.loads(welt.paths.software_soll.read_text()) == software
    assert oct(welt.paths.software_soll.stat().st_mode & 0o777) == "0o644"  # der Updater (root) liest
    welt.host.software_soll(None)
    assert json.loads(welt.paths.software_soll.read_text()) is None


def test_the_updates_setting_is_written_for_the_updater(welt):
    updates = {"funktion": "aufschub", "sicherheit": "automatisch"}
    welt.host.updates_soll(updates)
    assert json.loads(welt.paths.updates_soll.read_text()) == updates
    assert oct(welt.paths.updates_soll.stat().st_mode & 0o777) == "0o644"  # der Updater (root) liest
    welt.host.updates_soll(None)
    assert json.loads(welt.paths.updates_soll.read_text()) is None


def test_an_unchanged_updates_setting_is_not_written_again(welt):
    updates = {"funktion": "aus", "sicherheit": "aus"}
    welt.host.updates_soll(updates)
    os.utime(welt.paths.updates_soll, (1, 1))
    welt.host.updates_soll(updates)
    assert welt.paths.updates_soll.stat().st_mtime == 1


def test_software_results_are_sent_in_order_and_acknowledged(welt, clock):
    dateien.schreiben_json(welt.paths.software_meldungen, {"meldungen": [
        {"seq": 2, "version": "0.6.2", "result": "rollback", "reason": "ungesund"},
        {"seq": 1, "version": "0.6.1", "result": "ok", "reason": ""}]}, modus=dateien.LESBAR)
    welt.host.anzeigen(_anzeige())
    assert welt.device.ergebnisse == [("0.6.1", True, None), ("0.6.2", False, "ungesund")]
    assert json.loads(welt.paths.software_quittung.read_text()) == {"seq": 2}
    clock.advance(gh.SOFTWARE_SECONDS)
    welt.host.anzeigen(_anzeige())
    assert len(welt.device.ergebnisse) == 2  # quittiert: nichts doppelt


def test_unsent_software_results_wait_for_the_link(welt, clock):
    dateien.schreiben_json(welt.paths.software_meldungen, {"meldungen": [
        {"seq": 1, "version": "0.6.1", "result": "rollback", "reason": "server_unerreichbar"}]}, modus=dateien.LESBAR)
    welt.device.ergebnis_ok = False
    welt.host.anzeigen(_anzeige())
    assert not welt.paths.software_quittung.exists()
    welt.device.ergebnis_ok = True
    welt.host.anzeigen(_anzeige())  # binnen SOFTWARE_SECONDS: noch nicht erneut
    assert len(welt.device.ergebnisse) == 1
    clock.advance(gh.SOFTWARE_SECONDS)
    welt.host.anzeigen(_anzeige())
    assert len(welt.device.ergebnisse) == 2 and json.loads(welt.paths.software_quittung.read_text()) == {"seq": 1}


def test_software_results_go_up_once_per_seq_across_a_runtime_restart(welt, clock):
    meldungen = [{"seq": 1, "version": "0.6.1", "result": "ok", "reason": ""},
                 {"seq": 2, "version": "0.6.2", "result": "rollback", "reason": "ungesund"}]
    dateien.schreiben_json(welt.paths.software_meldungen, {"meldungen": meldungen}, modus=dateien.LESBAR)
    welt.host.anzeigen(_anzeige())
    assert [e[0] for e in welt.device.ergebnisse] == ["0.6.1", "0.6.2"]
    meldungen.append({"seq": 3, "version": "0.6.3", "result": "ok", "reason": ""})
    dateien.schreiben_json(welt.paths.software_meldungen, {"meldungen": meldungen}, modus=dateien.LESBAR)
    welt.device.ergebnis_ok = False  # Link weg: seq 3 bleibt offen
    clock.advance(gh.SOFTWARE_SECONDS)
    welt.host.anzeigen(_anzeige())
    # Neustart der Laufzeit: neuer Host und neues Geraet auf denselben Dateien
    neu = gh.GatewayDeviceHost(welt.paths, welt.mirror, host_dir=welt.host_dir, clock=clock,
                               wall=lambda: welt.wall["t"], echt=lambda: welt.wall["t"])
    geraet = FakeDevice()
    neu.verbinden(geraet)
    neu.anzeigen(_anzeige())
    clock.advance(gh.SOFTWARE_SECONDS)
    neu.anzeigen(_anzeige())
    assert geraet.ergebnisse == [("0.6.3", True, None)]
    assert json.loads(welt.paths.software_quittung.read_text()) == {"seq": 3}


def test_the_led_file_follows_the_state(welt, clock):
    welt.host.anzeigen(_anzeige("gesperrt"))
    first = json.loads(welt.paths.agent_state.read_text())
    assert first["zustand"] == "gesperrt"
    mtime = os.stat(welt.paths.agent_state).st_mtime_ns
    welt.host.anzeigen(_anzeige("gesperrt"))
    assert os.stat(welt.paths.agent_state).st_mtime_ns == mtime
    welt.host.anzeigen(_anzeige("regelt"))
    assert json.loads(welt.paths.agent_state.read_text())["zustand"] == "regelt"


def test_snapshot_has_no_claim_code_and_only_known_host_fields(welt):
    dateien.schreiben_json(welt.host_dir / "status.json", {"netz": True, "dns": False, "zeit_synchron": True, "geheim": "x"}, modus=dateien.LESBAR)
    hinweis = {"key": "gesperrt", "code": "meldung.gesperrt", "params": {}, "stufe": "rot"}
    welt.host.anzeigen(_anzeige(hinweise=(hinweis,)))
    snap = welt.host.snapshot()
    assert snap["geraet"] == "shg-aaaaaaaaaaaaaaaa" and snap["host"] == {"netz": True, "dns": False,
                                                                        "zeit_synchron": True}
    assert "ABCDEFGHIJKLMNOP" not in json.dumps(snap) and snap["hinweise"] == [hinweis]
    assert set(snap) == {"geraet", "zustand", "eingerichtet", "versionen", "server_ok", "laufzeit", "zigbee_stick", "funk", "nur_lesen",
                         "host", "hinweise", "meldungen", "konfiguration_abgelehnt"}


def test_wish_and_setpoint_source_go_to_the_device(welt):
    assert welt.host.wunsch(14.0) == 15.0 and welt.device.wuensche == [(14.0, "thermostat", None)]
    welt.host.soll_quelle_aus(True, 21.0)
    assert welt.device.aus == [(True, 21.0)]


def test_locked_the_setpoint_source_off_message_is_not_sent(welt, monkeypatch):
    """Im Nur-Lese-Betrieb regelt das Geraet nichts weiter: "Thermostat ist aus, regelt weiter" waere falsch."""
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    welt.host.soll_quelle_aus(True, 21.0)
    welt.host.soll_quelle_aus(False, None)
    assert welt.device.aus == []


def test_the_snapshot_tells_whether_the_device_only_reads(welt, monkeypatch):
    assert welt.host.snapshot()["nur_lesen"] is False
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert welt.host.snapshot()["nur_lesen"] is True


def test_the_driver_check_and_commands(welt, tmp_path):
    assert welt.host.treiber_pruefen({"treiber": {"id": "erfunden", "parameter": {}}})
    from smartheat_device.commands import CommandRegister

    register = CommandRegister(tmp_path / "reg", lambda body: True)
    welt.host.befehle_eintragen(register)
    assert {"sign_off", "inventory", "diagnostics"} <= registrierte_befehle(register)


SIM_BINDUNG = {"treiber": {"id": "simulation", "parameter": {"lever_set": "viessmann_vicare", "heizkreis": 0}}}
FUEHLER, THERMO, FERN = "0x00124b0000000001", "0x00124b0000000002", "0x00124b0000000099"


def _z2m_dazu(welt):
    from fake_z2m import FakeZigbee2Mqtt

    bus = FakeBus()
    welt.mirror = ZigbeeMirror(bus, welt.clock)
    welt.mirror.start()
    welt.host.mirror = welt.mirror
    z2m = FakeZigbee2Mqtt(bus)
    z2m.add_sensor(FUEHLER)
    z2m.add_thermostat(THERMO)
    z2m.add_ohne_definition(FERN)
    return z2m


def _funk_welt(welt):
    z2m = _z2m_dazu(welt)
    z2m.bridge(online=True)
    z2m.add_plug("0x00124b0000000003")
    return z2m


def test_snapshot_funk_lists_sensors_and_thermostats_with_quality_and_age(welt):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=120)
    welt.clock.advance(42.9)
    assert welt.host.snapshot()["funk"] == [
        {"ieee": FUEHLER, "art": "fuehler", "linkquality": 120, "alter_s": 42},
        {"ieee": THERMO, "art": "thermostat", "linkquality": None, "alter_s": None},
    ]  # Filter ist die Art (fuehler, thermostat): weder der Zwischenstecker (sonstig) noch das Geraet FERN erscheint


def _funk_replay(welt, body):
    """Spiegel auf eigenem Bus; die Meldung des Fuehlers kommt als Broker-Replay (retained) wie nach einem Neustart."""
    from fake_z2m import FakeZigbee2Mqtt

    bus = FakeBus()
    welt.mirror = ZigbeeMirror(bus, welt.clock, wall=lambda: WALL)
    welt.mirror.start()
    welt.host.mirror = welt.mirror
    z2m = FakeZigbee2Mqtt(bus)
    z2m.bridge(online=True)
    z2m.add_sensor(FUEHLER)
    bus.deliver(f"zigbee2mqtt/{FUEHLER}", body, retain=True)


@pytest.mark.parametrize("body", [
    {"linkquality": 120, "temperature": 20.0},  # ohne last_seen
    {"linkquality": 120, "last_seen": "2020-01-01T00:00:00+00:00"},  # aelter als die Frist des Spiegels
    {"linkquality": 120, "last_seen": "kaputt"},
])
def test_snapshot_funk_has_no_quality_and_no_age_for_a_replayed_message_without_fresh_last_seen(welt, body):
    _funk_replay(welt, body)
    assert welt.host.snapshot()["funk"] == [{"ieee": FUEHLER, "art": "fuehler", "linkquality": None, "alter_s": None}]


def test_snapshot_funk_takes_quality_and_age_from_a_replayed_message_with_fresh_last_seen(welt):
    _funk_replay(welt, {"linkquality": 120, "last_seen": datetime.fromtimestamp(WALL - 600, UTC).isoformat()})
    assert welt.host.snapshot()["funk"] == [{"ieee": FUEHLER, "art": "fuehler", "linkquality": 120, "alter_s": 600}]


def test_the_page_extract_carries_an_entry_from_the_mirror(welt, data_dir):
    from smartheat_gateway.diagnose import render_html, seite

    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=120)
    daten = seite(welt.host)
    assert daten["funk"][0] == {"ieee": FUEHLER, "art": "fuehler", "linkquality": 120, "alter_s": 0}
    assert "120 (gut)" in render_html(daten, "de")


def test_the_funk_error_is_logged_again_after_a_successful_read(welt, caplog, monkeypatch):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=120)
    echt = welt.mirror.devices

    def kaputt():
        raise RuntimeError("x")

    with caplog.at_level("DEBUG"):
        monkeypatch.setattr(welt.mirror, "devices", kaputt)
        welt.host.snapshot()
        welt.host.snapshot()
        assert caplog.text.count("RuntimeError") == 1
        monkeypatch.setattr(welt.mirror, "devices", echt)
        assert welt.host.snapshot()["funk"] != []
        monkeypatch.setattr(welt.mirror, "devices", kaputt)
        welt.host.snapshot()
    assert caplog.text.count("RuntimeError") == 2


@pytest.mark.parametrize("wert", [True, False, -1, 256, 300, "120", 12.5, None, [1], {"a": 1}])
def test_snapshot_funk_takes_only_an_int_in_range_as_quality(welt, wert):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=wert)
    eintrag = welt.host.snapshot()["funk"][0]
    assert eintrag["ieee"] == FUEHLER and eintrag["linkquality"] is None and eintrag["alter_s"] == 0


@pytest.mark.parametrize("wert", [0, 255])
def test_snapshot_funk_keeps_the_range_limits(welt, wert):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=wert)
    assert welt.host.snapshot()["funk"][0]["linkquality"] == wert


def test_snapshot_funk_is_empty_while_the_mirror_is_offline_or_not_ready(welt):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=120)
    z2m.bridge(online=False)
    assert welt.host.snapshot()["funk"] == []
    welt.mirror._online = None
    assert welt.host.snapshot()["funk"] == []


def test_a_failing_mirror_costs_only_funk_and_logs_the_type_once(welt, caplog, monkeypatch):
    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=120)

    def kaputt():
        raise RuntimeError("geheim-wert-7")

    monkeypatch.setattr(welt.mirror, "devices", kaputt)
    with caplog.at_level("DEBUG"):
        erste, zweite = welt.host.snapshot(), welt.host.snapshot()
    assert erste["funk"] == [] and erste["zustand"] == "startet" and erste["zigbee_stick"] is True
    assert set(erste) == set(zweite) and "geheim-wert-7" not in caplog.text
    assert caplog.text.count("RuntimeError") == 1


def test_snapshot_funk_has_at_most_32_entries(welt):
    z2m = _funk_welt(welt)
    for nummer in range(40):
        z2m.add_sensor(f"0x00124b00000001{nummer:02x}")
    assert len(welt.host.snapshot()["funk"]) == 32


def test_the_diagnostics_command_carries_funk(welt, tmp_path):
    from smartheat_device.commands import CommandRegister

    z2m = _funk_welt(welt)
    z2m.report(FUEHLER, temperature=20.0, linkquality=77)
    gesendet: list[dict] = []
    register = CommandRegister(tmp_path / "reg", lambda body: gesendet.append(body) or True, clock=welt.clock)
    welt.host.befehle_eintragen(register)
    register.empfangen({"schema": 2, "command_id": "c1", "kind": "diagnostics", "payload": {},
                        "expires_at": "2027-01-01T00:00:00+00:00"})
    ergebnis = gesendet[-1]["result"]
    assert ergebnis["funk"][0] == {"ieee": FUEHLER, "art": "fuehler", "linkquality": 77, "alter_s": 0}


def test_a_bound_thermostat_that_the_mirror_knows_as_a_sensor_is_refused(welt, caplog):
    _z2m_dazu(welt)
    with caplog.at_level("DEBUG"):
        assert welt.host.treiber_pruefen({**SIM_BINDUNG, "thermostat": FUEHLER}) == {
            "feld": "thermostat", "regel": "nicht_erlaubt"}
    assert FUEHLER not in caplog.text


def test_a_bound_thermostat_is_accepted_when_it_is_a_thermostat_unknown_undefined_or_not_bound(welt):
    _z2m_dazu(welt)
    sim = {**SIM_BINDUNG, "hebelsatz": "viessmann_vicare"}  # config_check legt den Hebelsatz des Kreises mit hinein
    assert welt.host.treiber_pruefen({**sim, "thermostat": THERMO}) is None
    assert welt.host.treiber_pruefen({**sim, "thermostat": "0x00124b00000000ee"}) is None  # unbekannt
    assert welt.host.treiber_pruefen({**sim, "thermostat": FERN}) is None  # kein definiertes Geraet
    assert welt.host.treiber_pruefen({**sim, "thermostat": None}) is None
    assert welt.host.treiber_pruefen(sim) is None


def test_the_thermostat_check_comes_before_the_driver_check(welt):
    _z2m_dazu(welt)
    kaputt = {"treiber": {"id": "erfunden", "parameter": {}}, "thermostat": FUEHLER}
    assert welt.host.treiber_pruefen(kaputt) == {"feld": "thermostat", "regel": "nicht_erlaubt"}
    assert welt.host.treiber_pruefen({**kaputt, "thermostat": THERMO}) == {"feld": "id", "regel": "unbekannt"}


def test_a_sensor_bound_as_thermostat_is_refused_by_the_config_check_as_rolle_unzulaessig(welt):
    from smartheat_core import config_check

    _z2m_dazu(welt)
    neu = konfiguration(bindung={**SIM_BINDUNG, "thermostat": FUEHLER})
    ablehnung = config_check.pruefen(neu, None, host=config_check.HOST_GATEWAY,
                                     treiber_pruefen=welt.host.treiber_pruefen)
    assert ablehnung is not None and ablehnung.grund == config_check.ROLLE_UNZULAESSIG


def test_an_unexpected_driver_error_becomes_a_rejection(welt, caplog, monkeypatch):
    # Ein Fehler, den config.treiber_pruefen nicht kennt (hier ein OverflowError aus dem Treiber): Ablehnung statt keiner
    # Antwort; im Log nur der Typname, nie der Text oder die Parameter (Regel 6).
    class Kaputt:
        IDENTITY_PARAMETERS = ()

        def __init__(self, parameter, *args, **kwargs):
            raise OverflowError(f"geheim: {parameter}")

    monkeypatch.setitem(registry.DRIVERS, "simulation", Kaputt)
    bindung = {"treiber": {"id": "simulation", "parameter": {"lever_set": "viessmann_vicare", "token": "geheim-wert-1"}}}
    details = welt.host.treiber_pruefen(bindung)
    assert details == {"feld": "parameter", "regel": "ungueltig"}
    assert "OverflowError" in caplog.text and "geheim" not in caplog.text


def test_a_failing_led_write_does_not_stop_the_software_results(welt):
    (welt.paths.agent_state / "belegt").mkdir(parents=True)  # Ziel ist ein Ordner: das Schreiben scheitert
    dateien.schreiben_json(welt.paths.software_meldungen, {"meldungen": [
        {"seq": 1, "version": "0.6.1", "result": "ok", "reason": ""}]}, modus=dateien.LESBAR)
    welt.host.anzeigen(_anzeige())
    assert welt.device.ergebnisse == [("0.6.1", True, None)]
    assert welt.host.letzte_anzeige is not None


def test_a_persistently_failing_led_write_is_logged_once_per_error_type_and_on_recovery(welt, caplog, monkeypatch):
    """Die Anzeige kommt jeden Takt: ein dauerhaft scheiternder Schreibversuch loggt nur beim Wechsel der Fehlerart
    einen ERROR und bei der Erholung eine INFO (nur Typnamen, Regel 6)."""
    fehler: list[Exception] = [OSError("platte voll")]

    def update(zustand, *, uebernommen=True):
        if fehler:
            raise fehler[0]

    monkeypatch.setattr(welt.host._datei, "update", update)
    with caplog.at_level("INFO", logger="smartheat_gateway.geraet_host"):
        for _ in range(3):
            welt.host.anzeigen(_anzeige())
        fehler[0] = PermissionError("nur lesbar")
        for _ in range(2):
            welt.host.anzeigen(_anzeige())
        fehler.clear()
        for _ in range(2):
            welt.host.anzeigen(_anzeige())
        fehler.append(OSError("wieder"))
        welt.host.anzeigen(_anzeige())
    led = [(r.levelname, r.getMessage()) for r in caplog.records if "LED-Datei" in r.getMessage()]
    assert led == [
        ("ERROR", "LED-Datei nicht geschrieben (OSError)"),
        ("ERROR", "LED-Datei nicht geschrieben (PermissionError)"),
        ("INFO", "LED-Datei wieder geschrieben"),
        ("ERROR", "LED-Datei nicht geschrieben (OSError)"),
    ]
    assert "platte voll" not in caplog.text


def test_an_operation_in_the_idle_state_is_not_posted_to_the_worker(welt, caplog):
    """Ruhezustand (IdleBridge): der Worker hat keinen Soll-Eingang; die Bedienung bleibt im Geraetekern gespeichert
    und gilt beim naechsten Start mit Regelung. Kein "Kein Handler ... verworfen" je Dokument."""
    leerlauf = RegulationWorker(clock=welt.clock)
    welt.host.bedienung_uebernommen(bedienung(21.0))  # vor dem Binden
    with caplog.at_level("WARNING"):
        welt.host.worker_binden(leerlauf, soll_eingang=False)
        welt.host.bedienung_uebernommen(bedienung(22.5))
        leerlauf.run_pending()
    assert "Kein Handler" not in caplog.text


def test_das_gateway_hat_keine_integration_und_meldet_nie_integration_veraltet():
    """Die Meldung zur veralteten Integration gibt es nur im HA-Host: das Gateway hat weder ein Lebenszeichen der
    Integration noch einen Code dafuer."""
    assert not hasattr(gh.GatewayDeviceHost, "integration_stand")
    quellen = Path(gh.__file__).parent
    assert not [p.name for p in quellen.rglob("*.py") if "integration_veraltet" in p.read_text()]


def test_das_gateway_hat_kein_ereignis_der_integration_und_meldet_nie_push_nicht_zugestellt():
    """Die Meldung zum aufgegebenen Push gibt es nur im HA-Host (Ereignis der Integration): das Gateway hat keinen
    Stand dafuer und keinen Code."""
    assert not hasattr(gh.GatewayDeviceHost, "push_stand")
    quellen = Path(gh.__file__).parent
    assert not [p.name for p in quellen.rglob("*.py") if "push_nicht_zugestellt" in p.read_text()]


# --- WLAN-Wechsel: der Host schreibt host/wlan_wechsel.json, der Container meldet jeden Wechsel einmal ---

def _wechsel(welt, zaehler):
    (welt.host_dir / gh.WECHSEL_DATEI).parent.mkdir(parents=True, exist_ok=True)
    dateien.schreiben_json(welt.host_dir / gh.WECHSEL_DATEI, {"zaehler": zaehler, "ts": "2027-01-15T07:00:00+00:00"},
                           modus=dateien.LESBAR)


def _wlan_meldungen(welt):
    return [eintrag for eintrag in welt.device.meldungen if eintrag[0] == "wlan_geaendert"]


def _neuer_host(welt, clock):
    """Neustart des Containers: neuer Geraete-Host auf demselben Datenordner und Host-Ordner."""
    host = gh.GatewayDeviceHost(welt.paths, welt.mirror, host_dir=welt.host_dir, clock=clock,
                                wall=lambda: welt.wall["t"], echt=lambda: welt.wall["t"])
    host.verbinden(welt.device)
    return host


def test_ein_wlan_wechsel_wird_einmal_gemeldet_nicht_je_takt(welt):
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == []  # keine Datei, kein Wechsel
    _wechsel(welt, 1)
    welt.host.anzeigen(_anzeige())
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == [("wlan_geaendert", meldungen.neu("meldung.wlan_geaendert"), False)]
    _wechsel(welt, 2)
    welt.host.anzeigen(_anzeige())
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 2


def test_mehrere_wechsel_zwischen_zwei_takten_sind_eine_meldung(welt):
    welt.host.anzeigen(_anzeige())  # Stand 0 ist gesehen
    _wechsel(welt, 4)
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1


def test_ein_gesehener_wechsel_wird_nach_dem_neustart_nicht_erneut_gemeldet(welt, clock):
    welt.host.anzeigen(_anzeige())
    _wechsel(welt, 1)
    welt.host.anzeigen(_anzeige())
    neu = _neuer_host(welt, clock)
    neu.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1
    _wechsel(welt, 2)
    neu.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 2


def test_ein_wechsel_vor_der_uebernahme_wird_nie_gemeldet(welt):
    """Die Einrichtung des WLANs vor der Uebernahme (oder vor einem Besitzerwechsel) ist kein "WLAN geaendert": der Stand
    gilt bei der Uebernahme als gesehen; erst der naechste Wechsel danach wird gemeldet."""
    _wechsel(welt, 1)
    for stand in ("nicht_uebernommen", None):
        welt.host.anzeigen(_anzeige("nicht_uebernommen", device_state=stand, eingerichtet=False))
    welt.host.anzeigen(_anzeige())
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == []
    _wechsel(welt, 2)
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1


def test_ohne_verbindung_des_geraetekerns_wird_der_wlan_wechsel_nachgeholt(welt):
    welt.host.anzeigen(_anzeige())  # Stand 0 ist gesehen
    _wechsel(welt, 1)
    geraet, welt.host.device = welt.host.device, None
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == []
    welt.host.verbinden(geraet)
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1


def test_bei_sperre_wird_der_wlan_wechsel_trotzdem_gemeldet(welt, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    welt.host.anzeigen(_anzeige("gesperrt"))
    _wechsel(welt, 1)
    welt.host.anzeigen(_anzeige("gesperrt"))
    assert len(_wlan_meldungen(welt)) == 1


@pytest.mark.parametrize("inhalt", ['{"zaehler": -1}', '{"zaehler": "3"}', '{"zaehler": 2.5}', '{"zaehler": true}',
                                    '{"zaehler": null}', '{"ts": "x"}', "[1]", "kaputt{", ""])
def test_ein_ungueltiger_inhalt_der_wechseldatei_wird_ignoriert(welt, inhalt):
    (welt.host_dir / gh.WECHSEL_DATEI).parent.mkdir(parents=True, exist_ok=True)
    (welt.host_dir / gh.WECHSEL_DATEI).write_text(inhalt)
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == []


def test_ein_anderer_zaehler_als_gesehen_wird_gemeldet_auch_ein_kleinerer(welt):
    """Verliert der Host die Datei, beginnt sein Zaehler wieder bei 0: jede Abweichung ist ein Wechsel."""
    welt.host.anzeigen(_anzeige())
    _wechsel(welt, 5)
    welt.host.anzeigen(_anzeige())
    _wechsel(welt, 1)  # Host-Datei verloren, der naechste Wechsel zaehlt wieder ab 1
    welt.host.anzeigen(_anzeige())
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 2


@pytest.mark.parametrize("inhalt", [None, "kaputt{", '{"zaehler": -1}'])
def test_ein_fehlender_oder_unlesbarer_gesehen_stand_uebernimmt_den_aktuellen_ohne_meldung(welt, inhalt):
    welt.paths.wlan_gesehen.parent.mkdir(parents=True, exist_ok=True)
    if inhalt is not None:
        welt.paths.wlan_gesehen.write_text(inhalt)
    _wechsel(welt, 7)
    welt.host.anzeigen(_anzeige())
    assert _wlan_meldungen(welt) == []
    assert dateien.lesen_json(welt.paths.wlan_gesehen) == {"zaehler": 7}
    _wechsel(welt, 8)
    welt.host.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1


def test_ohne_wechseldatei_und_ohne_gesehen_stand_gilt_null_als_gesehen(welt, clock):
    welt.host.anzeigen(_anzeige())
    assert dateien.lesen_json(welt.paths.wlan_gesehen) == {"zaehler": 0}
    neu = _neuer_host(welt, clock)
    _wechsel(welt, 1)  # nach dem Neustart: der Stand 0 blieb auf der Platte, der erste Wechsel wird gemeldet
    neu.anzeigen(_anzeige())
    assert len(_wlan_meldungen(welt)) == 1


# --- Frische-Warnung des Updaters: updates_veraltet.json wird zur Meldung des Geraets ---

def _frische(welt, inhalt) -> None:
    dateien.schreiben_json(welt.paths.updates_veraltet, inhalt, modus=dateien.LESBAR)


def _frische_meldungen(welt) -> list:
    return [eintrag for eintrag in welt.device.meldungen if eintrag[0] == "updates_veraltet"]


def _takt(welt, clock) -> None:
    clock.advance(gh.SOFTWARE_SECONDS)
    welt.host.anzeigen(_anzeige())


@pytest.mark.parametrize("grund", ["ablauf", "kein_angebot"])
def test_a_valid_staleness_file_shows_the_orange_message_once(welt, clock, grund):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": grund}, "stufe": "orange"}})
    welt.host.anzeigen(_anzeige())
    erwartet = meldungen.neu("meldung.updates_veraltet", grund=grund)
    assert erwartet.stufe == "orange"
    assert _frische_meldungen(welt) == [("updates_veraltet", erwartet, True)]
    _takt(welt, clock)
    _takt(welt, clock)
    assert len(_frische_meldungen(welt)) == 1  # gleicher Inhalt: keine zweite Sendung


def test_a_changed_reason_replaces_the_open_message(welt, clock):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    welt.host.anzeigen(_anzeige())
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "kein_angebot"}}})
    _takt(welt, clock)
    assert _frische_meldungen(welt) == [
        ("updates_veraltet", meldungen.neu("meldung.updates_veraltet", grund="ablauf"), True),
        ("updates_veraltet", meldungen.neu("meldung.updates_veraltet", grund="kein_angebot"), True)]


@pytest.mark.parametrize("weg", ["null", "fehlt", "kaputt"])
def test_the_message_is_withdrawn_when_the_file_has_no_valid_warning_any_more(welt, clock, weg):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    welt.host.anzeigen(_anzeige())
    if weg == "null":
        _frische(welt, {"meldung": None})
    elif weg == "fehlt":
        welt.paths.updates_veraltet.unlink()
    else:
        welt.paths.updates_veraltet.write_text("{kaputt")
    _takt(welt, clock)
    # geschlossen wird mit der zuletzt offenen Meldung des keys
    assert _frische_meldungen(welt)[-1] == (
        "updates_veraltet", meldungen.neu("meldung.updates_veraltet", grund="ablauf"), False)
    assert len(_frische_meldungen(welt)) == 2
    _takt(welt, clock)
    assert len(_frische_meldungen(welt)) == 2  # nichts offen: nicht noch einmal schliessen


FALSCHE_FRISCHE = [
    {"meldung": {"code": "meldung.nur_lesen", "params": {"grund": "ablauf"}}},
    {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "boese"}}},
    {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": ["ablauf"]}}},
    {"meldung": {"code": "meldung.updates_veraltet", "params": {}}},
    {"meldung": {"code": "meldung.updates_veraltet", "params": "ablauf"}},
    {"meldung": {"code": ["meldung.updates_veraltet"], "params": {"grund": "ablauf"}}},
    {"meldung": "meldung.updates_veraltet"},
    {"meldung": []},
    {"andere": 1},
    ["meldung"],
    "ablauf",
    7,
    {"meldung": {"code": "meldung.nur_lesen", "params": {"grund": "Hallo"}, "text": "Hallo"}},
]


def _frische_warnungen(caplog) -> list[str]:
    return [satz.getMessage() for satz in caplog.records if satz.getMessage().startswith("Frische-Datei")]


@pytest.mark.parametrize("inhalt", FALSCHE_FRISCHE)
def test_a_foreign_or_malformed_staleness_file_shows_nothing_and_logs_no_content(welt, clock, caplog, inhalt):
    _frische(welt, inhalt)
    with caplog.at_level(logging.DEBUG):
        welt.host.anzeigen(_anzeige())
        _takt(welt, clock)
    assert _frische_meldungen(welt) == []
    for inhalt_wort in ("boese", "nur_lesen", "Hallo", "ablauf", "meldung.updates_veraltet"):
        assert inhalt_wort not in caplog.text
    assert len(_frische_warnungen(caplog)) == 1


@pytest.mark.parametrize("lage", ["fremd", "kaputt"])
def test_an_invalid_staleness_file_is_warned_about_once_per_situation_not_per_cycle(welt, clock, caplog, lage):
    if lage == "fremd":
        _frische(welt, {"meldung": {"code": "meldung.nur_lesen", "params": {"grund": "ablauf"}}})
    else:
        dateien.schreiben_text(welt.paths.updates_veraltet, '{"meldung": "Hallo ablauf', modus=dateien.LESBAR)
    with caplog.at_level(logging.DEBUG):
        welt.host.anzeigen(_anzeige())
        _takt(welt, clock)
        _takt(welt, clock)
        assert len(_frische_warnungen(caplog)) == 1
        _frische(welt, {"meldung": None})  # gueltig: die Lage ist vorbei
        _takt(welt, clock)
        welt.paths.updates_veraltet.write_text("{")  # neue ungueltige Lage: wieder genau eine Warnung
        _takt(welt, clock)
        _takt(welt, clock)
    assert len(_frische_warnungen(caplog)) == 2
    assert "Hallo" not in caplog.text and "ablauf" not in caplog.text
    assert _frische_meldungen(welt) == []


def test_a_broken_staleness_file_closes_an_open_message_like_a_foreign_one(welt, clock):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    welt.host.anzeigen(_anzeige())
    welt.paths.updates_veraltet.write_text("")  # leere Datei: lesen_json liefert None, die Datei existiert
    _takt(welt, clock)
    assert _frische_meldungen(welt)[-1][2] is False


def test_an_unexpected_exception_in_the_staleness_reader_never_stops_the_cycle(welt, clock, caplog, monkeypatch):
    def kaputt(raw):
        raise RecursionError("Hallo")

    monkeypatch.setattr(welt.host, "_frische_lesen", kaputt)
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    with caplog.at_level(logging.DEBUG):
        welt.host.anzeigen(_anzeige())
        _takt(welt, clock)
        _takt(welt, clock)
    assert _frische_meldungen(welt) == []
    treffer = [satz.getMessage() for satz in caplog.records if "nicht abgeglichen" in satz.getMessage()]
    assert treffer == ["Frische-Meldung nicht abgeglichen (RecursionError)"]
    monkeypatch.undo()
    _takt(welt, clock)  # der Takt laeuft weiter: die gueltige Datei wird danach gelesen
    assert len(_frische_meldungen(welt)) == 1


def test_the_level_comes_from_the_catalog_never_from_the_file(welt):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf", "text": "Hallo"},
                                "stufe": "rot", "text": "Hallo"}})
    welt.host.anzeigen(_anzeige())
    assert _frische_meldungen(welt) == [
        ("updates_veraltet", meldungen.neu("meldung.updates_veraltet", grund="ablauf"), True)]
    assert _frische_meldungen(welt)[0][1].stufe == "orange"


def test_an_open_message_is_withdrawn_when_the_file_turns_foreign(welt, clock):
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    welt.host.anzeigen(_anzeige())
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "boese"}}})
    _takt(welt, clock)
    assert _frische_meldungen(welt)[-1][2] is False


def test_the_staleness_file_is_read_in_the_cycle_of_the_software_bridge(welt, clock):
    welt.host.anzeigen(_anzeige())
    _frische(welt, {"meldung": {"code": "meldung.updates_veraltet", "params": {"grund": "ablauf"}}})
    welt.host.anzeigen(_anzeige())
    assert _frische_meldungen(welt) == []  # binnen SOFTWARE_SECONDS noch nicht
    _takt(welt, clock)
    assert len(_frische_meldungen(welt)) == 1
