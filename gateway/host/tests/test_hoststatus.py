import json
import logging
import os
import socket
import stat
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from smartheat_host import hoststatus

ROUTE_WITH_DEFAULT = "Iface\tDestination\tGateway\nwlan0\t00000000\t0102A8C0\n"
ROUTE_WITHOUT = "Iface\tDestination\tGateway\nwlan0\t0002A8C0\t00000000\n"
BOOT = "0f0e0d0c-0b0a-4908-8706-050403020100"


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


def _collect(tmp_path, resolve, api_host="api.example.test"):
    return hoststatus.collect(route_file=tmp_path / "fehlt", resolve=resolve, api_host=api_host,
                              sync_flag=tmp_path / "fehlt", timedatectl=lambda: None)


def _wirf(fehler):
    def resolve(host, port):
        raise fehler
    return resolve


def test_dns_fehler_ist_immer_da_und_ohne_fehler_none(tmp_path):
    data = _collect(tmp_path, lambda h, p: [("x",)])
    assert data["dns"] is True and data["dns_fehler"] is None
    data = _collect(tmp_path, lambda h, p: [])  # leere Antwort: kein Treffer, aber auch kein Fehler
    assert data["dns"] is False and data["dns_fehler"] is None


@pytest.mark.parametrize(("fehler", "code"), [(TimeoutError("haengt"), "frist"), (socket.gaierror(-2, "x"), "aufloesung"),
                                              (OSError("sonst"), "fehler"), (ConnectionResetError("x"), "fehler")])
def test_dns_fehler_unterscheidet_frist_aufloesung_und_sonstiges(tmp_path, fehler, code):
    data = _collect(tmp_path, _wirf(fehler))
    assert data["dns"] is False and data["dns_fehler"] == code


def test_ohne_api_host_ist_dns_fehler_kein_host(tmp_path):
    data = _collect(tmp_path, lambda h, p: [("x",)], api_host=None)
    assert data["dns"] is False and data["dns_fehler"] == "kein_host"


def test_haengendes_dns_ist_die_frist(tmp_path):
    frei = threading.Event()
    aufloeser = hoststatus.Aufloeser(lambda h, p: frei.wait(5), frist=0.05)
    try:
        assert _collect(tmp_path, aufloeser)["dns_fehler"] == "frist"
    finally:
        frei.set()


def test_dns_fehler_enthaelt_nie_den_text_des_fehlers(tmp_path):
    data = _collect(tmp_path, _wirf(OSError("api.example.test geheim")))
    assert "geheim" not in json.dumps(data) and "api.example.test" not in json.dumps(data)


def test_die_leser_ignorieren_das_fremde_feld_dns_fehler(tmp_path):
    from datetime import UTC, datetime

    from smartheat_gateway.geraet_host import HOST_FIELDS
    from smartheat_host import updater

    assert "dns_fehler" not in HOST_FIELDS and HOST_FIELDS == ("netz", "dns", "zeit_synchron")
    (tmp_path / "synchronized").write_text("")
    data = hoststatus.collect(route_file=tmp_path / "fehlt", resolve=_wirf(socket.gaierror(-2, "x")),
                              api_host="api.example.test", sync_flag=tmp_path / "synchronized",
                              timedatectl=lambda: None)
    assert data["dns_fehler"] == "aufloesung"
    status = tmp_path / "host" / "status.json"
    hoststatus.write(status, data)
    assert updater.zeit_aus_status(status) is not None  # liest nur zeit_synchron und ts
    assert abs(datetime.now(UTC) - updater.zeit_aus_status(status)) .total_seconds() < 5
    assert {k: data[k] for k in HOST_FIELDS} == {"netz": False, "dns": False, "zeit_synchron": True}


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


def _diag(tmp_path, **kw):
    kw.setdefault("route_file", tmp_path / "fehlt")
    kw.setdefault("stick_pfad", tmp_path / "zigbee")
    kw.setdefault("wlan_datei", tmp_path / "led_wlan.json")
    kw.setdefault("temperatur_datei", tmp_path / "temp")
    kw.setdefault("hwmon_ordner", tmp_path / "hwmon")
    kw.setdefault("boot_id", lambda: BOOT)
    kw.setdefault("statvfs", _statvfs(1000))  # fest: der echte Platz aendert sich zwischen zwei Aufrufen
    return hoststatus.diag_geraet(tmp_path, **kw)


def _hwmon(tmp_path, nummer=3, name="rpi_volt", alarm="0"):
    ordner = tmp_path / "hwmon" / f"hwmon{nummer}"
    ordner.mkdir(parents=True, exist_ok=True)
    (ordner / "name").write_text(name + "\n")
    if alarm is not None:
        (ordner / "in0_lcrit_alarm").write_text(alarm + "\n")
    return ordner


def _statvfs(bavail, frsize=4096):
    return lambda pfad: SimpleNamespace(f_bavail=bavail, f_frsize=frsize)


def test_diag_geraet_hat_genau_die_felder_led_stick_netzweg_und_rechner(tmp_path):
    assert set(_diag(tmp_path)) == {"led", "stick", "netzweg", "rechner"}


def test_rechner_ohne_jede_quelle_hat_nur_den_platz_und_die_felder_fehlen_einzeln(tmp_path):
    assert set(_diag(tmp_path)["rechner"]) == {"boot", "platz_frei_mib"}  # Temperatur und Spannung sind nicht messbar

    def kaputt(pfad):
        raise OSError("weg")
    assert _diag(tmp_path, statvfs=kaputt)["rechner"] == {"boot": BOOT}


def test_rechner_alle_felder_gut(tmp_path):
    (tmp_path / "temp").write_text("46300\n")
    _hwmon(tmp_path)
    assert _diag(tmp_path, statvfs=_statvfs(2048))["rechner"] == {"boot": BOOT, "platz_frei_mib": 8, "temperatur_c": 46,
                                                                  "unterspannung": False}


def test_rechner_traegt_die_boot_id_des_messens_und_laesst_sie_bei_fehler_weg(tmp_path):
    assert _diag(tmp_path)["rechner"]["boot"] == BOOT

    def kaputt():
        raise OSError("weg")
    assert "boot" not in _diag(tmp_path, boot_id=kaputt)["rechner"]
    assert "boot" not in _diag(tmp_path, boot_id=lambda: "")["rechner"]
    assert "platz_frei_mib" in _diag(tmp_path, boot_id=kaputt)["rechner"]  # nur dieses Feld fehlt


def test_rechner_platz_ist_f_bavail_abgerundet(tmp_path):
    assert _diag(tmp_path, statvfs=_statvfs(300, 4096))["rechner"]["platz_frei_mib"] == 1  # 1,17 MiB
    assert _diag(tmp_path, statvfs=_statvfs(255, 4096))["rechner"]["platz_frei_mib"] == 0
    echt = hoststatus.rechner(tmp_path, temperatur_datei=tmp_path / "temp", hwmon_ordner=tmp_path / "hwmon")
    assert isinstance(echt["platz_frei_mib"], int) and echt["platz_frei_mib"] >= 0  # echtes statvfs auf tmp_path


@pytest.mark.parametrize("text, soll", [("46300", 46), ("46500", 46), ("46501", 47), ("-40000", -40), ("125000\n", 125)])
def test_rechner_temperatur_in_milligrad_gerundet(tmp_path, text, soll):
    (tmp_path / "temp").write_text(text)
    assert _diag(tmp_path)["rechner"]["temperatur_c"] == soll


@pytest.mark.parametrize("text", ["", "heiss", "46.3", "\x00\xff", "9" * 400])
def test_rechner_kaputte_temperatur_laesst_nur_dieses_feld_weg(tmp_path, text):
    (tmp_path / "temp").write_text(text)
    _hwmon(tmp_path)
    rechner = _diag(tmp_path)["rechner"]
    assert "temperatur_c" not in rechner and rechner["unterspannung"] is False and "platz_frei_mib" in rechner


def test_rechner_temperatur_datei_ist_ein_ordner_laesst_das_feld_weg(tmp_path):
    (tmp_path / "temp").mkdir()
    assert "temperatur_c" not in _diag(tmp_path)["rechner"]


def test_rechner_hwmon_wird_ueber_den_namen_gefunden_nicht_ueber_die_nummer(tmp_path):
    _hwmon(tmp_path, 0, name="cpu_thermal", alarm="1")  # fremder Sensor mit gleicher Datei: darf nicht zaehlen
    _hwmon(tmp_path, 7, name="rpi_volt", alarm="0")
    assert _diag(tmp_path)["rechner"]["unterspannung"] is False
    _hwmon(tmp_path, 7, name="rpi_volt", alarm="1")
    assert _diag(tmp_path)["rechner"]["unterspannung"] is True


@pytest.mark.parametrize("alarm", [None, "", "2", "ja"])
def test_rechner_ohne_lesbaren_alarm_fehlt_die_unterspannung(tmp_path, alarm):
    _hwmon(tmp_path, alarm=alarm)
    assert "unterspannung" not in _diag(tmp_path)["rechner"]


def test_rechner_ohne_den_spannungssensor_fehlt_die_unterspannung(tmp_path):
    _hwmon(tmp_path, name="cpu_thermal")
    assert "unterspannung" not in _diag(tmp_path)["rechner"]
    assert "unterspannung" not in _diag(tmp_path, hwmon_ordner=tmp_path / "gibt-es-nicht")["rechner"]


def test_unterspannung_bleibt_im_merker_bis_zum_neustart_des_dienstes(tmp_path):
    merker = hoststatus.Unterspannung()
    _hwmon(tmp_path, alarm="0")
    assert _diag(tmp_path, merker=merker)["rechner"]["unterspannung"] is False
    _hwmon(tmp_path, alarm="1")
    assert _diag(tmp_path, merker=merker)["rechner"]["unterspannung"] is True
    _hwmon(tmp_path, alarm="0")
    assert _diag(tmp_path, merker=merker)["rechner"]["unterspannung"] is True  # bleibt
    _hwmon(tmp_path, alarm=None)
    (tmp_path / "hwmon" / "hwmon3" / "in0_lcrit_alarm").unlink(missing_ok=True)
    assert _diag(tmp_path, merker=merker)["rechner"]["unterspannung"] is True  # auch wenn die Datei verschwindet
    assert _diag(tmp_path, merker=hoststatus.Unterspannung())["rechner"].get("unterspannung") is None  # neuer Dienst: frisch


def test_ohne_merker_gilt_nur_der_wert_des_takts(tmp_path):
    _hwmon(tmp_path, alarm="1")
    assert _diag(tmp_path)["rechner"]["unterspannung"] is True
    _hwmon(tmp_path, alarm="0")
    assert _diag(tmp_path)["rechner"]["unterspannung"] is False


def test_takt_reicht_denselben_merker_durch_alle_takte(tmp_path, monkeypatch):
    gesehen = []
    monkeypatch.setattr(hoststatus, "diag_geraet", lambda root, **kw: gesehen.append(kw["merker"]) or {})
    monkeypatch.setattr(hoststatus, "collect", lambda **kw: {"netz": True})
    merker = hoststatus.Unterspannung()
    hoststatus.takt(tmp_path, None, merker)
    hoststatus.takt(tmp_path, None, merker)
    assert gesehen == [merker, merker]


def test_diag_geraet_led_ist_das_soll_der_led(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "agent_state.json").write_text(json.dumps({"zustand": "regelt"}))
    assert _diag(tmp_path)["led"] == "regelt"
    (tmp_path / "led_wlan.json").write_text(json.dumps({"hotspot_offen": True}))
    assert _diag(tmp_path)["led"] == "hotspot_offen"


def test_diag_geraet_led_ohne_stand_ist_ein_muster_der_led(tmp_path):
    from smartheat_host import led

    assert _diag(tmp_path)["led"] in led.MUSTER


def test_diag_geraet_stick_ok_fehlt_unbekannt(tmp_path, monkeypatch):
    assert _diag(tmp_path)["stick"] == "fehlt"
    (tmp_path / "zigbee").write_text("")
    assert _diag(tmp_path)["stick"] == "ok"
    (tmp_path / "zigbee").unlink()
    (tmp_path / "zigbee").symlink_to(tmp_path / "ttyACM0")  # Link ohne Ziel: Stick weg
    assert _diag(tmp_path)["stick"] == "fehlt"

    (tmp_path / "zigbee").unlink()
    (tmp_path / "zigbee").symlink_to(tmp_path / "zigbee")  # Linkschleife: stat scheitert mit ELOOP, nicht mit "fehlt"
    assert _diag(tmp_path)["stick"] == "unbekannt"


def test_diag_geraet_netzweg_kommt_aus_der_standardroute(tmp_path):
    route = tmp_path / "route"
    route.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                     "eth0\t00000000\t0102A8C0\t0003\t0\t0\t100\t00000000\n")
    assert _diag(tmp_path, route_file=route)["netzweg"] == "kabel"
    assert _diag(tmp_path)["netzweg"] == "unbekannt"


def test_diag_geraet_nennt_nur_codes(tmp_path):
    (tmp_path / "zigbee").write_text("")
    text = json.dumps(_diag(tmp_path))
    assert str(tmp_path) not in text


def test_takt_schreibt_status_auch_wenn_diag_geraet_beliebig_wirft(tmp_path, monkeypatch):
    def kaputt(root, **kw):
        raise RuntimeError("geheim")

    monkeypatch.setattr(hoststatus, "diag_geraet", kaputt)
    monkeypatch.setattr(hoststatus, "collect", lambda **kw: {"netz": True})
    hoststatus.takt(tmp_path, None)
    assert json.loads((tmp_path / "host" / "status.json").read_text()) == {"netz": True}
    assert not (tmp_path / "host" / "diag-geraet.json").exists()


def test_takt_loggt_beim_diag_fehler_nur_den_typnamen(tmp_path, monkeypatch, caplog):
    def kaputt(root, **kw):
        raise RuntimeError("geheim")

    monkeypatch.setattr(hoststatus, "diag_geraet", kaputt)
    monkeypatch.setattr(hoststatus, "collect", lambda **kw: {"netz": True})
    with caplog.at_level(logging.WARNING):
        hoststatus.takt(tmp_path, None)
    assert "RuntimeError" in caplog.text and "geheim" not in caplog.text


def test_takt_schreibt_beide_dateien(tmp_path, monkeypatch):
    monkeypatch.setattr(hoststatus, "diag_geraet", lambda root, **kw: {"led": "x", "stick": "ok", "netzweg": "kabel"})
    monkeypatch.setattr(hoststatus, "collect", lambda **kw: {"netz": True})
    hoststatus.takt(tmp_path, None)
    assert json.loads((tmp_path / "host" / "diag-geraet.json").read_text())["stick"] == "ok"


def test_write_nennt_beim_fehlschlag_den_richtigen_dateinamen_ohne_pfad(tmp_path, caplog):
    ordner = tmp_path / "ro"
    ordner.mkdir()
    ordner.chmod(0o500)
    try:
        if os.access(ordner, os.W_OK):
            pytest.skip("laeuft als root")
        with caplog.at_level(logging.WARNING):
            hoststatus.write(ordner / "host" / "diag-geraet.json", {"led": "x"})
    finally:
        ordner.chmod(0o700)
    assert "diag-geraet.json nicht geschrieben" in caplog.text and str(tmp_path) not in caplog.text


def test_die_diagnosedatei_liegt_lesbar_im_hostordner(tmp_path):
    ziel = tmp_path / "host" / "diag-geraet.json"
    hoststatus.write(ziel, _diag(tmp_path))
    assert json.loads(ziel.read_text()) == _diag(tmp_path)
    assert stat.S_IMODE(ziel.stat().st_mode) == 0o644

