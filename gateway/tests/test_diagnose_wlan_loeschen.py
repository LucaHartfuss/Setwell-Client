"""Gespeichertes WLAN loeschen auf der Geraeteseite: nur aus dem offenen Hotspot, hinter Sitzung, Origin und CSRF, mit
Bestaetigungsschritt. Der Host prueft Hotspot und Absender selbst; die Seite ruft ihn nur, wenn sie beides ebenfalls sieht.
Ein Loeschen wirkt wie ein WLAN-Ausfall: an Regelung und Grenzen und an der Zeitsteuerung des Hotspots aendert die Seite
nichts."""
import html
import http.client
import ipaddress
import time
import urllib.parse
from pathlib import Path

import pytest

from smartheat_gateway import diagnose, lokale_texte
from smartheat_gateway.anmeldung import Zugang
from smartheat_gateway.diagnose import start_server
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis, HostZustand

ZUGANG = Zugang(Path("/gibt/es/nicht/werk.json"))
TOKEN = ZUGANG.sitzungen.neu()
COOKIE = f"shg_sitzung={TOKEN}"
CSRF = ZUGANG.sitzungen.csrf(TOKEN)
HOST = "127.0.0.1"
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}
OFFEN = HostZustand(("Heimnetz-Mueller",), "hotspot", None, False, True)


def _text(sprache: str, schluessel: str) -> str:
    return html.escape(lokale_texte.alle(sprache)[schluessel])


class FakeWlan:
    def __init__(self, zustand=None, loeschen=None) -> None:
        self.aufrufe: list[tuple] = []
        self._zustand = zustand if zustand is not None else Ergebnis(True, None, OFFEN)
        self._loeschen = loeschen if loeschen is not None else Ergebnis(True, None, OFFEN)

    def scan(self):
        self.aufrufe.append(("scan",))
        return self._zustand

    def zustand(self):
        self.aufrufe.append(("zustand",))
        if isinstance(self._zustand, Exception):
            raise self._zustand
        return self._zustand

    def speichern(self, ssid, passwort):
        self.aufrufe.append(("speichern", ssid, passwort))
        return self._zustand

    def verbinden(self):
        self.aufrufe.append(("verbinden",))
        return self._zustand

    def loeschen(self, absender):
        self.aufrufe.append(("loeschen", absender))
        return self._loeschen


def _loeschaufrufe(wlan: FakeWlan) -> list[tuple]:
    return [a for a in wlan.aufrufe if a[0] == "loeschen"]


@pytest.fixture
def starten(monkeypatch):
    """Der Client (127.0.0.1) gilt als Besucher des Hotspots im DHCP-Bereich; `bereich=False` lassen die echten Grenzen."""
    gestartet = []

    def _start(wlan, *, hotspot=True, bereich=True):
        monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: hotspot)
        if bereich:
            monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.1"))
            monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.1"))
        server = start_server(0, lambda: BASIS, zugang=ZUGANG, wlan=wlan, jetzt=time.monotonic)
        gestartet.append(server)
        return server.server_address[1]

    yield _start
    for server in gestartet:
        server.shutdown()
        server.server_close()


def _anfrage(port, methode, pfad, *, felder=None, cookie=COOKIE, origin=f"http://{HOST}", sprache="en"):
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        kopf = {"Host": HOST, "Accept-Language": sprache, **({"Cookie": cookie} if cookie else {}),
                **({"Origin": origin} if origin else {})}
        body = None
        if felder is not None:
            body = urllib.parse.urlencode(felder).encode()
            kopf["Content-Type"] = "application/x-www-form-urlencoded"
        verbindung.request(methode, pfad, body=body, headers=kopf)
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode()
    finally:
        verbindung.close()


def _loeschen(port, *, bestaetigt="ja", csrf=CSRF, **kwargs):
    felder = {}
    if csrf is not None:
        felder["csrf"] = csrf
    if bestaetigt is not None:
        felder["bestaetigt"] = bestaetigt
    return _anfrage(port, "POST", "/wlan/loeschen", felder=felder, **kwargs)


# --- die Texte sagen, was nach dem Loeschen geschieht (offline bis zum Neustart, wenn der Hotspot geschlossen hat) ---

@pytest.mark.parametrize("sprache,offline,strom", [("de", "nicht mit dem Server verbunden", "vom Strom"),
                                                    ("en", "not connected to the server", "from power")])
def test_die_texte_nennen_offline_und_neustart_statt_zu_versprechen(sprache, offline, strom):
    for schluessel in ("wlan.loeschen.hinweis", "wlan.loeschen.frage", "wlan.loeschen.regelung"):
        text = _text(sprache, schluessel)
        assert offline in text, schluessel
        assert strom in text, schluessel


# --- der Weg zum Host ---

@pytest.mark.parametrize("sprache", ["de", "en"])
def test_mit_bestaetigung_geht_der_absender_an_den_host_und_die_seite_meldet_das_ergebnis(starten, sprache):
    wlan = FakeWlan()
    port = starten(wlan)
    status, seite = _loeschen(port, sprache=sprache)
    assert status == 200
    assert _loeschaufrufe(wlan) == [("loeschen", HOST)]
    assert _text(sprache, "wlan.loeschen.ergebnis") in seite
    assert _text(sprache, "wlan.loeschen.regelung") in seite  # die Heizung regelt weiter, es ist ein WLAN-Ausfall
    assert "Heimnetz-Mueller" not in seite


def test_ohne_bestaetigung_kommt_nur_die_rueckfrage_und_der_host_wird_nicht_gerufen(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    status, seite = _loeschen(port, bestaetigt=None)
    assert status == 200
    assert _loeschaufrufe(wlan) == []
    assert _text("en", "wlan.loeschen.frage") in seite
    assert 'name="bestaetigt" value="ja"' in seite and f'value="{CSRF}"' in seite
    assert 'action="/wlan/loeschen"' in seite


@pytest.mark.parametrize("wert", ["", "nein", "JA", "1", "true"])
def test_nur_ja_bestaetigt(starten, wert):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _loeschen(port, bestaetigt=wert)[0] == 200
    assert _loeschaufrufe(wlan) == []


def test_ein_vom_host_abgelehntes_loeschen_zeigt_den_grund(starten):
    wlan = FakeWlan(loeschen=Ergebnis(False, "absender_fremd", OFFEN))
    port = starten(wlan)
    status, seite = _loeschen(port)
    assert status == 200
    assert _text("en", "wlan.grund.absender_fremd") in seite
    assert _text("en", "wlan.loeschen.ergebnis") not in seite


def test_ein_unerreichbarer_host_beim_loeschen_zeigt_den_grund(starten):
    wlan = FakeWlan(loeschen=Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND))
    port = starten(wlan)
    status, seite = _loeschen(port)
    assert status == 200 and _text("en", "wlan.grund.host_nicht_erreichbar") in seite
    assert _text("en", "wlan.loeschen.ergebnis") not in seite


def test_die_wlan_seite_bietet_den_loeschknopf_mit_token(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    status, seite = _anfrage(port, "GET", "/wlan")
    assert status == 200
    assert 'action="/wlan/loeschen"' in seite and _text("en", "wlan.loeschen.knopf") in seite
    assert f'value="{CSRF}"' in seite
    assert 'name="bestaetigt"' not in seite  # erst die Rueckfrage bestaetigt
    assert _loeschaufrufe(wlan) == []


# --- Origin, CSRF, Sitzung ---

@pytest.mark.parametrize("csrf", [None, "", "falsch"])
def test_ohne_oder_mit_falschem_token_wird_nicht_geloescht(starten, csrf):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _loeschen(port, csrf=csrf)[0] == 403
    assert _loeschaufrufe(wlan) == []


@pytest.mark.parametrize("origin", [None, "http://boese.example", "null"])
def test_ohne_oder_mit_fremdem_origin_wird_nicht_geloescht(starten, origin):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _loeschen(port, origin=origin)[0] == 403
    assert _loeschaufrufe(wlan) == []


def test_ohne_sitzung_wird_nicht_geloescht(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _loeschen(port, cookie=None)[0] == 401
    assert _loeschaufrufe(wlan) == []


def test_ein_get_loescht_nicht(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _anfrage(port, "GET", "/wlan/loeschen")[0] == 404
    assert _loeschaufrufe(wlan) == []


def test_aus_dem_hausnetz_gibt_es_den_weg_nicht(starten):
    wlan = FakeWlan()
    port = starten(wlan, hotspot=False)
    assert _loeschen(port)[0] == 404
    assert wlan.aufrufe == []


def test_ohne_anschluss_des_wlan_clients_gibt_es_den_weg_nicht(starten):
    port = starten(None)
    assert _loeschen(port)[0] == 404


# --- die Seite prueft Hotspot und Absender ebenfalls, der Host bleibt ungerufen ---

def test_ausserhalb_des_dhcp_bereichs_wird_nicht_geloescht(starten):
    wlan = FakeWlan()
    port = starten(wlan, bereich=False)  # 127.0.0.1 liegt nicht im Bereich des Hotspots
    status, seite = _loeschen(port)
    assert status == 403 and _text("en", "wlan.abweisung.kein_hotspot") in seite
    assert _loeschaufrufe(wlan) == []

@pytest.mark.parametrize("zustand", [
    Ergebnis(True, None, HostZustand((), "hotspot", None, False, False)),  # Soll Hotspot, aber nicht wirklich offen
    Ergebnis(True, None, HostZustand((), "client", None, False, True)),  # anderer Funk
    Ergebnis(True, None, HostZustand((), None, None, False, True)),
    Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND),
])
def test_ohne_offenen_hotspot_laut_host_wird_nicht_geloescht(starten, zustand):
    wlan = FakeWlan(zustand=zustand)
    port = starten(wlan)
    status, seite = _loeschen(port)
    assert status == 403 and _text("en", "wlan.abweisung.kein_hotspot") in seite
    assert _loeschaufrufe(wlan) == []


def test_ein_host_der_beim_zustand_ausfaellt_verhindert_das_loeschen_ohne_fehlerseite(starten):
    wlan = FakeWlan(zustand=OSError("Host weg"))
    port = starten(wlan)
    status, _seite = _loeschen(port)
    assert status == 403
    assert _loeschaufrufe(wlan) == []


def test_die_rueckfrage_ruft_den_host_nur_zum_lesen(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    _loeschen(port, bestaetigt=None)
    assert all(a[0] in ("zustand", "scan") for a in wlan.aufrufe)
