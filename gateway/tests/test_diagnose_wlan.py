"""WLAN-Wahl auf der Geraeteseite: nur ueber den Hotspot des Geraets, hinter der Anmeldung, mit CSRF und Origin. Das
Passwort verlaesst die Seite nur zum Host; es steht nie in der Antwort, nie im Log, nie im Formular."""
import html
import http.client
import ipaddress
import logging
import socket
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from smartheat_gateway import diagnose, lokale_texte, wlan_uebergabe
from smartheat_gateway.anmeldung import Zugang
from smartheat_gateway.diagnose import im_hotspot_netz, start_server
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis, HostZustand

ZUGANG = Zugang(Path("/gibt/es/nicht/werk.json"))
TOKEN = ZUGANG.sitzungen.neu()
COOKIE = f"shg_sitzung={TOKEN}"
CSRF = ZUGANG.sitzungen.csrf(TOKEN)
HOST = "127.0.0.1"
GEHEIM = "Geheim-Passwort-4711"
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}
GRUENDE_DES_HOSTS = ("anfrage_ungueltig", "zu_gross", "art_unbekannt", "kein_fenster", "ssid_ungueltig",
                     "passwort_ungueltig", "zu_viele_anfragen", "kein_kandidat", "grund_ungueltig", "funk_fehler",
                     "absender_fremd")


def _text(sprache: str, schluessel: str) -> str:
    """Der feste Text so, wie die Seite ihn ausgibt (maskiert)."""
    return html.escape(lokale_texte.alle(sprache)[schluessel])


def _zustand(netze=("Haus", "Gast"), funk="hotspot", fehler=None) -> HostZustand:
    return HostZustand(tuple(netze), funk, fehler, False)


class FakeWlan:
    """Die Gegenstelle zum Host: zeichnet die Aufrufe auf und liefert vorgegebene Ergebnisse."""

    def __init__(self, scan=None, speichern=None, verbinden=None) -> None:
        self.aufrufe: list[tuple] = []
        self._scan = scan or Ergebnis(True, None, _zustand())
        self._speichern = speichern or Ergebnis(True, None, _zustand())
        self._verbinden = verbinden or Ergebnis(True, None, _zustand())

    def scan(self):
        self.aufrufe.append(("scan",))
        return self._scan

    def speichern(self, ssid, passwort):
        self.aufrufe.append(("speichern", ssid, passwort))
        return self._speichern

    def verbinden(self):
        self.aufrufe.append(("verbinden",))
        return self._verbinden

    def zustand(self):
        self.aufrufe.append(("zustand",))
        return self._scan


@pytest.fixture
def starten(monkeypatch):
    gestartet = []

    def _start(wlan, *, hotspot=True, jetzt=time.monotonic):
        monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: hotspot)
        server = start_server(0, lambda: BASIS, zugang=ZUGANG, wlan=wlan, jetzt=jetzt)
        gestartet.append(server)
        return server.server_address[1]

    yield _start
    for server in gestartet:
        server.shutdown()
        server.server_close()


def _anfrage(port, methode, pfad, *, felder=None, cookie=COOKIE, origin=f"http://{HOST}", kopf=None, sprache="en"):
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        kopfzeilen = {"Host": HOST, "Accept-Language": sprache, **({"Cookie": cookie} if cookie else {}),
                      **({"Origin": origin} if origin else {})}
        body = None
        if felder is not None:
            body = urllib.parse.urlencode(felder).encode()
            kopfzeilen["Content-Type"] = "application/x-www-form-urlencoded"
        verbindung.request(methode, pfad, body=body, headers={**kopfzeilen, **(kopf or {})})
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode(), antwort.headers
    finally:
        verbindung.close()


def _veraendernd(aufrufe) -> list[tuple]:
    """Die Aufrufe an den Host ohne das reine Lesen des Zustands (das auch eine Abweisung fuer die Netzliste braucht)."""
    return [aufruf for aufruf in aufrufe if aufruf[0] != "zustand"]


def _post(port, *, ssid="Haus", passwort=GEHEIM, csrf=CSRF, **kwargs):
    felder = {"ssid": ssid, "passwort": passwort}
    if csrf is not None:
        felder["csrf"] = csrf
    return _anfrage(port, "POST", "/wlan", felder=felder, **kwargs)


# --- das Hotspot-Netz ---

@pytest.mark.parametrize(("adresse", "erwartet"), [
    ("10.213.47.2", True), ("10.213.47.254", True), ("::ffff:10.213.47.9", True),
    ("192.168.2.5", False), ("10.213.48.2", False), ("127.0.0.1", False), ("kein-ip", False), ("", False),
])
def test_nur_das_netz_des_hotspots_zaehlt(adresse, erwartet):
    assert im_hotspot_netz(adresse) is erwartet


def test_das_hotspot_netz_ist_das_24er_netz_der_adresse_der_seite():
    assert ipaddress.ip_interface(diagnose.HOTSPOT_ADRESSE).network == diagnose.HOTSPOT_NETZ
    assert diagnose.HOTSPOT_NETZ.prefixlen == 24


# --- GET /wlan ---

def test_aus_dem_hausnetz_gibt_es_die_seite_nicht_und_keinen_link(starten):
    wlan = FakeWlan()
    port = starten(wlan, hotspot=False)
    assert _anfrage(port, "GET", "/wlan")[0] == 404
    assert "/wlan" not in _anfrage(port, "GET", "/")[1]
    assert wlan.aufrufe == []


def test_ohne_anschluss_des_wlan_clients_gibt_es_die_seite_nicht(starten):
    port = starten(None)
    assert _anfrage(port, "GET", "/wlan")[0] == 404
    assert "/wlan" not in _anfrage(port, "GET", "/")[1]
    assert _post(port)[0] == 404


def test_ohne_sitzung_leitet_die_seite_auf_die_anmeldung(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    status, _, kopf = _anfrage(port, "GET", "/wlan", cookie=None)
    assert (status, kopf["Location"]) == (303, "/anmelden") and wlan.aufrufe == []


def test_im_hotspot_fuehrt_die_startseite_auf_die_wlan_seite(starten):
    port = starten(FakeWlan())
    assert 'href="/wlan"' in _anfrage(port, "GET", "/")[1]


@pytest.mark.parametrize("sprache", ["de", "en"])
def test_die_uebersicht_zeigt_den_grund_des_letzten_wlan_versuchs_ueber_dem_link(starten, sprache):
    # Das Captive-Fenster des Handys oeffnet die Uebersicht, nicht /wlan: der Grund muss dort stehen.
    port = starten(FakeWlan(scan=Ergebnis(True, None, _zustand(fehler="passwort_falsch"))))
    text = _anfrage(port, "GET", "/", sprache=sprache)[1]
    zeile = (f"<p>{_text(sprache, 'wlan.label.letzter_versuch')}: "
             f"{_text(sprache, 'wlan.verbindungsfehler.passwort_falsch')}</p>")
    assert zeile in text
    assert text.index(zeile) < text.index('href="/wlan"')


def test_die_uebersicht_maskiert_und_kennt_nur_feste_gruende(starten):
    port = starten(FakeWlan(scan=Ergebnis(True, None, _zustand(fehler="<b>x</b>"))))
    text = _anfrage(port, "GET", "/")[1]
    assert "<b>x</b>" not in text
    assert _text("en", "wlan.verbindungsfehler.unbekannt") in text


@pytest.mark.parametrize("scan", [
    Ergebnis(True, None, _zustand(fehler=None)),
    Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND),
])
def test_die_uebersicht_zeigt_ohne_grund_oder_bei_ausfall_keine_zeile_und_bleibt_erreichbar(starten, scan):
    port = starten(FakeWlan(scan=scan))
    status, text, _ = _anfrage(port, "GET", "/")
    assert status == 200 and 'href="/wlan"' in text
    assert lokale_texte.alle("en")["wlan.label.letzter_versuch"] not in text


def test_die_uebersicht_ueberlebt_eine_ausnahme_des_hosts(starten):
    class Kaputt(FakeWlan):
        def zustand(self):
            raise OSError("weg")

    status, text, _ = _anfrage(starten(Kaputt()), "GET", "/")
    assert status == 200 and 'href="/wlan"' in text
    assert lokale_texte.alle("en")["wlan.label.letzter_versuch"] not in text


def test_die_uebersicht_fragt_den_host_hoechstens_einmal(starten, monkeypatch):
    monkeypatch.setattr(diagnose, "im_hotspot_dhcp_bereich", lambda adresse: True)
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand(fehler="netz_fehlt")))
    port = starten(wlan)
    text = _anfrage(port, "GET", "/")[1]
    assert _text("en", "wlan.verbindungsfehler.netz_fehlt") in text
    assert wlan.aufrufe.count(("zustand",)) == 1


def test_die_uebersicht_im_hotspot_ohne_sitzung_teilt_eine_hostabfrage_fuer_zugang_und_grund(starten, monkeypatch):
    # Ohne Cookie fragt der Zugang (Hotspot offen?) und die Zeile "Letzter WLAN-Versuch" denselben Host: nur einmal.
    monkeypatch.setattr(diagnose, "im_hotspot_dhcp_bereich", lambda adresse: True)
    wlan = FakeWlan(scan=Ergebnis(True, None, HostZustand(("Haus",), "hotspot", "passwort_falsch", False, True)))
    port = starten(wlan)
    status, text, _ = _anfrage(port, "GET", "/", cookie=None)
    assert status == 200
    assert lokale_texte.alle("en")["wlan.label.letzter_versuch"] in text
    assert _text("en", "wlan.verbindungsfehler.passwort_falsch") in text
    assert wlan.aufrufe.count(("zustand",)) == 1


def test_ohne_wlan_link_keine_zeile_und_keine_abfrage(starten):
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand(fehler="passwort_falsch")))
    port = starten(wlan, hotspot=False)
    assert lokale_texte.alle("en")["wlan.label.letzter_versuch"] not in _anfrage(port, "GET", "/")[1]
    assert wlan.aufrufe == []


def test_die_seite_zeigt_netze_formular_und_zustand_ohne_selbstaktualisierung(starten):
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand(("Haus", "Gast"), "hotspot", "passwort_falsch")))
    port = starten(wlan)
    status, text, kopf = _anfrage(port, "GET", "/wlan")
    assert status == 200 and wlan.aufrufe == [("scan",)]
    assert "http-equiv" not in text and kopf["Cache-Control"] == "no-store"
    assert 'method="post" action="/wlan"' in text and f'name="csrf" value="{CSRF}"' in text
    assert '<option value="Haus">' in text and '<option value="Gast">' in text
    assert 'type="password"' in text and 'name="passwort"' in text and 'name="ssid"' in text
    t = lokale_texte.alle("en")
    assert t["wlan.funk.hotspot"] in text and t["wlan.verbindungsfehler.passwort_falsch"] in text


# --- Scan-Drossel und Hinweis zu http ---

def test_zwei_seitenaufrufe_nacheinander_loesen_einen_scan_aus_und_nach_ablauf_einen_neuen(starten):
    uhr = [100.0]
    wlan = FakeWlan()
    port = starten(wlan, jetzt=lambda: uhr[0])
    erste = _anfrage(port, "GET", "/wlan")
    uhr[0] += diagnose.SCAN_CACHE_SEKUNDEN - 0.5
    zweite = _anfrage(port, "GET", "/wlan")
    assert erste[0] == zweite[0] == 200 and wlan.aufrufe == [("scan",)]
    assert '<option value="Haus">' in zweite[1]  # auch die zweite Antwort traegt die Netzliste
    uhr[0] += 1.0
    _anfrage(port, "GET", "/wlan")
    assert wlan.aufrufe == [("scan",), ("scan",)]


def test_gleichzeitige_seitenaufrufe_teilen_sich_einen_scan(starten):
    freigabe, begonnen = threading.Event(), threading.Event()

    class LangsamerScan(FakeWlan):
        def scan(self):
            self.aufrufe.append(("scan",))
            begonnen.set()
            assert freigabe.wait(5)
            return self._scan

    wlan = LangsamerScan()
    port = starten(wlan)
    status: list[int] = []
    arbeiter = [threading.Thread(target=lambda: status.append(_anfrage(port, "GET", "/wlan")[0])) for _ in range(3)]
    arbeiter[0].start()
    assert begonnen.wait(5)
    for thread in arbeiter[1:]:
        thread.start()
    time.sleep(0.2)  # die beiden anderen warten jetzt auf den laufenden Scan
    freigabe.set()
    for thread in arbeiter:
        thread.join(10)
    assert status == [200, 200, 200] and wlan.aufrufe == [("scan",)]


def test_ein_post_nutzt_den_zwischengespeicherten_scan_nie_und_verwirft_ihn(starten):
    """Das Absenden geht immer an den Host; seine Antwort (hier der Grund einer Ablehnung) ist die Seite, nie der
    Scan von vorhin. Nach einem Versuch gilt die Netzliste als veraltet: der naechste Aufruf scannt neu."""
    wlan = FakeWlan(speichern=Ergebnis(False, "passwort_ungueltig", _zustand(("Anderes",))))
    port = starten(wlan)
    assert _anfrage(port, "GET", "/wlan")[0] == 200
    status, text, _ = _post(port)
    assert status == 200 and wlan.aufrufe == [("scan",), ("speichern", "Haus", GEHEIM)]
    assert lokale_texte.alle("en")["wlan.grund.passwort_ungueltig"] in text
    assert '<option value="Anderes">' in text and '<option value="Haus">' not in text
    _anfrage(port, "GET", "/wlan")
    assert wlan.aufrufe[-1] == ("scan",) and wlan.aufrufe.count(("scan",)) == 2


def test_ein_abgewiesener_post_loest_keinen_scan_aus_und_laesst_den_zwischenspeicher_stehen(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    _anfrage(port, "GET", "/wlan")
    assert _post(port, csrf="falsch")[0] == 403
    _anfrage(port, "GET", "/wlan")
    assert wlan.aufrufe.count(("scan",)) == 1


@pytest.mark.parametrize("sprache", ["de", "en"])
def test_die_seite_nennt_den_grund_der_http_warnung_des_browsers(starten, sprache):
    port = starten(FakeWlan())
    text = _anfrage(port, "GET", "/wlan", sprache=sprache)[1]
    assert _text(sprache, "wlan.http_hinweis") in text
    assert "http" in lokale_texte.alle(sprache)["wlan.http_hinweis"]


def test_der_grund_funk_fehler_hat_einen_eigenen_text_in_beiden_sprachen(starten):
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand(("Haus",), "hotspot", "funk_fehler")))
    text = _anfrage(starten(wlan), "GET", "/wlan")[1]
    en, de = lokale_texte.alle("en"), lokale_texte.alle("de")
    assert en["wlan.verbindungsfehler.funk_fehler"] in text
    assert de["wlan.verbindungsfehler.funk_fehler"] not in text
    assert en["wlan.verbindungsfehler.funk_fehler"] != en["wlan.verbindungsfehler.unbekannt"]
    assert de["wlan.verbindungsfehler.funk_fehler"] != de["wlan.verbindungsfehler.unbekannt"]


def test_das_passwortfeld_ist_nie_vorbelegt(starten):
    port = starten(FakeWlan())
    text = _anfrage(port, "GET", "/wlan")[1]
    feld = text[text.index('name="passwort"') - 40:text.index('name="passwort"') + 120]
    assert "value=" not in feld


def test_ssids_werden_maskiert_und_unbrauchbare_nicht_gezeigt(starten):
    boese = '<script>alert("x")</script>\'&'
    zu_lang = "ä" * 17  # 34 Byte
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand((boese, "", zu_lang, "Gut", "\ud800"))))
    port = starten(wlan)
    text = _anfrage(port, "GET", "/wlan")[1]
    assert "<script>" not in text and "&lt;script&gt;" in text and "&quot;x&quot;" in text
    assert zu_lang not in text and '<option value="">' not in text and "\ud800" not in text
    assert '<option value="Gut">' in text


def test_ein_unerreichbarer_host_zeigt_den_grund_und_eine_leere_liste(starten):
    wlan = FakeWlan(scan=Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND))
    port = starten(wlan)
    status, text, _ = _anfrage(port, "GET", "/wlan")
    assert status == 200 and _text("en", "wlan.grund.host_nicht_erreichbar") in text
    assert "<option" not in text


def test_die_seite_gibt_es_auch_auf_deutsch(starten):
    port = starten(FakeWlan())
    assert lokale_texte.alle("de")["wlan.titel"] in _anfrage(port, "GET", "/wlan", sprache="de")[1]


def test_ein_langsamer_scan_wird_abgewartet_statt_nach_der_verbindungsfrist_gekappt(starten, monkeypatch):
    """Der Scan unter hostapd dauert bis 20 s, die Verbindungsfrist der Seite (Schutz gegen tropfende Clients) bleibt
    kurz: nach dem Lesen der Anfrage gilt die Arbeitsfrist, der Client ist dann nicht mehr beteiligt."""
    monkeypatch.setattr(diagnose, "VERBINDUNG_FRIST_SECONDS", 0.4)
    monkeypatch.setattr(diagnose, "WLAN_ARBEIT_FRIST_SECONDS", 3.0)

    class Langsam(FakeWlan):
        def scan(self):
            time.sleep(1.0)
            return super().scan()

    port = starten(Langsam())
    status, text, _ = _anfrage(port, "GET", "/wlan")
    assert status == 200 and "Haus" in text


def test_die_arbeitsfrist_der_seite_deckt_den_scan_des_clients():
    assert diagnose.WLAN_ARBEIT_FRIST_SECONDS > wlan_uebergabe.FRIST_SCAN_S
    assert diagnose.VERBINDUNG_FRIST_SECONDS == 10.0  # die Schutzfrist gegen tropfende Clients bleibt unveraendert


def test_ein_tropfender_client_wird_weiter_nach_der_verbindungsfrist_gekappt(starten, monkeypatch):
    monkeypatch.setattr(diagnose, "VERBINDUNG_FRIST_SECONDS", 0.4)
    monkeypatch.setattr(diagnose, "WLAN_ARBEIT_FRIST_SECONDS", 3.0)
    port = starten(FakeWlan())
    with socket.create_connection((HOST, port), timeout=3) as verbindung:
        verbindung.sendall(b"GET /wlan HTTP/1.1\r\nHost: 127.0.0.1\r\n")  # Kopf nie beendet
        start = time.monotonic()
        assert verbindung.recv(100) == b""
        assert time.monotonic() - start < 2.0


# --- POST /wlan ---

def test_speichern_dann_verbinden_und_die_antwort_nennt_den_hotspot_hinweis(starten, caplog):
    caplog.set_level(logging.DEBUG)
    wlan = FakeWlan()
    port = starten(wlan)
    status, text, kopf = _post(port, ssid="Mein Haus")
    assert status == 200 and wlan.aufrufe == [("speichern", "Mein Haus", GEHEIM), ("verbinden",)]
    assert lokale_texte.alle("en")["wlan.ergebnis.ok"] in text and kopf["Cache-Control"] == "no-store"
    assert GEHEIM not in text and GEHEIM not in caplog.text and urllib.parse.quote(GEHEIM) not in text


def test_ein_abgelehntes_speichern_zeigt_den_grund_und_verbindet_nicht(starten, caplog):
    caplog.set_level(logging.DEBUG)
    wlan = FakeWlan(speichern=Ergebnis(False, "passwort_ungueltig", _zustand()))
    port = starten(wlan)
    status, text, _ = _post(port)
    assert status == 200 and wlan.aufrufe == [("speichern", "Haus", GEHEIM)]
    assert lokale_texte.alle("en")["wlan.grund.passwort_ungueltig"] in text
    assert GEHEIM not in text and GEHEIM not in caplog.text


def test_ein_abgelehntes_verbinden_zeigt_den_grund(starten):
    wlan = FakeWlan(verbinden=Ergebnis(False, "kein_fenster", _zustand()))
    port = starten(wlan)
    assert lokale_texte.alle("en")["wlan.grund.kein_fenster"] in _post(port)[1]


@pytest.mark.parametrize("grund", [*GRUENDE_DES_HOSTS, "host_nicht_erreichbar"])
@pytest.mark.parametrize("sprache", lokale_texte.SPRACHEN)
def test_jeder_grund_des_hosts_hat_einen_text(starten, grund, sprache):
    wlan = FakeWlan(speichern=Ergebnis(False, grund, LEERER_ZUSTAND))
    port = starten(wlan)
    text = _post(port, sprache=sprache)[1]
    assert _text(sprache, f"wlan.grund.{grund}") in text


def test_ein_unbekannter_grund_wird_nie_roh_ausgegeben(starten):
    wlan = FakeWlan(speichern=Ergebnis(False, "<b>boese</b>", LEERER_ZUSTAND))
    port = starten(wlan)
    text = _post(port)[1]
    assert "boese" not in text and _text("en", "wlan.grund.unbekannt") in text


def test_das_ergebnis_zeigt_den_hinweis_dass_der_hotspot_kurz_zugeht(starten):
    port = starten(FakeWlan())
    assert _text("en", "wlan.ergebnis.hotspot") in _post(port)[1]


def test_nach_angenommenem_verbinden_steht_der_wechsel_ins_heim_wlan_und_der_rueckweg_im_text(starten):
    port = starten(FakeWlan())
    text = html.unescape(_anfrage(port, "POST", "/wlan", felder={"ssid": "Haus", "passwort": GEHEIM, "csrf": CSRF},
                                  sprache="de")[1])
    assert "schließt" in text and "gewohntes Netz" in text and "öffnet sich" in text and "Grund" in text


def test_der_text_zu_host_nicht_erreichbar_deckt_auch_einen_laufenden_versuch_ab():
    assert "versuch" in lokale_texte.alle("de")["wlan.grund.host_nicht_erreichbar"].lower()
    assert "attempt" in lokale_texte.alle("en")["wlan.grund.host_nicht_erreichbar"]


@pytest.mark.parametrize("csrf", [None, "", "falsch", "ü"])
def test_ohne_oder_mit_falschem_token_403(starten, csrf):
    wlan = FakeWlan()
    port = starten(wlan)
    status, text, _ = _post(port, csrf=csrf)
    assert status == 403 and "<form" in text and _veraendernd(wlan.aufrufe) == []


def test_das_token_einer_anderen_sitzung_gilt_nicht(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    fremd = ZUGANG.sitzungen.csrf(ZUGANG.sitzungen.neu())
    assert _post(port, csrf=fremd)[0] == 403 and _veraendernd(wlan.aufrufe) == []


@pytest.mark.parametrize("origin", [None, "http://evil.example", "null", "http://10.0.0.9"])
def test_ohne_oder_mit_fremdem_origin_403(starten, origin):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _post(port, origin=origin)[0] == 403 and _veraendernd(wlan.aufrufe) == []


def test_fremde_seite_im_browser_403(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _post(port, kopf={"Sec-Fetch-Site": "cross-site"})[0] == 403 and _veraendernd(wlan.aufrufe) == []


def test_ohne_sitzung_401(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _post(port, cookie=None)[0] == 401 and _veraendernd(wlan.aufrufe) == []


def test_aus_dem_hausnetz_404_und_kein_aufruf(starten, caplog):
    wlan = FakeWlan()
    port = starten(wlan, hotspot=False)
    for kwargs in ({}, {"csrf": "falsch"}, {"origin": None}):
        assert _post(port, **kwargs)[:2] == (404, "")  # leer, keine Formularseite
    assert _post(port, cookie=None)[:2] == (401, "")  # wie bisher: ohne Sitzung zuerst 401, leer
    assert wlan.aufrufe == [] and "abgewiesen" not in caplog.text


def test_falscher_typ_zu_viel_und_doppelte_felder_werden_abgewiesen(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _anfrage(port, "POST", "/wlan", kopf={"Content-Type": "application/json", "Content-Length": "2"})[0] == 415
    assert _post(port, passwort="x" * 600)[0] == 413
    doppelt = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        koerper = f"csrf={CSRF}&ssid=a&ssid=b&passwort=12345678".encode()
        doppelt.request("POST", "/wlan", body=koerper, headers={
            "Host": HOST, "Cookie": COOKIE, "Origin": f"http://{HOST}",
            "Content-Type": "application/x-www-form-urlencoded"})
        assert doppelt.getresponse().status == 400
    finally:
        doppelt.close()
    assert _veraendernd(wlan.aufrufe) == []


def test_die_groesste_zulaessige_eingabe_passt_in_die_grenze(starten):
    """32 Byte SSID und 63 Zeichen Passwort, jedes Zeichen prozentkodiert (der unguenstigste Fall)."""
    wlan = FakeWlan()
    port = starten(wlan)
    ssid, passwort = "ä" * 16, "&" * 63
    assert _post(port, ssid=ssid, passwort=passwort)[0] == 200
    assert wlan.aufrufe[0] == ("speichern", ssid, passwort)


def test_ein_fehlendes_feld_ist_ein_fehler_ohne_aufruf(starten):
    wlan = FakeWlan()
    port = starten(wlan)
    assert _anfrage(port, "POST", "/wlan", felder={"csrf": CSRF, "ssid": "Haus"})[0] == 400
    assert _veraendernd(wlan.aufrufe) == []


def test_jede_antwort_traegt_form_action_und_frame_ancestors(starten):
    port = starten(FakeWlan())
    for status, _, kopf in (_anfrage(port, "GET", "/wlan"), _post(port), _post(port, csrf="x")):
        assert "form-action 'self'" in kopf["Content-Security-Policy"], status


def test_die_antwort_laeuft_ohne_selbstaktualisierung_und_ohne_formularwert_des_passworts(starten):
    port = starten(FakeWlan(speichern=Ergebnis(False, "ssid_ungueltig", _zustand())))
    text = _post(port)[1]
    assert GEHEIM not in text and "http-equiv" not in text


# --- Abweisungen als Formularseite mit Grund ---

EIGENE_SSID = "Eingabe-Netz-77"


def _formular_fehler(port, art, sprache="en"):
    """Eine abgewiesene WLAN-Eingabe je Art: (Status, Text, Kopf, Grundschluessel)."""
    felder = {"ssid": EIGENE_SSID, "passwort": GEHEIM, "csrf": CSRF}
    kopf = {"Host": HOST, "Accept-Language": sprache}
    if art == "sitzung":
        return (*_post(port, ssid=EIGENE_SSID, cookie=None, sprache=sprache), "sitzung")
    if art in ("origin", "origin_fremd", "csrf", "csrf_fehlt", "cross_site"):
        kwargs = {"origin": {"origin": None, "origin_fremd": "http://evil.example"}.get(art, f"http://{HOST}")}
        if art == "csrf":
            kwargs["csrf"] = "falsch"
        if art == "csrf_fehlt":
            kwargs["csrf"] = None
        if art == "cross_site":
            kwargs["kopf"] = {"Sec-Fetch-Site": "cross-site"}
        return (*_post(port, ssid=EIGENE_SSID, sprache=sprache, **kwargs), "herkunft")
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        kopf = {**kopf, "Cookie": COOKIE, "Origin": f"http://{HOST}", "Content-Type": "application/x-www-form-urlencoded"}
        if art == "typ":
            kopf["Content-Type"] = "application/json"
            koerper = b"{}"
        elif art == "laenge":
            kopf["Content-Length"] = "abc"
            koerper = None
        elif art == "gross":
            koerper = urllib.parse.urlencode({**felder, "passwort": "x" * 600}).encode()
        elif art == "doppelt":
            koerper = f"csrf={CSRF}&ssid=a&ssid={EIGENE_SSID}&passwort={GEHEIM}".encode()
        elif art == "format":
            koerper = b"kein-formular"
        else:  # fehlendes Feld
            koerper = urllib.parse.urlencode({"ssid": EIGENE_SSID, "csrf": CSRF}).encode()
        verbindung.request("POST", "/wlan", body=koerper, headers=kopf)
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode(), antwort.headers, "formular"
    finally:
        verbindung.close()


ABWEISUNGEN = [("sitzung", 401), ("origin", 403), ("origin_fremd", 403), ("csrf", 403), ("csrf_fehlt", 403),
               ("cross_site", 403), ("typ", 415), ("laenge", 411), ("gross", 413), ("doppelt", 400), ("format", 400),
               ("feld_fehlt", 400)]


@pytest.mark.parametrize(("art", "status"), ABWEISUNGEN)
@pytest.mark.parametrize("sprache", lokale_texte.SPRACHEN)
def test_jede_abweisung_ist_eine_formularseite_mit_grund_und_journalzeile(starten, caplog, art, status, sprache):
    caplog.set_level(logging.DEBUG)
    wlan = FakeWlan()
    port = starten(wlan)
    code, text, kopf, grund = _formular_fehler(port, art, sprache)  # "sitzung": ohne Beitritt, Seite ohne Formular
    assert code == status and kopf["Content-Type"].startswith("text/html")
    assert _text(sprache, f"wlan.abweisung.{grund}") in text
    assert EIGENE_SSID not in text and GEHEIM not in text and urllib.parse.quote(GEHEIM) not in text
    assert "http-equiv" not in text and "form-action 'self'" in kopf["Content-Security-Policy"]
    if art != "sitzung":
        assert f'name="csrf" value="{CSRF}"' in text and 'name="passwort"' in text and "<option" in text
        assert _text(sprache, f"wlan.abweisung.{grund}") in text.split("<form")[0]  # oben, vor dem Formular
    zeilen = [satz for satz in caplog.messages if "abgewiesen" in satz]
    assert zeilen == [f"Geraeteseite: WLAN-Eingabe abgewiesen ({grund}, 1x)"]
    assert HOST not in zeilen[0] and TOKEN not in caplog.text and GEHEIM not in caplog.text
    assert EIGENE_SSID not in caplog.text and CSRF not in caplog.text
    assert _veraendernd(wlan.aufrufe) == []


def test_ohne_sitzung_und_ohne_beitritt_gibt_es_die_seite_ohne_formular_mit_link_zum_neu_laden(starten):
    port = starten(FakeWlan())
    status, text, kopf = _post(port, cookie=None)
    assert status == 401 and "<form" not in text and 'name="csrf"' not in text and "Set-Cookie" not in kopf
    assert 'href="/wlan"' in text and _text("en", "wlan.neu_laden") in text


def test_die_netzliste_der_abweisung_kommt_ohne_neuen_scan_aus_dem_zustand(starten):
    wlan = FakeWlan(scan=Ergebnis(True, None, _zustand(("Haus", "Gast"))))
    port = starten(wlan)
    text = _post(port, csrf="falsch")[1]
    assert '<option value="Haus">' in text and ("scan",) not in wlan.aufrufe and ("zustand",) in wlan.aufrufe


def test_ist_der_host_nicht_erreichbar_bleibt_die_liste_der_abweisung_leer(starten):
    class Wirft(FakeWlan):
        def zustand(self):
            raise OSError("Host weg")

    for wlan in (Wirft(), FakeWlan(scan=Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND))):
        status, text, _ = _post(starten(wlan), csrf="falsch")
        assert status == 403 and "<option" not in text and _text("en", "wlan.abweisung.herkunft") in text


def test_die_abweisung_nennt_nie_die_meldung_zu_anderen_gruenden(starten):
    text = _post(starten(FakeWlan()), csrf="falsch")[1]
    assert _text("en", "wlan.abweisung.sitzung") not in text and _text("en", "wlan.abweisung.formular") not in text


def test_der_fruehere_code_pfad_ist_ein_unbekannter_pfad_ohne_antworttext(starten):
    port = starten(FakeWlan())
    status, text, _ = _anfrage(port, "POST", "/code", felder={"csrf": "falsch"})
    assert (status, text) == (404, "")


# --- das Ende des Versuchs ---

def test_ein_vom_host_abgelehntes_speichern_zeigt_die_formularseite_mit_grund_und_frischem_token(starten, caplog):
    caplog.set_level(logging.DEBUG)
    wlan = FakeWlan(speichern=Ergebnis(False, "passwort_ungueltig", _zustand()))
    status, text, kopf = _post(starten(wlan), ssid=EIGENE_SSID)
    grund = _text("en", "wlan.grund.passwort_ungueltig")
    assert status == 200 and kopf["Content-Type"].startswith("text/html")
    assert grund in text.split("<form")[0] and f'name="csrf" value="{CSRF}"' in text
    assert _text("en", "wlan.ergebnis.ok") not in text and EIGENE_SSID not in text and GEHEIM not in text
    assert "abgewiesen" not in caplog.text


def test_die_erfolgsseite_erklaert_den_ablauf_mit_der_frist_in_beiden_sprachen(starten):
    port = starten(FakeWlan())
    for sprache in lokale_texte.SPRACHEN:
        status, text, _ = _post(port, ssid=EIGENE_SSID, sprache=sprache)
        t = lokale_texte.alle(sprache)
        assert status == 200 and "<form" not in text
        assert _text(sprache, "wlan.ergebnis.ok") in text and _text(sprache, "wlan.ergebnis.hotspot") in text
        assert html.escape(t["wlan.ergebnis.rueckfall"].replace("{sekunden}", str(diagnose.VERBINDUNG_MAX_S))) in text
        assert "{sekunden}" not in text and EIGENE_SSID not in text and GEHEIM not in text


def test_die_verbindungsfrist_der_erfolgsseite_ist_neunzig_sekunden():
    assert diagnose.VERBINDUNG_MAX_S == 90
