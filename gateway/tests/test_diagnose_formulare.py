"""Formulare der Geraeteseite hinter der Anmeldung: CSRF-Token je Sitzung, Origin als Pflicht, die Schutzkoepfe und der Knopf
"Code anzeigen" (POST /code). Der Uebernahme-Code entsteht nur auf diesen Druck, hoechstens ein neuer je 60 s."""
import http.client
import urllib.parse
from pathlib import Path

import pytest
from geraet_welt import Welt

from smartheat_device.host import Anzeige
from smartheat_gateway import lokale_texte
from smartheat_gateway.anmeldung import Zugang
from smartheat_gateway.diagnose import client_allowed, host_allowed, render_html, seite, start_server

ZUGANG = Zugang(Path("/gibt/es/nicht/werk.json"))
TOKEN = ZUGANG.sitzungen.neu()
COOKIE = f"shg_sitzung={TOKEN}"
CSRF = ZUGANG.sitzungen.csrf(TOKEN)
HOST = "127.0.0.1"
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None, "code": None,
}


class Zaehler:
    """Ein code_anfordern, das mitzaehlt und einen festen Code liefert."""

    def __init__(self) -> None:
        self.aufrufe = 0

    def __call__(self) -> str | None:
        self.aufrufe += 1
        return "ABCDEFGHJKLM"


@pytest.fixture
def starten():
    gestartet = []

    def _start(snapshot, code_anfordern):
        server = start_server(0, lambda: snapshot, zugang=ZUGANG, code_anfordern=code_anfordern)
        gestartet.append(server)
        return server.server_address[1]

    yield _start
    for server in gestartet:
        server.shutdown()
        server.server_close()


def _anfrage(port: int, methode: str, pfad: str, *, felder: dict | None = None, cookie: str | None = COOKIE,
             origin: str | None = f"http://{HOST}", kopf: dict | None = None, host: str = HOST):
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        kopfzeilen = {"Host": host, **({"Cookie": cookie} if cookie else {}), **({"Origin": origin} if origin else {})}
        body = None
        if felder is not None:
            body = urllib.parse.urlencode(felder).encode()
            kopfzeilen["Content-Type"] = "application/x-www-form-urlencoded"
        verbindung.request(methode, pfad, body=body, headers={**kopfzeilen, **(kopf or {})})
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode(), antwort.headers
    finally:
        verbindung.close()


def _code_post(port: int, *, csrf: str | None = CSRF, **kwargs):
    return _anfrage(port, "POST", "/code", felder={"x": "1"} if csrf is None else {"csrf": csrf}, **kwargs)


# --- das Token je Sitzung ---

def test_jede_sitzung_hat_ein_eigenes_token_und_ein_fremdes_gilt_nicht():
    andere = ZUGANG.sitzungen.neu()
    assert ZUGANG.sitzungen.csrf(andere) not in (None, CSRF)
    assert ZUGANG.sitzungen.csrf("unbekannt") is None and ZUGANG.sitzungen.csrf(None) is None
    assert ZUGANG.sitzungen.csrf_gueltig(TOKEN, CSRF) and not ZUGANG.sitzungen.csrf_gueltig(TOKEN, "falsch")
    assert not ZUGANG.sitzungen.csrf_gueltig(TOKEN, None) and not ZUGANG.sitzungen.csrf_gueltig("unbekannt", CSRF)
    assert not ZUGANG.sitzungen.csrf_gueltig(TOKEN, "ü")  # kein ASCII: kein Fehler, nur nein


def test_die_seite_traegt_das_token_im_versteckten_feld_und_den_knopf_solange_nicht_uebernommen(starten):
    port = starten(BASIS, Zaehler())
    status, seite_text, _ = _anfrage(port, "GET", "/")
    assert status == 200 and f'<input type="hidden" name="csrf" value="{CSRF}">' in seite_text
    assert 'action="/code"' in seite_text and 'method="post"' in seite_text
    assert lokale_texte.alle("en")["knopf.code_anzeigen"] in seite_text
    port = starten({**BASIS, "device_state": "uebernommen"}, Zaehler())
    assert "/code" not in _anfrage(port, "GET", "/")[1]


def test_ohne_token_rendert_die_seite_kein_formular():
    assert "<form" not in render_html(BASIS)


# --- POST /code: Pflichten ---

def test_der_knopf_loest_den_code_aus_und_leitet_auf_die_seite(starten):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    status, text, kopf = _code_post(port)
    assert (status, text, kopf["Location"]) == (303, "", "/") and zaehler.aufrufe == 1


@pytest.mark.parametrize("csrf", [None, "", "falsch", "ü"])
def test_ohne_oder_mit_falschem_token_403(starten, csrf):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    status, text, _ = _code_post(port, csrf=csrf)
    assert (status, text) == (403, "") and zaehler.aufrufe == 0


def test_das_token_einer_anderen_sitzung_gilt_nicht(starten):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    fremd = ZUGANG.sitzungen.csrf(ZUGANG.sitzungen.neu())
    assert _code_post(port, csrf=fremd)[0] == 403 and zaehler.aufrufe == 0


@pytest.mark.parametrize("origin", [None, "null", "http://evil.example", "http://10.0.0.99", "http://127.0.0.1.evil.test"])
def test_ohne_oder_mit_fremdem_origin_403(starten, origin):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    assert _code_post(port, origin=origin)[0] == 403 and zaehler.aufrufe == 0


def test_fremde_seite_im_browser_403(starten):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    assert _code_post(port, kopf={"Sec-Fetch-Site": "cross-site"})[0] == 403 and zaehler.aufrufe == 0


def test_ohne_sitzung_401_und_ohne_aufruf(starten):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    assert _code_post(port, cookie=None)[0] == 401 and zaehler.aufrufe == 0
    assert _code_post(port, cookie="shg_sitzung=falsch")[0] == 401 and zaehler.aufrufe == 0


def test_falscher_typ_zu_viel_und_doppeltes_feld_werden_abgewiesen(starten):
    zaehler = Zaehler()
    port = starten(BASIS, zaehler)
    assert _anfrage(port, "POST", "/code", kopf={"Content-Type": "application/json"})[0] == 415
    assert _anfrage(port, "POST", "/code", felder={"csrf": "x" * 300})[0] == 413
    assert _anfrage(port, "POST", "/code", felder=[("csrf", CSRF), ("csrf", CSRF)])[0] == 403  # type: ignore[arg-type]
    assert zaehler.aufrufe == 0


def test_uebernommen_kein_aufruf_und_kein_code(starten):
    zaehler = Zaehler()
    port = starten({**BASIS, "device_state": "uebernommen"}, zaehler)
    status, _, kopf = _code_post(port)
    assert (status, kopf["Location"]) == (303, "/") and zaehler.aufrufe == 0


def test_ohne_anschluss_des_geraets_ist_der_pfad_unbekannt(starten):
    port = starten(BASIS, None)
    assert _code_post(port)[0] == 501


def test_antworten_auf_fehler_nennen_keine_einzelheiten(starten):
    port = starten(BASIS, Zaehler())
    for antwort in (_code_post(port, csrf="falsch"), _code_post(port, origin=None), _code_post(port, cookie=None)):
        assert antwort[1] == "" and "csrf" not in str(antwort[2]).lower() and "origin" not in str(antwort[2]).lower()


# --- Schutzkoepfe ---

@pytest.mark.parametrize(("methode", "pfad", "kwargs"), [
    ("GET", "/", {}), ("GET", "/anmelden", {"cookie": None}), ("GET", "/x", {}), ("GET", "/", {"cookie": None}),
    ("GET", "/healthz", {}), ("POST", "/code", {"felder": {"csrf": "x"}}), ("GET", "/", {"host": "evil.example"}),
    ("PUT", "/", {}),
])
def test_jede_antwort_traegt_form_action_und_frame_ancestors(starten, methode, pfad, kwargs):
    port = starten(BASIS, Zaehler())
    kopf = _anfrage(port, methode, pfad, **kwargs)[2]
    csp = kopf["Content-Security-Policy"]
    assert "form-action 'self'" in csp and "frame-ancestors 'none'" in csp


def test_der_gesundheitsserver_traegt_den_kopf_auch():
    server = start_server(0, lambda: BASIS, nur_health=True)
    try:
        kopf = _anfrage(server.server_address[1], "GET", "/healthz", cookie=None)[2]
        assert "frame-ancestors 'none'" in kopf["Content-Security-Policy"]
    finally:
        server.shutdown()
        server.server_close()


# --- mit dem echten Geraete-Host: Takt von 60 s und Fenster ---

def _anzeige(zustand="nicht_uebernommen", **felder) -> Anzeige:
    werte = {"zustand": zustand, "server_ok": True, "device_state": "nicht_uebernommen",
             "eingerichtet": False, "hinweise": (), "meldungen": (), "konfiguration_abgelehnt": None}
    return Anzeige(**{**werte, **felder})


@pytest.fixture
def welt(tmp_path, clock):
    return Welt(tmp_path, clock)


def _server_zum_host(welt):
    server = start_server(0, lambda: seite(welt.host, welt.device), zugang=ZUGANG, code_anfordern=welt.host.code_anfordern)
    return server


def test_der_druck_zeigt_den_code_und_ein_zweiter_binnen_60_s_denselben(welt, clock):
    welt.host.anzeigen(_anzeige())
    server = _server_zum_host(welt)
    port = server.server_address[1]
    try:
        assert "ABCDEFGHIJKLMNOP" not in _anfrage(port, "GET", "/")[1]  # ohne Druck kein Code
        assert _code_post(port)[0] == 303
        erste = _anfrage(port, "GET", "/")[1]
        assert "ABCDEFGHIJKLMNOP" in erste and welt.device.code_aufrufe == 1
        clock.advance(30.0)
        assert _code_post(port)[0] == 303 and welt.device.code_aufrufe == 1  # derselbe Code
        clock.advance(31.0)
        assert _code_post(port)[0] == 303 and welt.device.code_aufrufe == 2  # neuer Code
        assert "CODE000000000002" in _anfrage(port, "GET", "/")[1]
    finally:
        server.shutdown()
        server.server_close()


def test_nach_der_uebernahme_gibt_der_druck_keinen_code(welt):
    welt.host.anzeigen(_anzeige("wartet_auf_einrichtung", device_state="uebernommen"))
    server = _server_zum_host(welt)
    port = server.server_address[1]
    try:
        assert _code_post(port)[0] == 303
        text = _anfrage(port, "GET", "/")[1]
        assert welt.device.code_aufrufe == 0 and "ABCDEFGHIJKLMNOP" not in text and "/code" not in text
    finally:
        server.shutdown()
        server.server_close()


def test_ohne_bereites_geraet_zeigt_die_seite_den_hinweis_statt_des_codes(welt):
    server = _server_zum_host(welt)  # noch keine Anzeige
    port = server.server_address[1]
    try:
        assert _code_post(port)[0] == 303
        text = _anfrage(port, "GET", "/", kopf={"Accept-Language": "de"})[1]
        assert lokale_texte.gruppe("de", "code_hinweis")["keine_verbindung"] in text and welt.device.code_aufrufe == 0
    finally:
        server.shutdown()
        server.server_close()


# --- Hotspot-Netz: Gaeste im eigenen WLAN des Geraets erreichen die Seite unter 10.213.47.1 ---

@pytest.mark.parametrize("adresse", ["10.213.47.2", "10.213.47.254"])
def test_ein_client_im_hotspot_netz_ist_zugelassen(adresse):
    assert client_allowed(adresse)


@pytest.mark.parametrize("adresse", ["8.8.8.8", "10.213.47.256", "213.47.1.5"])
def test_ein_fremdes_netz_ist_nicht_zugelassen(adresse):
    assert not client_allowed(adresse)


@pytest.mark.parametrize(("header", "erlaubt"), [("10.213.47.1", True), ("10.213.47.1:80", True), ("10.213.47.1.evil.test", False)])
def test_die_adresse_der_seite_im_hotspot_ist_ein_erlaubter_host(header, erlaubt):
    assert host_allowed(header, frozenset()) is erlaubt
