"""Funk-Anbindung des WLAN-Dienstes: Hotspot (hostapd samt DHCP ueber networkd), Heim-WLAN (iwd mit gespeicherter
Passphrase), Scan. Alle Prozessaufrufe laufen ueber einen Laeufer; hier eine Attrappe, alle Dateien in tmp_path."""
import logging
import os
import stat
import sys

import pytest

from smartheat_host import wlan
from smartheat_host.wlan_funk import (
    FunkAnbindung,
    Kindprozess,
    SystemLaeufer,
    profil_dateiname,
)

SSID = "Heimnetz Mueller"
PASSWORT = "geheimes-passwort-123"
WERK_SSID = "Setwell-0001"
PMK = "ab" * 32
GEHEIM = (PASSWORT, PMK)


class ProzessAttrappe:
    def __init__(self, zeilen=("AP-ENABLED",), haengt=False):
        self.zeilen = list(zeilen)
        self.haengt = haengt  # beendet sich auf terminate nicht
        self.beendet = False
        self.ereignisse = []
        self.verworfen = False

    def poll(self):
        return 0 if self.beendet else None

    def zeile(self, frist_s):
        return self.zeilen.pop(0) if self.zeilen else None

    def verwerfen(self):
        self.verworfen = True

    def terminate(self):
        self.ereignisse.append("terminate")
        if not self.haengt:
            self.beendet = True

    def kill(self):
        self.ereignisse.append("kill")
        self.beendet = True

    def wait(self, frist_s):
        if not self.beendet:
            raise TimeoutError("haengt")


class LaeuferAttrappe:
    def __init__(self, verlauf):
        self.verlauf = verlauf  # gemeinsame Liste der Ereignisse
        self.aufrufe = []
        self.antworten = {}  # argv-Tuple -> (rc, ausgabe) oder Funktion(argv) -> (rc, ausgabe)
        self.prozess = ProzessAttrappe()
        self.gestartet = []
        self.ausnahme = None

    def antwort_setzen(self, *argv, rc=0, ausgabe=""):
        self.antworten[argv] = (rc, ausgabe)

    def ausfuehren(self, argv, frist_s):
        self.aufrufe.append(list(argv))
        self.verlauf.append(("ausfuehren", *argv))
        if self.ausnahme is not None:
            raise self.ausnahme
        antwort = self.antworten.get(tuple(argv), (0, ""))
        return antwort(argv) if callable(antwort) else antwort

    def starten(self, argv):
        self.gestartet.append(list(argv))
        self.verlauf.append(("starten", *argv))
        return self.prozess


class Zeit:
    """Uhr, die nur durch Schlafen vorrueckt."""

    def __init__(self):
        self.jetzt = 0.0

    def __call__(self):
        return self.jetzt

    def schlafen(self, s):
        self.jetzt += s


@pytest.fixture
def verlauf():
    return []


@pytest.fixture
def laeufer(verlauf):
    obj = LaeuferAttrappe(verlauf)
    obj.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="3: wlan0 inet 192.168.2.31/24 brd x\n")
    return obj


@pytest.fixture
def pfade(tmp_path):
    return {"arbeitsordner": tmp_path / "wlan", "networkd_datei": tmp_path / "net" / "60-smartheat-hotspot.network",
            "iwd_ordner": tmp_path / "iwd"}


@pytest.fixture
def funk(laeufer, pfade):
    zeit = Zeit()
    return FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)


def modus(pfad):
    return stat.S_IMODE(os.stat(pfad).st_mode)


def index(verlauf, *anfang):
    return next(i for i, e in enumerate(verlauf) if e[: len(anfang)] == anfang)


# --- Hotspot oeffnen ---


def test_oeffnen_schreibt_hostapd_conf_und_networkd_datei(funk, laeufer, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    conf = pfade["arbeitsordner"] / "hostapd.conf"
    assert modus(conf) == 0o600
    zeilen = conf.read_text().splitlines()
    for erwartet in ("interface=wlan0", "driver=nl80211", f"ssid={WERK_SSID}", "country_code=DE", "hw_mode=g", "channel=1",
                     "wpa=2", "wpa_key_mgmt=WPA-PSK", "rsn_pairwise=CCMP", f"wpa_psk={PMK}",
                     f"ctrl_interface={pfade['arbeitsordner']}/hostapd"):
        assert erwartet in zeilen
    netz = pfade["networkd_datei"].read_text()
    for erwartet in ("[Match]", "Name=wlan0", "Address=10.213.47.1/24", "DHCPServer=yes", "[DHCPServer]", "EmitDNS=no",
                     "EmitRouter=no", "PoolOffset=10", "PoolSize=41"):
        assert erwartet in netz.splitlines()
    assert laeufer.gestartet == [["hostapd", str(conf)]]
    assert funk.hotspot_offen


def test_oeffnen_stoppt_iwd_zuerst_und_laedt_networkd(funk, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert index(verlauf, "ausfuehren", "systemctl", "stop", "iwd") < index(verlauf, "starten", "hostapd")
    assert index(verlauf, "ausfuehren", "networkctl", "reload") < index(verlauf, "starten", "hostapd")


def test_oeffnen_gibt_den_ausgabestrom_nach_bereitschaft_frei(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert laeufer.prozess.verworfen


def test_oeffnen_ohne_bereit_zeile_raeumt_auf_und_startet_iwd(funk, laeufer, verlauf, pfade):
    laeufer.prozess = ProzessAttrappe(zeilen=["irgendwas"])
    with pytest.raises(OSError) as fehler:
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert PMK not in str(fehler.value)
    assert not funk.hotspot_offen
    assert "terminate" in laeufer.prozess.ereignisse
    assert not (pfade["arbeitsordner"] / "hostapd.conf").exists()
    assert not pfade["networkd_datei"].exists()
    assert verlauf[-1] == ("ausfuehren", "systemctl", "start", "iwd")


def test_oeffnen_wenn_hostapd_nicht_startet(funk, laeufer, verlauf, pfade):
    def kaputt(argv):
        raise FileNotFoundError("hostapd")

    laeufer.starten = kaputt
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert not pfade["networkd_datei"].exists()
    assert verlauf[-1] == ("ausfuehren", "systemctl", "start", "iwd")


@pytest.mark.parametrize("ssid, pmk", [("", PMK), ("a\nb", PMK), ("ä", PMK), ("x" * 33, PMK), (WERK_SSID, "zz" * 32),
                                      (WERK_SSID, "ab" * 31)])
def test_oeffnen_lehnt_ungueltige_werte_ab_bevor_etwas_geschieht(funk, verlauf, ssid, pmk):
    with pytest.raises(ValueError) as fehler:
        funk.hotspot_oeffnen(ssid, pmk)
    assert pmk not in str(fehler.value)
    assert verlauf == []


def test_oeffnen_ist_idempotent(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert len(laeufer.gestartet) == 1


def test_hotspot_lebt_folgt_dem_prozess(funk, laeufer):
    assert not funk.hotspot_lebt()
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert funk.hotspot_lebt()
    laeufer.prozess.beendet = True
    assert not funk.hotspot_lebt()


# --- Hotspot schliessen ---


def test_schliessen_raeumt_auf_und_startet_iwd(funk, laeufer, verlauf, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.hotspot_schliessen()
    assert laeufer.prozess.ereignisse == ["terminate"]
    assert not (pfade["arbeitsordner"] / "hostapd.conf").exists()
    assert not pfade["networkd_datei"].exists()
    assert verlauf == [("ausfuehren", "networkctl", "reload"), ("ausfuehren", "ip", "addr", "flush", "dev", "wlan0"),
                       ("ausfuehren", "systemctl", "start", "iwd")]
    assert not funk.hotspot_offen


def test_schliessen_beendet_hartnaeckiges_hostapd_per_kill(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.prozess.haengt = True
    funk.hotspot_schliessen()
    assert laeufer.prozess.ereignisse == ["terminate", "kill"]


def test_schliessen_ohne_offenen_hotspot_tut_nichts(funk, verlauf):
    funk.hotspot_schliessen()
    assert verlauf == []


def test_schliessen_arbeitet_alle_schritte_ab_und_meldet_den_fehler(funk, laeufer, verlauf, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen("networkctl", "reload", rc=1)
    laeufer.antwort_setzen("systemctl", "start", "iwd", rc=1)
    verlauf.clear()
    with pytest.raises(OSError):
        funk.hotspot_schliessen()
    assert not pfade["networkd_datei"].exists()
    assert ("ausfuehren", "systemctl", "start", "iwd") in verlauf
    assert ("ausfuehren", "ip", "addr", "flush", "dev", "wlan0") in verlauf
    assert not funk.hotspot_offen


# --- Verbinden mit dem Heim-WLAN ---


def profil(pfade, ssid=SSID):
    return pfade["iwd_ordner"] / profil_dateiname(ssid)


def test_profil_dateiname():
    assert profil_dateiname("Heim_netz-1") == "Heim_netz-1.psk"
    assert profil_dateiname("Heimnetz Mueller") == "Heimnetz Mueller.psk"
    assert profil_dateiname("Café") == "=" + "Café".encode().hex() + ".psk"
    assert profil_dateiname("../x") == "=" + b"../x".hex() + ".psk"


def test_verbinden_erfolg_schreibt_profil_mit_passphrase(funk, laeufer, pfade):
    funk.verbinden(SSID, PASSWORT)
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n"
    assert modus(profil(pfade)) == 0o600
    assert ["iwctl", "station", "wlan0", "connect", SSID] in laeufer.aufrufe
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG
    assert funk.ergebnis_abholen() is None


def test_verbinden_schreibt_64_hex_als_vorschluessel(funk, pfade):
    funk.verbinden(SSID, PMK)
    assert profil(pfade).read_text() == f"[Security]\nPreSharedKey={PMK}\n"


def test_verbinden_gibt_das_passwort_nie_als_argument(funk, laeufer):
    funk.verbinden(SSID, PASSWORT)
    for argv in laeufer.aufrufe + laeufer.gestartet:
        assert not any(PASSWORT in teil for teil in argv)


def test_verbinden_schliesst_zuerst_den_offenen_hotspot(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.verbinden(SSID, PASSWORT)
    assert index(verlauf, "ausfuehren", "systemctl", "start", "iwd") < index(verlauf, "ausfuehren", "iwctl")
    assert not funk.hotspot_offen
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG


def test_verbinden_sichert_altprofil_und_ersetzt_es_erst_nach_erfolg(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("[Security]\nPassphrase=altaltalt\n")
    funk.verbinden(SSID, PASSWORT)
    assert (pfade["arbeitsordner"] / "alt" / "Altnetz.psk").exists()  # bis zur Bestaetigung gesichert
    funk.profil_ersetzen(SSID, PASSWORT)
    assert not alt.exists()
    assert not list((pfade["arbeitsordner"] / "alt").glob("*"))
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n"
    assert modus(profil(pfade)) == 0o600


def test_verbinden_misserfolg_stellt_das_altprofil_her(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("[Security]\nPassphrase=altaltalt\n")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Invalid network name\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not profil(pfade).exists()
    assert alt.read_text() == "[Security]\nPassphrase=altaltalt\n"
    assert modus(alt) == 0o600
    assert not list((pfade["arbeitsordner"] / "alt").glob("*"))


def test_verbinden_misserfolg_ohne_altprofil_hinterlaesst_nichts(funk, laeufer, pfade):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Invalid network name\n")
    funk.verbinden(SSID, PASSWORT)
    assert list(pfade["iwd_ordner"].glob("*")) == []


def test_verbinden_falsches_passwort_bei_sichtbarer_ssid(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Operation failed\n")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks",
                           ausgabe=f"\x1b[1;37m  Available networks\x1b[0m\n  > \x1b[0m{SSID}      psk    ****\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_PASSWORT_FALSCH


def test_verbinden_fehlschlag_bei_unsichtbarer_ssid_ist_netz_fehlt(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Operation failed\n")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Andere      psk    ***\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT


def test_verbinden_ohne_adresse_bis_zur_frist_scheitert_und_stellt_her(funk, laeufer, pfade):
    laeufer.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not profil(pfade).exists()


def test_verbinden_unbekannter_fehler_ist_netz_fehlt(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="was ganz anderes\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT


def test_verbinden_wenn_der_laeufer_scheitert_wirft_oserror_und_stellt_her(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")
    laeufer.ausnahme = TimeoutError("iwctl")
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    assert alt.read_text() == "alt"
    assert not profil(pfade).exists()


# --- Passwort nie in Log und Ausnahme ---


def test_passwort_und_pmk_stehen_in_keinem_log_und_keiner_ausnahme(funk, laeufer, caplog):
    caplog.set_level(logging.DEBUG)
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe=f"Operation failed {PASSWORT}\n")
    texte = []
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    funk.verbinden(SSID, PASSWORT)
    funk.hotspot_schliessen()
    laeufer.ausnahme = OSError("Laeufer kaputt")
    for aufruf in (lambda: funk.verbinden(SSID, PASSWORT), lambda: funk.hotspot_oeffnen(WERK_SSID, PMK),
                   lambda: funk.profil_ersetzen(SSID, PASSWORT)):
        try:
            aufruf()
        except OSError as fehler:
            texte.append(str(fehler) + repr(fehler))
    gesamt = caplog.text + "".join(texte)
    for geheim in GEHEIM:
        assert geheim not in gesamt


# --- Scan ---

IW_AUSGABE = """BSS aa:bb:cc:dd:ee:01(on wlan0)
\tfreq: 2412
\tSSID: Eins
BSS aa:bb:cc:dd:ee:02(on wlan0)
\tSSID: Zwei Netz
BSS aa:bb:cc:dd:ee:03(on wlan0)
\tSSID:
BSS aa:bb:cc:dd:ee:04(on wlan0)
\tSSID: \\x00\\x00\\x00
BSS aa:bb:cc:dd:ee:05(on wlan0)
\tSSID: Caf\\xc3\\xa9
BSS aa:bb:cc:dd:ee:06(on wlan0)
\tSSID: Eins
"""


def test_scan_im_hotspot_nutzt_iw_mit_ap_force(funk, laeufer):
    laeufer.antwort_setzen("iw", "dev", "wlan0", "scan", "ap-force", ausgabe=IW_AUSGABE)
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert funk.scan() == ["Eins", "Zwei Netz", "Café"]


def test_scan_im_hotspot_faellt_auf_die_liste_vor_dem_oeffnen_zurueck(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Vorher      psk    ****\n")
    assert funk.scan() == ["Vorher"]  # Station-Zustand: merkt die Liste
    laeufer.antwort_setzen("iw", "dev", "wlan0", "scan", "ap-force", rc=240, ausgabe="command failed: Device or resource busy")
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert funk.scan() == ["Vorher"]


def test_oeffnen_scannt_vorher_best_effort(funk, laeufer, verlauf):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Vorher      psk    ****\n")
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert index(verlauf, "ausfuehren", "iwctl", "station", "wlan0", "scan") < index(verlauf, "ausfuehren", "systemctl", "stop")
    laeufer.antwort_setzen("iw", "dev", "wlan0", "scan", "ap-force", rc=1)
    assert funk.scan() == ["Vorher"]


def test_scan_im_hotspot_ohne_jede_liste_ist_leer(funk, laeufer):
    laeufer.antwort_setzen("iw", "dev", "wlan0", "scan", "ap-force", rc=1)
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert funk.scan() == []


GET_NETWORKS = (
    "\x1b[0m\n                               \x1b[1;90mAvailable networks\x1b[0m\n"
    "--------------------------------------------------------------------------------\n"
    "    \x1b[1;90mNetwork name                    Security  Signal\x1b[0m\n"
    "--------------------------------------------------------------------------------\n"
    "\x1b[1;90m  > \x1b[0mHaLuMi                          psk       \x1b[1;90m****\x1b[0m\n"
    "    Mein WLAN                       open      **\n"
    "    Cafe 5G                         8021x     ***\n")


def test_scan_im_station_zustand_nutzt_iwctl_und_entfernt_ansi(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe=GET_NETWORKS)
    assert funk.scan() == ["HaLuMi", "Mein WLAN", "Cafe 5G"]
    assert ["iwctl", "station", "wlan0", "scan"] in laeufer.aufrufe


def test_scan_im_station_zustand_ohne_antwort_wirft_oserror(funk, laeufer):
    laeufer.ausnahme = TimeoutError("iwctl")
    with pytest.raises(OSError):
        funk.scan()


# --- echter Laeufer (nur harmlose Aufrufe des eigenen Interpreters) ---


def test_systemlaeufer_stdin_ist_leer_und_ausgabe_kommt_zurueck():
    rc, ausgabe = SystemLaeufer().ausfuehren(
        [sys.executable, "-I", "-c", "import sys; print(repr(sys.stdin.read())); print('fehler', file=sys.stderr)"], 10)
    assert rc == 0
    assert "''" in ausgabe and "fehler" in ausgabe


def test_systemlaeufer_frist_wirft_timeouterror():
    with pytest.raises(TimeoutError):
        SystemLaeufer().ausfuehren([sys.executable, "-I", "-c", "import time; time.sleep(30)"], 0.3)


def test_systemlaeufer_fehlender_befehl_wirft_oserror():
    with pytest.raises(OSError):
        SystemLaeufer().ausfuehren(["/nicht/vorhanden/befehl"], 1)


def test_kindprozess_liefert_zeilen_mit_frist_und_wird_beendet():
    prozess = SystemLaeufer().starten(
        [sys.executable, "-I", "-u", "-c", "import time; print('hallo'); print('AP-ENABLED'); time.sleep(30)"])
    assert isinstance(prozess, Kindprozess)
    try:
        assert prozess.zeile(5) == "hallo"
        assert prozess.zeile(5) == "AP-ENABLED"
        assert prozess.zeile(0.2) is None  # nichts mehr, aber lebt noch
        assert prozess.poll() is None
    finally:
        prozess.terminate()
        prozess.wait(5)
    assert prozess.poll() is not None
