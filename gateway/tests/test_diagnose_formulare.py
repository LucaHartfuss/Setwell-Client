"""Formulare der Geraeteseite hinter der Anmeldung: CSRF-Token je Sitzung, Origin als Pflicht, die Schutzkoepfe. Die Seite
nimmt ausser dem Passwort nur die WLAN-Wahl an; am Geraet entsteht und erscheint kein Uebernahme-Code, und weder der Hash
des Etikett-Codes noch ein Code steht in einer Antwort."""
import http.client
import json
import re
import urllib.parse
from pathlib import Path

import pytest
from geraet_welt import Welt

from smartheat_device.host import Anzeige
from smartheat_gateway import lokale_texte
from smartheat_gateway.anmeldung import Zugang, passwort_eintrag
from smartheat_gateway.diagnose import client_allowed, host_allowed, render_html, seite, start_server

ZUGANG = Zugang(Path("/gibt/es/nicht/werk.json"))
TOKEN = ZUGANG.sitzungen.neu()
COOKIE = f"shg_sitzung={TOKEN}"
CSRF = ZUGANG.sitzungen.csrf(TOKEN)
HOST = "127.0.0.1"
HASH = "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a"
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}
CODE_MUSTER = re.compile(r"[A-Z0-9]{12,}")  # ein Uebernahme-Code (Grossbuchstaben und Ziffern, mindestens 12 Zeichen)


@pytest.fixture
def starten():
    gestartet = []

    def _start(snapshot, **kwargs):
        server = start_server(0, lambda: snapshot, zugang=kwargs.pop("zugang", ZUGANG), **kwargs)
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


# --- das Token je Sitzung ---

def test_jede_sitzung_hat_ein_eigenes_token_und_ein_fremdes_gilt_nicht():
    andere = ZUGANG.sitzungen.neu()
    assert ZUGANG.sitzungen.csrf(andere) not in (None, CSRF)
    assert ZUGANG.sitzungen.csrf("unbekannt") is None and ZUGANG.sitzungen.csrf(None) is None
    assert ZUGANG.sitzungen.csrf_gueltig(TOKEN, CSRF) and not ZUGANG.sitzungen.csrf_gueltig(TOKEN, "falsch")
    assert not ZUGANG.sitzungen.csrf_gueltig(TOKEN, None) and not ZUGANG.sitzungen.csrf_gueltig("unbekannt", CSRF)
    assert not ZUGANG.sitzungen.csrf_gueltig(TOKEN, "ü")  # kein ASCII: kein Fehler, nur nein


# --- die Seite nimmt ausser dem Passwort nur die WLAN-Wahl an ---

@pytest.mark.parametrize("zustand", ["nicht_uebernommen", "uebernommen"])
def test_die_startseite_hat_kein_formular_und_keinen_knopf(starten, zustand):
    port = starten({**BASIS, "device_state": zustand})
    status, text, _ = _anfrage(port, "GET", "/")
    assert status == 200 and "<form" not in text and "<button" not in text and 'name="csrf"' not in text
    assert "/code" not in text
    assert "<form" not in render_html({**BASIS, "device_state": zustand})


@pytest.mark.parametrize("pfad", ["/code", "/uebernahme", "/uebernehmen", "/x"])
def test_post_auf_einen_anderen_pfad_als_anmeldung_und_wlan_ist_unbekannt(starten, pfad):
    gelesen = []

    def snapshot():
        gelesen.append(1)
        return BASIS

    server = start_server(0, snapshot, zugang=ZUGANG)
    try:
        port = server.server_address[1]
        status, text, _ = _anfrage(port, "POST", pfad, felder={"csrf": CSRF})  # Sitzung, Origin und Token gueltig
        assert (status, text) == (404, "") and gelesen == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_auf_die_seite_selbst_bleibt_nicht_ausgefuehrt(starten):
    assert _anfrage(starten(BASIS), "POST", "/", felder={"csrf": CSRF})[0] == 501


def test_der_parameter_code_anfordern_ist_weg():
    with pytest.raises(TypeError):
        start_server(0, lambda: BASIS, zugang=ZUGANG, code_anfordern=lambda: None)  # type: ignore[call-arg]


# --- weder Hash noch Code in einer Antwort ---

def _werk(tmp_path: Path) -> Path:
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps({
        "format": "smartheat-werk-3", "seriennummer": "SHG-0001", "hostname": "smartheat-0001",
        "passwort": passwort_eintrag("richtiges-Passwort", bytes(range(16))), "uebernahme_hash": HASH,
        "bespielt": "2026-10-27", "hardware": "Raspberry Pi 5"}), encoding="utf-8")
    return pfad


def test_weder_hash_noch_code_steht_in_einer_antwort_der_seite_und_von_healthz(starten, tmp_path):
    zugang = Zugang(_werk(tmp_path))
    assert zugang.werk()["uebernahme_hash"] == HASH  # der Container kennt den Hash, die Seite gibt ihn nie aus
    sitzung = zugang.sitzungen.neu()
    port = starten({**BASIS, "device_state": "uebernommen", "konto_hinweis": "a***@e***.com"}, zugang=zugang)
    for pfad in ("/", "/healthz", "/anmelden", "/x"):
        for sprache in ("de", "en"):
            status, text, kopf = _anfrage(port, "GET", pfad, cookie=f"shg_sitzung={sitzung}",
                                          kopf={"Accept-Language": sprache})
            gesamt = text + str(kopf)
            assert HASH not in gesamt and "uebernahme_hash" not in gesamt, pfad
            assert not CODE_MUSTER.search(text), pfad
    assert "SHG-0001" in _anfrage(port, "GET", "/", cookie=f"shg_sitzung={sitzung}")[1]


def test_der_abschnitt_zeigt_nach_der_uebernahme_die_maskierte_e_mail_und_vorher_nicht_uebernommen():
    nach = render_html({**BASIS, "device_state": "uebernommen", "konto_hinweis": "a***@e***.com"}, "de")
    assert "übernommen · a***@e***.com" in nach
    vor = render_html(BASIS, "de")
    assert "a***@e***.com" not in vor and lokale_texte.gruppe("de", "zustand")["nicht_uebernommen"] in vor


@pytest.mark.parametrize("name", ["code", "code_hinweis", "geraet"])
def test_eine_alte_angabe_im_auszug_wird_nie_ausgegeben(name):
    seite_text = render_html({**BASIS, name: "ZZZZ-9999-YYYY-8888"}, "de")
    assert "ZZZZ-9999-YYYY-8888" not in seite_text


# --- Schutzkoepfe ---

@pytest.mark.parametrize(("methode", "pfad", "kwargs"), [
    ("GET", "/", {}), ("GET", "/anmelden", {"cookie": None}), ("GET", "/x", {}), ("GET", "/", {"cookie": None}),
    ("GET", "/healthz", {}), ("POST", "/code", {"felder": {"csrf": "x"}}), ("GET", "/", {"host": "evil.example"}),
    ("PUT", "/", {}),
])
def test_jede_antwort_traegt_form_action_und_frame_ancestors(starten, methode, pfad, kwargs):
    port = starten(BASIS)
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


# --- mit dem echten Geraete-Host: nie ein Code ---

def _anzeige(zustand="nicht_uebernommen", **felder) -> Anzeige:
    werte = {"zustand": zustand, "server_ok": True, "device_state": "nicht_uebernommen",
             "eingerichtet": False, "hinweise": (), "meldungen": (), "konfiguration_abgelehnt": None}
    return Anzeige(**{**werte, **felder})


@pytest.fixture
def welt(tmp_path, clock):
    return Welt(tmp_path, clock)


@pytest.mark.parametrize("anzeige", [None, _anzeige(), _anzeige("wartet_auf_einrichtung", device_state="uebernommen")])
def test_der_echte_host_zeigt_nie_einen_code_und_erzeugt_keinen(welt, anzeige):
    if anzeige is not None:
        welt.host.anzeigen(anzeige)
    server = start_server(0, lambda: seite(welt.host), zugang=ZUGANG)
    port = server.server_address[1]
    try:
        text = _anfrage(port, "GET", "/")[1]
        assert "ABCDEFGHIJKLMNOP" not in text and "shg-aaaaaaaaaaaaaaaa" not in text and "<form" not in text
        assert _anfrage(port, "POST", "/code", felder={"csrf": CSRF})[0] == 404
        assert welt.device.code_aufrufe == 0
        assert set(seite(welt.host)) & {"code", "geraet", "code_hinweis"} == set()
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
