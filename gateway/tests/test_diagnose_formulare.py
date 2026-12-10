"""Formulare der Geraeteseite im offenen Hotspot: CSRF-Token je Sitzung, Origin als Pflicht, Grenzen des Koerpers (Typ, Laenge,
Feldzahl) und die Schutzkoepfe. Die Seite nimmt nur die WLAN-Wahl an; am Geraet entsteht und erscheint kein Uebernahme-Code,
und weder der Hash des Etikett-Codes noch ein Code steht in einer Antwort. Die Sitzung kommt mit dem GET auf `/wlan`."""
import json
import re
from pathlib import Path

import pytest
from geraet_welt import Welt
from hotspot_fakes import (
    BASIS,
    HOST,
    IM_BEREICH,
    LAN,
    ZWEITER,
    FakeWlan,
    anfrage,
    bereich_setzen,
    cookie,
    csrf,
    hotspot_server,
    keine_antwort,
    roh,
    sitzung_holen,
    wlan_wahl,
)

from smartheat_device.host import Anzeige
from smartheat_gateway import diagnose, lokale_texte
from smartheat_gateway.anmeldung import Sitzungen, passwort_eintrag
from smartheat_gateway.diagnose import client_allowed, host_allowed, render_html, seite, start_server

HASH = "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a"
CODE_MUSTER = re.compile(r"[A-Z0-9]{12,}")  # ein Uebernahme-Code (Grossbuchstaben und Ziffern, mindestens 12 Zeichen)
TOKEN_FELD = re.compile(r'name="csrf" value="[^"]+"')


@pytest.fixture
def aufbau(monkeypatch):
    with hotspot_server(monkeypatch) as laufend:
        yield laufend


def _sitzung(port, von=IM_BEREICH) -> tuple[str, str]:
    """(Cookie, CSRF-Token) einer neuen Sitzung: die Antwort auf GET /wlan bringt beides."""
    status, text, kopf = anfrage(port, "GET", "/wlan", von=von)
    assert status == 200
    return cookie(kopf), csrf(text)


def _post(port, zeilen=(), koerper=b"", *, sitzung=None, von=IM_BEREICH, pfad="/wlan") -> tuple[int, str]:
    """POST ohne Hilfsfelder: nur die genannten Kopfzeilen (Host immer), so fehlen Origin oder Laenge wirklich.
    Liefert (Status, Antworttext)."""
    kopf = [f"POST {pfad} HTTP/1.1", f"Host: {HOST}", *([f"Cookie: {sitzung}"] if sitzung else []), *zeilen, ""]
    daten = ("\r\n".join(kopf) + "\r\n").encode() + koerper
    antwort = roh(port, daten, von=von)
    kopfteil, _, text = antwort.partition(b"\r\n\r\n")
    return int(kopfteil.split(b" ", 2)[1]), text.decode(errors="replace")


FORM = ("Content-Type: application/x-www-form-urlencoded",)


def _formular(sitzung_, token, **felder) -> tuple[list[str], bytes]:
    """Kopfzeilen und Koerper eines gueltigen Formulars (Origin, Typ, Laenge); `felder` ersetzen ssid und passwort."""
    werte = {"csrf": token, "ssid": "Haus", "passwort": "geheim", **felder}
    koerper = "&".join(f"{k}={v}" for k, v in werte.items()).encode()
    return [f"Origin: http://{HOST}", *FORM, f"Content-Length: {len(koerper)}"], koerper


# --- das Token je Sitzung ---

def test_jede_sitzung_hat_ein_eigenes_token_und_ein_fremdes_gilt_nicht():
    sitzungen = Sitzungen()
    eigene, andere = sitzungen.neu(IM_BEREICH), sitzungen.neu(ZWEITER)
    token = sitzungen.csrf(eigene, IM_BEREICH)
    assert sitzungen.csrf(andere, ZWEITER) not in (None, token)
    assert sitzungen.csrf("unbekannt", IM_BEREICH) is None and sitzungen.csrf(None, IM_BEREICH) is None
    assert sitzungen.csrf_gueltig(eigene, token, IM_BEREICH) and not sitzungen.csrf_gueltig(eigene, "falsch", IM_BEREICH)
    assert not sitzungen.csrf_gueltig(eigene, None, IM_BEREICH) and not sitzungen.csrf_gueltig("unbekannt", token, IM_BEREICH)
    assert not sitzungen.csrf_gueltig(eigene, "ü", IM_BEREICH)  # kein ASCII: kein Fehler, nur nein
    assert not sitzungen.csrf_gueltig(eigene, token, ZWEITER)  # die Sitzung gilt nur fuer ihre Adresse


def test_die_seiten_zweier_handys_tragen_verschiedene_token(aufbau):
    (_, erstes), (_, zweites) = _sitzung(aufbau.port), _sitzung(aufbau.port, ZWEITER)
    assert erstes != zweites


# --- die Seite nimmt nur die WLAN-Wahl an ---

@pytest.mark.parametrize("zustand", ["nicht_uebernommen", "uebernommen"])
def test_die_startseite_hat_kein_formular_und_keinen_knopf(monkeypatch, zustand):
    bereich_setzen(monkeypatch)
    server = start_server(0, lambda: {**BASIS, "device_state": zustand}, wlan=FakeWlan())
    try:
        status, text, _ = anfrage(server.server_address[1], "GET", "/")
        assert status == 200 and "<form" not in text and "<button" not in text and 'name="csrf"' not in text
        assert "/code" not in text
        assert "<form" not in render_html({**BASIS, "device_state": zustand})
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("pfad", ["/code", "/uebernahme", "/uebernehmen", "/x", "/anmelden"])
def test_post_auf_einen_anderen_pfad_als_wlan_ist_unbekannt(monkeypatch, pfad):
    gelesen = []
    bereich_setzen(monkeypatch)
    wlan = FakeWlan()
    server = start_server(0, lambda: gelesen.append(1) or BASIS, wlan=wlan)
    try:
        port = server.server_address[1]
        sitzung, token = _sitzung(port)
        gelesen.clear()
        kopf, koerper = _formular(sitzung, token)
        status, text = _post(port, kopf, koerper, sitzung=sitzung, pfad=pfad)  # Sitzung, Origin und Token gueltig
        assert (status, text) == (404, "") and gelesen == [] and wlan.wirkungen() == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_auf_die_seite_selbst_bleibt_nicht_ausgefuehrt(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(sitzung, token)
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung, pfad="/")[0] == 501


def test_der_parameter_code_anfordern_ist_weg():
    with pytest.raises(TypeError):
        start_server(0, lambda: BASIS, wlan=FakeWlan(), code_anfordern=lambda: None)  # type: ignore[call-arg]


def test_der_parameter_zugang_ist_weg():
    with pytest.raises(TypeError):
        start_server(0, lambda: BASIS, wlan=FakeWlan(), zugang=None)  # type: ignore[call-arg]


def test_ein_gueltiges_formular_wirkt_und_zeichnet_nur_die_wahl_auf(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    assert wlan_wahl(aufbau.port, sitzung, token) == 200
    assert aufbau.wlan.wirkungen() == [("speichern", "Haus"), ("verbinden",)]


# --- Origin ist Pflicht ---

@pytest.mark.parametrize("zeilen", [
    [],  # kein Origin
    ["Origin: http://127.0.0.1", "Origin: http://127.0.0.1"],  # zwei Origin
    ["Origin: null"],
    ["Origin: http://evil.example"],
    ["Origin: http://127.0.0.2"],  # ein anderer Host als der Host-Header
    ["Origin: ftp://127.0.0.1"],
    ["Origin: http://127.0.0.1", "Sec-Fetch-Site: cross-site"],
    ["Origin: http://127.0.0.1", "Sec-Fetch-Site: same-site"],
])
def test_ohne_gueltigen_origin_wirkt_das_formular_nicht(aufbau, zeilen):
    sitzung, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(sitzung, token)
    kopf = [z for z in kopf if not z.startswith("Origin:")] + zeilen
    status, text = _post(aufbau.port, kopf, koerper, sitzung=sitzung)
    assert status == 403 and aufbau.wlan.wirkungen() == [] and "geheim" not in text


def test_ein_gleicher_ursprung_mit_sec_fetch_site_same_origin_ist_erlaubt(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(sitzung, token)
    assert _post(aufbau.port, [*kopf, "Sec-Fetch-Site: same-origin"], koerper, sitzung=sitzung)[0] == 200


# --- CSRF-Token ---

@pytest.mark.parametrize("felder", [
    {"csrf": "falsch"}, {"csrf": ""}, {"csrf": "ü"},
])
def test_ein_falsches_token_wirkt_nicht(aufbau, felder):
    sitzung, _ = _sitzung(aufbau.port)
    assert wlan_wahl(aufbau.port, sitzung, felder["csrf"]) == 403
    assert aufbau.wlan.wirkungen() == []


def test_ein_token_fehlt_oder_steht_doppelt_wirkt_nicht(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    for koerper in (b"ssid=Haus&passwort=geheim", f"csrf={token}&csrf={token}&ssid=Haus".encode()):
        kopf = [f"Origin: http://{HOST}", *FORM, f"Content-Length: {len(koerper)}"]
        assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 403
    assert aufbau.wlan.wirkungen() == []


def test_das_token_einer_fremden_sitzung_wirkt_nicht(aufbau):
    sitzung, _ = _sitzung(aufbau.port)
    _, fremdes = _sitzung(aufbau.port, ZWEITER)
    assert wlan_wahl(aufbau.port, sitzung, fremdes) == 403
    assert aufbau.wlan.wirkungen() == []


def test_ohne_oder_mit_unbekannter_sitzung_wirkt_das_formular_nicht(aufbau):
    _, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(None, token)
    assert _post(aufbau.port, kopf, koerper)[0] == 401
    assert _post(aufbau.port, kopf, koerper, sitzung=f"{diagnose.SITZUNG_COOKIE}=unbekannt")[0] == 401
    assert aufbau.wlan.wirkungen() == []


# --- Typ, Laenge und Feldzahl des Koerpers ---

def test_ein_anderer_inhaltstyp_wird_vor_dem_lesen_abgewiesen(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    koerper = json.dumps({"csrf": token, "ssid": "Haus", "passwort": "geheim"}).encode()
    kopf = [f"Origin: http://{HOST}", "Content-Type: application/json", f"Content-Length: {len(koerper)}"]
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 415
    kopf = [f"Origin: http://{HOST}", f"Content-Length: {len(koerper)}"]  # gar kein Typ
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 415
    assert aufbau.wlan.wirkungen() == []


def test_der_inhaltstyp_darf_einen_zeichensatz_tragen(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(sitzung, token)
    kopf[1] = "Content-Type: Application/X-WWW-Form-Urlencoded; charset=utf-8"
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 200


@pytest.mark.parametrize("laenge", [None, "abc", "-1", "1.5", "", "٣"])
def test_eine_fehlende_oder_ungueltige_laenge_wird_abgewiesen(aufbau, laenge):
    sitzung, token = _sitzung(aufbau.port)
    kopf = [f"Origin: http://{HOST}", *FORM, *([f"Content-Length: {laenge}"] if laenge is not None else [])]
    assert _post(aufbau.port, kopf, f"csrf={token}".encode(), sitzung=sitzung)[0] == 411
    assert aufbau.wlan.wirkungen() == []


def test_ein_chunked_koerper_wird_abgewiesen(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    kopf = [f"Origin: http://{HOST}", *FORM, "Transfer-Encoding: chunked", "Content-Length: 5"]
    assert _post(aufbau.port, kopf, b"csrf=", sitzung=sitzung)[0] == 411


@pytest.mark.parametrize("laenge", [str(diagnose.WLAN_MAX_BYTES + 1), "9" * 5000])
def test_ein_zu_langer_koerper_wird_nicht_gelesen(aufbau, laenge):
    sitzung, token = _sitzung(aufbau.port)
    kopf = [f"Origin: http://{HOST}", *FORM, f"Content-Length: {laenge}"]
    status, _ = _post(aufbau.port, kopf, b"csrf=" + token.encode(), sitzung=sitzung)  # der Koerper bleibt ungelesen
    assert status == 413 and aufbau.wlan.wirkungen() == []


def test_ein_koerper_an_der_grenze_wird_angenommen(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    auffuellung = diagnose.WLAN_MAX_BYTES - len(f"csrf={token}&ssid=Haus&passwort=")
    kopf, koerper = _formular(sitzung, token, passwort="x" * auffuellung)
    assert len(koerper) == diagnose.WLAN_MAX_BYTES
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 200


def test_zu_viele_oder_zu_wenige_felder_wirken_nicht(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    zu_viele, ohne_ssid, ohne_passwort, doppelt = (
        f"csrf={token}&ssid=Haus&passwort=geheim&extra=1".encode(),
        f"csrf={token}&passwort=geheim".encode(),
        f"csrf={token}&ssid=Haus".encode(),
        f"csrf={token}&ssid=Haus&ssid=Anders&passwort=geheim".encode(),
    )
    for koerper, erwartet in ((zu_viele, 400), (ohne_ssid, 400), (ohne_passwort, 400), (doppelt, 400)):
        kopf = [f"Origin: http://{HOST}", *FORM, f"Content-Length: {len(koerper)}"]
        assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == erwartet
    assert aufbau.wlan.wirkungen() == []


@pytest.mark.parametrize("koerper", [b"csrf", b"%ff=1", b"csrf=%ff"])
def test_ein_unlesbarer_koerper_wirkt_nicht(aufbau, koerper):
    sitzung, _ = _sitzung(aufbau.port)
    kopf = [f"Origin: http://{HOST}", *FORM, f"Content-Length: {len(koerper)}"]
    assert _post(aufbau.port, kopf, koerper, sitzung=sitzung)[0] == 400
    assert aufbau.wlan.wirkungen() == []


def test_die_abweisung_traegt_weder_passwort_noch_kopfzeilen(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    kopf, koerper = _formular(sitzung, token, csrf="falsch")
    kopf.append("X-Mein-Kopf: GeheimerWert")
    status, text = _post(aufbau.port, kopf, koerper.replace(token.encode(), b"falsch"), sitzung=sitzung)
    assert status == 403 and "geheim" not in text and "GeheimerWert" not in text


# --- weder Hash noch Code in einer Antwort ---

def _werk(tmp_path: Path) -> Path:
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps({
        "format": "smartheat-werk-3", "seriennummer": "SHG-0001", "hostname": "smartheat-0001",
        "passwort": passwort_eintrag("richtiges-Passwort", bytes(range(16))), "uebernahme_hash": HASH,
        "bespielt": "2026-10-27", "hardware": "Raspberry Pi 5"}), encoding="utf-8")
    return pfad


def test_weder_hash_noch_code_steht_in_einer_antwort_der_seite_und_von_healthz(monkeypatch, tmp_path):
    werk = _werk(tmp_path)
    with hotspot_server(monkeypatch, werk_pfad=werk) as laufend:
        for pfad in ("/", "/wlan", "/healthz", "/anmelden", "/x"):
            for sprache in ("de", "en"):
                status, text, kopf = anfrage(laufend.port, "GET", pfad, kopf={"Accept-Language": sprache})
                gesamt = text + str(kopf)
                assert HASH not in gesamt and "uebernahme_hash" not in gesamt, pfad
                assert not CODE_MUSTER.search(TOKEN_FELD.sub("", text)), pfad  # das CSRF-Token ist kein Code
        assert "SHG-0001" in anfrage(laufend.port, "GET", "/")[1]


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
    ("GET", "/", {}), ("GET", "/wlan", {}), ("GET", "/x", {}), ("GET", "/healthz", {}), ("GET", "/anmelden", {}),
    ("GET", "/", {"kopf": {"Host": "evil.example"}}), ("PUT", "/", {}),
    ("POST", "/code", {"felder": {"csrf": "x"}}), ("POST", "/wlan", {"felder": {"csrf": "x"}}),
    ("POST", "/", {"felder": {"csrf": "x"}}),
])
def test_jede_antwort_traegt_form_action_und_frame_ancestors(aufbau, methode, pfad, kwargs):
    kopf = anfrage(aufbau.port, methode, pfad, **kwargs)[2]
    csp = kopf["Content-Security-Policy"]
    assert "form-action 'self'" in csp and "frame-ancestors 'none'" in csp


def test_der_gesundheitsserver_traegt_den_kopf_auch():
    server = start_server(0, lambda: {**BASIS, "laufzeit": None}, nur_health=True)
    try:
        kopf = anfrage(server.server_address[1], "GET", "/healthz", von=LAN)[2]
        assert "frame-ancestors 'none'" in kopf["Content-Security-Policy"]
    finally:
        server.shutdown()
        server.server_close()


def test_ohne_den_hotspot_bleibt_ein_formular_ohne_antwort(aufbau):
    sitzung, token = _sitzung(aufbau.port)
    aufbau.wlan.funk = None  # der Host meldet den Hotspot nicht mehr
    assert keine_antwort(aufbau.port, "POST", "/wlan", von=IM_BEREICH, cookie=sitzung,
                         felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert aufbau.wlan.wirkungen() == []


# --- mit dem echten Geraete-Host: nie ein Code ---

def _anzeige(zustand="nicht_uebernommen", **felder) -> Anzeige:
    werte = {"zustand": zustand, "server_ok": True, "device_state": "nicht_uebernommen",
             "eingerichtet": False, "hinweise": (), "meldungen": (), "konfiguration_abgelehnt": None}
    return Anzeige(**{**werte, **felder})


@pytest.fixture
def welt(tmp_path, clock):
    return Welt(tmp_path, clock)


@pytest.mark.parametrize("anzeige", [None, _anzeige(), _anzeige("wartet_auf_einrichtung", device_state="uebernommen")])
def test_der_echte_host_zeigt_nie_einen_code_und_erzeugt_keinen(monkeypatch, welt, anzeige):
    if anzeige is not None:
        welt.host.anzeigen(anzeige)
    bereich_setzen(monkeypatch)
    server = start_server(0, lambda: seite(welt.host), wlan=FakeWlan())
    port = server.server_address[1]
    try:
        sitzung = sitzung_holen(port)
        text = anfrage(port, "GET", "/")[1]
        assert "ABCDEFGHIJKLMNOP" not in text and "shg-aaaaaaaaaaaaaaaa" not in text and "<form" not in text
        status, _ = _post(port, [f"Origin: http://{HOST}", *FORM, "Content-Length: 0"], sitzung=sitzung, pfad="/code")
        assert status == 404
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
