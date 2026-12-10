"""Ferndiagnose am Gateway: die Host-Dateien (`wlan/diag-wlan.json`, `diag-geraet.json`, `diag-start.json`) werden zu
`rechner`, `diagnose` und `startbericht` des Vertrags. Jeder Fehler (fehlende, kaputte, fremde, zu grosse Datei) laesst
nur das Feld weg oder macht den Code `unbekannt`, nie eine Ausnahme."""
import json
from pathlib import Path

import pytest
from fakes import FakeBus

from smartheat_device import nachrichten, wire
from smartheat_gateway import ferndiagnose, geraet_host
from smartheat_gateway.ferndiagnose import Ferndiagnose
from smartheat_gateway.paths import Paths
from smartheat_gateway.zigbee import ZigbeeMirror

BOOT = "0f0e0d0c-0b0a-4908-8706-050403020100"


def _schreiben(host_dir: Path, name: str, inhalt) -> None:
    pfad = host_dir / name
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text(inhalt if isinstance(inhalt, str) else json.dumps(inhalt))


def _lauf(tmp_path, boot=BOOT) -> tuple[Ferndiagnose, Path]:
    return Ferndiagnose(tmp_path, boot_id=lambda: boot), tmp_path


WLAN = {"wlan_versuche": 7, "wlan_fehlschlaege": 2, "wlan_anstoesse": 1, "hotspot_oeffnungen": 3,
        "wlan_grund": "netz_fehlt", "hotspot_grund": "einrichtung"}
GERAET = {"led": "regelt", "stick": "ok", "netzweg": "kabel"}


def test_die_dateien_werden_zur_diagnose_des_vertrags(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", WLAN)
    _schreiben(host, "diag-geraet.json", GERAET)
    diagnose = fern.diagnose()
    assert diagnose == {**WLAN, **GERAET}
    assert nachrichten.diagnose(diagnose)  # und der Vertrag nimmt sie an


def test_ohne_dateien_keine_angabe(tmp_path):
    fern, _ = _lauf(tmp_path)
    assert fern.rechner() is None and fern.diagnose() is None and fern.startbericht() is None


def test_fehlende_gruende_bleiben_weg_nur_vorhandene_felder(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", {"wlan_versuche": 1})
    assert fern.diagnose() == {"wlan_versuche": 1}


@pytest.mark.parametrize("datei, feld, fremd", [
    ("wlan/diag-wlan.json", "hotspot_grund", "uebernahme_fehler"), ("wlan/diag-wlan.json", "hotspot_grund", "Freitext mit SSID"),
    ("wlan/diag-wlan.json", "wlan_grund", 5), ("wlan/diag-wlan.json", "wlan_grund", None),
    ("diag-geraet.json", "led", "gibt_es_nicht"), ("diag-geraet.json", "stick", "antwortet_nicht"),
    ("diag-geraet.json", "netzweg", ["kabel"])])
def test_fremde_codes_werden_unbekannt(tmp_path, datei, feld, fremd):
    fern, host = _lauf(tmp_path)
    _schreiben(host, datei, {feld: fremd})
    assert fern.diagnose() == {feld: "unbekannt"}


def test_zaehler_saettigen_und_unbrauchbare_zaehler_fehlen(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", {"wlan_versuche": 10 ** 9, "wlan_fehlschlaege": -1, "wlan_anstoesse": True,
                                              "hotspot_oeffnungen": 1.5, "laufzeit_starts": "x", "fremd": 1})
    assert fern.diagnose() == {"wlan_versuche": wire.DIAGNOSE_ZAEHLER_MAX["wlan_versuche"]}


@pytest.mark.parametrize("inhalt", ["", "{kaputt", "[1, 2]", "null", "\x00\xff", "x" * 100_000, '{"led": "regelt"' + " " * 70_000 + "}"])
def test_kaputte_dateien_sind_keine_angabe_und_kein_absturz(tmp_path, inhalt):
    fern, host = _lauf(tmp_path)
    for name in ("wlan/diag-wlan.json", "diag-geraet.json", "diag-start.json"):
        _schreiben(host, name, inhalt)
    assert fern.rechner() is None and fern.diagnose() is None and fern.startbericht() is None


def test_ordner_statt_datei_und_unlesbare_datei_sind_keine_angabe(tmp_path):
    fern, host = _lauf(tmp_path)
    (host / "diag-geraet.json").mkdir()
    (host / "diag-start.json").symlink_to(host / "gibt-es-nicht.json")
    _schreiben(host, "wlan/diag-wlan.json", WLAN)
    (host / "wlan" / "diag-wlan.json").chmod(0)
    try:
        assert fern.diagnose() in (None, WLAN)  # root liest trotz Rechten, sonst keine Angabe
        assert fern.rechner() is None and fern.startbericht() is None
    finally:
        (host / "wlan" / "diag-wlan.json").chmod(0o644)


def test_neustarts_im_rechner_gesaettigt_und_nur_gueltige(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"start_grund": "strom", "neustarts": 3, "boot": "fremd"})
    assert fern.rechner() == {"neustarts": 3}  # die Zaehlung gilt auch ueber den Boot hinweg
    _schreiben(host, "diag-start.json", {"neustarts": 10 ** 12})
    assert fern.rechner() == {"neustarts": wire.RECHNER_NEUSTARTS_MAX}
    for schlecht in (-1, True, "3", 2.5, None):
        _schreiben(host, "diag-start.json", {"neustarts": schlecht})
        assert fern.rechner() is None


def test_der_startbericht_kommt_nur_vom_eigenen_boot(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"start_grund": "update", "neustarts": 1, "boot": BOOT})
    bericht = fern.startbericht()
    assert bericht == {"phasen": [], "start_grund": "update"}
    assert nachrichten.startbericht(bericht)
    _schreiben(host, "diag-start.json", {"start_grund": "update", "neustarts": 1, "boot": "anderer-boot"})
    assert fern.startbericht() is None
    _schreiben(host, "diag-start.json", {"start_grund": "update", "neustarts": 1})
    assert fern.startbericht() is None
    _schreiben(host, "diag-start.json", {"start_grund": "update", "neustarts": 1, "boot": BOOT})
    assert Ferndiagnose(host, boot_id=lambda: None).startbericht() is None  # eigene boot_id unlesbar
    assert Ferndiagnose(host, boot_id=lambda: "").startbericht() is None


def test_ein_fremder_start_grund_wird_unbekannt(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"start_grund": "Strom war weg", "boot": BOOT})
    assert fern.startbericht() == {"phasen": [], "start_grund": "unbekannt"}


def test_ein_werfender_boot_rueckruf_oder_leser_laesst_nur_das_feld_weg(tmp_path):
    def kaputt():
        raise RuntimeError("geheim")
    host = tmp_path
    _schreiben(host, "diag-start.json", {"start_grund": "update", "neustarts": 1, "boot": BOOT})
    _schreiben(host, "diag-geraet.json", GERAET)
    fern = Ferndiagnose(host, boot_id=kaputt)
    assert fern.startbericht() is None and fern.rechner() == {"neustarts": 1} and fern.diagnose() == GERAET


def test_ein_ausfall_einer_datei_trifft_nur_ihre_felder(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", "{kaputt")
    _schreiben(host, "diag-geraet.json", GERAET)
    assert fern.diagnose() == GERAET


def test_die_groesse_bei_hoechstwerten_bleibt_unter_der_grenze(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", {**{feld: 10 ** 9 for feld in wire.DIAGNOSE_ZAEHLER_MAX},
                                              "wlan_grund": "x", "hotspot_grund": "y"})
    _schreiben(host, "diag-geraet.json", GERAET)
    _schreiben(host, "diag-start.json", {"start_grund": "waechter_hw", "neustarts": 10 ** 9, "boot": BOOT})
    status = nachrichten.status(zustand=wire.ZUSTAENDE[0], runtime_status={}, kreise=[{"kreis": 1, "raum": None}],
                                ts="2027-01-15T07:00:00+00:00", rechner_werte=fern.rechner(), diagnose_werte=fern.diagnose())
    assert len(json.dumps(status)) <= wire.MAX_MESSAGE_BYTES


def test_nichts_loggt_werte_der_dateien(tmp_path, caplog):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", {"wlan_grund": "geheime SSID", "wlan_versuche": "geheim"})
    _schreiben(host, "diag-geraet.json", "{geheim")
    fern.diagnose()
    fern.diagnose()
    assert "geheim" not in caplog.text


def test_der_gateway_host_reicht_die_rueckrufe_durch(tmp_path, clock):
    host_dir = tmp_path / "host"
    host = geraet_host.GatewayDeviceHost(Paths(tmp_path / "data"), ZigbeeMirror(FakeBus(), clock), host_dir=host_dir,
                                         clock=clock, boot_id=lambda: BOOT)
    assert host.rechner() is None and host.diagnose() is None and host.startbericht() is None
    _schreiben(host_dir, "wlan/diag-wlan.json", WLAN)
    _schreiben(host_dir, "diag-geraet.json", GERAET)
    _schreiben(host_dir, "diag-start.json", {"start_grund": "geordnet", "neustarts": 4, "boot": BOOT})
    assert host.rechner() == {"neustarts": 4} and host.diagnose() == {**WLAN, **GERAET}
    assert host.startbericht() == {"phasen": [], "start_grund": "geordnet"}


def test_die_eigene_boot_id_kommt_aus_dem_kernel():
    boot = ferndiagnose.boot_id_lesen()
    assert boot is None or (isinstance(boot, str) and boot.strip() == boot and boot)
