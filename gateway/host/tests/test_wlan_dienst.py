"""WLAN-Dienst: Hauptschleife ueber Zeitsteuerung, Uebergabe und Funk-Anbindung. Funk, Socket, Uhr und Adressen sind
Attrappen; die Uebergabe ist die echte (das Ersetzen des Profils nach Erfolg gehoert zu ihr)."""
import base64
import json
import logging
from pathlib import Path

import pytest

from smartheat_host import diag, wlan
from smartheat_host.diag import WlanZaehler
from smartheat_host.wlan_dienst import (
    DIAG_DATEI,
    LED_ERNEUERN_S,
    OEFFNEN_PAUSE_S,
    Dienst,
    adressen_beider,
    adressen_lesen,
    probestart_laeuft,
    profil_gespeichert,
)
from smartheat_host.wlan_funk import ARBEITSORDNER, SchliessenOffen
from smartheat_host.wlan_uebergabe import STANDARD_PFAD, Uebergabe

SSID = "Heimnetz Mueller"
PASSWORT = "geheimes-passwort-123"
MAC = "aa:bb:cc:dd:ee:ff"
PMK = bytes(range(32))
GEHEIM = (SSID, PASSWORT, MAC, PMK.hex(), base64.b64encode(PMK).decode())
WERK = {"seriennummer": "P-0001", "pmk": base64.b64encode(PMK).decode()}
FENSTER_NACH_S = wlan.ERSTSTART_WARTEN_S + 10


class FunkAttrappe:
    def __init__(self):
        self.offen = False
        self.lebt = True
        self.ergebnis = None
        self.oeffnen_aufrufe = []
        self.oeffnen_fehler = None
        self.schliessen_ok = True
        self.schliessen_haengt = False  # das Schliessen scheitert, die Prozesse und die Tabelle bleiben
        self.schliessen_aufrufe = 0
        self.iwd_laeuft = True
        self.verbinden_fehler = None
        self.verbinden_ergebnis = wlan.VERSUCH_ERFOLG
        self.verbinden_aufrufe = 0
        self.profile = []
        self.wlan_adresse = False
        self.tabelle = True
        self.zurueckgespielt = 0
        self.zurueckspielen_fehler = None
        self.ereignisse = []
        self.clients = False
        self.clients_fehler = None
        self.clients_abfragen = 0
        self.anstoesse = []  # je Neustart von iwd ein "neustart"
        self.anstoss_fehler = None
        self.heilen_fehler = None

    def profile_heilen(self):
        self.ereignisse.append("heilen")
        if self.heilen_fehler is not None:
            raise self.heilen_fehler

    def iwd_neustarten(self):
        self.anstoesse.append("neustart")
        if self.anstoss_fehler is not None:
            raise self.anstoss_fehler

    @property
    def hotspot_offen(self):
        return self.offen

    def hotspot_lebt(self):
        return self.offen and self.lebt

    def hotspot_clients(self):
        self.clients_abfragen += 1
        if self.clients_fehler is not None:
            raise self.clients_fehler
        return self.clients

    def ergebnis_abholen(self):
        ergebnis, self.ergebnis = self.ergebnis, None
        return ergebnis

    def hotspot_oeffnen(self, ssid, pmk_hex):
        self.oeffnen_aufrufe.append((ssid, pmk_hex))
        if self.oeffnen_fehler is not None:
            raise self.oeffnen_fehler
        self.offen, self.lebt, self.iwd_laeuft, self.tabelle = True, True, False, True

    def hotspot_tabelle_da(self):
        return self.tabelle

    def profile_zurueckspielen(self):
        self.ereignisse.append("zurueckspielen")
        self.zurueckgespielt += 1
        if self.zurueckspielen_fehler is not None:
            raise self.zurueckspielen_fehler

    def hotspot_schliessen_still(self):
        self.ereignisse.append("schliessen")
        self.schliessen_aufrufe += 1
        if self.schliessen_haengt:
            return False
        if not self.schliessen_ok:
            self.offen = False  # die Prozesse sind weg, ein spaeterer Schritt scheiterte
            return False
        self.offen, self.iwd_laeuft = False, True
        return True

    def scan(self):
        return [SSID]

    def verbinden(self, ssid, passwort):
        self.offen = False  # wie die echte Anbindung: der Versuch schliesst den Hotspot
        if self.verbinden_fehler is not None:
            raise self.verbinden_fehler
        self.verbinden_aufrufe += 1
        self.ergebnis = self.verbinden_ergebnis
        self.wlan_adresse = self.verbinden_ergebnis == wlan.VERSUCH_ERFOLG

    def profil_ersetzen(self, ssid, passwort):
        self.profile.append((ssid, passwort))

    def profile_loeschen(self):
        self.ereignisse.append("loeschen")
        self.profile.clear()


class ServerAttrappe:
    def __init__(self):
        self.geoeffnet = 0
        self.geschlossen = 0
        self.bedient = []
        self.bei_bedienen = None

    def oeffnen(self):
        self.geoeffnet += 1

    def schliessen(self):
        self.geschlossen += 1

    def bedienen(self, wartezeit_s):
        self.bedient.append(wartezeit_s)
        if self.bei_bedienen is not None:
            self.bei_bedienen(len(self.bedient))
        return False


class Welt:
    """Alles, was der Dienst von draussen liest."""

    def __init__(self, tmp_path):
        self.t = 1000.0
        self.kabel = []
        self.wlan = []
        self.uebernommen = False
        self.ausdruecklich = None  # None: wie `uebernommen`; sonst das ausdrueckliche `true` der frischen Datei
        self.probestart = False
        self.laufzeit = True  # agent_state.json frisch und lesbar
        self.gespeichert = False
        self.werk = WERK
        self.led = tmp_path / "run" / "led_wlan.json"
        self.wechsel = tmp_path / "host" / "wlan_wechsel.json"
        self.diag = tmp_path / "host" / "wlan" / "diag-wlan.json"
        self.zaehler = WlanZaehler()
        self.funk = FunkAttrappe()
        self.server = ServerAttrappe()
        self.uebergabe = Uebergabe(self.funk)
        self.dienst = Dienst(
            funk=self.funk, uebergabe=self.uebergabe, server=self.server, adressen=self._adressen,
            uebernommen=lambda: self.uebernommen,
            uebernommen_ausdruecklich=lambda: self.uebernommen if self.ausdruecklich is None else self.ausdruecklich,
            laufzeit_lebt=lambda: self.laufzeit,
            probestart=lambda: self.probestart, werk=lambda: self.werk,
            profil_gespeichert=lambda: self.gespeichert, led_datei=self.led, wechsel_datei=self.wechsel,
            uhr=lambda: self.t, zaehler=self.zaehler, diag_datei=self.diag)

    def _adressen(self):
        return list(self.kabel), (["192.168.1.7/24"] if self.funk.wlan_adresse else list(self.wlan))

    def weiter(self, sekunden):
        self.t += sekunden
        self.dienst.takt()

    def led_inhalt(self):
        return json.loads(self.led.read_text()) if self.led.exists() else None

    def anfrage(self, **felder):
        antwort = json.loads(self.uebergabe.bearbeiten(json.dumps(felder).encode()))
        return antwort

    def wlan_wechseln(self):
        """Hotspot offen, Netz gewaehlt, Verbindung gelungen (der Takt danach ersetzt das Profil)."""
        if not self.funk.offen:
            self.dienst.takt()
            self.weiter(wlan.PROFIL_WARTEN_S + 10 if self.gespeichert else FENSTER_NACH_S)
        assert self.funk.offen
        assert self.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)["ok"]
        assert self.anfrage(art="verbinden")["ok"]
        self.weiter(1)

    def wechsel_inhalt(self):
        return json.loads(self.wechsel.read_text()) if self.wechsel.exists() else None


@pytest.fixture
def welt(tmp_path):
    return Welt(tmp_path)


def hotspot_oeffnen(welt):
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert welt.funk.offen


# --- Hotspot oeffnen und schliessen ---

def profil_fenster_am_ende(welt):
    """Mit gespeichertem WLAN: Hotspot offen, 10 s vor dem regulaeren Ende des Fensters."""
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.PROFIL_WARTEN_S + 10)
    assert welt.funk.offen
    welt.weiter(wlan.PROFIL_FENSTER_S - 20)
    assert welt.funk.offen


def test_ein_angemeldetes_geraet_haelt_das_fenster_ueber_das_regulaere_ende_offen(welt):
    profil_fenster_am_ende(welt)
    welt.funk.clients = True
    welt.weiter(30)
    assert welt.funk.offen
    welt.weiter(wlan.HOTSPOT_NACHLAUF_S - 40)
    assert welt.funk.offen
    welt.weiter(50)  # der Takt sah das Ende erst bei 1220 s: der Deckel liegt bei 3020 s
    assert not welt.funk.offen  # der Deckel greift trotz Geraet


def test_ohne_angemeldetes_geraet_schliesst_das_fenster_nach_der_uhr(welt):
    profil_fenster_am_ende(welt)
    welt.weiter(30)
    assert not welt.funk.offen


def test_die_clients_werden_nur_bei_offenem_hotspot_abgefragt(welt):
    welt.dienst.takt()
    welt.weiter(5)
    assert not welt.funk.offen
    assert welt.funk.clients_abfragen == 0


def test_eine_unerwartete_ausnahme_der_abfrage_heisst_kein_geraet(welt):
    profil_fenster_am_ende(welt)
    welt.funk.clients = True
    welt.funk.clients_fehler = RuntimeError("unerwartet")
    welt.weiter(30)
    assert welt.funk.clients_abfragen > 0
    assert not welt.funk.offen  # fail closed: das Fenster endet nach der Uhr, der Takt laeuft weiter


def test_start_ohne_netz_wartet_und_oeffnet_dann_den_hotspot(welt):
    welt.dienst.takt()
    assert not welt.funk.offen and welt.funk.oeffnen_aufrufe == []
    welt.weiter(FENSTER_NACH_S)
    assert welt.funk.offen
    assert welt.funk.oeffnen_aufrufe == [("Setwell-0001", PMK.hex())]


def test_ohne_lebende_laufzeit_bleibt_der_hotspot_zu(welt):
    welt.laufzeit = False
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    welt.weiter(FENSTER_NACH_S)
    assert not welt.funk.offen and welt.funk.oeffnen_aufrufe == []


def test_die_wartezeit_des_hotspots_zaehlt_ab_dem_ersten_stand_der_laufzeit(welt):
    welt.laufzeit = False
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    welt.laufzeit = True
    welt.weiter(1)
    assert not welt.funk.offen
    welt.weiter(FENSTER_NACH_S)
    assert welt.funk.offen


def test_ohne_werkdaten_oeffnet_kein_hotspot_und_der_dienst_laeuft_weiter(welt):
    welt.werk = None
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert not welt.funk.offen and welt.funk.oeffnen_aufrufe == []


def test_kabel_schliesst_den_offenen_hotspot(welt):
    hotspot_oeffnen(welt)
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    assert not welt.funk.offen and welt.funk.iwd_laeuft


def test_adresse_im_hotspot_netz_schliesst_den_hotspot(welt):
    hotspot_oeffnen(welt)
    welt.kabel = ["10.213.47.99/24"]
    welt.weiter(1)
    assert not welt.funk.offen


def test_erfolg_schliesst_den_hotspot_und_ersetzt_das_profil(welt):
    hotspot_oeffnen(welt)
    assert welt.anfrage(art="scan")["ok"]
    assert welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)["ok"]
    assert welt.anfrage(art="verbinden")["ok"]
    assert welt.funk.verbinden_aufrufe == 0  # die Antwort kommt vor dem Funk-Versuch
    welt.weiter(1)
    assert welt.funk.verbinden_aufrufe == 1
    assert not welt.funk.offen
    assert welt.funk.profile == [(SSID, PASSWORT)]
    assert len(welt.funk.oeffnen_aufrufe) == 1
    welt.weiter(60)
    assert not welt.funk.offen and len(welt.funk.oeffnen_aufrufe) == 1


def test_fehlschlag_oeffnet_den_hotspot_wieder(welt):
    hotspot_oeffnen(welt)
    welt.funk.verbinden_ergebnis = wlan.VERSUCH_PASSWORT_FALSCH
    assert welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)["ok"]
    assert welt.anfrage(art="verbinden")["ok"]
    welt.weiter(1)
    assert welt.funk.verbinden_aufrufe == 1
    assert welt.funk.offen and len(welt.funk.oeffnen_aufrufe) == 2
    assert welt.funk.profile == []
    # Der erste Takt nach dem Versuch beendet ihn: Fenster offen, Grund im Zustand, ein neuer Versuch ist moeglich.
    antwort = welt.anfrage(art="scan")
    assert antwort["ok"] and antwort["zustand"]["verbindungsfehler"] == wlan.VERSUCH_PASSWORT_FALSCH
    welt.funk.verbinden_ergebnis = wlan.VERSUCH_ERFOLG
    assert welt.anfrage(art="verbinden")["grund"] == "kein_kandidat"  # der Kandidat des Fehlschlags ist verworfen
    assert welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)["ok"]
    assert welt.anfrage(art="verbinden")["ok"]
    welt.weiter(1)
    assert welt.funk.verbinden_aufrufe == 2 and welt.funk.profile == [(SSID, PASSWORT)]
    assert not welt.funk.offen


def test_oserror_bei_verbinden_oeffnet_den_hotspot_neu(welt):
    hotspot_oeffnen(welt)
    welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)
    welt.funk.verbinden_fehler = OSError("kaputt")
    assert welt.anfrage(art="verbinden")["ok"]  # der Fehler erscheint nicht als Antwort, sondern im Zustand des Takts
    welt.weiter(1)
    assert welt.funk.offen and len(welt.funk.oeffnen_aufrufe) == 2
    assert welt.anfrage(art="scan")["ok"]  # das Fenster ist wieder offen


def test_toter_hostapd_oeffnet_den_hotspot_neu(welt):
    hotspot_oeffnen(welt)
    welt.funk.lebt = False
    welt.weiter(1)
    assert len(welt.funk.oeffnen_aufrufe) == 2 and welt.funk.hotspot_lebt()


def test_gescheitertes_oeffnen_pausiert_und_versucht_es_wieder(welt):
    welt.funk.oeffnen_fehler = OSError("kein Funk")
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert len(welt.funk.oeffnen_aufrufe) == 1
    welt.weiter(OEFFNEN_PAUSE_S - 1)
    assert len(welt.funk.oeffnen_aufrufe) == 1
    welt.funk.oeffnen_fehler = None
    welt.weiter(2)
    assert len(welt.funk.oeffnen_aufrufe) == 2 and welt.funk.offen


def test_gescheitertes_schliessen_startet_kein_client_und_wird_wiederholt(welt):
    hotspot_oeffnen(welt)
    welt.funk.schliessen_ok = False
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    assert not welt.funk.iwd_laeuft
    welt.weiter(OEFFNEN_PAUSE_S)  # die Prozesse sind weg, aber der Rest scheiterte: es bleibt Aufgabe, nicht vergessen
    assert welt.funk.schliessen_aufrufe == 2 and not welt.funk.iwd_laeuft
    welt.funk.schliessen_ok = True
    welt.weiter(OEFFNEN_PAUSE_S)
    assert welt.funk.schliessen_aufrufe == 3 and welt.funk.iwd_laeuft
    welt.weiter(OEFFNEN_PAUSE_S)
    assert welt.funk.schliessen_aufrufe == 3  # erledigt


def test_das_wiederholte_schliessen_wartet_eine_pause(welt):
    hotspot_oeffnen(welt)
    welt.funk.schliessen_ok = False
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    assert welt.funk.schliessen_aufrufe == 1
    for _ in range(5):
        welt.weiter(2)  # nicht alle 2 s nft, reload, flush und start iwd
    assert welt.funk.schliessen_aufrufe == 1
    welt.weiter(OEFFNEN_PAUSE_S)
    assert welt.funk.schliessen_aufrufe == 2


def test_scheitert_das_oeffnen_samt_aufraeumen_wird_bei_soll_client_erneut_geschlossen(welt):
    welt.dienst.takt()
    welt.funk.oeffnen_fehler = SchliessenOffen("iwd laeuft nicht")  # die Prozesse sind weg, aber iwd blieb gestoppt
    welt.weiter(FENSTER_NACH_S)
    assert len(welt.funk.oeffnen_aufrufe) == 1 and not welt.funk.offen
    assert welt.funk.schliessen_aufrufe == 0
    welt.kabel = ["192.168.1.5/24"]  # Soll Client
    welt.weiter(1)
    assert welt.funk.schliessen_aufrufe == 1 and welt.funk.iwd_laeuft


def test_scheitert_das_oeffnen_ohne_rest_wird_bei_soll_client_nicht_geschlossen(welt):
    welt.dienst.takt()
    welt.funk.oeffnen_fehler = OSError("kein Funk")
    welt.weiter(FENSTER_NACH_S)
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    assert welt.funk.schliessen_aufrufe == 0


def test_nach_gescheitertem_schliessen_oeffnet_der_hotspot_nicht_ueber_toten_resten(welt):
    hotspot_oeffnen(welt)
    welt.funk.schliessen_ok = False
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    welt.kabel = []
    welt.weiter(wlan.ERSTSTART_WARTEN_S + 1)
    assert welt.funk.schliessen_aufrufe >= 2


def test_probestart_haelt_den_hotspot_zu(welt):
    welt.probestart = True
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert not welt.funk.offen


# --- LED-Datei ---

def test_led_datei_folgt_dem_hotspot(welt):
    welt.dienst.takt()
    assert welt.led_inhalt() == {"hotspot_offen": False}
    welt.weiter(FENSTER_NACH_S)
    assert welt.led_inhalt() == {"hotspot_offen": True}
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    assert welt.led_inhalt() == {"hotspot_offen": False}


def test_led_datei_zeigt_keinen_toten_hotspot_als_offen(welt):
    hotspot_oeffnen(welt)
    welt.funk.oeffnen_fehler = OSError("kein Funk")
    welt.funk.lebt = False
    welt.weiter(1)
    assert welt.led_inhalt() == {"hotspot_offen": False}


def test_led_datei_wird_spaetestens_alle_zwanzig_sekunden_erneuert(welt):
    welt.dienst.takt()
    welt.led.unlink()
    welt.weiter(LED_ERNEUERN_S - 1)
    assert welt.led_inhalt() is None
    welt.weiter(2)
    assert welt.led_inhalt() == {"hotspot_offen": False}


# --- Start, Schleife, Ende ---

def test_starten_oeffnet_den_socket_und_raeumt_altlasten_des_funks(welt):
    welt.funk.offen = True  # Rest einer frueheren Sitzung im selben Prozess ist nicht moeglich; die Anbindung raeumt dennoch auf
    welt.dienst.starten()
    assert welt.server.geoeffnet == 1
    assert welt.funk.schliessen_aufrufe == 1 and welt.funk.iwd_laeuft


def test_starten_merkt_ein_gescheitertes_aufraeumen_und_wiederholt_es(welt):
    welt.funk.schliessen_ok = False
    welt.dienst.starten()
    welt.funk.schliessen_ok = True
    welt.kabel = ["192.168.1.5/24"]
    welt.dienst.takt()
    assert welt.funk.schliessen_aufrufe == 2


def test_lauf_taktet_bis_anhalten_und_beendet_danach(welt):
    welt.server.bei_bedienen = lambda n: welt.dienst.anhalten() if n == 3 else None
    welt.dienst.starten()
    welt.dienst.lauf()
    assert len(welt.server.bedient) == 3
    assert welt.server.geschlossen == 1
    assert welt.led_inhalt() is None


def test_ein_fehler_im_takt_beendet_die_schleife_nicht(welt, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    aufrufe = []

    def takt():
        aufrufe.append(1)
        raise RuntimeError(PASSWORT)

    monkeypatch.setattr(welt.dienst, "takt", takt)
    welt.server.bei_bedienen = lambda n: welt.dienst.anhalten() if n == 2 else None
    welt.dienst.lauf()
    assert len(aufrufe) == 2 and "RuntimeError" in caplog.text and PASSWORT not in caplog.text


def test_ein_fehler_im_takt_loggt_den_stack_aber_nie_den_meldungstext(welt, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def takt():
        raise RuntimeError(PASSWORT)

    monkeypatch.setattr(welt.dienst, "takt", takt)
    welt.server.bei_bedienen = lambda n: welt.dienst.anhalten()
    welt.dienst.lauf()
    assert "in takt" in caplog.text and 'File "' in caplog.text and PASSWORT not in caplog.text


def test_beenden_schliesst_socket_und_hotspot_und_loescht_die_led_datei(welt):
    hotspot_oeffnen(welt)
    welt.dienst.beenden()
    assert welt.server.geschlossen == 1
    assert not welt.funk.offen and welt.funk.iwd_laeuft
    assert welt.led_inhalt() is None
    welt.dienst.beenden()  # ein zweites Mal schadet nicht
    assert welt.server.geschlossen == 2 or welt.server.geschlossen == 1


# --- Logzeilen ohne Geheimnisse ---

def test_log_enthaelt_weder_ssid_noch_mac_noch_passwort(welt, caplog):
    caplog.set_level(logging.DEBUG)
    geheim = " ".join(GEHEIM)
    welt.funk.oeffnen_fehler = OSError(geheim)
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    welt.weiter(OEFFNEN_PAUSE_S + 1)
    welt.funk.oeffnen_fehler = None
    welt.weiter(OEFFNEN_PAUSE_S + 1)
    welt.funk.schliessen_ok = False
    welt.kabel = ["192.168.1.5/24"]
    welt.weiter(1)
    welt.dienst.beenden()
    assert welt.funk.oeffnen_aufrufe
    for wert in GEHEIM:
        assert wert not in caplog.text
    assert caplog.records


def test_log_nennt_bei_fehlern_nur_den_ausnahmetyp(welt, caplog):
    caplog.set_level(logging.DEBUG)
    welt.funk.oeffnen_fehler = OSError(" ".join(GEHEIM))
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert "OSError" in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    for wert in GEHEIM:
        assert wert not in caplog.text


def test_kaputte_werkdaten_werfen_nicht_und_stehen_nicht_im_log(welt, caplog):
    caplog.set_level(logging.DEBUG)
    welt.werk = {"seriennummer": MAC, "pmk": PASSWORT}
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert not welt.funk.offen
    for wert in GEHEIM:
        assert wert not in caplog.text


# --- Eingaben aus dem Geraet ---

class LaeuferAttrappe:
    def __init__(self, antworten):
        self.antworten = antworten
        self.aufrufe = []

    def ausfuehren(self, argv, frist_s):
        self.aufrufe.append(list(argv))
        return self.antworten.get(argv[argv.index("dev") + 1], (1, ""))


IP_ETH = "2: eth0    inet 192.168.1.5/24 brd 192.168.1.255 scope global eth0\\       valid_lft forever\n"
IP_WLAN = "3: wlan0    inet 10.213.47.1/24 brd 10.213.47.255 scope global wlan0\\       valid_lft forever\n"


def test_adressen_lesen_liefert_die_ipv4_adressen_und_leer_bei_fehler():
    laeufer = LaeuferAttrappe({"eth0": (0, IP_ETH), "wlan0": (1, "")})
    assert adressen_lesen(laeufer, "eth0") == ["192.168.1.5/24"]
    assert adressen_lesen(laeufer, "wlan0") == []
    assert laeufer.aufrufe[0] == ["ip", "-4", "-o", "addr", "show", "dev", "eth0", "scope", "global"]


def test_adressen_beider_ignoriert_die_eigene_adresse_des_hotspots_am_wlan():
    laeufer = LaeuferAttrappe({"eth0": (0, IP_ETH), "wlan0": (0, IP_WLAN)})
    assert adressen_beider(laeufer) == (["192.168.1.5/24"], [])
    laeufer = LaeuferAttrappe({"eth0": (0, IP_ETH), "wlan0": (0, IP_WLAN.replace("10.213.47.1/24", "192.168.9.4/24"))})
    assert adressen_beider(laeufer) == (["192.168.1.5/24"], ["192.168.9.4/24"])


def test_profil_gespeichert_verlangt_eine_psk_datei(tmp_path):
    assert not profil_gespeichert(tmp_path)
    assert not profil_gespeichert(tmp_path / "fehlt")
    (tmp_path / "Heim.open").write_text("")
    assert not profil_gespeichert(tmp_path)
    (tmp_path / "Heim.psk").write_text("")
    assert profil_gespeichert(tmp_path)


@pytest.mark.parametrize("phase, erwartet", [("probestart", True), ("bestaetigt", True), ("installiere", True),
                                             ("abgeschlossen", False)])
def test_probestart_laeuft_nach_der_phase_des_systemwechsels(tmp_path, phase, erwartet):
    (tmp_path / "updater").mkdir()
    zustand = {"system": {"version": "0.9.0", "phase": phase, "slot_alt": "A"}}
    (tmp_path / "updater" / "state.json").write_text(json.dumps(zustand))
    assert probestart_laeuft(tmp_path) is erwartet


def test_probestart_laeuft_nicht_ohne_zustandsdatei(tmp_path):
    assert probestart_laeuft(tmp_path) is False


def test_der_arbeitsordner_liegt_nicht_im_in_den_container_gemounteten_ordner():
    compose = Path(__file__).resolve().parents[2] / "compose" / "docker-compose.yml"
    gemountet = [Path(z.split(":")[0]) for z in compose.read_text().split() if z.startswith("/run/smartheat-wlan")]
    assert gemountet == [Path(STANDARD_PFAD).parent]  # nur der Ordner mit dem Uebergabe-Socket
    arbeit = Path(ARBEITSORDNER)
    for ordner in gemountet:
        assert ordner != arbeit and ordner not in arbeit.parents and arbeit not in ordner.parents


# --- Wechsel des WLANs eines uebernommenen Geraets (Datei fuer den Container) ---

def test_ein_wlan_wechsel_des_uebernommenen_geraets_schreibt_die_wechseldatei(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.wlan_wechseln()
    assert welt.funk.profile == [(SSID, PASSWORT)]
    inhalt = welt.wechsel_inhalt()
    assert inhalt["zaehler"] == 1 and inhalt["ts"].endswith("+00:00")
    assert oct(welt.wechsel.stat().st_mode & 0o777) == "0o644"
    welt.weiter(60)
    assert welt.wechsel_inhalt()["zaehler"] == 1  # je Wechsel einmal, nicht je Takt


def test_jeder_weitere_wechsel_erhoeht_den_zaehler_vom_stand_der_datei_aus(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.wechsel.parent.mkdir(parents=True)
    welt.wechsel.write_text(json.dumps({"zaehler": 7, "ts": "x"}))
    welt.wlan_wechseln()
    assert welt.wechsel_inhalt()["zaehler"] == 8


def test_die_wechseldatei_nennt_weder_netz_noch_passwort(welt, caplog):
    caplog.set_level(logging.DEBUG)
    welt.uebernommen, welt.gespeichert = True, True
    welt.wlan_wechseln()
    text = welt.wechsel.read_text() + caplog.text
    assert not any(geheim in text for geheim in GEHEIM)


def test_vor_der_uebernahme_entsteht_keine_wechseldatei(welt):
    welt.uebernommen = False  # Ersteinrichtung ueber den Hotspot
    welt.wlan_wechseln()
    assert welt.funk.profile == [(SSID, PASSWORT)]
    assert welt.wechsel_inhalt() is None


def test_ein_fehlschlag_der_verbindung_schreibt_keine_wechseldatei(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.funk.verbinden_ergebnis = wlan.VERSUCH_PASSWORT_FALSCH
    welt.wlan_wechseln()
    assert welt.funk.profile == [] and welt.wechsel_inhalt() is None


# --- Gespeichertes WLAN loeschen (wirkt wie ein WLAN-Ausfall, die Regelung bleibt unberuehrt) ---

def test_loeschen_laesst_den_hotspot_im_fenster_nach_dem_start_offen_und_schreibt_keine_wechseldatei(welt):
    """Ein uebernommenes Geraet hat den Hotspot nur in den ersten 30 Minuten nach dem Start; das Loeschen verlaengert
    das Fenster nicht."""
    welt.uebernommen, welt.gespeichert = True, True
    welt.dienst.takt()
    welt.weiter(wlan.PROFIL_WARTEN_S + 10)
    assert welt.funk.offen
    assert welt.anfrage(art="loeschen", absender="10.213.47.20")["ok"]
    welt.gespeichert = False  # die Profile sind weg
    welt.weiter(60)
    assert "loeschen" in welt.funk.ereignisse
    assert welt.funk.offen and welt.funk.schliessen_aufrufe == 0
    assert welt.wechsel_inhalt() is None
    assert welt.funk.verbinden_aufrufe == 0


def test_nach_dem_loeschen_schliesst_der_hotspot_eines_uebernommenen_geraets_nach_dem_startfenster(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.dienst.takt()
    welt.weiter(wlan.PROFIL_WARTEN_S + 10)
    assert welt.anfrage(art="loeschen", absender="10.213.47.20")["ok"]
    welt.gespeichert = False
    welt.weiter(60)
    assert welt.funk.offen
    welt.weiter(wlan.NACH_UEBERNAHME_S)  # hinter dem Startfenster von 30 Minuten
    assert not welt.funk.offen
    assert welt.funk.verbinden_aufrufe == 0
    welt.weiter(wlan.NACH_UEBERNAHME_S)  # und auch spaeter kein neues Fenster ohne Neustart
    assert not welt.funk.offen


def test_loeschen_ohne_offenen_hotspot_ruehrt_die_profile_nicht_an(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.dienst.takt()
    assert not welt.funk.offen
    antwort = welt.anfrage(art="loeschen", absender="10.213.47.20")
    assert antwort["ok"] is False and antwort["grund"] == "kein_fenster"
    assert "loeschen" not in welt.funk.ereignisse


def test_eine_unlesbare_wechseldatei_zaehlt_als_null(welt):
    welt.uebernommen, welt.gespeichert = True, True
    welt.wechsel.parent.mkdir(parents=True)
    welt.wechsel.write_text("kaputt{")
    welt.wlan_wechseln()
    assert welt.wechsel_inhalt()["zaehler"] == 1


def test_ein_schreibfehler_der_wechseldatei_laesst_den_dienst_weiterlaufen(welt, caplog, monkeypatch):
    from smartheat_core import dateien

    original = dateien.schreiben_json

    def schreiben(pfad, *args, **kwargs):
        if Path(pfad) == welt.wechsel:
            raise OSError("Platte voll")
        return original(pfad, *args, **kwargs)

    welt.uebernommen, welt.gespeichert = True, True
    monkeypatch.setattr(dateien, "schreiben_json", schreiben)
    caplog.set_level(logging.WARNING)
    welt.wlan_wechseln()
    assert welt.funk.profile == [(SSID, PASSWORT)] and welt.wechsel_inhalt() is None
    assert "Wechseldatei nicht geschrieben: OSError" in caplog.text
    assert not any(geheim in caplog.text for geheim in GEHEIM)
    welt.weiter(1)  # der naechste Takt laeuft


def test_ohne_ausdrueckliches_uebernommen_zaehlt_ein_wechsel_nicht(welt):
    welt.uebernommen, welt.ausdruecklich, welt.gespeichert = True, False, True  # Zweifel an der Datei: im Zweifel uebernommen
    welt.wlan_wechseln()
    assert welt.funk.profile == [(SSID, PASSWORT)]
    assert welt.wechsel_inhalt() is None


def test_mit_ausdruecklichem_uebernommen_zaehlt_ein_wechsel(welt):
    welt.uebernommen, welt.ausdruecklich, welt.gespeichert = True, True, True
    welt.wlan_wechseln()
    assert welt.wechsel_inhalt()["zaehler"] == 1


# --- Start: Profile zurueckspielen ---

def test_starten_spielt_die_profile_zurueck_bevor_aufgeraeumt_und_der_socket_geoeffnet_wird(welt):
    welt.server.oeffnen = lambda: welt.funk.ereignisse.append("socket")
    welt.dienst.starten()
    assert welt.funk.ereignisse == ["zurueckspielen", "heilen", "schliessen", "socket"]


def test_starten_laeuft_nach_einem_fehler_bei_der_selbstheilung_weiter_und_loggt_einen_festen_text(welt, caplog):
    caplog.set_level(logging.WARNING)
    welt.funk.heilen_fehler = OSError(f"kaputt {SSID}")
    welt.dienst.starten()
    assert welt.server.geoeffnet == 1 and welt.funk.schliessen_aufrufe == 1
    assert "Profile nicht geheilt: OSError" in caplog.text
    assert not any(geheim in caplog.text for geheim in GEHEIM)


# --- Aktiver Anstoss nach dem Start: gespeichertes WLAN, keine Verbindung ---

def test_mit_profil_ohne_wlan_stoesst_der_dienst_fruehestens_45_s_nach_dem_start_den_neustart_von_iwd_an(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S - 1)
    assert welt.funk.anstoesse == []
    welt.weiter(1)
    assert welt.funk.anstoesse == ["neustart"]


def test_jeder_anstoss_startet_iwd_neu_und_der_naechste_folgt_nach_zwei_minuten_solange_keine_adresse_da_ist(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S - 1)  # 44 s
    assert welt.funk.anstoesse == []
    welt.weiter(1)  # 45 s
    assert welt.funk.anstoesse == ["neustart"]
    welt.weiter(wlan.ANSTOSS_ABSTAND_S - 1)  # 164 s
    assert welt.funk.anstoesse == ["neustart"]
    welt.weiter(1)  # 165 s
    assert welt.funk.anstoesse == ["neustart", "neustart"]
    welt.weiter(wlan.ANSTOSS_ABSTAND_S)
    assert welt.funk.anstoesse == ["neustart"] * 3


def test_mit_adresse_nach_dem_neustart_folgt_kein_weiterer_anstoss(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S)
    welt.wlan = ["192.168.1.7/24"]
    welt.weiter(wlan.ANSTOSS_ABSTAND_S + 1)
    assert welt.funk.anstoesse == ["neustart"]


def test_ohne_profil_kein_anstoss(welt):
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    assert welt.funk.anstoesse == []


def test_mit_wlan_adresse_kein_anstoss(welt):
    welt.gespeichert = True
    welt.wlan = ["192.168.1.7/24"]
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    assert welt.funk.anstoesse == []


def test_bei_offenem_hotspot_kein_anstoss(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.PROFIL_WARTEN_S + 10)  # vorher liefen die Anstoesse; jetzt steht der Hotspot
    assert welt.funk.offen
    vorher = list(welt.funk.anstoesse)
    welt.weiter(wlan.ANSTOSS_ABSTAND_S + 1)
    assert welt.funk.anstoesse == vorher


def test_ein_stehender_verbindungsversuch_haelt_den_anstoss_zurueck(welt, monkeypatch):
    welt.gespeichert = True
    monkeypatch.setattr(type(welt.uebergabe), "versuch_steht_an", property(lambda self: True))
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    assert welt.funk.anstoesse == []


def test_ein_fehlgeschlagener_neustart_wird_nur_geloggt_und_der_naechste_folgt_nach_zwei_minuten(welt, caplog):
    caplog.set_level(logging.INFO)
    welt.gespeichert = True
    welt.funk.anstoss_fehler = OSError(f"kaputt {SSID} {PASSWORT}")
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S)
    welt.weiter(wlan.ANSTOSS_ABSTAND_S - 1)
    assert welt.funk.anstoesse == ["neustart"]
    assert "Anstoss zum WLAN gescheitert: OSError" in caplog.text
    welt.funk.anstoss_fehler = None
    welt.weiter(1)
    assert welt.funk.anstoesse == ["neustart", "neustart"]
    assert not any(geheim in caplog.text for geheim in GEHEIM)


def test_bei_noch_offenem_hotspot_kein_anstoss_auch_nach_der_wartezeit(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.funk.offen = True
    welt.dienst._schliessen_pause_bis = welt.t + 1000  # das Schliessen ruht (Pause nach einem Fehlschlag), der Hotspot bleibt offen
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    assert welt.funk.hotspot_offen and not welt.dienst._schliessen_offen
    assert welt.funk.anstoesse == []


def test_nach_einem_misslungenen_schliessen_kein_anstoss_auch_nach_der_wartezeit(welt):
    welt.gespeichert = True
    welt.funk.schliessen_ok = False
    welt.funk.offen = True
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    assert not welt.funk.hotspot_offen and welt.dienst._schliessen_offen
    assert welt.funk.anstoesse == []


def test_mit_adresse_am_kabel_kein_anstoss(welt):
    welt.gespeichert = True
    welt.kabel = ["192.168.0.5/24"]
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S + 1)
    welt.weiter(wlan.ANSTOSS_ABSTAND_S + 1)
    assert welt.funk.anstoesse == []


def test_nach_dem_schliessen_des_hotspots_folgt_der_anstoss_erst_nach_der_wartezeit(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.PROFIL_WARTEN_S + 10)
    assert welt.funk.offen
    vorher = list(welt.funk.anstoesse)
    welt.weiter(wlan.PROFIL_FENSTER_S + 10)  # das Fenster endet: Hotspot zu, Soll wieder Client
    assert not welt.funk.offen
    assert welt.funk.anstoesse == vorher  # nicht im selben Takt gegen das frisch gestartete iwd
    welt.weiter(wlan.ANSTOSS_NACH_START_S - 1)
    assert welt.funk.anstoesse == vorher
    welt.weiter(1)
    assert len(welt.funk.anstoesse) == len(vorher) + 1


def test_starten_laeuft_nach_einem_fehler_beim_zurueckspielen_weiter_und_loggt_einen_festen_text(welt, caplog):
    caplog.set_level(logging.WARNING)
    welt.funk.zurueckspielen_fehler = OSError(f"kaputt {SSID}")
    welt.dienst.starten()
    assert welt.server.geoeffnet == 1 and welt.funk.schliessen_aufrufe == 1
    assert "Profile nicht zurueckgespielt: OSError" in caplog.text
    assert not any(geheim in caplog.text for geheim in GEHEIM)


# --- Nftables-Tabelle des Hotspots weg ---

def test_fehlt_die_tabelle_des_offenen_hotspots_schliesst_der_dienst_ihn_und_pausiert(welt, caplog):
    caplog.set_level(logging.INFO)
    hotspot_oeffnen(welt)
    welt.funk.tabelle = False
    welt.weiter(1)
    assert not welt.funk.offen and welt.funk.schliessen_aufrufe == 1
    assert "Hotspot ohne Tabelle geschlossen" in caplog.text
    welt.weiter(OEFFNEN_PAUSE_S - 5)
    assert len(welt.funk.oeffnen_aufrufe) == 1 and not welt.funk.offen
    welt.weiter(10)
    assert len(welt.funk.oeffnen_aufrufe) == 2 and welt.funk.offen


def test_ein_geschlossener_hotspot_ohne_tabelle_ist_kein_anlass_zum_schliessen(welt):
    welt.funk.tabelle = False
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert welt.funk.offen and len(welt.funk.oeffnen_aufrufe) == 1  # oeffnen legt die Tabelle an


# --- LED vor dem Versuch ---

def test_led_zeigt_den_hotspot_schon_vor_dem_verbindungsversuch_als_zu(welt):
    hotspot_oeffnen(welt)
    assert welt.led_inhalt() == {"hotspot_offen": True}
    gesehen = []
    echt = welt.funk.verbinden

    def verbinden(ssid, passwort):
        gesehen.append(welt.led_inhalt())
        echt(ssid, passwort)

    welt.funk.verbinden = verbinden
    welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)
    assert welt.anfrage(art="verbinden")["ok"]
    welt.weiter(1)
    assert gesehen == [{"hotspot_offen": False}]


# --- Ist des Hotspots in der Antwort (nicht das Soll) ---

def _aktiv(welt):
    antwort = welt.anfrage(art="zustand")
    assert antwort["ok"]
    return antwort["zustand"]["hotspot_aktiv"]


def test_hotspot_aktiv_ist_wahr_nur_wenn_der_hotspot_wirklich_offen_ist(welt):
    welt.dienst.takt()
    assert _aktiv(welt) is False  # nichts offen
    welt.weiter(FENSTER_NACH_S)
    assert welt.anfrage(art="zustand")["zustand"]["funk"] == wlan.FUNK_HOTSPOT
    assert _aktiv(welt) is True


def test_hotspot_aktiv_ist_falsch_wenn_das_oeffnen_scheitert_obwohl_das_soll_hotspot_ist(welt):
    welt.funk.oeffnen_fehler = OSError("hostapd")
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    zustand = welt.anfrage(art="zustand")["zustand"]
    assert zustand["funk"] == wlan.FUNK_HOTSPOT and zustand["hotspot_aktiv"] is False


def test_hotspot_aktiv_ist_falsch_wenn_nach_dem_oeffnen_die_tabelle_fehlt(welt):
    oeffnen = welt.funk.hotspot_oeffnen

    def ohne_tabelle(ssid, pmk_hex):
        oeffnen(ssid, pmk_hex)
        welt.funk.tabelle = False  # Prozesse laufen, die Absender-Sperre fehlt: das Ist folgt der Tabelle selbst

    welt.funk.hotspot_oeffnen = ohne_tabelle
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)  # genau der Takt, der oeffnet
    assert welt.funk.offen and welt.funk.hotspot_lebt()
    zustand = welt.anfrage(art="zustand")["zustand"]
    assert zustand["funk"] == wlan.FUNK_HOTSPOT and zustand["hotspot_aktiv"] is False


def test_hotspot_aktiv_ist_falsch_ohne_werkdaten(welt):
    welt.werk = None
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    zustand = welt.anfrage(art="zustand")["zustand"]
    assert zustand["funk"] == wlan.FUNK_HOTSPOT and zustand["hotspot_aktiv"] is False


def test_hotspot_aktiv_ist_falsch_wenn_die_tabelle_fehlt_und_das_schliessen_scheitert(welt):
    hotspot_oeffnen(welt)
    assert _aktiv(welt) is True
    welt.funk.tabelle = False
    welt.funk.schliessen_haengt = True  # offen und lebendig, aber ohne Absender-Sperre
    welt.weiter(1)
    assert welt.funk.offen and welt.funk.hotspot_lebt()
    zustand = welt.anfrage(art="zustand")["zustand"]
    assert zustand["funk"] == wlan.FUNK_HOTSPOT and zustand["hotspot_aktiv"] is False


def test_hotspot_aktiv_ist_falsch_sobald_hostapd_tot_ist_auch_zwischen_zwei_takten(welt):
    hotspot_oeffnen(welt)
    assert _aktiv(welt) is True
    welt.funk.lebt = False  # kein Takt dazwischen
    assert _aktiv(welt) is False


def test_hotspot_aktiv_ist_falsch_nach_dem_wechsel_ins_client_netz(welt):
    hotspot_oeffnen(welt)
    welt.wlan_wechseln()
    assert _aktiv(welt) is False


# --- Diagnosezaehler ---

def diag_inhalt(welt):
    return json.loads(welt.diag.read_text()) if welt.diag.exists() else None


def test_die_diagnosedatei_liegt_im_wlan_ordner_unter_host():
    assert DIAG_DATEI == "wlan/diag-wlan.json"


def test_oeffnen_zaehlt_einmal_mit_grund_und_die_wiederholung_zaehlt_nicht(welt):
    hotspot_oeffnen(welt)
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 1
    assert welt.zaehler.als_dict()["hotspot_grund"] == "einrichtung"
    welt.weiter(5)
    welt.weiter(5)
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 1


def test_gescheitertes_oeffnen_zaehlt_nicht(welt):
    welt.funk.oeffnen_fehler = OSError("kein Funk")
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 0
    assert "hotspot_grund" not in welt.zaehler.als_dict()


def test_oeffnen_scheitert_und_gelingt_nach_der_pause_zaehlt_genau_einmal(welt):
    welt.funk.oeffnen_fehler = OSError("kein Funk")
    welt.dienst.takt()
    welt.weiter(FENSTER_NACH_S)
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 0
    welt.funk.oeffnen_fehler = None
    welt.weiter(OEFFNEN_PAUSE_S + 1)
    assert welt.funk.offen
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 1
    assert welt.zaehler.als_dict()["hotspot_grund"] == "einrichtung"
    welt.weiter(5)
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 1


def test_fehlschlag_passwort_falsch_laeuft_bis_zum_hotspot_grund_in_zaehler_und_diagnosedatei(welt):
    hotspot_oeffnen(welt)
    welt.funk.verbinden_ergebnis = wlan.VERSUCH_PASSWORT_FALSCH
    assert welt.anfrage(art="speichern", ssid=SSID, passwort=PASSWORT)["ok"]
    assert welt.anfrage(art="verbinden")["ok"]
    welt.weiter(1)
    assert welt.funk.offen and len(welt.funk.oeffnen_aufrufe) == 2
    assert welt.zaehler.als_dict()["hotspot_oeffnungen"] == 2
    assert welt.zaehler.als_dict()["hotspot_grund"] == "passwort_falsch"
    assert diag_inhalt(welt)["hotspot_grund"] == "passwort_falsch"


def test_anstoss_zaehlt_und_setzt_den_grund_haengt(welt):
    welt.gespeichert = True
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S)
    assert welt.funk.anstoesse == ["neustart"]
    assert welt.zaehler.als_dict()["wlan_anstoesse"] == 1
    assert welt.zaehler.als_dict()["wlan_grund"] == "haengt"


def test_die_diagnosedatei_entsteht_mit_den_feldern(welt):
    hotspot_oeffnen(welt)
    daten = diag_inhalt(welt)
    assert daten == {"wlan_versuche": 0, "wlan_fehlschlaege": 0, "wlan_anstoesse": 0, "hotspot_oeffnungen": 1,
                     "hotspot_grund": "einrichtung"}
    assert (welt.diag.stat().st_mode & 0o777) == 0o644


def test_ohne_diagnosedatei_wird_nichts_geschrieben(welt):
    dienst = Dienst(
        funk=welt.funk, uebergabe=welt.uebergabe, server=welt.server, adressen=welt._adressen,
        uebernommen=lambda: False, uebernommen_ausdruecklich=lambda: False, laufzeit_lebt=lambda: True,
        probestart=lambda: False, werk=lambda: welt.werk, profil_gespeichert=lambda: False, led_datei=welt.led,
        uhr=lambda: welt.t)
    dienst.takt()
    assert not welt.diag.exists()


def test_die_diagnosedatei_wird_nur_bei_aenderung_oder_nach_zwanzig_sekunden_geschrieben(welt, monkeypatch):
    aufrufe = []
    echt = diag.schreiben
    monkeypatch.setattr("smartheat_host.wlan_dienst.diag.schreiben", lambda p, d: aufrufe.append(d) or echt(p, d))
    welt.dienst.takt()
    assert len(aufrufe) == 1  # erster Takt
    welt.weiter(2)
    welt.weiter(2)
    assert len(aufrufe) == 1  # unveraendert, noch keine 20 s
    welt.weiter(LED_ERNEUERN_S)
    assert len(aufrufe) == 2  # Auffrischung
    welt.zaehler.versuch()
    welt.weiter(1)
    assert len(aufrufe) == 3 and aufrufe[-1]["wlan_versuche"] == 1


def test_ein_schreibfehler_der_diagnosedatei_wird_beim_naechsten_takt_wiederholt(welt, monkeypatch):
    ergebnisse = iter([False, True])
    aufrufe = []
    monkeypatch.setattr("smartheat_host.wlan_dienst.diag.schreiben", lambda p, d: aufrufe.append(d) or next(ergebnisse))
    welt.dienst.takt()
    welt.weiter(1)
    assert len(aufrufe) == 2  # der Fehlversuch gilt nicht als geschrieben
    welt.weiter(1)
    assert len(aufrufe) == 2


def test_diagnose_und_start_loggen_keine_geheimnisse(welt, caplog):
    caplog.set_level(logging.DEBUG)
    welt.gespeichert = True
    welt.dienst.starten()
    welt.dienst.takt()
    welt.weiter(wlan.ANSTOSS_NACH_START_S)
    welt.weiter(wlan.PROFIL_WARTEN_S)
    assert welt.funk.anstoesse and welt.funk.oeffnen_aufrufe
    assert "WLAN-Dienst gestartet" in caplog.text
    for wert in GEHEIM:
        assert wert not in caplog.text
