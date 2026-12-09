import json
import logging
import os
import stat
import subprocess
import threading
import time

import pytest

from smartheat_host import hoststatus

ROUTE_WITH_DEFAULT = "Iface\tDestination\tGateway\nwlan0\t00000000\t0102A8C0\n"
ROUTE_WITHOUT = "Iface\tDestination\tGateway\nwlan0\t0002A8C0\t00000000\n"


def test_collect_all_good(tmp_path):
    (tmp_path / "route").write_text(ROUTE_WITH_DEFAULT)
    (tmp_path / "synchronized").write_text("")
    data = hoststatus.collect(route_file=tmp_path / "route", resolve=lambda host, port: [("x",)],
                              api_host="api.example.test", sync_flag=tmp_path / "synchronized",
                              timedatectl=lambda: None)
    assert (data["netz"], data["dns"], data["zeit_synchron"]) == (True, True, True)
    assert isinstance(data["ts"], str)


def test_collect_all_bad(tmp_path):
    (tmp_path / "route").write_text(ROUTE_WITHOUT)

    def fail(host, port):
        raise OSError("dns")

    data = hoststatus.collect(route_file=tmp_path / "route", resolve=fail, api_host="api.example.test",
                              sync_flag=tmp_path / "fehlt", timedatectl=lambda: False)
    assert (data["netz"], data["dns"], data["zeit_synchron"]) == (False, False, False)


def test_missing_route_file_means_no_network(tmp_path):
    data = hoststatus.collect(route_file=tmp_path / "fehlt", resolve=lambda h, p: [("x",)], api_host=None,
                              sync_flag=tmp_path / "fehlt", timedatectl=lambda: None)
    assert data["netz"] is False and data["zeit_synchron"] is False


def test_timedatectl_is_the_fallback(tmp_path):
    (tmp_path / "route").write_text(ROUTE_WITH_DEFAULT)
    data = hoststatus.collect(route_file=tmp_path / "route", resolve=lambda h, p: [("x",)], api_host=None,
                              sync_flag=tmp_path / "fehlt", timedatectl=lambda: True)
    assert data["zeit_synchron"] is True and data["dns"] is False  # ohne Host kein DNS-Test


def test_fields_are_the_ones_the_runtime_reads(tmp_path):
    from smartheat_gateway.geraet_host import HOST_FIELDS

    data = hoststatus.collect(route_file=tmp_path / "fehlt", resolve=lambda h, p: [], api_host=None,
                              sync_flag=tmp_path / "fehlt", timedatectl=lambda: None)
    assert set(HOST_FIELDS) <= set(data)


def test_write_is_atomic_and_readable(tmp_path):
    hoststatus.write(tmp_path / "host" / "status.json", {"netz": True, "dns": True, "zeit_synchron": True, "ts": "t"})
    assert json.loads((tmp_path / "host" / "status.json").read_text())["netz"] is True
    assert stat.S_IMODE((tmp_path / "host" / "status.json").stat().st_mode) == 0o644  # Laufzeit (uid 1000) muss lesen
    assert not list((tmp_path / "host").glob("*.tmp"))


def test_haengendes_dns_haelt_collect_nicht_laenger_als_die_frist_auf(tmp_path):
    frei = threading.Event()
    aufrufe = []

    def haengt(host, port):
        aufrufe.append(host)
        frei.wait(5)
        return [("x",)]

    aufloeser = hoststatus.Aufloeser(haengt, frist=0.05)
    start = time.monotonic()
    for _ in range(2):  # beim zweiten Mal haengt der erste Aufruf noch: kein neuer Thread
        data = hoststatus.collect(route_file=tmp_path / "fehlt", resolve=aufloeser, api_host="api.example.test",
                                  sync_flag=tmp_path / "fehlt", timedatectl=lambda: None)
        assert data["dns"] is False
    frei.set()
    assert time.monotonic() - start < 1 and len(aufrufe) == 1


def test_aufloeser_liefert_das_ergebnis_und_reicht_fehler_weiter():
    assert hoststatus.Aufloeser(lambda h, p: [("x",)], frist=1)("h", 443) == [("x",)]

    def fail(host, port):
        raise OSError("dns")

    with pytest.raises(OSError):
        hoststatus.Aufloeser(fail, frist=1)("h", 443)


def test_write_auf_schreibgeschuetztem_ordner_wirft_nicht(tmp_path, caplog):
    ordner = tmp_path / "ro"
    ordner.mkdir()
    ordner.chmod(0o500)
    try:
        if os.access(ordner, os.W_OK):
            pytest.skip("laeuft als root")
        with caplog.at_level(logging.WARNING):
            hoststatus.write(ordner / "host" / "status.json", {"netz": True})
    finally:
        ordner.chmod(0o700)
    assert "PermissionError" in caplog.text and str(tmp_path) not in caplog.text


def test_firewall_feld_kommt_aus_dem_injizierten_aufruf(tmp_path):
    def feld(wert):
        return hoststatus.collect(route_file=tmp_path / "fehlt", resolve=lambda h, p: [], api_host=None,
                                  sync_flag=tmp_path / "fehlt", timedatectl=lambda: None, firewall=lambda: wert)["firewall"]

    assert feld(True) is True and feld(False) is False and feld(None) is None


def test_firewall_zustand_aus_systemctl(monkeypatch):
    def fake(zustand, rc=0):
        def run(cmd, **kw):
            assert cmd == ["systemctl", "show", "smartheat-firewall.service", "-p", "ActiveState", "--value"]
            return subprocess.CompletedProcess(cmd, rc, stdout=zustand + "\n", stderr="")
        return run

    for zustand, erwartet in (("active", True), ("failed", False), ("inactive", None), ("activating", None)):
        monkeypatch.setattr(hoststatus.subprocess, "run", fake(zustand))
        assert hoststatus._firewall() is erwartet
    monkeypatch.setattr(hoststatus.subprocess, "run", fake("active", rc=1))
    assert hoststatus._firewall() is None

    def kaputt(cmd, **kw):
        raise OSError("weg")

    monkeypatch.setattr(hoststatus.subprocess, "run", kaputt)
    assert hoststatus._firewall() is None
