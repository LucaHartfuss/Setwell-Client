"""Uebergabe der WLAN-Einrichtung vom Container an den Host: Eingabepruefung, Protokoll, Grenze je Fenster und der
Unix-Socket (echter Socket in einem kurzen Verzeichnis unter TMPDIR, Pfadlaenge von AF_UNIX).

Der Container gilt als nicht vertrauenswuerdig: jede Eingabe wird im Host geprueft, nie ein Wert im Log."""
import json
import logging
import os
import shutil
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from smartheat_host import wlan, wlan_uebergabe
from smartheat_host.wlan_uebergabe import (
    BEFEHL_MAX_BYTES,
    SPEICHERN_JE_FENSTER,
    Uebergabe,
    UebergabeFehler,
    UebergabeServer,
    passwort_pruefen,
    ssid_abgleichen,
    ssid_pruefen,
)

PASSWORT = "geheimes-passwort-123"
SSID = "Heimnetz-Mueller"


class FunkAttrappe:
    def __init__(self, netze=None):
        self.netze = netze if netze is not None else ["Eins", "Zwei"]
        self.aufrufe = []
        self.scan_fehler = False
        self.verbinden_fehler = None
        self.loeschen_fehler = None

    def scan(self):
        self.aufrufe.append("scan")
        if self.scan_fehler:
            raise OSError("kein Funk")
        return list(self.netze)

    def verbinden(self, ssid, passwort):
        self.aufrufe.append(("verbinden", ssid, passwort))
        if self.verbinden_fehler is not None:
            raise self.verbinden_fehler

    def profil_ersetzen(self, ssid, passwort):
        self.aufrufe.append(("profil_ersetzen", ssid, passwort))

    def profile_loeschen(self):
        self.aufrufe.append("profile_loeschen")
        if self.loeschen_fehler is not None:
            raise self.loeschen_fehler


def entscheidung(funk=wlan.FUNK_HOTSPOT, fehler=None, ersetzen=False):
    return wlan.Entscheidung(funk, "Grund", profil_ersetzen=ersetzen, verbindungsfehler=fehler)


@pytest.fixture
def funk():
    return FunkAttrappe()


@pytest.fixture
def uebergabe(funk):
    u = Uebergabe(funk)
    u.hotspot_ist_quelle(lambda: True)  # der Hotspot ist wirklich offen
    u.entscheidung_melden(entscheidung())
    return u


def anfrage(u, **felder):
    return json.loads(u.bearbeiten(json.dumps(felder).encode()))


# --- Eingabepruefung ---


@pytest.mark.parametrize("ssid,ok", [
    ("", False),
    ("a", True),
    ("a" * 32, True),
    ("a" * 33, False),
    ("ä" * 16, True),  # 32 Byte
    ("ä" * 17, False),  # 34 Byte
    ("mit\ttab", False),
    ("mit\nzeile", False),
    ("nul\x00", False),
    ("del\x7f", False),
    ("c1\x85", False),
    ("Café Setwell ☕", True),
    ("\ud800", False),  # unpaariges Surrogat, nicht als UTF-8 kodierbar
])
def test_ssid_pruefen(ssid, ok):
    assert (ssid_pruefen(ssid) is None) == ok
    if not ok:
        assert ssid_pruefen(ssid) == "ssid_ungueltig"


def test_ssid_muss_text_sein():
    assert ssid_pruefen(None) == "ssid_ungueltig"
    assert ssid_pruefen(12345) == "ssid_ungueltig"
    assert ssid_pruefen(b"abc") == "ssid_ungueltig"


@pytest.mark.parametrize("passwort,ok", [
    ("", False),
    ("a" * 7, False),
    ("a" * 8, True),
    ("a" * 63, True),
    ("z" * 64, False),  # 64 Zeichen nur als Hex
    ("a" * 65, False),
    ("0123456789abcdef" * 4, True),
    ("0123456789ABCDEF" * 4, True),
    ("0123456789abcdeg" * 4, False),
    ("mit leerzeichen ok", True),
    ("umlautääää", False),
    ("tab\there123", False),
    ("zeile\nzwei12", False),
    ("del\x7fdel\x7fdel", False),
])
def test_passwort_pruefen(passwort, ok):
    assert (passwort_pruefen(passwort) is None) == ok
    if not ok:
        assert passwort_pruefen(passwort) == "passwort_ungueltig"


def test_passwort_muss_text_sein():
    assert passwort_pruefen(None) == "passwort_ungueltig"
    assert passwort_pruefen(12345678) == "passwort_ungueltig"


# --- Abgleich der getippten SSID mit dem Scan ---


@pytest.mark.parametrize("eingabe,scan,erwartet", [
    ("Heimnetz", ["Heimnetz", "Anderes"], "Heimnetz"),  # exakt
    ("  Heimnetz ", ["Heimnetz"], "Heimnetz"),  # Randleerzeichen
    ("heimnetz", ["Heimnetz"], "Heimnetz"),  # Gross-/Kleinschreibung
    ("Lucas iPhone", ["Lucas’ iPhone", "Lucas iPhone"], "Lucas iPhone"),  # exakter Treffer bleibt (andere Schluessel)
    ("Lucas' iPhone", ["Lucas’ iPhone"], "Lucas’ iPhone"),  # typografischer Apostroph im Scan
    ("Lucas’ iPhone", ["Lucas' iPhone"], "Lucas' iPhone"),  # Autokorrektur beim Tippen
    ("“Cafe”-Netz", ['"Cafe"-Netz'], '"Cafe"-Netz'),  # typografische Anfuehrungszeichen
    ("Netz–Gast", ["Netz-Gast"], "Netz-Gast"),  # Halbgeviertstrich
    ("Café", ["Café"], "Café"),  # Unicode-Normalisierung
    ("Heimnetz", ["HEIMNETZ", "heimnetz"], "Heimnetz"),  # mehrdeutig: unveraendert
    ("Versteckt", ["Heimnetz", "Anderes"], "Versteckt"),  # kein Treffer: verstecktes Netz bleibt moeglich
    ("Heimnetz", [], "Heimnetz"),  # leerer Scan
    ("a—b", ["a--b"], "a--b"),  # iOS macht aus zwei Bindestrichen einen Geviertstrich
    ("Netz…", ["Netz..."], "Netz..."),  # iOS macht aus drei Punkten ein Auslassungszeichen
    ("X", ["X "], "X "),  # Randleerzeichen im Scan-Namen: genau ein Treffer
    ("X", ["X ", " X"], "X"),  # zwei Namen mit gleichem Schluessel: mehrdeutig, Eingabe bleibt
])
def test_ssid_abgleichen(eingabe, scan, erwartet):
    assert ssid_abgleichen(eingabe, scan) == erwartet


def test_speichern_nimmt_den_namen_aus_dem_scan(uebergabe, funk):
    funk.netze = ["Lucas’ iPhone", "Zwei"]
    anfrage(uebergabe, art="scan")
    assert anfrage(uebergabe, art="speichern", ssid=" lucas' iphone ", passwort=PASSWORT)["ok"] is True
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    assert funk.aufrufe[-1] == ("verbinden", "Lucas’ iPhone", PASSWORT)


def test_speichern_laesst_ein_unbekanntes_netz_unveraendert(uebergabe, funk):
    anfrage(uebergabe, art="scan")
    anfrage(uebergabe, art="speichern", ssid="Versteckt ", passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    assert funk.aufrufe[-1] == ("verbinden", "Versteckt ", PASSWORT)


def test_netzliste_wird_mit_einem_neuen_fenster_geleert(uebergabe, funk):
    funk.netze = ["Eins"]
    assert anfrage(uebergabe, art="scan")["zustand"]["netze"] == ["Eins"]
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="zustand")["zustand"]["netze"] == []


def test_netzliste_bleibt_nach_einem_beendeten_versuch_im_selben_fenster(uebergabe, funk):
    funk.netze = ["Eins"]
    anfrage(uebergabe, art="scan")
    anfrage(uebergabe, art="speichern", ssid="Eins", passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_PASSWORT_FALSCH))  # Hotspot, vorher schon Hotspot
    assert anfrage(uebergabe, art="zustand")["zustand"]["netze"] == ["Eins"]


def test_netzliste_bleibt_bei_wiederholter_hotspot_meldung(uebergabe, funk):
    funk.netze = ["Eins"]
    anfrage(uebergabe, art="scan")
    uebergabe.entscheidung_melden(entscheidung())
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="zustand")["zustand"]["netze"] == ["Eins"]


# --- Protokoll ohne Socket ---


def test_scan_liefert_netzliste_und_zustand(uebergabe, funk):
    antwort = anfrage(uebergabe, art="scan")
    assert antwort["ok"] is True and "grund" not in antwort
    assert antwort["zustand"] == {"netze": ["Eins", "Zwei"], "funk": "hotspot", "verbindungsfehler": None,
                                  "kandidat": False, "hotspot_aktiv": True}
    assert funk.aufrufe == ["scan"]


def test_zustand_antwortet_ohne_offenes_fenster_mit_dem_funk_und_ruehrt_den_funk_nicht_an(funk):
    u = Uebergabe(funk)
    assert anfrage(u, art="zustand")["zustand"]["funk"] is None
    u.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    antwort = anfrage(u, art="zustand")
    assert antwort["ok"] is True and "grund" not in antwort
    assert antwort["zustand"] == {"netze": [], "funk": wlan.FUNK_CLIENT, "verbindungsfehler": None, "kandidat": False,
                                  "hotspot_aktiv": False}
    assert funk.aufrufe == []


def test_scan_bereinigt_die_netzliste(funk):
    funk.netze = ["gut", "gut", "", "x" * 33, "tab\t", "ä" * 16, 7, "z"] + [f"n{i}" for i in range(100)]
    u = Uebergabe(funk)
    u.hotspot_ist_quelle(lambda: True)
    u.entscheidung_melden(entscheidung())
    netze =anfrage(u, art="scan")["zustand"]["netze"]
    assert netze[:3] == ["gut", "ä" * 16, "z"] and len(netze) == wlan_uebergabe.NETZE_MAX


def test_scan_fehler_ist_abgelehnt_und_zustand_bleibt(uebergabe, funk):
    anfrage(uebergabe, art="scan")
    funk.scan_fehler = True
    antwort = anfrage(uebergabe, art="scan")
    assert antwort["ok"] is False and antwort["grund"] == "funk_fehler"
    assert antwort["zustand"]["netze"] == ["Eins", "Zwei"]


def test_unbekannte_art_abgelehnt(uebergabe):
    for art in ("formatieren", "", None, 5, ["scan"]):
        antwort = anfrage(uebergabe, art=art)
        assert antwort["ok"] is False and antwort["grund"] == "art_unbekannt"
        assert "zustand" in antwort
    assert json.loads(uebergabe.bearbeiten(b'{"ssid": "x"}'))["grund"] == "art_unbekannt"


@pytest.mark.parametrize("roh", [b"", b"nicht json", b"[1, 2]", b'"scan"', b"null", b"\xff\xfe", b'{"art": ',
                                 b"[" * 450 + b"]" * 450])
def test_kaputte_anfrage_abgelehnt(uebergabe, roh):
    antwort = json.loads(uebergabe.bearbeiten(roh))
    assert antwort["ok"] is False and antwort["grund"] == "anfrage_ungueltig"
    assert "zustand" in antwort


def test_speichern_prueft_ssid_und_passwort(uebergabe):
    assert anfrage(uebergabe, art="speichern", ssid="", passwort=PASSWORT)["grund"] == "ssid_ungueltig"
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort="kurz")["grund"] == "passwort_ungueltig"
    assert anfrage(uebergabe, art="speichern", ssid=SSID)["grund"] == "passwort_ungueltig"
    assert anfrage(uebergabe, art="speichern", passwort=PASSWORT)["grund"] == "ssid_ungueltig"
    assert anfrage(uebergabe, art="scan")["zustand"]["kandidat"] is False


def test_antwort_nennt_nie_den_wert(uebergabe):
    roh = uebergabe.bearbeiten(json.dumps({"art": "speichern", "ssid": SSID, "passwort": "zu kurz"}).encode()).decode()
    assert SSID not in roh and "zu kurz" not in roh
    roh = uebergabe.bearbeiten(json.dumps({"art": "speichern", "ssid": SSID, "passwort": PASSWORT}).encode()).decode()
    assert PASSWORT not in roh and SSID not in roh

def test_speichern_merkt_kandidat_nur_im_speicher(uebergabe, funk):
    antwort = anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert antwort["ok"] is True and antwort["zustand"]["kandidat"] is True
    assert funk.aufrufe == []  # nichts gespeichert, nichts verbunden


def test_verbinden_ohne_kandidat(uebergabe, funk):
    antwort = anfrage(uebergabe, art="verbinden")
    assert antwort["ok"] is False and antwort["grund"] == "kein_kandidat"
    assert funk.aufrufe == []


def test_verbinden_antwortet_sofort_ohne_funk_aufruf_und_der_takt_fuehrt_es_einmal_aus(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    assert funk.aufrufe == []  # der Funk-Versuch dauert bis zu 90 s: nie im Socket-Handler
    uebergabe.versuch_ausfuehren()
    uebergabe.versuch_ausfuehren()
    assert funk.aufrufe == [("verbinden", SSID, PASSWORT)]


def test_funk_fehler_beim_verbinden_erscheint_nicht_als_antwort_und_das_fenster_oeffnet_wieder(uebergabe, funk):
    def kaputt(ssid, passwort):
        raise OSError("kein Funk")

    funk.verbinden = kaputt
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    uebergabe.versuch_ausfuehren()  # wirft nicht
    assert anfrage(uebergabe, art="scan")["grund"] == "kein_fenster"  # bis der Takt meldet
    uebergabe.entscheidung_melden(entscheidung())  # der Dienst oeffnet den Hotspot neu
    assert anfrage(uebergabe, art="scan")["ok"] is True
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["ok"] is True


def _scheitern_lassen(uebergabe, funk):
    funk.verbinden_fehler = OSError("kein Funk")
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    assert uebergabe.versuch_steht_an is True
    uebergabe.versuch_ausfuehren()
    assert uebergabe.versuch_steht_an is False


def test_funk_fehler_beim_versuch_erscheint_als_grund_im_zustand(uebergabe, funk):
    _scheitern_lassen(uebergabe, funk)
    uebergabe.entscheidung_melden(entscheidung())  # die Entscheidung kennt keinen Fehler: der Funk antwortete nicht
    assert anfrage(uebergabe, art="scan")["zustand"]["verbindungsfehler"] == "funk_fehler"


def test_ein_eigener_fehler_der_entscheidung_geht_dem_funk_fehler_vor(uebergabe, funk):
    _scheitern_lassen(uebergabe, funk)
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_NETZ_FEHLT))
    assert anfrage(uebergabe, art="scan")["zustand"]["verbindungsfehler"] == "netz_fehlt"


def test_ein_neuer_versuch_loescht_den_funk_fehler(uebergabe, funk):
    _scheitern_lassen(uebergabe, funk)
    uebergabe.entscheidung_melden(entscheidung())
    funk.verbinden_fehler = None
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)  # der Kandidat des Fehlschlags ist verworfen
    assert anfrage(uebergabe, art="verbinden")["zustand"]["verbindungsfehler"] is None
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="scan")["zustand"]["verbindungsfehler"] is None


def test_ein_ersetztes_profil_loescht_den_funk_fehler(uebergabe, funk):
    _scheitern_lassen(uebergabe, funk)
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_HOTSPOT))
    assert anfrage(uebergabe, art="scan")["zustand"]["verbindungsfehler"] is None


def test_profil_wird_erst_nach_erfolg_ersetzt(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    # Der Takt fuehrt den Versuch aus und meldet gleich den Fehlschlag (der Hotspot oeffnet neu): kein Ersetzen, der
    # Kandidat ist verworfen
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_HOTSPOT, fehler=wlan.VERSUCH_PASSWORT_FALSCH))
    assert not any(a[0] == "profil_ersetzen" for a in funk.aufrufe if isinstance(a, tuple))
    # Neuer Versuch mit neu gespeichertem Kandidaten, Erfolg: jetzt wird das Profil ersetzt, der Kandidat ist danach weg
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    assert funk.aufrufe[-1] == ("profil_ersetzen", SSID, PASSWORT)
    assert anfrage(uebergabe, art="scan")["zustand"]["kandidat"] is False
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))  # ein zweites Mal: nichts mehr
    assert sum(1 for a in funk.aufrufe if isinstance(a, tuple) and a[0] == "profil_ersetzen") == 1


def test_die_meldung_der_entscheidung_sagt_ob_das_profil_ersetzt_wurde(uebergabe, funk):
    assert uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_HOTSPOT)) is False
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    assert uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True)) is True
    assert uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True)) is False  # nichts mehr zu ersetzen


def test_ein_gescheitertes_ersetzen_ist_kein_wechsel(uebergabe, funk):
    def kaputt(ssid, passwort):
        raise OSError("Platte voll")

    funk.profil_ersetzen = kaputt
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    assert uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True)) is False


def test_antwort_traegt_zustand_und_verbindungsgrund(uebergabe):
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_HOTSPOT, fehler=wlan.VERSUCH_NETZ_FEHLT))
    zustand = anfrage(uebergabe, art="scan")["zustand"]
    assert zustand["funk"] == "hotspot" and zustand["verbindungsfehler"] == "netz_fehlt"
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    zustand = anfrage(uebergabe, art="speichern", ssid="", passwort="")["zustand"]
    assert zustand["funk"] == "client" and zustand["verbindungsfehler"] is None


def test_ohne_offenes_fenster_nichts_ausser_zustand(funk):
    u = Uebergabe(funk)
    for art in ("scan", "speichern", "verbinden"):
        antwort = anfrage(u, art=art, ssid=SSID, passwort=PASSWORT)
        assert antwort["ok"] is False and antwort["grund"] == "kein_fenster"
        assert antwort["zustand"]["funk"] is None
    u.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    assert anfrage(u, art="scan")["grund"] == "kein_fenster"
    assert funk.aufrufe == []


def test_sechstes_speichern_je_fenster_abgelehnt(uebergabe):
    assert SPEICHERN_JE_FENSTER == 5
    for _ in range(5):
        assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["ok"] is True
    antwort = anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert antwort["ok"] is False and antwort["grund"] == "zu_viele_anfragen"


def test_ungueltige_eingaben_zaehlen_mit(uebergabe):
    for _ in range(5):
        anfrage(uebergabe, art="speichern", ssid=SSID, passwort="kurz")
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["grund"] == "zu_viele_anfragen"


def test_zaehler_setzt_beim_naechsten_oeffnen_zurueck(uebergabe):
    for _ in range(6):
        anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    # Hotspot bleibt offen: weiter gesperrt, auch bei wiederholter Meldung desselben Zustands
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["grund"] == "zu_viele_anfragen"
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_HOTSPOT))
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["ok"] is True


def test_ersetzt_wird_nur_das_profil_des_versuchs_nicht_ein_spaeterer_kandidat(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid="Eins", passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_PASSWORT_FALSCH))  # Fehlschlag, Hotspot neu offen
    anfrage(uebergabe, art="speichern", ssid="Zwei", passwort=PASSWORT)  # ohne verbinden
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    assert not [a for a in funk.aufrufe if a[0] == "profil_ersetzen" and a[1] == "Zwei"]


def test_nach_verbinden_bleibt_das_fenster_zu_bis_der_takt_den_versuch_beendet(uebergabe, funk):
    for _ in range(5):
        anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    # Vom Annehmen bis zum Ergebnis kein zweiter Versuch, kein Speichern, kein Scan.
    for art in ("verbinden", "speichern", "scan"):
        assert anfrage(uebergabe, art=art, ssid=SSID, passwort=PASSWORT)["grund"] == "kein_fenster"
    uebergabe.versuch_ausfuehren()
    assert anfrage(uebergabe, art="verbinden")["grund"] == "kein_fenster"
    assert sum(1 for a in funk.aufrufe if a[0] == "verbinden") == 1
    # Der erste Takt danach meldet den Fehlschlag (Hotspot, vorher schon Hotspot): neues Fenster mit neuem Zaehler,
    # der Kandidat ist verworfen und wird neu gespeichert.
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_PASSWORT_FALSCH))
    assert anfrage(uebergabe, art="scan")["ok"] is True
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["ok"] is True
    assert anfrage(uebergabe, art="verbinden")["ok"] is True
    uebergabe.versuch_ausfuehren()
    assert sum(1 for a in funk.aufrufe if a[0] == "verbinden") == 2


def test_nach_erfolg_bleibt_das_fenster_zu_und_der_versuch_ist_beendet(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    assert funk.aufrufe[-1] == ("profil_ersetzen", SSID, PASSWORT)
    assert anfrage(uebergabe, art="scan")["grund"] == "kein_fenster"


@pytest.mark.parametrize("grund", ["abgelehnt", "frist_abgelaufen", None])
def test_eine_anfrage_uebernahme_fehler_wird_wie_jede_unbekannte_art_abgewiesen(funk, grund):
    u = Uebergabe(funk)
    antwort = anfrage(u, art="uebernahme_fehler", grund=grund)
    assert antwort["ok"] is False and antwort["grund"] == "art_unbekannt"
    assert not hasattr(u, "uebernahme_fehler_abholen")
    assert not hasattr(wlan_uebergabe, "ART_UEBERNAHME_FEHLER")


def test_kein_geheimnis_im_log(uebergabe, caplog):
    caplog.set_level(logging.DEBUG)
    anfrage(uebergabe, art="scan")
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort="zu kurz")
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    anfrage(uebergabe, art="geheim-" + SSID)
    uebergabe.bearbeiten(("{" + SSID).encode())
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    text = caplog.text
    assert text  # es wird protokolliert
    for geheim in (SSID, PASSWORT, "zu kurz", "Eins"):
        assert geheim not in text


# --- Unix-Socket ---


@pytest.fixture
def verzeichnis():
    ordner = Path(tempfile.mkdtemp(prefix="w"))
    yield ordner
    shutil.rmtree(ordner, ignore_errors=True)


@pytest.fixture
def server(verzeichnis, uebergabe):
    s = UebergabeServer(verzeichnis / "wlan.sock", uebergabe, erlaubte_uid=os.getuid(), lese_frist_s=0.5)
    s.oeffnen()
    yield s
    s.schliessen()


def verbinde(server):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(3)
    c.connect(str(server.pfad))
    return c


def lies(c):
    puffer = b""
    while not puffer.endswith(b"\n"):
        try:
            teil = c.recv(4096)
        except ConnectionResetError:  # ungelesene Daten beim Schliessen ohne Antwort
            break
        if not teil:
            break
        puffer += teil
    return puffer


def austausch(server, daten):
    c = verbinde(server)
    try:
        c.sendall(daten)
        assert server.bedienen(2.0) is True
        return lies(c)
    finally:
        c.close()


def test_socket_modus_0660(server):
    assert stat.S_ISSOCK(os.lstat(server.pfad).st_mode)
    assert stat.S_IMODE(os.lstat(server.pfad).st_mode) == 0o660


def test_socket_antwort_ist_eine_zeile_json(server):
    roh = austausch(server, b'{"art": "scan"}\n')
    assert roh.endswith(b"\n") and roh.count(b"\n") == 1
    antwort = json.loads(roh)
    assert antwort["ok"] is True and antwort["zustand"]["netze"] == ["Eins", "Zwei"]


def test_socket_mehrere_verbindungen_nacheinander(server):
    for _ in range(3):
        assert json.loads(austausch(server, b'{"art": "scan"}\n'))["ok"] is True


def test_socket_ablauf_speichern_verbinden(server, uebergabe, funk):
    zeile = json.dumps({"art": "speichern", "ssid": SSID, "passwort": PASSWORT}).encode() + b"\n"
    assert json.loads(austausch(server, zeile))["zustand"]["kandidat"] is True
    assert json.loads(austausch(server, b'{"art": "verbinden"}\n'))["ok"] is True
    assert funk.aufrufe == []  # die Antwort kommt vor dem Funk-Versuch; den fuehrt der Takt des Dienstes aus
    uebergabe.versuch_ausfuehren()
    assert funk.aufrufe == [("verbinden", SSID, PASSWORT)]


def test_socket_unbekannte_art_und_kaputtes_json(server):
    assert json.loads(austausch(server, b'{"art": "rm"}\n'))["grund"] == "art_unbekannt"
    assert json.loads(austausch(server, b"{kaputt\n"))["grund"] == "anfrage_ungueltig"


def test_socket_zu_lange_anfrage_abgelehnt_und_geschlossen(server, funk):
    zeile = b'{"art": "scan", "x": "' + b"a" * BEFEHL_MAX_BYTES + b'"}\n'
    c = verbinde(server)
    try:
        c.sendall(zeile[:BEFEHL_MAX_BYTES + 100])
        assert server.bedienen(2.0) is True
        antwort = json.loads(lies(c))
        assert antwort["ok"] is False and antwort["grund"] == "zu_gross"
        assert c.recv(10) == b""  # Verbindung vom Host geschlossen
    finally:
        c.close()
    assert funk.aufrufe == []


def test_socket_genau_an_der_grenze_noch_erlaubt(server):
    kopf = b'{"art": "scan", "x": "'
    ende = b'"}\n'
    zeile = kopf + b"a" * (BEFEHL_MAX_BYTES - len(kopf) - len(ende)) + ende
    assert len(zeile) == BEFEHL_MAX_BYTES
    assert json.loads(austausch(server, zeile))["ok"] is True


def test_socket_ohne_zeilenende_laeuft_in_die_frist(server, funk):
    c = verbinde(server)
    try:
        c.sendall(b'{"art": "scan"}')  # kein Zeilenende, Gegenstelle schweigt
        assert server.bedienen(2.0) is True
        assert lies(c) == b""  # ohne Antwort geschlossen
    finally:
        c.close()
    assert funk.aufrufe == []


def test_socket_verbindung_ohne_daten_blockiert_nicht_ewig(server):
    c = verbinde(server)
    try:
        assert server.bedienen(2.0) is True
        assert lies(c) == b""
    finally:
        c.close()
    assert json.loads(austausch(server, b'{"art": "scan"}\n'))["ok"] is True


def test_socket_ohne_verbindung_kehrt_nach_der_wartezeit_zurueck(server):
    assert server.bedienen(0.05) is False


def test_socket_fremde_uid_wird_ohne_antwort_geschlossen(verzeichnis, uebergabe, funk, caplog):
    caplog.set_level(logging.DEBUG)
    s = UebergabeServer(verzeichnis / "f.sock", uebergabe, erlaubte_uid=os.getuid() + 1, lese_frist_s=0.5)
    s.oeffnen()
    try:
        c = verbinde(s)
        try:
            c.sendall(b'{"art": "scan"}\n')
            assert s.bedienen(2.0) is True
            assert lies(c) == b""
        finally:
            c.close()
    finally:
        s.schliessen()
    assert funk.aufrufe == []
    assert "fremder uid" in caplog.text


def test_socket_alter_socket_wird_ersetzt(verzeichnis, uebergabe):
    pfad = verzeichnis / "alt.sock"
    alt = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    alt.bind(str(pfad))
    alt.close()  # Altlast eines abgestuerzten Dienstes
    s = UebergabeServer(pfad, uebergabe, erlaubte_uid=os.getuid())
    s.oeffnen()
    try:
        assert stat.S_ISSOCK(os.lstat(pfad).st_mode)
    finally:
        s.schliessen()
    assert not pfad.exists() and not pfad.is_symlink()


def test_socket_symlink_wird_nicht_geloescht_und_start_scheitert(verzeichnis, uebergabe):
    ziel = verzeichnis / "ziel.txt"
    ziel.write_text("wichtig", encoding="utf-8")
    pfad = verzeichnis / "link.sock"
    pfad.symlink_to(ziel)
    with pytest.raises(UebergabeFehler):
        UebergabeServer(pfad, uebergabe, erlaubte_uid=os.getuid()).oeffnen()
    assert pfad.is_symlink() and ziel.read_text(encoding="utf-8") == "wichtig"


def test_socket_symlink_auf_socket_wird_nicht_gefolgt(verzeichnis, uebergabe):
    echt = verzeichnis / "echt.sock"
    s0 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s0.bind(str(echt))
    s0.close()
    pfad = verzeichnis / "link.sock"
    pfad.symlink_to(echt)
    with pytest.raises(UebergabeFehler):
        UebergabeServer(pfad, uebergabe, erlaubte_uid=os.getuid()).oeffnen()
    assert pfad.is_symlink() and stat.S_ISSOCK(os.lstat(echt).st_mode)


def test_socket_reguelaere_datei_wird_nicht_geloescht(verzeichnis, uebergabe):
    pfad = verzeichnis / "datei.sock"
    pfad.write_text("wichtig", encoding="utf-8")
    with pytest.raises(UebergabeFehler):
        UebergabeServer(pfad, uebergabe, erlaubte_uid=os.getuid()).oeffnen()
    assert pfad.read_text(encoding="utf-8") == "wichtig"


def test_socket_verzeichnis_fehlt_scheitert_laut(verzeichnis, uebergabe):
    with pytest.raises(UebergabeFehler):
        UebergabeServer(verzeichnis / "fehlt" / "w.sock", uebergabe, erlaubte_uid=os.getuid()).oeffnen()


def test_schliessen_entfernt_nur_den_eigenen_socket(verzeichnis, uebergabe):
    pfad = verzeichnis / "s.sock"
    s = UebergabeServer(pfad, uebergabe, erlaubte_uid=os.getuid())
    s.oeffnen()
    s.schliessen()
    s.schliessen()  # zweimal ist harmlos
    pfad.write_text("fremd", encoding="utf-8")
    s.schliessen()
    assert pfad.read_text(encoding="utf-8") == "fremd"


def test_socket_kein_geheimnis_im_log(server, caplog):
    caplog.set_level(logging.DEBUG)
    austausch(server, json.dumps({"art": "speichern", "ssid": SSID, "passwort": PASSWORT}).encode() + b"\n")
    austausch(server, json.dumps({"art": "speichern", "ssid": SSID, "passwort": "kurz"}).encode() + b"\n")
    austausch(server, b'{"art": "verbinden"}\n')
    austausch(server, ("{" + SSID + PASSWORT + "\n").encode())
    for geheim in (SSID, PASSWORT):
        assert geheim not in caplog.text


def test_fenster_ohne_offenen_hotspot_lehnt_scan_speichern_und_verbinden_ab(funk):
    u = Uebergabe(funk)
    u.hotspot_ist_quelle(lambda: False)  # das Soll ist Hotspot, das Ist nicht
    u.entscheidung_melden(entscheidung())
    for art in ("scan", "speichern", "verbinden"):
        antwort = anfrage(u, art=art, ssid=SSID, passwort=PASSWORT)
        assert antwort["ok"] is False and antwort["grund"] == "kein_fenster"
    assert antwort["zustand"]["kandidat"] is False and funk.aufrufe == []
    u.hotspot_ist_quelle(lambda: True)
    assert anfrage(u, art="scan")["ok"] is True


def test_der_kandidat_faellt_mit_dem_ende_des_fensters(uebergabe):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    assert anfrage(uebergabe, art="zustand")["zustand"]["kandidat"] is True
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))
    assert anfrage(uebergabe, art="zustand")["zustand"]["kandidat"] is False
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="verbinden")["grund"] == "kein_kandidat"


def test_der_kandidat_faellt_nach_einem_fehlschlag(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_PASSWORT_FALSCH))
    assert anfrage(uebergabe, art="zustand")["zustand"]["kandidat"] is False
    assert anfrage(uebergabe, art="verbinden")["grund"] == "kein_kandidat"


def test_der_kandidat_faellt_nach_einem_funk_fehler_des_versuchs(uebergabe, funk):
    funk.verbinden_fehler = OSError("kein Funk")
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung())
    assert anfrage(uebergabe, art="zustand")["zustand"]["kandidat"] is False


def test_hotspot_aktiv_fragt_die_quelle_bei_jeder_antwort_und_ist_ohne_quelle_falsch(funk):
    u = Uebergabe(funk)
    u.entscheidung_melden(entscheidung())
    assert anfrage(u, art="zustand")["zustand"]["hotspot_aktiv"] is False
    aktiv = [True]
    u.hotspot_ist_quelle(lambda: aktiv[0])
    assert anfrage(u, art="zustand")["zustand"]["hotspot_aktiv"] is True
    aktiv[0] = False
    assert anfrage(u, art="zustand")["zustand"]["hotspot_aktiv"] is False
    assert anfrage(u, art="scan")["zustand"]["hotspot_aktiv"] is False


def _haelt_passwort(uebergabe):
    return any(PASSWORT in (w if isinstance(w, tuple) else (w,)) for w in vars(uebergabe).values())


def test_nach_einem_fehlschlag_haelt_das_objekt_das_passwort_nicht_mehr(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    assert _haelt_passwort(uebergabe)  # waehrend des Versuchs ist es gebraucht
    uebergabe.entscheidung_melden(entscheidung(fehler=wlan.VERSUCH_PASSWORT_FALSCH))
    assert not _haelt_passwort(uebergabe)


def test_nach_erfolg_ohne_ersetzen_haelt_das_objekt_das_passwort_nicht_mehr(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT))  # Soll Client ohne Ersetzen
    assert not _haelt_passwort(uebergabe)


def test_nach_dem_ersetzen_haelt_das_objekt_das_passwort_nicht_mehr(uebergabe, funk):
    anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)
    anfrage(uebergabe, art="verbinden")
    uebergabe.versuch_ausfuehren()
    uebergabe.entscheidung_melden(entscheidung(wlan.FUNK_CLIENT, ersetzen=True))
    assert not _haelt_passwort(uebergabe)


# --- Gespeichertes WLAN loeschen: der Host prueft Hotspot und Absender selbst ---

ABSENDER_IM_BEREICH = "10.213.47.20"


def test_loeschen_mit_offenem_hotspot_und_absender_im_dhcp_bereich_loescht_die_profile(uebergabe, funk):
    antwort = anfrage(uebergabe, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert antwort["ok"] is True
    assert funk.aufrufe == ["profile_loeschen"]
    assert antwort["zustand"]["hotspot_aktiv"] is True and antwort["zustand"]["funk"] == wlan.FUNK_HOTSPOT


@pytest.mark.parametrize("absender", ["10.213.47.10", "10.213.47.50"])
def test_loeschen_gilt_an_den_grenzen_des_dhcp_bereichs(uebergabe, funk, absender):
    assert anfrage(uebergabe, art="loeschen", absender=absender)["ok"] is True
    assert funk.aufrufe == ["profile_loeschen"]


@pytest.mark.parametrize("absender", [
    "10.213.47.9", "10.213.47.51", "10.213.47.1", "10.213.48.20", "192.168.1.20", "127.0.0.1", "::1",
    "10.213.47.20/24", " 10.213.47.20", "", None, 20, ["10.213.47.20"], "geheim"])
def test_loeschen_lehnt_absender_ausserhalb_des_dhcp_bereichs_ab(uebergabe, funk, absender):
    antwort = anfrage(uebergabe, art="loeschen", absender=absender)
    assert antwort["ok"] is False and antwort["grund"] == "absender_fremd"
    assert funk.aufrufe == []


def test_loeschen_ohne_absender_wird_abgelehnt(uebergabe, funk):
    antwort = anfrage(uebergabe, art="loeschen")
    assert antwort["ok"] is False and antwort["grund"] == "absender_fremd"
    assert funk.aufrufe == []


def test_loeschen_ohne_offenen_hotspot_wird_abgelehnt(funk):
    u = Uebergabe(funk)
    u.hotspot_ist_quelle(lambda: False)
    u.entscheidung_melden(entscheidung())
    antwort = anfrage(u, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert antwort["ok"] is False and antwort["grund"] == "kein_fenster"
    assert funk.aufrufe == []


def test_loeschen_ohne_fenster_laut_zeitsteuerung_wird_abgelehnt(funk):
    u = Uebergabe(funk)
    u.hotspot_ist_quelle(lambda: True)
    u.entscheidung_melden(entscheidung(funk=wlan.FUNK_CLIENT))
    antwort = anfrage(u, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert antwort["ok"] is False and antwort["grund"] == "kein_fenster"
    assert funk.aufrufe == []


def test_loeschen_scheitert_am_funk_mit_funk_fehler(uebergabe, funk):
    funk.loeschen_fehler = OSError("Platte")
    antwort = anfrage(uebergabe, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert antwort["ok"] is False and antwort["grund"] == "funk_fehler"


def test_loeschen_verwirft_den_kandidaten_und_laesst_das_fenster_offen(uebergabe, funk):
    assert anfrage(uebergabe, art="speichern", ssid=SSID, passwort=PASSWORT)["zustand"]["kandidat"] is True
    antwort = anfrage(uebergabe, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert antwort["ok"] is True and antwort["zustand"]["kandidat"] is False
    assert anfrage(uebergabe, art="scan")["ok"] is True  # das Fenster ist weiter offen
    assert not _haelt_passwort(uebergabe)


def test_loeschen_nennt_den_absender_nicht_im_log(uebergabe, caplog):
    caplog.set_level(logging.DEBUG)
    anfrage(uebergabe, art="loeschen", absender=ABSENDER_IM_BEREICH)
    assert ABSENDER_IM_BEREICH not in caplog.text
