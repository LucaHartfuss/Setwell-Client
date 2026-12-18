"""Funk-Anbindung des WLAN-Dienstes: Hotspot (hostapd, DHCP und DNS ueber dnsmasq), Heim-WLAN (iwd mit gespeicherter
Passphrase), Scan. Alle Prozessaufrufe laufen ueber einen Laeufer; hier eine Attrappe, alle Dateien in tmp_path."""
import json
import logging
import os
import stat
import sys
import time

import pytest
from smartheat_core import dateien

from smartheat_host import diag, wlan
from smartheat_host.wlan_funk import (
    NFT_HOTSPOT_DATEI,
    STATION_ABFRAGE_FRIST_S,
    FunkAnbindung,
    Kindprozess,
    SchliessenOffen,
    SystemLaeufer,
    dhcp_ereignis,
    profil_dateiname,
)
from smartheat_host.wlan_uebergabe import Uebergabe

SSID = "Heimnetz Mueller"
PASSWORT = "geheimes-passwort-123"
WERK_SSID = "Setwell-0001"
PMK = "ab" * 32
NFT_LADEN = ("ausfuehren", "nft", "-f", NFT_HOTSPOT_DATEI)
NFT_PRUEFEN = ("ausfuehren", "nft", "list", "table", "inet", "smartheat_hotspot")
NFT_LOESCHEN = ("ausfuehren", "nft", "delete", "table", "inet", "smartheat_hotspot")
IWD_START = ("ausfuehren", "systemctl", "start", "iwd")
GEHEIM = (PASSWORT, PMK)
HOTSPOT_ADRESSE_ABFRAGE = ("ip", "-4", "-o", "addr", "show", "dev", "wlan0", "to", "10.213.47.1")
ADRESSE_ENTFERNEN = ("ausfuehren", "ip", "addr", "del", "10.213.47.1/24", "dev", "wlan0")
RELOAD = ("ausfuehren", "networkctl", "reload")
HOTSPOT_ADRESSE_DA ="3: wlan0    inet 10.213.47.1/24 brd 10.213.47.255 scope global wlan0\n"
GET_NETWORKS_ABFRAGE = ("iwctl", "station", "wlan0", "get-networks")
SENDHOSTNAME = "\n[IPv4]\nSendHostname=true\n"  # iwd sendet den Hostnamen nur auf Wunsch (Etikett-Adresse am Router)
KANDIDAT_EINSTELLUNG ="\n[Settings]\nAutoConnect=false\n"  # nur unser connect verbindet, nicht iwds Autoconnect


class ProzessAttrappe:
    def __init__(self, zeilen=("AP-ENABLED",), haengt=False, name=None, verlauf=None):
        self.name = name
        self.verlauf = verlauf  # gemeinsame Ereignisliste (optional)
        self.zeilen = list(zeilen)
        self.haengt = haengt  # beendet sich auf terminate nicht
        self.beendet = False
        self.ereignisse = []
        self.verworfen = False
        self.weitergeleitet = None

    def poll(self):
        return 0 if self.beendet else None

    def zeile(self, frist_s):
        return self.zeilen.pop(0) if self.zeilen else None

    def verwerfen(self):
        self.verworfen = True

    def weiterleiten(self, filter_fn):
        self.weitergeleitet = filter_fn

    def terminate(self):
        self.ereignisse.append("terminate")
        if self.verlauf is not None:
            self.verlauf.append(("beenden", self.name))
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
        self.prozess = ProzessAttrappe(name="hostapd", verlauf=verlauf)
        self.dns = ProzessAttrappe(zeilen=("dnsmasq: started, version 2.90 cachesize 150",), name="dnsmasq",
                                   verlauf=verlauf)
        self.gestartet = []
        self.ausnahme = None
        self.fristen = {}  # argv-Tuple -> zuletzt uebergebene Frist

    def antwort_setzen(self, *argv, rc=0, ausgabe=""):
        self.antworten[argv] = (rc, ausgabe)

    def ausfuehren(self, argv, frist_s):
        self.aufrufe.append(list(argv))
        self.verlauf.append(("ausfuehren", *argv))
        self.fristen[tuple(argv)] = frist_s
        if self.ausnahme is not None:
            raise self.ausnahme
        antwort = self.antworten.get(tuple(argv), (0, ""))
        return antwort(argv) if callable(antwort) else antwort

    def starten(self, argv):
        self.gestartet.append(list(argv))
        self.verlauf.append(("starten", *argv))
        return self.dns if argv[0] == "dnsmasq" else self.prozess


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
    obj.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe=HOTSPOT_ADRESSE_DA)
    obj.antwort_setzen(*GET_NETWORKS_ABFRAGE, ausgabe=f"  {SSID}      psk    ****\n")  # das Heimnetz ist sichtbar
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


def test_der_arbeitsordner_ist_nur_fuer_root_zugaenglich(laeufer, pfade):
    pfade["arbeitsordner"].mkdir(mode=0o755)  # so legt ihn systemd an: fuer die Gruppe des Containers lesbar
    pfade["arbeitsordner"].chmod(0o755)
    FunkAnbindung(laeufer, **pfade)
    assert modus(pfade["arbeitsordner"]) == 0o700


def test_oeffnen_schreibt_hostapd_conf_und_networkd_datei(funk, laeufer, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    conf = pfade["arbeitsordner"] / "hostapd.conf"
    assert modus(conf) == 0o600
    zeilen = conf.read_text().splitlines()
    for erwartet in ("interface=wlan0", "driver=nl80211", f"ssid={WERK_SSID}", "country_code=DE", "hw_mode=g", "channel=1",
                     "wpa=2", "wpa_key_mgmt=WPA-PSK", "rsn_pairwise=CCMP", f"wpa_psk={PMK}"):
        assert erwartet in zeilen
    assert not any(z.startswith("ctrl_interface") for z in zeilen)  # kein Steuersocket: hostapd bleibt ungesteuert
    assert "logger_syslog=0" in zeilen  # sonst schreibt hostapd "STA <MAC> associated" per syslog ins Journal (HS-34)
    netz = pfade["networkd_datei"].read_text()
    assert netz.splitlines() == ["[Match]", "Name=wlan0", "", "[Network]", "Address=10.213.47.1/24"]
    assert "DHCPServer" not in netz
    dns_conf = pfade["arbeitsordner"] / "dnsmasq.conf"
    assert laeufer.gestartet == [["hostapd", str(conf)],
                                 ["dnsmasq", "--keep-in-foreground", f"--conf-file={dns_conf}"]]
    assert funk.hotspot_offen


def test_oeffnen_schreibt_dnsmasq_conf_ohne_protokollierung_von_geraeten(funk, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    text = (pfade["arbeitsordner"] / "dnsmasq.conf").read_text()
    zeilen = text.splitlines()
    assert "conf-dir" not in text and "conf-file" not in text
    assert "user=root" not in text  # dnsmasq liest Pakete aus dem Hotspot: Rechte nach dem Start abgeben
    for erwartet in ("interface=wlan0", "bind-interfaces", "listen-address=10.213.47.1", "except-interface=lo", "no-resolv", "no-hosts", "no-poll", "user=nobody", "group=nogroup", "pid-file=",
                     "address=/#/10.213.47.1", "dhcp-range=10.213.47.10,10.213.47.50,255.255.255.0,5m",
                     "dhcp-option=3,10.213.47.1", "dhcp-option=6,10.213.47.1",
                     f"dhcp-leasefile={pfade['arbeitsordner']}/dnsmasq.leases", "log-facility=-"):
        assert erwartet in zeilen
    assert "log-queries" not in text and "log-dhcp" not in text
    # Option 114 ist die URI der Captive-Portal-API (RFC 8910, JSON); eine HTML-Seite dort laesst iOS das Fenster nicht oeffnen.
    assert "dhcp-option=114" not in text


def test_oeffnen_startet_dnsmasq_nach_adresse_und_hostapd(funk, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert index(verlauf, "ausfuehren", "networkctl", "reload") < index(verlauf, "starten", "hostapd")
    assert index(verlauf, "starten", "hostapd") < index(verlauf, "starten", "dnsmasq")


def test_oeffnen_wartet_vor_dnsmasq_auf_die_hotspot_adresse(funk, laeufer, verlauf):
    # Labor 2026-11-29: networkd setzt die Adresse erst nach dem Carrier, dnsmasq band 4 ms danach und scheiterte.
    antworten = iter([(0, ""), (0, ""), (0, ""), (0, HOTSPOT_ADRESSE_DA)])
    laeufer.antworten[HOTSPOT_ADRESSE_ABFRAGE] = lambda argv: next(antworten)
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    abfragen = [i for i, e in enumerate(verlauf) if e[1:] == HOTSPOT_ADRESSE_ABFRAGE]
    assert len(abfragen) == 4
    assert index(verlauf, "starten", "hostapd") < abfragen[0]
    assert abfragen[-1] < index(verlauf, "starten", "dnsmasq")
    assert funk.hotspot_offen


def test_oeffnen_ohne_hotspot_adresse_startet_kein_dnsmasq_und_nimmt_zurueck(funk, laeufer, verlauf, pfade):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert ["dnsmasq"] not in [a[:1] for a in laeufer.gestartet]
    assert "terminate" in laeufer.prozess.ereignisse
    assert not funk.hotspot_offen and not pfade["networkd_datei"].exists()
    assert verlauf[-1] == IWD_START


def test_oeffnen_scheitert_wenn_dnsmasq_nicht_bereit_wird_und_nimmt_alles_zurueck(funk, laeufer, verlauf, pfade):
    laeufer.dns = ProzessAttrappe(zeilen=["dnsmasq: failed to create listening socket"])
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert not funk.hotspot_offen
    assert "terminate" in laeufer.prozess.ereignisse and "terminate" in laeufer.dns.ereignisse
    for name in ("hostapd.conf", "dnsmasq.conf"):
        assert not (pfade["arbeitsordner"] / name).exists()
    assert not pfade["networkd_datei"].exists()
    assert verlauf[-1] == ("ausfuehren", "systemctl", "start", "iwd")


def test_oeffnen_wenn_dnsmasq_nicht_startet(funk, laeufer, verlauf):
    starten = laeufer.starten

    def teils_kaputt(argv):
        if argv[0] == "dnsmasq":
            raise FileNotFoundError("dnsmasq")
        return starten(argv)

    laeufer.starten = teils_kaputt
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert "terminate" in laeufer.prozess.ereignisse
    assert verlauf[-1] == ("ausfuehren", "systemctl", "start", "iwd")


def test_oeffnen_stoppt_iwd_zuerst_und_laedt_networkd(funk, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert index(verlauf, "ausfuehren", "systemctl", "stop", "iwd") < index(verlauf, "starten", "hostapd")
    assert index(verlauf, "ausfuehren", "networkctl", "reload") < index(verlauf, "starten", "hostapd")


def test_oeffnen_gibt_den_ausgabestrom_nach_bereitschaft_frei(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert laeufer.prozess.verworfen and not laeufer.dns.verworfen
    assert laeufer.dns.weitergeleitet is dhcp_ereignis and laeufer.prozess.weitergeleitet is None


@pytest.mark.parametrize("zeile, art", [
    ("dnsmasq-dhcp[123]: DHCPACK(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff iPhone", "DHCPACK"),
    ("dnsmasq-dhcp[123]: DHCPDISCOVER(wlan0) aa:bb:cc:dd:ee:ff", "DHCPDISCOVER"),
    ("dnsmasq-dhcp[123]: DHCPOFFER(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff", "DHCPOFFER"),
    ("dnsmasq-dhcp[123]: DHCPREQUEST(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff", "DHCPREQUEST"),
    ("dnsmasq-dhcp[123]: DHCPNAK(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff wrong network", "DHCPNAK"),
    ("dnsmasq-dhcp[123]: DHCPDECLINE(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff", "DHCPDECLINE"),
    ("dnsmasq-dhcp[123]: DHCPRELEASE(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff", "DHCPRELEASE"),
    ("dnsmasq-dhcp[123]: DHCPINFORM(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff", "DHCPINFORM"),
])
def test_dhcp_ereignis_liefert_nur_die_art(zeile, art):
    assert dhcp_ereignis(zeile) == art


@pytest.mark.parametrize("zeile", [
    "dnsmasq[123]: query[A] geraet-von-anna.local from 10.213.47.34",
    "dnsmasq-dhcp[123]: read /etc/ethers - 0 addresses",
    "dnsmasq-dhcp[123]: 1234 client provides name: iPhone-von-Anna",
    "dnsmasq: started, version 2.90 cachesize 150",
    "",
])
def test_dhcp_ereignis_verwirft_alles_andere(zeile):
    assert dhcp_ereignis(zeile) is None


def test_kindprozess_leitet_gefiltert_weiter_und_schreibt_nur_die_art_ins_journal(caplog):
    prozess = SystemLaeufer().starten(
        [sys.executable, "-I", "-u", "-c",
         "import time; print('dnsmasq-dhcp[1]: DHCPACK(wlan0) 10.213.47.34 aa:bb:cc:dd:ee:ff iPhone-von-Anna'); "
         "print('dnsmasq[1]: query[A] geheim.example from 10.213.47.34'); time.sleep(30)"])
    try:
        with caplog.at_level(logging.INFO):
            prozess.weiterleiten(dhcp_ereignis)
            for _ in range(100):
                if "DHCPACK" in caplog.text:
                    break
                time.sleep(0.05)
    finally:
        prozess.terminate()
        prozess.wait(5)
    assert "Hotspot-DHCP: DHCPACK" in caplog.text
    for geheim in ("10.213.47", "aa:bb:cc", "iPhone", "Anna", "geheim.example", "query"):
        assert geheim not in caplog.text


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
    assert [argv[0] for argv in laeufer.gestartet] == ["hostapd", "dnsmasq"]


def test_hotspot_lebt_folgt_dem_prozess(funk, laeufer):
    assert not funk.hotspot_lebt()
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert funk.hotspot_lebt()
    laeufer.prozess.beendet = True
    assert not funk.hotspot_lebt()


def test_hotspot_lebt_verlangt_auch_dnsmasq(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.beendet = True
    assert not funk.hotspot_lebt()


# --- Hotspot schliessen ---


def test_schliessen_raeumt_auf_und_startet_iwd(funk, laeufer, verlauf, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.hotspot_schliessen()
    assert laeufer.prozess.ereignisse == ["terminate"]
    assert laeufer.dns.ereignisse == ["terminate"]
    assert not (pfade["arbeitsordner"] / "hostapd.conf").exists()
    assert not (pfade["arbeitsordner"] / "dnsmasq.conf").exists()
    assert not pfade["networkd_datei"].exists()
    assert [v for v in verlauf if "show" not in v] == [
        ("beenden", "dnsmasq"), ("beenden", "hostapd"), NFT_LOESCHEN, RELOAD, ADRESSE_ENTFERNEN, IWD_START]
    assert not any("flush" in v for v in verlauf)
    assert not funk.hotspot_offen


def test_schliessen_beendet_hartnaeckiges_hostapd_per_kill(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.prozess.haengt = True
    funk.hotspot_schliessen()
    assert laeufer.prozess.ereignisse == ["terminate", "kill"]


def test_schliessen_beendet_hartnaeckiges_dnsmasq_per_kill(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.haengt = True
    funk.hotspot_schliessen()
    assert laeufer.dns.ereignisse == ["terminate", "kill"]
    assert laeufer.prozess.ereignisse == ["terminate"]


@pytest.mark.parametrize("tot", ["prozess", "dns"])
def test_schliessen_beendet_beide_auch_wenn_einer_schon_tot_ist(funk, laeufer, tot):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    getattr(laeufer, tot).beendet = True
    funk.hotspot_schliessen()
    assert laeufer.prozess.ereignisse == ["terminate"]
    assert laeufer.dns.ereignisse == ["terminate"]
    assert not funk.hotspot_offen


def test_schliessen_beendet_dnsmasq_vor_dem_start_von_iwd(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.hotspot_schliessen()
    assert index(verlauf, "beenden", "dnsmasq") < index(verlauf, "ausfuehren", "systemctl", "start", "iwd")
    assert index(verlauf, "beenden", "hostapd") < index(verlauf, "ausfuehren", "systemctl", "start", "iwd")
    assert laeufer.dns.poll() is not None


def test_wechsel_vom_hotspot_zur_station_laesst_kein_dnsmasq_zurueck(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.verbinden(SSID, PASSWORT)
    assert laeufer.dns.poll() is not None and laeufer.prozess.poll() is not None
    assert index(verlauf, "beenden", "dnsmasq") < index(verlauf, "ausfuehren", "systemctl", "start", "iwd")
    assert not funk.hotspot_offen


def test_unsterbliches_dnsmasq_verhindert_den_start_von_iwd(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.haengt = True
    laeufer.dns.kill = lambda: laeufer.dns.ereignisse.append("kill")  # stirbt auch nicht
    verlauf.clear()
    with pytest.raises(OSError):
        funk.hotspot_schliessen()
    assert ("ausfuehren", "systemctl", "start", "iwd") not in verlauf
    assert laeufer.dns.ereignisse == ["terminate", "kill"]
    assert laeufer.prozess.ereignisse == ["terminate"]
    assert funk.hotspot_offen  # bleibt gemerkt, ein neuer Versuch beendet es


def test_unsterbliches_dnsmasq_laesst_verbinden_scheitern_ohne_iwd_start(funk, laeufer, verlauf, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.haengt = True
    laeufer.dns.kill = lambda: None
    verlauf.clear()
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    assert ("ausfuehren", "systemctl", "start", "iwd") not in verlauf
    assert not any(e[:2] == ("ausfuehren", "iwctl") and "connect" in e for e in verlauf)
    assert not profil(pfade).exists()


def test_schliessen_beendet_den_zweiten_auch_wenn_der_erste_nicht_beendbar_ist(funk, laeufer):
    def kaputt():
        raise OSError("nicht beendbar")

    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.prozess.terminate = kaputt
    with pytest.raises(OSError):
        funk.hotspot_schliessen()
    assert laeufer.dns.ereignisse == ["terminate"]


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
    assert ADRESSE_ENTFERNEN in verlauf
    assert not funk.hotspot_offen


def test_aufraeumen_ohne_altlast_laesst_die_client_adresse_in_ruhe(funk, laeufer, verlauf):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")  # am Funk steht nur die Adresse des Heim-WLANs
    assert funk.hotspot_schliessen_still()
    assert RELOAD not in verlauf and ADRESSE_ENTFERNEN not in verlauf
    assert not any("flush" in v for v in verlauf)
    assert NFT_LOESCHEN in verlauf and IWD_START in verlauf  # Prozesse, Tabelle und iwd wie bisher


def test_aufraeumen_mit_altlast_der_networkd_datei_laedt_neu_und_laesst_die_adresse_stehen(funk, laeufer, verlauf, pfade):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")
    pfade["networkd_datei"].parent.mkdir(parents=True)
    pfade["networkd_datei"].write_text("[Match]\n")
    assert funk.hotspot_schliessen_still()
    assert not pfade["networkd_datei"].exists()
    assert RELOAD in verlauf and ADRESSE_ENTFERNEN not in verlauf


def test_aufraeumen_mit_altlast_der_hotspot_adresse_entfernt_nur_diese(funk, verlauf):
    assert funk.hotspot_schliessen_still()  # die Attrappe meldet die Hotspot-Adresse an wlan0
    assert ADRESSE_ENTFERNEN in verlauf
    assert not any("flush" in v for v in verlauf)


def test_scheitert_das_aufraeumen_im_oeffnen_ist_der_fehler_ein_offenes_schliessen(funk, laeufer):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")  # das Oeffnen scheitert an der Adresse
    laeufer.antwort_setzen("systemctl", "start", "iwd", rc=1)
    with pytest.raises(SchliessenOffen):
        funk.hotspot_oeffnen(WERK_SSID, PMK)


def test_gelingt_das_aufraeumen_im_oeffnen_ist_der_fehler_kein_offenes_schliessen(funk, laeufer):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")
    with pytest.raises(OSError) as fehler:
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert not isinstance(fehler.value, SchliessenOffen)


# --- Hotspot-Tabelle der Firewall ---


def test_oeffnen_laedt_und_prueft_die_hotspot_tabelle_vor_hostapd(funk, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert index(verlauf, "ausfuehren", "systemctl", "stop", "iwd") < verlauf.index(NFT_LADEN)
    assert verlauf.index(NFT_LADEN) < verlauf.index(NFT_PRUEFEN) < index(verlauf, "starten", "hostapd")
    assert index(verlauf, "ausfuehren", "networkctl", "reload") > verlauf.index(NFT_PRUEFEN)


@pytest.mark.parametrize("scheitert", [NFT_LADEN, NFT_PRUEFEN], ids=["laden", "pruefen"])
def test_oeffnen_ohne_geladene_tabelle_startet_weder_hostapd_noch_dnsmasq(funk, laeufer, verlauf, scheitert):
    laeufer.antwort_setzen(*scheitert[1:], rc=1, ausgabe="Error: Operation not permitted")
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert laeufer.gestartet == []
    assert not funk.hotspot_offen
    assert verlauf[-1] == IWD_START  # Rueckweg: iwd laeuft wieder, die Tabelle ist (soweit da) weg
    assert NFT_LOESCHEN in verlauf


def test_schliessen_loescht_die_tabelle_erst_nach_dem_ende_der_prozesse_und_vor_iwd(funk, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    verlauf.clear()
    funk.hotspot_schliessen()
    assert verlauf.index(("beenden", "dnsmasq")) < verlauf.index(NFT_LOESCHEN)
    assert verlauf.index(("beenden", "hostapd")) < verlauf.index(NFT_LOESCHEN) < verlauf.index(IWD_START)


def test_schliessen_loescht_die_tabelle_nicht_solange_ein_prozess_lebt(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.haengt = True
    laeufer.dns.kill = lambda: None
    verlauf.clear()
    assert funk.hotspot_schliessen_still() is False
    assert NFT_LOESCHEN not in verlauf and IWD_START not in verlauf


def test_scheitert_das_loeschen_startet_iwd_nicht_und_der_naechste_versuch_wiederholt_es(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*NFT_LOESCHEN[1:], rc=1, ausgabe="Error: Operation not permitted")
    verlauf.clear()
    with pytest.raises(OSError):
        funk.hotspot_schliessen()
    assert IWD_START not in verlauf
    assert not funk.hotspot_offen  # die Prozesse sind weg; der Dienst wiederholt das Schliessen je Takt
    laeufer.antworten.clear()
    verlauf.clear()
    assert funk.hotspot_schliessen_still() is True
    assert NFT_LOESCHEN in verlauf and verlauf[-1] == IWD_START


def test_fehlende_tabelle_gilt_als_geloescht_ohne_fehler_im_log(funk, laeufer, verlauf, caplog):
    laeufer.antwort_setzen(*NFT_LOESCHEN[1:], rc=1, ausgabe="Error: No such file or directory\ndelete table inet x\n")
    with caplog.at_level(logging.INFO):
        assert funk.hotspot_schliessen_still() is True  # ohne offenen Hotspot: Altlast des Starts
    assert verlauf[-1] == IWD_START
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_schliessen_ohne_offenen_hotspot_raeumt_die_altlast_der_tabelle(funk, verlauf):
    assert funk.hotspot_schliessen_still() is True
    assert verlauf.index(NFT_LOESCHEN) < verlauf.index(IWD_START)


def test_oeffnen_mit_ueberlebendem_altprozess_scheitert_ohne_zweiten_hostapd(funk, laeufer, verlauf):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.dns.beendet = True  # hotspot_lebt() ist False: es wird erst geschlossen
    laeufer.prozess.haengt = True
    laeufer.prozess.kill = lambda: None  # stirbt auch nicht
    laeufer.gestartet.clear()
    verlauf.clear()
    with pytest.raises(OSError):
        funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert laeufer.gestartet == []
    assert NFT_LADEN not in verlauf and IWD_START not in verlauf
    assert funk.hotspot_offen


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
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}"
    assert modus(profil(pfade)) == 0o600
    assert ["iwctl", "station", "wlan0", "connect", SSID] in laeufer.aufrufe
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG
    assert funk.ergebnis_abholen() is None


def test_verbinden_schreibt_64_hex_als_vorschluessel(funk, pfade):
    funk.verbinden(SSID, PMK)
    assert profil(pfade).read_text() == f"[Security]\nPreSharedKey={PMK}\n{SENDHOSTNAME}"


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


def sicherung(pfade):
    return pfade["iwd_ordner"] / ".sicherung"


def test_verbinden_sichert_altprofile_dauerhaft_im_iwd_ordner_waehrend_des_versuchs(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("[Security]\nPassphrase=altaltalt\n")
    (pfade["iwd_ordner"] / "Offen.open").write_text("")
    beim_verbinden = {}

    def verbinden(argv):
        beim_verbinden["ordner"] = modus(sicherung(pfade))
        beim_verbinden["dateien"] = {d.name: (modus(d), d.read_text()) for d in sicherung(pfade).iterdir()}
        beim_verbinden["iwd"] = sorted(d.name for d in pfade["iwd_ordner"].iterdir() if d.is_file())
        return 0, ""

    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID)
    laeufer.antworten[("iwctl", "station", "wlan0", "connect", SSID)] = verbinden
    funk.verbinden(SSID, PASSWORT)
    assert beim_verbinden["ordner"] == 0o700  # Ordner vorhanden = ein Versuch laeuft
    assert beim_verbinden["dateien"] == {"Altnetz.psk": (0o600, "[Security]\nPassphrase=altaltalt\n"),
                                         "Offen.open": (0o600, "")}
    assert beim_verbinden["iwd"] == [profil_dateiname(SSID)]  # nur der Kandidat ist fuer iwd sichtbar
    assert not list(pfade["arbeitsordner"].glob("alt*"))  # nicht mehr im fluechtigen Arbeitsordner


def test_verbinden_erfolg_behaelt_den_kandidaten_und_loescht_die_sicherung(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    (pfade["iwd_ordner"] / "Altnetz.psk").write_text("[Security]\nPassphrase=altaltalt\n")
    funk.verbinden(SSID, PASSWORT)
    assert not sicherung(pfade).exists()
    assert not (pfade["iwd_ordner"] / "Altnetz.psk").exists()
    funk.profil_ersetzen(SSID, PASSWORT)
    assert sorted(d.name for d in pfade["iwd_ordner"].iterdir()) == [profil_dateiname(SSID)]
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}"
    assert modus(profil(pfade)) == 0o600


def test_der_kandidat_steht_waehrend_des_versuchs_unter_autoconnect_false(funk, laeufer, pfade):
    beim_verbinden = []
    laeufer.antworten[("iwctl", "station", "wlan0", "connect", SSID)] = \
        lambda argv: (beim_verbinden.append(profil(pfade).read_text()), (0, ""))[1]
    funk.verbinden(SSID, PASSWORT)
    assert beim_verbinden == [f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}{KANDIDAT_EINSTELLUNG}"]


def test_verbinden_erfolg_legt_das_profil_sofort_ohne_autoconnect_false_ab(funk, pfade):
    # Scheitert danach `profil_ersetzen` oder faellt der Strom aus, muss iwd nach dem Neustart selbst verbinden.
    funk.verbinden(SSID, PASSWORT)
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}"
    assert modus(profil(pfade)) == 0o600
    assert not sicherung(pfade).exists()


def test_verbinden_misserfolg_laesst_kein_profil_zurueck_auch_nicht_ohne_autoconnect(funk, laeufer, pfade):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Operation failed\n")
    funk.verbinden(SSID, PASSWORT)
    assert not profil(pfade).exists()


def test_profile_loeschen_entfernt_alle_profile_und_die_sicherung(funk, pfade):
    ordner = pfade["iwd_ordner"]
    (ordner / ".sicherung").mkdir(parents=True)
    (ordner / ".sicherung" / "Altnetz.psk").write_text("[Security]\nPassphrase=altaltalt\n")
    (ordner / ".sicherung.neu").mkdir()  # Rest einer unterbrochenen Sicherung
    (ordner / "Heim.psk").write_text("[Security]\nPassphrase=heimheim\n")
    (ordner / "Offen.open").write_text("")
    funk.profile_loeschen()
    assert sorted(p.name for p in ordner.iterdir()) == []


def test_loeschen_am_geraet_laesst_im_iwd_ordner_nichts_zurueck(funk, pfade):
    """Der Rueckgabe- und Ruecksetzweg am Geraet (Hotspot, Anfrage `loeschen`): keine Profilart, keine Sicherung und kein
    Rest einer unterbrochenen Sicherung bleibt im iwd-Ordner, auch nicht als Punktdatei."""
    ordner = pfade["iwd_ordner"]
    (ordner / ".sicherung").mkdir(parents=True)
    (ordner / ".sicherung" / "Altnetz.psk").write_text("[Security]\nPassphrase=altaltalt\n")
    (ordner / ".sicherung.neu").mkdir()
    (ordner / ".sicherung.neu" / "Alt2.psk").write_text("[Security]\nPassphrase=alt2alt2\n")
    for name in ("Heim.psk", "Offen.open", "Firma.8021x"):
        (ordner / name).write_text("[Security]\nPassphrase=heimheim\n")
    uebergabe = Uebergabe(funk)
    uebergabe.hotspot_ist_quelle(lambda: True)
    uebergabe.entscheidung_melden(wlan.Entscheidung(wlan.FUNK_HOTSPOT, "Grund"))
    antwort = json.loads(uebergabe.bearbeiten(json.dumps({"art": "loeschen", "absender": "10.213.47.20"}).encode()))
    assert antwort["ok"] is True
    assert list(ordner.rglob("*")) == []


def test_profile_loeschen_ohne_ordner_ist_kein_fehler(funk, pfade):
    assert not pfade["iwd_ordner"].exists()
    funk.profile_loeschen()


def test_nach_dem_loeschen_spielt_der_start_keine_alten_profile_zurueck(funk, pfade):
    ordner = pfade["iwd_ordner"]
    (ordner / ".sicherung").mkdir(parents=True)
    (ordner / ".sicherung" / "Altnetz.psk").write_text("[Security]\nPassphrase=altaltalt\n")
    funk.profile_loeschen()
    funk.profile_zurueckspielen()
    assert list(ordner.iterdir()) == []


def test_profil_ersetzen_legt_das_profil_ohne_autoconnect_false_ab(funk, pfade):
    funk.verbinden(SSID, PASSWORT)
    funk.profil_ersetzen(SSID, PASSWORT)
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}"


# --- Start nach Stromschnitt: Selbstheilung und aktiver Anstoss ---

PROFIL_OHNE = f"[Security]\nPassphrase={PASSWORT}\n{SENDHOSTNAME}"
KANDIDAT_PROFIL = PROFIL_OHNE + KANDIDAT_EINSTELLUNG


def test_profile_heilen_schreibt_autoconnect_false_ohne_sicherung_neu_und_loggt_ohne_inhalt(funk, pfade, caplog):
    caplog.set_level(logging.INFO)
    pfade["iwd_ordner"].mkdir(parents=True)
    profil(pfade).write_text(KANDIDAT_PROFIL)
    funk.profile_heilen()
    assert profil(pfade).read_text() == PROFIL_OHNE
    assert modus(profil(pfade)) == 0o600
    assert "AutoConnect=false" in caplog.text
    assert not any(geheim in caplog.text for geheim in (*GEHEIM, SSID))


def test_profile_heilen_laesst_ein_profil_ohne_die_zeile_unberuehrt(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    profil(pfade).write_text(PROFIL_OHNE)
    vorher = os.stat(profil(pfade)).st_mtime_ns
    funk.profile_heilen()
    assert profil(pfade).read_text() == PROFIL_OHNE
    assert os.stat(profil(pfade)).st_mtime_ns == vorher


def test_profile_heilen_tut_mit_sicherung_nichts(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    sicherung(pfade).mkdir()
    profil(pfade).write_text(KANDIDAT_PROFIL)  # ein Versuch laeuft: der Kandidat steht mit Absicht unter AutoConnect=false
    funk.profile_heilen()
    assert profil(pfade).read_text() == KANDIDAT_PROFIL


def test_profile_heilen_ohne_iwd_ordner_tut_nichts(funk):
    funk.profile_heilen()


def test_profile_heilen_behaelt_andere_einstellungen_und_heilt_hex_dateinamen(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    hexname = pfade["iwd_ordner"] / profil_dateiname("Café Netz")
    hexname.write_text("[Security]\nPassphrase=x\n\n[Settings]\nAutoConnect = false\nAlwaysRandomizeAddress=true\n")
    funk.profile_heilen()
    assert hexname.read_text() == "[Security]\nPassphrase=x\n\n[Settings]\nAlwaysRandomizeAddress=true\n"


def test_profile_heilen_heilt_auch_eine_datei_mit_crlf_zeilenenden(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    profil(pfade).write_bytes(KANDIDAT_PROFIL.replace("\n", "\r\n").encode())
    funk.profile_heilen()
    assert profil(pfade).read_text() == PROFIL_OHNE


def test_profile_heilen_mit_unlesbarer_datei_wirft_oserror_und_heilt_die_uebrigen(funk, pfade, caplog):
    caplog.set_level(logging.INFO)
    pfade["iwd_ordner"].mkdir(parents=True)
    (pfade["iwd_ordner"] / "Aaa.psk").mkdir()  # nicht lesbar als Datei (auch unter root)
    profil(pfade).write_text(KANDIDAT_PROFIL)
    with pytest.raises(OSError, match="Profile nicht geheilt"):
        funk.profile_heilen()
    assert profil(pfade).read_text() == PROFIL_OHNE
    assert not any(geheim in caplog.text for geheim in (*GEHEIM, SSID))


def test_iwd_neustarten_ruft_systemctl_restart(funk, laeufer):
    funk.iwd_neustarten()
    assert laeufer.aufrufe == [["systemctl", "restart", "iwd"]]


def test_iwd_neustarten_wirft_oserror_mit_festem_text(funk, laeufer):
    laeufer.antwort_setzen("systemctl", "restart", "iwd", rc=1)
    with pytest.raises(OSError, match="systemctl"):
        funk.iwd_neustarten()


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
    assert not sicherung(pfade).exists()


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


def test_verbinden_wartet_nach_dem_start_von_iwd_bis_das_netz_im_scan_steht(funk, laeufer, verlauf):
    # Labor 2026-11-29: iwd antwortet 1 ms nach dem Start, kennt aber noch kein Netz; connect meldete sofort
    # "Network not found". Erst wenn die SSID im Scan steht, darf connect kommen.
    antworten = iter(["", "  Andere      psk    ***\n", f"  {SSID}      psk    ****\n"])
    laeufer.antworten[GET_NETWORKS_ABFRAGE] = lambda argv: (0, next(antworten))
    funk.verbinden(SSID, PASSWORT)
    abfragen = [i for i, e in enumerate(verlauf) if e == ("ausfuehren", *GET_NETWORKS_ABFRAGE)]
    assert len(abfragen) == 3
    assert index(verlauf, "ausfuehren", "iwctl", "station", "wlan0", "connect") > abfragen[-1]
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG


def test_verbinden_ohne_sichtbares_netz_bis_zur_frist_ist_netz_fehlt_ohne_connect(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("[Security]\nPassphrase=altaltalt\n")
    laeufer.antwort_setzen(*GET_NETWORKS_ABFRAGE, ausgabe="  Andere      psk    ***\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not any(argv[3:4] == ["connect"] for argv in laeufer.aufrufe if argv[:1] == ["iwctl"])
    assert alt.read_text() == "[Security]\nPassphrase=altaltalt\n"
    assert not profil(pfade).exists()


def test_verbinden_endet_auch_wenn_jeder_befehl_seine_volle_frist_braucht_nach_hoechstens_90_s(laeufer, pfade):
    zeit = Zeit()
    frist_connect = []
    antwort = laeufer.ausfuehren

    def langsam(argv, frist_s):
        if argv[3:4] == ["connect"]:
            frist_connect.append(frist_s)
        rc_ausgabe = antwort(argv, frist_s)
        zeit.jetzt += frist_s  # jeder Befehl nutzt seine ganze Frist aus
        return rc_ausgabe

    laeufer.ausfuehren = langsam
    funk = FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)
    funk.verbinden(SSID, PASSWORT)
    assert zeit.jetzt <= wlan.VERBINDUNG_MAX_S
    assert frist_connect and frist_connect[0] < 30.0  # nur die Restzeit, nicht die eigene Frist
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not profil(pfade).exists()


def test_verbinden_haengt_connect_bis_zum_deckel_stellt_er_her_und_meldet_netz_fehlt(laeufer, pfade):
    zeit = Zeit()
    antwort = laeufer.ausfuehren

    def haengend(argv, frist_s):
        if argv[3:4] == ["connect"]:
            zeit.jetzt += frist_s
            raise TimeoutError("Befehl nicht rechtzeitig fertig")
        zeit.jetzt += 20.0
        return antwort(argv, frist_s)

    laeufer.ausfuehren = haengend
    funk = FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)
    funk.verbinden(SSID, PASSWORT)
    assert zeit.jetzt <= wlan.VERBINDUNG_MAX_S
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not profil(pfade).exists()


def test_nach_abgelaufenem_versuch_startet_der_naechste_mit_frischer_frist(laeufer, pfade):
    zeit = Zeit()
    antwort = laeufer.ausfuehren

    def langsam(argv, frist_s):
        rc_ausgabe = antwort(argv, frist_s)
        zeit.jetzt += frist_s
        return rc_ausgabe

    laeufer.ausfuehren = langsam
    funk = FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    laeufer.ausfuehren = antwort  # jetzt schnell
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG


def test_verbinden_connect_timeout_bei_genug_restzeit_bleibt_funk_fehler(laeufer, pfade):
    zeit = Zeit()
    antwort = laeufer.ausfuehren

    def haengend(argv, frist_s):
        if argv[3:4] == ["connect"]:
            raise TimeoutError("Befehl nicht rechtzeitig fertig")  # Restzeit >= 30 s: eigene Frist, kein Deckel
        return antwort(argv, frist_s)

    laeufer.ausfuehren = haengend
    funk = FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)
    with pytest.raises(OSError, match="Verbindungsversuch nicht moeglich"):
        funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() is None
    assert not profil(pfade).exists()


def test_verbinden_ohne_adresse_bis_zur_frist_scheitert_und_stellt_her(funk, laeufer, pfade):
    laeufer.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert not profil(pfade).exists()


def test_verbinden_operation_failed_bei_sichtbarer_ssid_ist_passwort_falsch_und_wird_als_kategorie_protokolliert(
        funk, laeufer, caplog):
    # Geraeteprobe 2026-12-01: SAE status 16 (falsches Passwort) meldet iwctl als "Operation failed".
    caplog.set_level(logging.INFO)
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Operation failed\n")
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_PASSWORT_FALSCH
    assert "Antwort von iwctl connect: operation_failed" in caplog.messages


@pytest.mark.parametrize("ausgabe, kategorie", [
    ("Operation aborted\n", "aborted"),
    ("was ganz anderes\n", "andere"),
])
def test_verbinden_aborted_und_unbekannte_antwort_sind_ein_funkfehler_und_stellen_her(
        funk, laeufer, pfade, caplog, ausgabe, kategorie):
    # Kein Beleg fuer ein falsches Passwort: der Funk-Fehler greift (OSError), die Altprofile sind zurueck.
    caplog.set_level(logging.INFO)
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe=ausgabe)
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() is None
    assert alt.read_text() == "alt"
    assert not profil(pfade).exists()
    assert not sicherung(pfade).exists()
    assert f"Antwort von iwctl connect: {kategorie}" in caplog.messages


@pytest.mark.parametrize("ausgabe", ["Operation already in progress\n", "Device or resource busy\n"])
def test_verbinden_busy_wird_einmal_wiederholt_und_kann_gelingen(funk, laeufer, caplog, ausgabe):
    caplog.set_level(logging.INFO)
    antworten = iter([(1, ausgabe), (0, "")])
    laeufer.antworten[("iwctl", "station", "wlan0", "connect", SSID)] = lambda argv: next(antworten)
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG
    assert len([a for a in laeufer.aufrufe if a[3:4] == ["connect"]]) == 2
    assert "Antwort von iwctl connect: busy" in caplog.messages


def test_verbinden_busy_zweimal_ist_ein_funkfehler(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Device or resource busy\n")
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    assert len([a for a in laeufer.aufrufe if a[3:4] == ["connect"]]) == 2  # einmal wiederholt, nicht endlos
    assert alt.read_text() == "alt"
    assert not profil(pfade).exists()


@pytest.mark.parametrize("ausgabe", ["Network not found\n", "Invalid network name\n"])
def test_verbinden_nicht_gefunden_bleibt_netz_fehlt_und_wird_als_not_found_protokolliert(funk, laeufer, caplog, ausgabe):
    caplog.set_level(logging.INFO)
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe=ausgabe)
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert "Antwort von iwctl connect: not_found" in caplog.messages


def test_verbinden_protokolliert_nur_die_kategorie_nie_ssid_oder_text(funk, laeufer, caplog):
    caplog.set_level(logging.DEBUG)
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1,
                           ausgabe=f"Operation failed {SSID} aa:bb:cc:dd:ee:ff\n")
    funk.verbinden(SSID, PASSWORT)
    assert SSID not in caplog.text
    assert "aa:bb:cc" not in caplog.text


def test_verbinden_wenn_der_laeufer_scheitert_wirft_oserror_und_stellt_her(funk, laeufer, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")
    laeufer.ausnahme = TimeoutError("iwctl")
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    assert alt.read_text() == "alt"
    assert not profil(pfade).exists()
    assert not sicherung(pfade).exists()


class Abbruch(BaseException):
    """Stromausfall oder SIGKILL: kein `except Exception` faengt ihn, es laeuft keine Aufraeumarbeit."""


def abbrechen(*_args, **_kwargs):
    raise Abbruch


def unterbrechen(monkeypatch, funk, stelle):
    monkeypatch.setattr(funk, stelle, abbrechen)
    with pytest.raises(Abbruch):
        funk.verbinden(SSID, PASSWORT)


def neu_starten(laeufer, pfade):
    zeit = Zeit()
    return FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, **pfade)


@pytest.mark.parametrize("stelle", ["_alte_loeschen", "_profil_schreiben", "_versuch"],
                         ids=["nach_kopieren", "nach_loeschen", "nach_kandidat"])
def test_unterbrochener_versuch_wird_beim_start_zurueckgespielt(funk, laeufer, pfade, monkeypatch, stelle):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("[Security]\nPassphrase=altaltalt\n")
    # gleicher Name wie der Altnetz-Kandidat: das Zurueckspielen muss ueberschreiben, nicht nur loeschen
    gleich = profil(pfade)
    gleich.write_text("[Security]\nPassphrase=alteSsid1\n")
    unterbrechen(monkeypatch, funk, stelle)
    assert sicherung(pfade).is_dir()
    neu = neu_starten(laeufer, pfade)
    neu.profile_zurueckspielen()
    assert alt.read_text() == "[Security]\nPassphrase=altaltalt\n"
    assert gleich.read_text() == "[Security]\nPassphrase=alteSsid1\n"
    assert sorted(d.name for d in pfade["iwd_ordner"].iterdir()) == sorted(["Altnetz.psk", gleich.name])
    assert modus(alt) == 0o600


def test_unterbrochenes_kopieren_laesst_die_altprofile_unberuehrt(funk, laeufer, pfade, monkeypatch):
    pfade["iwd_ordner"].mkdir(parents=True)
    for name in ("A.psk", "B.psk"):
        (pfade["iwd_ordner"] / name).write_text(f"alt {name}")
    echt = dateien.schreiben
    aufrufe = []

    def zweite_kopie_stirbt(pfad, daten, *, modus):
        aufrufe.append(pfad)
        if len(aufrufe) == 2:
            raise Abbruch
        echt(pfad, daten, modus=modus)

    monkeypatch.setattr(dateien, "schreiben", zweite_kopie_stirbt)
    with pytest.raises(Abbruch):
        funk.verbinden(SSID, PASSWORT)
    monkeypatch.undo()
    assert not sicherung(pfade).exists()  # unvollstaendige Sicherung ist nie "der Ordner"
    neu_starten(laeufer, pfade).profile_zurueckspielen()
    assert [(d.name, d.read_text()) for d in sorted(pfade["iwd_ordner"].glob("*.psk"))] == [("A.psk", "alt A.psk"),
                                                                                              ("B.psk", "alt B.psk")]
    assert not list(pfade["iwd_ordner"].glob(".sicherung*"))


def test_fehler_beim_kopieren_laesst_die_altprofile_unberuehrt(funk, pfade, monkeypatch):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")

    def voll(*_args, **_kwargs):
        raise OSError("voll")

    monkeypatch.setattr(dateien, "schreiben", voll)
    with pytest.raises(OSError):
        funk.verbinden(SSID, PASSWORT)
    monkeypatch.undo()
    assert alt.read_text() == "alt"
    assert sorted(d.name for d in pfade["iwd_ordner"].iterdir()) == ["Altnetz.psk"]


def test_zurueckspielen_ohne_sicherung_tut_nichts(funk, pfade):
    pfade["iwd_ordner"].mkdir(parents=True)
    profil(pfade).write_text("[Security]\nPassphrase=bestaetigt\n")
    funk.profile_zurueckspielen()
    assert profil(pfade).read_text() == "[Security]\nPassphrase=bestaetigt\n"


def test_zurueckspielen_entfernt_den_unverifizierten_kandidaten_ohne_altprofil(funk, laeufer, pfade, monkeypatch):
    unterbrechen(monkeypatch, funk, "_versuch")
    assert profil(pfade).exists()
    neu_starten(laeufer, pfade).profile_zurueckspielen()
    assert list(pfade["iwd_ordner"].glob("*")) == []


def test_zurueckspielen_mit_restfehler_wirft_oserror_und_behaelt_die_sicherung(funk, laeufer, pfade, monkeypatch):
    pfade["iwd_ordner"].mkdir(parents=True)
    (pfade["iwd_ordner"] / "Altnetz.psk").write_text("alt")
    unterbrechen(monkeypatch, funk, "_versuch")
    neu = neu_starten(laeufer, pfade)
    echt = type(profil(pfade)).unlink

    def kandidat_bleibt(self, *args, **kwargs):
        if self.name == profil_dateiname(SSID):
            raise PermissionError
        return echt(self, *args, **kwargs)

    monkeypatch.setattr(type(profil(pfade)), "unlink", kandidat_bleibt)
    with pytest.raises(OSError):
        neu.profile_zurueckspielen()
    assert sicherung(pfade).is_dir()  # der naechste Start versucht es erneut


def test_neuer_versuch_nach_unterbrechung_geht_vom_zurueckgespielten_altstand_aus(funk, laeufer, pfade, monkeypatch):
    pfade["iwd_ordner"].mkdir(parents=True)
    alt = pfade["iwd_ordner"] / "Altnetz.psk"
    alt.write_text("alt")
    unterbrechen(monkeypatch, funk, "_versuch")
    neu = neu_starten(laeufer, pfade)
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Invalid network name\n")
    neu.verbinden(SSID, PASSWORT)
    assert alt.read_text() == "alt"
    assert not profil(pfade).exists()
    assert not sicherung(pfade).exists()


# --- Hotspot-Tabelle ---


def test_hotspot_tabelle_da_liest_die_tabelle(funk, laeufer, verlauf):
    assert funk.hotspot_tabelle_da() is True
    assert verlauf == [NFT_PRUEFEN]
    laeufer.antwort_setzen(*NFT_PRUEFEN[1:], rc=1, ausgabe="Error: No such file or directory\n")
    assert funk.hotspot_tabelle_da() is False


def test_hotspot_tabelle_da_ist_false_wenn_nft_nicht_laeuft(funk, laeufer):
    laeufer.ausnahme = FileNotFoundError("nft")
    assert funk.hotspot_tabelle_da() is False


# --- Passphrase im iwd-Profil: ELL-Escapes ---


@pytest.mark.parametrize("passwort, erwartet", [
    ("a\\bcdefgh", "a\\\\bcdefgh"),
    (" xxxxxxx", "\\sxxxxxxx"),
    ("xxxxxxx ", "xxxxxxx\\s"),
    ("  x  yy  ", "\\s\\sx  yy\\s\\s"),
    ("\\ \\ \\ \\ ", "\\\\ \\\\ \\\\ \\\\\\s"),
    ("        ", "\\s\\s\\s\\s\\s\\s\\s\\s"),
])
def test_passphrase_wird_fuer_iwd_maskiert(funk, pfade, passwort, erwartet):
    funk.verbinden(SSID, passwort)
    assert profil(pfade).read_text() == f"[Security]\nPassphrase={erwartet}\n{SENDHOSTNAME}"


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


STATION_ABFRAGE = ("iw", "dev", "wlan0", "station", "dump")
STATION_AUSGABE = ("Station aa:bb:cc:dd:ee:ff (on wlan0)\n\tinactive time:\t120 ms\n\tauthorized:\tyes\n"
                   "\tconnected time:\t30 seconds\n")


def test_hotspot_clients_ist_wahr_mit_einer_angemeldeten_station(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=STATION_AUSGABE)
    assert funk.hotspot_clients() is True


def test_hotspot_clients_ist_falsch_ohne_station(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe="")
    assert funk.hotspot_clients() is False


def test_hotspot_clients_ist_falsch_bei_fehler_der_abfrage(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, rc=240, ausgabe=STATION_AUSGABE)
    assert funk.hotspot_clients() is False
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe="command failed: No such device\n")
    assert funk.hotspot_clients() is False
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=STATION_AUSGABE)
    laeufer.ausnahme = TimeoutError("zu langsam")
    assert funk.hotspot_clients() is False


def test_hotspot_clients_zaehlt_nur_autorisierte_stationen(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe="Station aa:bb:cc:dd:ee:01 (on wlan0)\n\tauthorized:\tno\n")
    assert funk.hotspot_clients() is False  # nur assoziiert, Handshake nicht bestanden
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe="Station aa:bb:cc:dd:ee:01 (on wlan0)\n\tinactive time:\t5 ms\n")
    assert funk.hotspot_clients() is False  # Zeile fehlt = nein


def test_hotspot_clients_ist_wahr_mit_einem_autorisierten_unter_zwei_stationen(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=(
        "Station aa:bb:cc:dd:ee:01 (on wlan0)\n\tauthorized:\tno\n"
        "Station aa:bb:cc:dd:ee:02 (on wlan0)\n\tauthorized: yes\n"))
    assert funk.hotspot_clients() is True


def test_hotspot_clients_ordnet_authorized_dem_eigenen_block_zu(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=(
        "Station aa:bb:cc:dd:ee:01 (on wlan0)\n\tauthorized:\tno\n"
        "Station aa:bb:cc:dd:ee:02 (on wlan0)\n\tauthenticated:\tyes\n"))
    assert funk.hotspot_clients() is False


def test_hotspot_clients_hat_eine_kurze_eigene_frist(funk, laeufer):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=STATION_AUSGABE)
    funk.hotspot_clients()
    assert laeufer.fristen[STATION_ABFRAGE] == STATION_ABFRAGE_FRIST_S <= 3.0


def test_hotspot_clients_loggt_den_ausnahmetyp_ohne_mac_und_ssid(funk, laeufer, caplog):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.ausnahme = TimeoutError("zu langsam aa:bb:cc:dd:ee:ff")
    with caplog.at_level(logging.WARNING):
        assert funk.hotspot_clients() is False
    assert "TimeoutError" in caplog.text
    assert "aa:bb:cc" not in caplog.text and WERK_SSID not in caplog.text


def test_hotspot_clients_fragt_ohne_offenen_hotspot_nicht(funk, laeufer):
    laeufer.antwort_setzen(*STATION_ABFRAGE, ausgabe=STATION_AUSGABE)
    assert funk.hotspot_clients() is False
    assert list(STATION_ABFRAGE) not in laeufer.aufrufe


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
    laeufer.antwort_setzen(*GET_NETWORKS_ABFRAGE, ausgabe="")  # auch vor dem Oeffnen kein Netz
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


IW_DUMP_ABFRAGE = ("iw", "dev", "wlan0", "scan", "dump")


def test_scan_im_station_zustand_ignoriert_veraltete_namen_des_iw_cache(funk, laeufer):
    # Nach einem Hotspot-Scan haelt der Kernel-Cache Netze, die iwd nicht kennt: die Menge bestimmt iwd allein.
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Eins        psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe="BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: Eins\n"
                           "BSS aa:bb:cc:dd:ee:02(on wlan0)\n\tSSID: Veraltet\n")
    assert funk.scan() == ["Eins"]
    assert ["iwctl", "station", "wlan0", "scan"] in laeufer.aufrufe


@pytest.mark.parametrize("iw_name", ["X\\x20", "X "])
def test_scan_im_station_zustand_stellt_randleerzeichen_aus_dem_iw_cache_wieder_her(funk, laeufer, iw_name):
    # `iw` schreibt ein Leerzeichen am Rand des Namens als Escape `\x20`.
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks",
                           ausgabe="    X           psk    ****\n    Y           psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe=f"BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: {iw_name}\n")
    assert funk.scan() == ["X ", "Y"]  # Reihenfolge und Menge bleiben die von iwctl


def test_scan_im_station_zustand_stellt_fuehrende_randleerzeichen_wieder_her(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Rand        psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe="BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: \\x20Rand\n")
    assert funk.scan() == [" Rand"]


def test_scan_im_station_zustand_laesst_einen_mehrdeutigen_namen_unveraendert(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    X           psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe="BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: X\n"
                           "BSS aa:bb:cc:dd:ee:02(on wlan0)\n\tSSID: X\\x20\n")
    assert funk.scan() == ["X"]
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe="BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: X\\x20\n"
                           "BSS aa:bb:cc:dd:ee:02(on wlan0)\n\tSSID: \\x20X\n")
    assert funk.scan() == ["X"]


def test_scan_im_station_zustand_belaesst_die_iwctl_liste_bei_iw_fehler(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Nur iwctl   psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, rc=240, ausgabe="command failed")
    assert funk.scan() == ["Nur iwctl"]


def test_scan_im_station_zustand_belaesst_die_iwctl_liste_bei_iw_ausnahme(funk, laeufer):
    def kaputt(argv):
        raise OSError("iw fehlt")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Nur iwctl   psk    ****\n")
    laeufer.antworten[IW_DUMP_ABFRAGE] = kaputt
    assert funk.scan() == ["Nur iwctl"]


def test_scan_im_station_zustand_belaesst_die_iwctl_liste_bei_leerem_iw_cache(funk, laeufer):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "get-networks", ausgabe="    Nur iwctl   psk    ****\n")
    laeufer.antwort_setzen(*IW_DUMP_ABFRAGE, ausgabe="")
    assert funk.scan() == ["Nur iwctl"]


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


# --- Merker: networkd neu laden offen ---


MERKER = "networkd-neu-laden-offen"


def test_reload_scheitert_beim_ersten_schliessen_das_zweite_laedt_neu_und_meldet_dann_erfolg(funk, laeufer, verlauf, pfade):
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    laeufer.antwort_setzen("networkctl", "reload", rc=1)
    assert funk.hotspot_schliessen_still() is False
    assert not pfade["networkd_datei"].exists()
    assert (pfade["arbeitsordner"] / MERKER).exists()  # die Datei ist weg, networkd haelt die Konfiguration noch
    laeufer.antwort_setzen("networkctl", "reload", rc=0)
    verlauf.clear()
    assert funk.hotspot_schliessen_still() is True
    assert RELOAD in verlauf
    assert not (pfade["arbeitsordner"] / MERKER).exists()
    verlauf.clear()
    assert funk.hotspot_schliessen_still() is True
    assert RELOAD not in verlauf  # nach gelungenem reload ist nichts mehr offen


def test_der_merker_steht_vor_der_networkd_datei(funk, pfade, monkeypatch):
    ordner = pfade["arbeitsordner"]
    orig = dateien.schreiben_text
    gesehen = []

    def schreiben(pfad, *args, **kwargs):
        if pfad == pfade["networkd_datei"]:
            gesehen.append((ordner / MERKER).exists())
        return orig(pfad, *args, **kwargs)

    monkeypatch.setattr(dateien, "schreiben_text", schreiben)
    funk.hotspot_oeffnen(WERK_SSID, PMK)
    assert gesehen == [True]
    assert (ordner / MERKER).exists()  # erst das Schliessen loescht ihn


def test_merker_aus_frueherem_lauf_laedt_beim_start_neu(laeufer, verlauf, pfade):
    pfade["arbeitsordner"].mkdir(parents=True)
    (pfade["arbeitsordner"] / MERKER).write_text("")
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")
    neuer = FunkAnbindung(laeufer, **pfade)
    assert neuer.hotspot_schliessen_still() is True
    assert RELOAD in verlauf
    assert not (pfade["arbeitsordner"] / MERKER).exists()


def test_merker_bleibt_wenn_der_reload_beim_start_scheitert(laeufer, pfade):
    pfade["arbeitsordner"].mkdir(parents=True)
    (pfade["arbeitsordner"] / MERKER).write_text("")
    laeufer.antwort_setzen("networkctl", "reload", rc=1)
    neuer = FunkAnbindung(laeufer, **pfade)
    assert neuer.hotspot_schliessen_still() is False
    assert (pfade["arbeitsordner"] / MERKER).exists()


def test_ohne_merker_und_ohne_altlast_kein_reload(funk, verlauf, laeufer, pfade):
    laeufer.antwort_setzen(*HOTSPOT_ADRESSE_ABFRAGE, ausgabe="")
    assert funk.hotspot_schliessen_still() is True
    assert RELOAD not in verlauf
    assert not (pfade["arbeitsordner"] / MERKER).exists()


# --- Diagnosezaehler ---

@pytest.fixture
def zaehler():
    return diag.WlanZaehler()


@pytest.fixture
def zfunk(laeufer, pfade, zaehler):
    zeit = Zeit()
    return FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, zaehler=zaehler, **pfade)


def test_zaehler_erfolg_zaehlt_nur_den_versuch(zfunk, zaehler):
    zfunk.verbinden(SSID, PASSWORT)
    assert zfunk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG
    assert zaehler.als_dict() == {"wlan_versuche": 1, "wlan_fehlschlaege": 0, "wlan_anstoesse": 0, "hotspot_oeffnungen": 0}


def test_zaehler_ungueltige_werte_zaehlen_keinen_versuch(zfunk, zaehler):
    with pytest.raises(ValueError):
        zfunk.verbinden("", PASSWORT)
    assert zaehler.als_dict()["wlan_versuche"] == 0


def test_zaehler_passwort_falsch(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Operation failed\n")
    zfunk.verbinden(SSID, PASSWORT)
    daten = zaehler.als_dict()
    assert (daten["wlan_versuche"], daten["wlan_fehlschlaege"], daten["wlan_grund"]) == (1, 1, "passwort_falsch")


def test_zaehler_netz_nicht_gefunden(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Not found\n")
    zfunk.verbinden(SSID, PASSWORT)
    assert zaehler.als_dict()["wlan_grund"] == "netz_fehlt"
    assert zaehler.als_dict()["wlan_fehlschlaege"] == 1


def test_zaehler_verbunden_aber_ohne_adresse_ist_der_untergrund_keine_adresse(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="")
    zfunk.verbinden(SSID, PASSWORT)
    assert zfunk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT  # die Entscheidung bleibt bei netz_fehlt
    assert zaehler.als_dict()["wlan_grund"] == "keine_adresse"
    assert zaehler.als_dict()["wlan_fehlschlaege"] == 1


def test_zaehler_gesamtfrist_waehrend_der_adresssuche_behaelt_den_untergrund_keine_adresse(laeufer, pfade, zaehler):
    zeit = Zeit()
    antwort = laeufer.ausfuehren

    def langsam(argv, frist_s):
        if argv[3:4] == ["connect"]:
            zeit.jetzt += wlan.VERBINDUNG_MAX_S  # verbunden, aber die Gesamtfrist ist beim ersten Adressbefehl abgelaufen
        return antwort(argv, frist_s)

    laeufer.ausfuehren = langsam
    funk = FunkAnbindung(laeufer, uhr=zeit, schlafen=zeit.schlafen, zaehler=zaehler, **pfade)
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_NETZ_FEHLT
    assert zaehler.als_dict()["wlan_grund"] == "keine_adresse"


def test_zaehler_der_untergrund_haengt_nicht_am_naechsten_versuch(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="")
    zfunk.verbinden(SSID, PASSWORT)
    laeufer.antwort_setzen("ip", "-4", "-o", "addr", "show", "dev", "wlan0", ausgabe="3: wlan0 inet 192.168.2.31/24 brd x\n")
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="Not found\n")
    zfunk.verbinden(SSID, PASSWORT)
    assert zaehler.als_dict()["wlan_grund"] == "netz_fehlt"


def test_zaehler_netz_nicht_im_scan_ist_netz_fehlt(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen(*GET_NETWORKS_ABFRAGE, ausgabe="")
    zfunk.verbinden(SSID, PASSWORT)
    assert zaehler.als_dict()["wlan_grund"] == "netz_fehlt"


def test_zaehler_ausnahme_in_verbinden_ist_funk_fehler(zfunk, laeufer, zaehler):
    laeufer.antwort_setzen("iwctl", "station", "wlan0", "connect", SSID, rc=1, ausgabe="was ganz anderes\n")
    with pytest.raises(OSError):
        zfunk.verbinden(SSID, PASSWORT)
    daten = zaehler.als_dict()
    assert (daten["wlan_versuche"], daten["wlan_fehlschlaege"], daten["wlan_grund"]) == (1, 1, "funk_fehler")


def test_zaehler_ohne_zaehler_arbeitet_die_anbindung_wie_zuvor(funk):
    funk.verbinden(SSID, PASSWORT)
    assert funk.ergebnis_abholen() == wlan.VERSUCH_ERFOLG
