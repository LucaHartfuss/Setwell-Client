"""Diagnosezaehler des WLAN-Dienstes: Saettigung, Codelisten, Schreiber. Reine Logik, Dateien in tmp_path."""
import json
import logging
import os
import stat

import pytest

from smartheat_host import diag


def test_neu_stehen_die_zaehler_auf_null_und_die_gruende_fehlen():
    assert diag.WlanZaehler().als_dict() == {"wlan_versuche": 0, "wlan_fehlschlaege": 0, "wlan_anstoesse": 0,
                                             "hotspot_oeffnungen": 0}


def test_versuch_und_fehlschlag_zaehlen_und_merken_den_grund():
    z = diag.WlanZaehler()
    z.versuch()
    z.versuch()
    z.fehlschlag("passwort_falsch")
    assert z.als_dict() == {"wlan_versuche": 2, "wlan_fehlschlaege": 1, "wlan_anstoesse": 0, "hotspot_oeffnungen": 0,
                            "wlan_grund": "passwort_falsch"}


def test_der_grund_bleibt_nach_einem_erfolg_stehen():
    z = diag.WlanZaehler()
    z.versuch()
    z.fehlschlag("netz_fehlt")
    z.versuch()  # Erfolg: kein weiterer Aufruf
    assert z.als_dict()["wlan_grund"] == "netz_fehlt"


def test_anstoss_zaehlt_und_setzt_den_grund_haengt():
    z = diag.WlanZaehler()
    z.anstoss()
    assert z.als_dict()["wlan_anstoesse"] == 1
    assert z.als_dict()["wlan_grund"] == "haengt"
    assert z.als_dict()["wlan_fehlschlaege"] == 0


def test_oeffnung_zaehlt_und_merkt_den_grund():
    z = diag.WlanZaehler()
    z.hotspot_oeffnung("kein_profil")
    assert z.als_dict()["hotspot_oeffnungen"] == 1
    assert z.als_dict()["hotspot_grund"] == "kein_profil"


@pytest.mark.parametrize("grund", ["", "Passwort falsch", "irgendwas", None, 5, "geheim-ssid"])
def test_unbekannte_codes_werden_unbekannt_und_nie_durchgereicht(grund):
    z = diag.WlanZaehler()
    z.fehlschlag(grund)
    z.hotspot_oeffnung(grund)
    daten = z.als_dict()
    assert daten["wlan_grund"] == "unbekannt"
    assert daten["hotspot_grund"] == "unbekannt"


def test_die_codelisten_stehen_wie_in_der_spec():
    assert {"passwort_falsch", "netz_fehlt", "keine_adresse", "funk_fehler", "haengt", "unbekannt"} == diag.WLAN_GRUENDE
    assert {"einrichtung", "kein_profil", "passwort_falsch", "netz_fehlt",
            "uebernahme_fehler", "unbekannt"} == diag.HOTSPOT_GRUENDE


def test_die_zaehler_saettigen_an_ihren_grenzen():
    z = diag.WlanZaehler()
    for _ in range(diag.GRENZE_VERSUCHE + 5):
        z.versuch()
        z.fehlschlag("netz_fehlt")
    for _ in range(diag.GRENZE_EREIGNISSE + 5):
        z.anstoss()
        z.hotspot_oeffnung("einrichtung")
    daten = z.als_dict()
    assert (diag.GRENZE_VERSUCHE, diag.GRENZE_EREIGNISSE) == (100_000, 10_000)
    assert daten["wlan_versuche"] == daten["wlan_fehlschlaege"] == diag.GRENZE_VERSUCHE
    assert daten["wlan_anstoesse"] == daten["hotspot_oeffnungen"] == diag.GRENZE_EREIGNISSE


def test_stand_aendert_sich_mit_jedem_ereignis_und_sonst_nicht():
    z = diag.WlanZaehler()
    alt = z.stand()
    assert z.stand() == alt
    z.versuch()
    assert z.stand() != alt


KOPF = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"


def _route(tmp_path, *zeilen):
    pfad = tmp_path / "route"
    pfad.write_text(KOPF + "".join(f"{i}\t{d}\t0102A8C0\t0003\t0\t0\t{m}\t00000000\n" for i, d, m in zeilen))
    return pfad


@pytest.mark.parametrize(("schnittstelle", "soll"), [("eth0", "kabel"), ("end0", "kabel"), ("enx001122", "kabel"),
                                                      ("wlan0", "wlan"), ("wlan1", "wlan"), ("usb0", "unbekannt"),
                                                      ("tun0", "unbekannt"), ("", "unbekannt")])
def test_netzweg_ordnet_die_schnittstelle_der_standardroute_zu(tmp_path, schnittstelle, soll):
    assert diag.netzweg(_route(tmp_path, (schnittstelle, "00000000", 100))) == soll


def test_netzweg_ohne_standardroute_oder_datei_ist_unbekannt(tmp_path):
    assert diag.netzweg(_route(tmp_path, ("eth0", "0002A8C0", 0))) == "unbekannt"
    assert diag.netzweg(_route(tmp_path)) == "unbekannt"
    assert diag.netzweg(tmp_path / "fehlt") == "unbekannt"


def test_netzweg_nimmt_bei_zwei_standardrouten_die_mit_der_kleinsten_metrik(tmp_path):
    assert diag.netzweg(_route(tmp_path, ("wlan0", "00000000", 600), ("eth0", "00000000", 100))) == "kabel"
    assert diag.netzweg(_route(tmp_path, ("eth0", "00000000", 700), ("wlan0", "00000000", 300))) == "wlan"


def test_netzweg_haelt_kaputte_zeilen_aus(tmp_path):
    pfad = tmp_path / "route"
    pfad.write_text(KOPF + "eth0\t00000000\n\x00\xff\nwlan0\t00000000\t0102A8C0\t0003\t0\t0\tx\t0\n")
    assert diag.netzweg(pfad) in {"unbekannt", "wlan"}


def test_schreiben_legt_die_datei_lesbar_an_und_meldet_erfolg(tmp_path):
    ziel = tmp_path / "wlan" / "diag-wlan.json"
    ziel.parent.mkdir()
    assert diag.schreiben(ziel, {"wlan_versuche": 1}) is True
    assert json.loads(ziel.read_text()) == {"wlan_versuche": 1}
    assert stat.S_IMODE(os.stat(ziel).st_mode) == 0o644


def test_schreiben_faengt_oserror_und_loggt_nur_den_typnamen(tmp_path, caplog):
    ziel = tmp_path / "gibt-es-nicht-geheim" / "unten" / "diag.json"
    ziel.parent.parent.write_text("datei statt ordner")  # das Anlegen scheitert
    caplog.set_level(logging.DEBUG)
    assert diag.schreiben(ziel, {"x": 1}) is False
    text = "\n".join(caplog.messages)
    assert "OSError" in text or "NotADirectoryError" in text
    assert "geheim" not in text
