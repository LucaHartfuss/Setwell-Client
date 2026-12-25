"""Marker der Schreibsperre im Host: Anlegen unter der Sperre, Entfernen nach dem Neumerken, Verhalten bei Dateifehlern.
Der Marker ist nur eine Vormerkung: ein Fehler wirft nicht, er wird ohne Pfad gewarnt."""
import logging

from configs import konfiguration
from fakes import FakeBus
from geraet_fakes import geraet_fuer

from smartheat_gateway import betriebsart
from smartheat_gateway.host import GatewayHost
from smartheat_gateway.paths import Paths
from smartheat_gateway.zigbee import ZigbeeMirror


def _host_mit_marker(data_dir, clock):
    paths = Paths(data_dir)
    mirror = ZigbeeMirror(FakeBus(), clock)
    mirror.start()
    host = GatewayHost(paths, FakeBus(), mirror, geraet_fuer(paths, mirror, konfiguration()), clock=clock,
                       driver_threads=False, devices_wait_seconds=0.1)
    return host, paths.ursprung_marker(host.kreis)


def test_under_the_lock_ursprung_offen_creates_the_marker_and_answers_false(data_dir, clock, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    host, marker = _host_mit_marker(data_dir, clock)
    assert host.ursprung_offen() is False
    assert marker.exists()


def test_under_the_lock_an_unwritable_marker_location_does_not_raise(data_dir, clock, monkeypatch, caplog):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    host, marker = _host_mit_marker(data_dir, clock)
    marker.parent.parent.mkdir(parents=True, exist_ok=True)
    marker.parent.write_text("kein Verzeichnis")  # mkdir scheitert mit FileExistsError
    with caplog.at_level(logging.WARNING):
        assert host.ursprung_offen() is False
    assert "Marker der Schreibsperre nicht gesetzt (FileExistsError)" in caplog.text
    assert str(data_dir) not in caplog.text


def test_without_the_lock_ursprung_offen_follows_the_marker(data_dir, clock):
    host, marker = _host_mit_marker(data_dir, clock)
    assert host.ursprung_offen() is False
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert host.ursprung_offen() is True
    assert marker.exists(), "Abfragen entfernt den Marker nicht"


def test_ursprung_erledigt_removes_the_marker_and_tolerates_a_missing_one(data_dir, clock):
    host, marker = _host_mit_marker(data_dir, clock)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    host.ursprung_erledigt()
    assert not marker.exists()
    host.ursprung_erledigt()


def test_ursprung_erledigt_survives_a_marker_that_cannot_be_removed(data_dir, clock, caplog):
    host, marker = _host_mit_marker(data_dir, clock)
    marker.mkdir(parents=True)  # ein Verzeichnis statt der Datei: unlink wirft OSError
    with caplog.at_level(logging.WARNING):
        host.ursprung_erledigt()
    assert marker.is_dir()
    assert "Marker der Schreibsperre nicht entfernt (" in caplog.text
    assert str(data_dir) not in caplog.text
