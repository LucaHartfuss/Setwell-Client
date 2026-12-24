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
from smartheat_gateway import ferndiagnose, geraet_host, laufzeitstart
from smartheat_gateway.ferndiagnose import Ferndiagnose
from smartheat_gateway.laufzeitstart import LaufzeitStart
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


def _stick_fern(tmp_path, jetzt: float) -> tuple[Ferndiagnose, Path]:
    return Ferndiagnose(tmp_path, boot_id=lambda: BOOT, jetzt=lambda: jetzt), tmp_path


def _mit_alter(host: Path, inhalt, alter_s: float, jetzt: float) -> None:
    _schreiben(host, "diag-geraet.json", inhalt)
    os.utime(host / "diag-geraet.json", (jetzt - alter_s, jetzt - alter_s))


@pytest.mark.parametrize("stick", ["ok", "fehlt", "unbekannt"])
def test_stick_gibt_den_frischen_code_der_geraetedatei(tmp_path, stick):
    fern, host = _stick_fern(tmp_path, 1_700_000_000.0)
    _mit_alter(host, {**GERAET, "stick": stick}, 30, 1_700_000_000.0)
    assert fern.stick() == stick


@pytest.mark.parametrize("alter_s", [0, ferndiagnose.STICK_MAX_ALTER_S])
def test_stick_an_den_grenzen_des_alters_gilt_noch(tmp_path, alter_s):
    fern, host = _stick_fern(tmp_path, 1_700_000_000.0)
    _mit_alter(host, {**GERAET, "stick": "fehlt"}, alter_s, 1_700_000_000.0)
    assert fern.stick() == "fehlt"


@pytest.mark.parametrize("alter_s", [ferndiagnose.STICK_MAX_ALTER_S + 1, 3600, -600])
def test_stick_nicht_frisch_gibt_keine_angabe(tmp_path, alter_s):
    fern, host = _stick_fern(tmp_path, 1_700_000_000.0)
    _mit_alter(host, {**GERAET, "stick": "fehlt"}, alter_s, 1_700_000_000.0)
    assert fern.stick() is None


@pytest.mark.parametrize("inhalt, erwartet", [
    ("kein json", None), ("[1]", None), ({"led": "regelt"}, None),
    ({"stick": "antwortet_nicht"}, "unbekannt"), ({"stick": 3}, "unbekannt")])
def test_stick_unlesbar_ohne_feld_oder_fremd(tmp_path, inhalt, erwartet):
    fern, host = _stick_fern(tmp_path, 1_700_000_000.0)
    _mit_alter(host, inhalt, 5, 1_700_000_000.0)
    assert fern.stick() == erwartet


def test_stick_ohne_datei_gibt_keine_angabe(tmp_path):
    fern, _ = _stick_fern(tmp_path, 1_700_000_000.0)
    assert fern.stick() is None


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


MESSWERTE = {"platz_frei_mib": 12_345, "temperatur_c": 46, "unterspannung": False}
GEMESSEN = {**MESSWERTE, "boot": BOOT}  # so schreibt der Host das Objekt: mit der boot_id seines Boots


def test_messwerte_eines_fremden_boots_werden_nicht_uebernommen_die_neustarts_bleiben(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"neustarts": 4})
    _schreiben(host, "diag-geraet.json", {"rechner": {**MESSWERTE, "boot": "anderer-boot"}})
    assert fern.rechner() == {"neustarts": 4}
    _schreiben(host, "diag-geraet.json", {"rechner": MESSWERTE})  # Kennung fehlt in der Datei
    assert fern.rechner() == {"neustarts": 4}
    _schreiben(host, "diag-geraet.json", {"rechner": {**MESSWERTE, "boot": 5}})  # Kennung ohne Sinn
    assert fern.rechner() == {"neustarts": 4}
    _schreiben(host, "diag-geraet.json", {"rechner": GEMESSEN})
    assert Ferndiagnose(host, boot_id=lambda: None).rechner() == {"neustarts": 4}  # eigene Kennung unbekannt
    assert Ferndiagnose(host, boot_id=lambda: "").rechner() == {"neustarts": 4}

    def kaputt():
        raise RuntimeError("geheim")
    assert Ferndiagnose(host, boot_id=kaputt).rechner() == {"neustarts": 4}
    assert fern.rechner() == {**MESSWERTE, "neustarts": 4}  # gleicher Boot


def test_ohne_neustarts_und_fremder_boot_gibt_es_keine_angabe_und_die_kennung_geht_nie_hinaus(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": {**MESSWERTE, "boot": "anderer-boot"}})
    assert fern.rechner() is None
    _schreiben(host, "diag-geraet.json", {"rechner": GEMESSEN})
    assert "boot" not in fern.rechner()


def test_rechner_uebernimmt_die_messwerte_des_hosts_neben_den_neustarts(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"start_grund": "strom", "neustarts": 4, "boot": BOOT})
    _schreiben(host, "diag-geraet.json", {**GERAET, "rechner": GEMESSEN})
    rechner = fern.rechner()
    assert rechner == {**MESSWERTE, "neustarts": 4}
    assert nachrichten.rechner(rechner) and _kompakt(rechner) <= RECHNER_MAX_BYTES
    assert "leiter_stufe" not in rechner
    assert fern.diagnose() == GERAET  # das Objekt `rechner` landet nicht in der Diagnose


def test_rechner_ohne_diag_start_sendet_die_messwerte_trotzdem(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": GEMESSEN})
    assert fern.rechner() == MESSWERTE


def test_rechner_alte_geraetedatei_ohne_rechner_traegt_nur_neustarts(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"neustarts": 4})
    _schreiben(host, "diag-geraet.json", GERAET)
    assert fern.rechner() == {"neustarts": 4}
    _schreiben(host, "diag-start.json", {"neustarts": "kaputt"})
    assert fern.rechner() is None


@pytest.mark.parametrize("feld", sorted(MESSWERTE))
def test_rechner_jedes_feld_darf_einzeln_fehlen(tmp_path, feld):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": {k: v for k, v in GEMESSEN.items() if k != feld}})
    assert fern.rechner() == {k: v for k, v in MESSWERTE.items() if k != feld}


@pytest.mark.parametrize("feld, schlecht", [
    ("platz_frei_mib", -1), ("platz_frei_mib", True), ("platz_frei_mib", "5"), ("platz_frei_mib", 2.5), ("platz_frei_mib", None),
    ("temperatur_c", True), ("temperatur_c", "46"), ("temperatur_c", 46.5), ("temperatur_c", None), ("temperatur_c", -41),
    ("temperatur_c", 126), ("temperatur_c", 10 ** 12),
    ("unterspannung", 0), ("unterspannung", 1), ("unterspannung", "false"), ("unterspannung", None), ("unterspannung", [])])
def test_ein_kaputtes_feld_laesst_nur_sich_weg_die_anderen_bleiben(tmp_path, feld, schlecht):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"neustarts": 4})
    _schreiben(host, "diag-geraet.json", {"rechner": {**GEMESSEN, feld: schlecht}})
    erwartet = {k: v for k, v in {**MESSWERTE, "neustarts": 4}.items() if k != feld}
    rechner = fern.rechner()
    assert rechner == erwartet
    assert nachrichten.rechner(rechner)  # das Gesamtobjekt geht durch den Vertrag


@pytest.mark.parametrize("temperatur", [-40, 0, 125])
def test_temperatur_grenzen_des_vertrags_gelten(tmp_path, temperatur):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": {"boot": BOOT, "temperatur_c": temperatur}})
    assert fern.rechner() == {"temperatur_c": temperatur}


def test_zu_grosser_platz_saettigt_am_hoechstwert(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": {"boot": BOOT, "platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX + 1}})
    assert fern.rechner() == {"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX}
    _schreiben(host, "diag-geraet.json", {"rechner": {"boot": BOOT, "platz_frei_mib": 10 ** 15}})
    assert fern.rechner() == {"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX}


@pytest.mark.parametrize("fremd", [[], "text", 5, None, {}, {"leiter_stufe": 1, "fremd": 3}])
def test_ein_fremdes_rechner_objekt_liefert_keine_messwerte_und_nie_leiter_stufe(tmp_path, fremd):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": fremd})
    assert fern.rechner() is None


def test_fremde_felder_im_rechner_objekt_werden_nicht_weitergereicht(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-geraet.json", {"rechner": {**GEMESSEN, "leiter_stufe": 1, "ssid": "geheim"}})
    assert fern.rechner() == MESSWERTE


def test_rechner_kaputte_geraetedatei_traegt_weiter_die_neustarts(tmp_path):
    fern, host = _lauf(tmp_path)
    _schreiben(host, "diag-start.json", {"neustarts": 2})
    _schreiben(host, "diag-geraet.json", "{kaputt")
    assert fern.rechner() == {"neustarts": 2}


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
    _schreiben(host, "diag-geraet.json", {**{feld: laengste[feld] for feld in ferndiagnose.CODES_GERAET},
                                          "rechner": {"boot": BOOT, "platz_frei_mib": 10 ** 12, "temperatur_c": -40, "unterspannung": False}})
    laengster_grund = max(wire.START_GRUENDE, key=len)
    _schreiben(host, "diag-start.json", {"start_grund": laengster_grund, "neustarts": 10 ** 9, "boot": BOOT})
    rechner, diagnose, bericht = fern.rechner(), fern.diagnose(), fern.startbericht()
    assert rechner == {"platz_frei_mib": wire.RECHNER_PLATZ_MIB_MAX, "temperatur_c": -40, "unterspannung": False,
                       "neustarts": wire.RECHNER_NEUSTARTS_MAX}
    assert nachrichten.rechner(rechner) and _kompakt(rechner) <= RECHNER_MAX_BYTES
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


# --- laufzeit_starts, start_grund `laufzeit` und die Startphasen ---

def _laufzeit(neustart, starts, zeit=40.0) -> LaufzeitStart:
    return LaufzeitStart(neustart=neustart, starts=starts, monotonic_s=zeit)


def _mit_start(tmp_path, laufzeit, *, phasen=None, grund="strom", merker=False) -> Ferndiagnose:
    host = tmp_path / "host"
    _schreiben(host, "diag-start.json", {"start_grund": grund, "neustarts": 1, "boot": BOOT})
    if phasen is not None:
        _schreiben(host, "startphasen", phasen if isinstance(phasen, str) else "\n".join(phasen) + "\n")
    return Ferndiagnose(host, boot_id=lambda: BOOT, laufzeit_start=laufzeit,
                        merker=tmp_path / "data" / "startbericht_boot.json" if merker else None)


PHASEN = [f"boot {BOOT}", "ablage 5.0", "docker 12.0", "geladen 20.0", "gestartet 30.0"]


def test_laufzeit_starts_reist_in_der_diagnose_auch_ohne_andere_felder(tmp_path):
    fern = Ferndiagnose(tmp_path, boot_id=lambda: BOOT, laufzeit_start=_laufzeit(True, 3))
    assert fern.diagnose() == {"laufzeit_starts": 3}
    _schreiben(tmp_path, "wlan/diag-wlan.json", WLAN)
    assert list(fern.diagnose()) == [f for f in wire.DIAGNOSE_FIELDS if f in {**WLAN, "laufzeit_starts": 3}]
    assert nachrichten.diagnose(fern.diagnose())


def test_laufzeit_starts_null_ist_eine_angabe_unbekannt_ist_keine(tmp_path):
    assert Ferndiagnose(tmp_path, laufzeit_start=_laufzeit(False, 0)).diagnose() == {"laufzeit_starts": 0}
    assert Ferndiagnose(tmp_path, laufzeit_start=_laufzeit(None, None)).diagnose() is None
    assert Ferndiagnose(tmp_path, laufzeit_start=None).diagnose() is None


def test_ein_neustart_der_laufzeit_sendet_den_bericht_laufzeit_ohne_phasen(tmp_path):
    fern = Ferndiagnose(tmp_path, boot_id=lambda: BOOT, laufzeit_start=_laufzeit(True, 1))
    bericht = fern.startbericht()
    assert bericht == {"phasen": [], "start_grund": "laufzeit"}
    assert nachrichten.startbericht(bericht)


@pytest.mark.parametrize("start", [None, _laufzeit(False, 0), _laufzeit(None, None)])
def test_ohne_neustart_der_laufzeit_und_ohne_geraetestart_kein_bericht(tmp_path, start):
    assert Ferndiagnose(tmp_path, boot_id=lambda: BOOT, laufzeit_start=start).startbericht() is None


def test_der_geraetestart_hat_vorrang_vor_laufzeit(tmp_path):
    fern = _mit_start(tmp_path, _laufzeit(True, 1), merker=True)
    assert fern.startbericht()["start_grund"] == "strom"
    fern.startbericht_gesendet()  # der Geraetebericht ging hinaus: jetzt zaehlt nur noch der Neustart der Laufzeit
    assert fern.startbericht() == {"phasen": [], "start_grund": "laufzeit"}


def test_nach_einem_senden_und_laufzeit_neustart_geht_laufzeit_hinaus_nicht_der_alte_grund(tmp_path):
    erste = _mit_start(tmp_path, _laufzeit(False, 0), merker=True)
    assert erste.startbericht()["start_grund"] == "strom"
    erste.startbericht_gesendet()
    zweite = _mit_start(tmp_path, _laufzeit(True, 1), phasen=PHASEN, merker=True)
    assert zweite.startbericht() == {"phasen": [], "start_grund": "laufzeit"}  # die Phasen des Geraetestarts waeren veraltet


def test_die_phasen_des_geraetestarts_mit_dauer_zum_vorgaenger_und_der_eigenen_phase_laufzeit(tmp_path):
    fern = _mit_start(tmp_path, _laufzeit(False, 0, 41.0), phasen=PHASEN)
    bericht = fern.startbericht()
    assert bericht["phasen"] == [{"phase": "ablage", "dauer_s": 5}, {"phase": "docker", "dauer_s": 7},
                                 {"phase": "geladen", "dauer_s": 8}, {"phase": "gestartet", "dauer_s": 10},
                                 {"phase": "laufzeit", "dauer_s": 11}]
    assert nachrichten.startbericht(bericht)


def test_die_dauer_ist_der_ganzzahlige_abstand_und_nach_zeit_sortiert(tmp_path):
    fern = _mit_start(tmp_path, _laufzeit(False, 0, 20.9), phasen=[f"boot {BOOT}", "docker 12.5", "ablage 5.0"])
    assert fern.startbericht()["phasen"] == [{"phase": "ablage", "dauer_s": 5}, {"phase": "docker", "dauer_s": 7},
                                             {"phase": "laufzeit", "dauer_s": 8}]


def test_fremde_phasen_fallen_weg_heilung_ist_weder_phase_noch_feld(tmp_path):
    zeilen = [f"boot {BOOT}", "heilung 2.0", "ablage 5.0", "uebergeben 6.0", "gibtsnicht 7.0", "docker 12.0"]
    bericht = _mit_start(tmp_path, _laufzeit(False, 0, 30.0), phasen=zeilen).startbericht()
    assert [p["phase"] for p in bericht["phasen"]] == ["ablage", "docker", "laufzeit"]
    assert "heilung" not in bericht and "heilung" not in json.dumps(bericht["phasen"])
    assert bericht["phasen"][1]["dauer_s"] == 7  # gemessen an ablage, nicht an den verworfenen Zeilen
    assert nachrichten.startbericht(bericht)


def test_jede_phase_nur_einmal_und_laufzeit_aus_der_datei_gilt(tmp_path):
    zeilen = [f"boot {BOOT}", "ablage 5.0", "ablage 6.0", "laufzeit 9.0"]
    bericht = _mit_start(tmp_path, _laufzeit(False, 0, 40.0), phasen=zeilen).startbericht()
    assert bericht["phasen"] == [{"phase": "ablage", "dauer_s": 5}, {"phase": "laufzeit", "dauer_s": 4}]


@pytest.mark.parametrize("zeile", ["ablage -3.0", "ablage nan", "ablage inf", "ablage abc", "ablage", "ablage 1 2",
                                   "ablage 100000.0", "", "   "])
def test_eine_unbrauchbare_zeile_verwirft_nur_diese_phase(tmp_path, zeile):
    bericht = _mit_start(tmp_path, _laufzeit(False, 0, 40.0), phasen=[f"boot {BOOT}", zeile, "docker 12.0"]).startbericht()
    assert [p["phase"] for p in bericht["phasen"]] == ["docker", "laufzeit"]
    assert bericht["phasen"][0]["dauer_s"] == 12
    assert nachrichten.startbericht(bericht)


def test_eine_datei_startphasen_ohne_utf8_ergibt_keine_phasen_und_einen_typ_ohne_wert(tmp_path, caplog):
    fern = _mit_start(tmp_path, _laufzeit(False, 0), phasen=[f"boot {BOOT}"])
    (tmp_path / "host" / "startphasen").write_bytes(b"\xff\xfe\n")
    with caplog.at_level("WARNING"):
        assert fern.startbericht()["phasen"] == []
    assert "UnicodeDecodeError" in caplog.text and "xff" not in caplog.text


def test_eine_dauer_ueber_dem_vertragsende_verwirft_die_phase(tmp_path):
    zeilen = [f"boot {BOOT}", "ablage 5.0", "docker 100000.0"]
    bericht = _mit_start(tmp_path, _laufzeit(False, 0, 50.0), phasen=zeilen).startbericht()
    assert [p["phase"] for p in bericht["phasen"]] == ["ablage", "laufzeit"]
    assert nachrichten.startbericht(bericht)


def test_hoechstens_so_viele_phasen_wie_der_vertrag_erlaubt(tmp_path, monkeypatch):
    zeilen = [f"boot {BOOT}", "ablage 1.0", "docker 2.0", "geladen 3.0", "gestartet 4.0", "register 5.0"]
    assert len(_mit_start(tmp_path, _laufzeit(False, 0, 6.0), phasen=zeilen).startbericht()["phasen"]) <= wire.STARTPHASEN_MAX
    monkeypatch.setattr(wire, "STARTPHASEN_MAX", 2)
    bericht = _mit_start(tmp_path, _laufzeit(False, 0, 6.0), phasen=zeilen).startbericht()
    assert [p["phase"] for p in bericht["phasen"]] == ["ablage", "docker"]


@pytest.mark.parametrize("phasen", [
    "boot xxxxx\nablage 5.0\n", "ablage 5.0\n", "", "\n", "boot\nablage 5.0\n", "\xff\xfe\n",
    f"boot {BOOT} extra\nablage 5.0\n", "boot " + BOOT + "\n" + "a" * 20000])
def test_fremder_boot_oder_defekte_datei_gibt_leere_phasen_der_bericht_geht_trotzdem(tmp_path, phasen):
    bericht = _mit_start(tmp_path, _laufzeit(False, 0), phasen=phasen).startbericht()
    assert bericht == {"phasen": [], "start_grund": "strom"}


def test_ohne_datei_oder_ohne_eigene_laufzeit_zeit_gibt_es_keine_phase_laufzeit(tmp_path):
    assert _mit_start(tmp_path, _laufzeit(False, 0)).startbericht()["phasen"] == []
    bericht = _mit_start(tmp_path, None, phasen=PHASEN).startbericht()
    assert [p["phase"] for p in bericht["phasen"]] == ["ablage", "docker", "geladen", "gestartet"]


def test_ein_symlink_als_startphasen_wird_nicht_gefolgt(tmp_path):
    fern = _mit_start(tmp_path, _laufzeit(False, 0))
    ziel = tmp_path / "fremd"
    ziel.write_text("\n".join(PHASEN) + "\n")
    os.symlink(ziel, tmp_path / "host" / "startphasen")
    assert fern.startbericht()["phasen"] == []


def test_der_gateway_host_zaehlt_den_laufzeitstart_und_sendet_laufzeit(tmp_path, clock):
    host_dir, datei = tmp_path / "host", tmp_path / "data" / "laufzeit_start.json"

    def neuer_host():
        start = laufzeitstart.erfassen(datei, lambda: BOOT)
        return geraet_host.GatewayDeviceHost(Paths(tmp_path / "data"), ZigbeeMirror(FakeBus(), clock), host_dir=host_dir,
                                             clock=clock, boot_id=lambda: BOOT, laufzeit_start=start)
    erster = neuer_host()
    assert erster.diagnose() == {"laufzeit_starts": 0} and erster.startbericht() is None
    zweiter = neuer_host()
    assert zweiter.diagnose() == {"laufzeit_starts": 1}
    bericht = zweiter.startbericht()
    assert bericht == {"phasen": [], "start_grund": "laufzeit"} and nachrichten.startbericht(bericht)


def test_ohne_laufzeit_start_kennt_der_gateway_host_nichts_davon(tmp_path, clock):
    host = geraet_host.GatewayDeviceHost(Paths(tmp_path / "data"), ZigbeeMirror(FakeBus(), clock),
                                         host_dir=tmp_path / "host", clock=clock, boot_id=lambda: BOOT)
    assert host.diagnose() is None and host.startbericht() is None
