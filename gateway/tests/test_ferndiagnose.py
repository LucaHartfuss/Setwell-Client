"""Ferndiagnose am Gateway: die Host-Dateien (`wlan/diag-wlan.json`, `diag-geraet.json`, `diag-start.json`) werden zu
`rechner`, `diagnose` und `startbericht` des Vertrags. Jeder Fehler (fehlende, kaputte, fremde, zu grosse Datei) laesst
nur das Feld weg oder macht den Code `unbekannt`, nie eine Ausnahme."""
import json
import os
import signal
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


def test_ordner_statt_datei_ist_keine_angabe(tmp_path):
    fern, host = _lauf(tmp_path)
    (host / "diag-geraet.json").mkdir()
    (host / "diag-start.json").symlink_to(host / "gibt-es-nicht.json")
    assert fern.diagnose() is None and fern.rechner() is None and fern.startbericht() is None


def test_unlesbare_datei_ist_keine_angabe_eindeutig_auch_als_root(tmp_path, monkeypatch, caplog):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", WLAN)
    echt = os.open

    def verweigert(pfad, *args, **kwargs):
        if str(pfad).endswith("diag-wlan.json"):
            raise PermissionError(13, "geheim")
        return echt(pfad, *args, **kwargs)
    monkeypatch.setattr(ferndiagnose.os, "open", verweigert)
    assert fern.diagnose() is None
    assert fern.diagnose() is None
    assert len(caplog.records) == 1 and "geheim" not in caplog.text  # je Datei und Fehlerart einmal, ohne Text


def test_ein_fifo_blockiert_nicht_und_ist_keine_angabe(tmp_path, caplog):
    fern, host = _lauf(tmp_path)
    os.mkfifo(host / "diag-geraet.json")
    os.mkfifo(host / "diag-start.json")
    _schreiben(host, "wlan/diag-wlan.json", WLAN)

    def haengt(*_):
        raise AssertionError("das Lesen eines FIFO blockiert")
    alt = signal.signal(signal.SIGALRM, haengt)
    signal.alarm(5)
    try:
        assert fern.diagnose() == WLAN  # nur die gewoehnliche Datei zaehlt
        assert fern.rechner() is None and fern.startbericht() is None
        fern.diagnose()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, alt)
    assert len(caplog.records) == 2  # je FIFO einmal ("kein_file"), nicht je Aufruf


def test_ein_symlink_auf_eine_vorhandene_datei_wird_nicht_gelesen(tmp_path, caplog):
    fern, host = _lauf(tmp_path)
    echt = host / "echt.json"
    echt.write_text(json.dumps({"neustarts": 5, "start_grund": "strom", "boot": BOOT}))
    (host / "diag-start.json").symlink_to(echt)
    assert fern.rechner() is None and fern.startbericht() is None
    fern.rechner()
    assert len(caplog.records) == 1


def test_fehlende_dateien_sind_still_keine_angabe(tmp_path, caplog):
    fern, _ = _lauf(tmp_path)
    for _ in range(2):
        assert fern.rechner() is None and fern.diagnose() is None and fern.startbericht() is None
    assert not caplog.records


def test_zu_tief_verschachteltes_json_laesst_nur_diese_datei_weg(tmp_path, caplog, monkeypatch):
    fern, host = _lauf(tmp_path)
    echt = json.loads

    def laden(roh, *args, **kwargs):  # der Parser wirft je nach Python-Version und Stapel RecursionError; hier erzwungen
        if roh.startswith(b"[[["):
            raise RecursionError("maximum recursion depth exceeded")
        return echt(roh, *args, **kwargs)
    monkeypatch.setattr(ferndiagnose.json, "loads", laden)
    _schreiben(host, "diag-geraet.json", "[" * 4000 + "]" * 4000)  # unter MAX_BYTES
    _schreiben(host, "wlan/diag-wlan.json", WLAN)
    _schreiben(host, "diag-start.json", {"start_grund": "strom", "neustarts": 2, "boot": BOOT})
    assert fern.diagnose() == WLAN and fern.rechner() == {"neustarts": 2}
    assert fern.startbericht() == {"phasen": [], "start_grund": "strom"}
    fern.diagnose()
    assert len(caplog.records) == 1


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


# Obergrenzen, die der Server je Baustein in der kompakten JSON-Form prueft (device_checks); sie stehen nicht in wire.py
RECHNER_MAX_BYTES = 256
DIAGNOSE_MAX_BYTES = 320
STARTBERICHT_MAX_BYTES = 2048


def _kompakt(wert) -> int:
    return len(json.dumps(wert, sort_keys=True, separators=(",", ":")).encode())


def test_die_groesse_je_baustein_bei_hoechstwerten_und_laengsten_echten_codes(tmp_path):
    fern, host = _lauf(tmp_path)
    laengste = {feld: max(codes, key=len) for feld, codes in wire.DIAGNOSE_CODES.items()}
    _schreiben(host, "wlan/diag-wlan.json", {**{feld: 10 ** 9 for feld in wire.DIAGNOSE_ZAEHLER_MAX},
                                              "wlan_grund": laengste["wlan_grund"], "hotspot_grund": laengste["hotspot_grund"]})
    _schreiben(host, "diag-geraet.json", {feld: laengste[feld] for feld in ferndiagnose.CODES_GERAET})
    laengster_grund = max(wire.START_GRUENDE, key=len)
    _schreiben(host, "diag-start.json", {"start_grund": laengster_grund, "neustarts": 10 ** 9, "boot": BOOT})
    rechner, diagnose, bericht = fern.rechner(), fern.diagnose(), fern.startbericht()
    assert rechner == {"neustarts": wire.RECHNER_NEUSTARTS_MAX} and _kompakt(rechner) <= RECHNER_MAX_BYTES
    erwartet = {**wire.DIAGNOSE_ZAEHLER_MAX, **laengste}
    del erwartet["laufzeit_starts"]  # den Zaehler liefert erst die Laufzeit selbst
    assert diagnose == erwartet and _kompakt(diagnose) <= DIAGNOSE_MAX_BYTES
    assert _kompakt({**erwartet, "laufzeit_starts": 10_000}) <= DIAGNOSE_MAX_BYTES  # und mit ihm passt es auch
    assert bericht == {"phasen": [], "start_grund": laengster_grund}
    voll = {**bericht, "phasen": [{"phase": p, "dauer_s": wire.PHASE_DAUER_S[1]} for p in wire.STARTPHASEN],
            "heilung": {"stufe": wire.HEILUNG_STUFEN[1], "at": 2 ** 40}}  # spaeter hinzukommende Felder passen auch
    assert nachrichten.startbericht(voll) == voll and _kompakt(voll) <= STARTBERICHT_MAX_BYTES
    assert _kompakt(bericht) <= STARTBERICHT_MAX_BYTES


def test_nichts_loggt_werte_der_dateien_und_je_datei_und_fehlerart_einmal(tmp_path, caplog):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "wlan/diag-wlan.json", {"wlan_grund": "geheime SSID", "wlan_versuche": "geheim"})
    _schreiben(host, "diag-geraet.json", "{geheim")
    fern.diagnose()
    fern.diagnose()
    assert "geheim" not in caplog.text
    assert len(caplog.records) == 1  # nur die kaputte Datei, einmal ueber zwei Aufrufe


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


# --- der Merker: der Startbericht geht je Kernel-Boot nur einmal hinaus, auch ueber Neustarts der Laufzeit ---

def _mit_merker(tmp_path, boot=BOOT) -> tuple[Ferndiagnose, Path]:
    merker = tmp_path / "data" / "startbericht_boot.json"
    _schreiben(tmp_path / "host", "diag-start.json", {"start_grund": "strom", "neustarts": 1, "boot": BOOT})
    return Ferndiagnose(tmp_path / "host", boot_id=lambda: boot, merker=merker), merker


def test_nach_dem_senden_gibt_es_im_selben_boot_keinen_startbericht_mehr(tmp_path):
    fern, merker = _mit_merker(tmp_path)
    assert fern.startbericht() == {"phasen": [], "start_grund": "strom"}
    assert fern.startbericht() == {"phasen": [], "start_grund": "strom"}  # ohne Meldung des Geraets bleibt er offen
    fern.startbericht_gesendet()
    assert json.loads(merker.read_text()) == {"boot": BOOT}
    assert fern.startbericht() is None
    neuer_start, _ = _mit_merker(tmp_path)  # Neustart der Laufzeit: neue Instanz, derselbe Boot
    assert neuer_start.startbericht() is None and neuer_start.rechner() == {"neustarts": 1}


def test_ein_neuer_kernel_boot_sendet_wieder(tmp_path):
    fern, merker = _mit_merker(tmp_path)
    fern.startbericht_gesendet()
    anderer = "11111111-2222-4333-8444-555555555555"
    _schreiben(tmp_path / "host", "diag-start.json", {"start_grund": "update", "neustarts": 2, "boot": anderer})
    neu = Ferndiagnose(tmp_path / "host", boot_id=lambda: anderer, merker=merker)
    assert neu.startbericht() == {"phasen": [], "start_grund": "update"}
    neu.startbericht_gesendet()
    assert json.loads(merker.read_text()) == {"boot": anderer} and neu.startbericht() is None


@pytest.mark.parametrize("inhalt", ["", "{kaputt", "[1]", "null", '{"boot": 5}', '{"boot": "anderer"}', "{}"])
def test_ein_kaputter_oder_fremder_merker_gilt_als_nicht_gesendet(tmp_path, inhalt):
    fern, merker = _mit_merker(tmp_path)
    merker.parent.mkdir(parents=True)
    merker.write_text(inhalt)
    assert fern.startbericht() == {"phasen": [], "start_grund": "strom"}


def test_ohne_eigene_boot_id_wird_nichts_gemerkt(tmp_path):
    fern, merker = _mit_merker(tmp_path, boot=None)
    fern.startbericht_gesendet()
    assert not merker.exists()


def test_scheitert_das_schreiben_des_merkers_stoert_es_nicht_und_loggt_einmal_ohne_text(tmp_path, caplog):
    fern, merker = _mit_merker(tmp_path)
    merker.parent.write_text("ist eine Datei, kein Ordner geheim")
    fern.startbericht_gesendet()
    fern.startbericht_gesendet()
    assert fern.startbericht() == {"phasen": [], "start_grund": "strom"}  # bleibt offen: eher doppelt als nie
    assert len(caplog.records) == 1 and "geheim" not in caplog.text


def test_ohne_merker_pfad_ist_gesendet_ein_nichts(tmp_path):
    fern, _ = _lauf(tmp_path)
    fern.startbericht_gesendet()


def test_der_gateway_host_merkt_den_startbericht_im_datenordner(tmp_path, clock):
    host_dir, daten = tmp_path / "host", tmp_path / "data"
    _schreiben(host_dir, "diag-start.json", {"start_grund": "geordnet", "neustarts": 4, "boot": BOOT})

    def neuer_host():
        return geraet_host.GatewayDeviceHost(Paths(daten), ZigbeeMirror(FakeBus(), clock), host_dir=host_dir,
                                             clock=clock, boot_id=lambda: BOOT)
    host = neuer_host()
    assert host.startbericht() == {"phasen": [], "start_grund": "geordnet"}
    host.startbericht_gesendet()
    assert neuer_host().startbericht() is None  # Neustart der Laufzeit im selben Boot
    assert not (host_dir / "startbericht_boot.json").exists()  # der Host-Ordner ist fuer die Laufzeit nur lesbar
