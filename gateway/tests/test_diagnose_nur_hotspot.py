"""Die Geraeteseite antwortet nur im offenen Hotspot: das Tor vor jeder Verarbeitung (kein Absender im Hausnetz, kein
Absender bei geschlossenem Hotspot bekommt eine Antwort, auch nicht bei Fehlformat), die zweite Linie dahinter (auch bei
offenem Tor keine Sitzung und keine Wirkung fuer einen fremden Absender), was ein Handy im Hotspot sieht, und dass die
festen Texte keine Waisen haben."""
import json
import re
from pathlib import Path

import pytest
from hotspot_fakes import (
    AUSSERHALB,
    BASIS,
    IM_BEREICH,
    LAN,
    ZWEITER,
    anfrage,
    cookie,
    csrf,
    hotspot_server,
    keine_antwort,
    roh,
    sitzung_holen,
    wlan_wahl,
)

from smartheat_gateway import lokale_texte
from smartheat_gateway.diagnose import SITZUNG_COOKIE, start_server

FELDER = {"csrf": "x", "ssid": "Haus", "passwort": "geheim123"}
ANFRAGEN = [("GET", "/"), ("POST", "/"), ("GET", "/wlan"), ("POST", "/wlan"), ("GET", "/healthz"),
            ("GET", "/gibt-es-nicht"), ("POST", "/anmelden")]


@pytest.fixture
def aufbau(monkeypatch):
    with hotspot_server(monkeypatch) as laufend:
        yield laufend


# --- das Tor ---

@pytest.mark.parametrize("von", AUSSERHALB)
@pytest.mark.parametrize(("methode", "pfad"), ANFRAGEN)
def test_ausserhalb_des_bereichs_gibt_es_keine_antwort(aufbau, von, methode, pfad):
    port, wlan, _ = aufbau
    felder = FELDER if methode == "POST" else None
    assert keine_antwort(port, methode, pfad, von=von, felder=felder)
    assert wlan.zustand_aufrufe() == 0  # ein Client im Hausnetz loest keinen Host-Aufruf aus
    assert wlan.wirkungen() == []


@pytest.mark.parametrize(("methode", "pfad"), [("GET", "/"), ("GET", "/wlan"), ("POST", "/wlan"), ("POST", "/")])
def test_lan_bekommt_weder_antwort_noch_sitzung(aufbau, methode, pfad):
    port, wlan, _ = aufbau
    felder = FELDER if methode == "POST" else None
    assert keine_antwort(port, methode, pfad, von=LAN, felder=felder)
    assert wlan.wirkungen() == []
    assert sitzung_holen(port).startswith(f"{SITZUNG_COOKIE}=")  # das Handy im Hotspot bekommt weiter seine Sitzung


@pytest.mark.parametrize("daten", [
    b"KAPUTT\r\n\r\n",
    b"GET\r\n\r\n",
    b"FOO / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 4\r\n\r\nabcd",
    b"GET / HTTP/9.9\r\nHost: 127.0.0.1\r\n\r\n",
    b"\x00\x01\x02\r\n\r\n",
], ids=["fehlformat", "ohne-pfad", "unbekannte-methode", "post-mit-koerper", "version", "binaer"])
def test_lan_bekommt_auch_bei_fehlformat_und_unbekannter_methode_keine_antwort(aufbau, daten):
    port, wlan, _ = aufbau
    assert roh(port, daten, von=LAN) == b""
    assert wlan.wirkungen() == []


def test_hotspot_bekommt_bei_fehlformat_eine_antwort_des_servers(aufbau):
    """Gegenprobe zum Tor: im Hotspot antwortet der Server auf die unbekannte Methode (sonst bewiese die Stille nichts)."""
    port, _, _ = aufbau
    assert roh(port, b"FOO / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n", von=IM_BEREICH).startswith(b"HTTP/")


@pytest.mark.parametrize("zustand", ["anderer_funk", "kein_funk", "nicht_ok", "ausnahme", "soll_ohne_ist", "ist_fehlt"])
@pytest.mark.parametrize(("methode", "pfad"), ANFRAGEN)
def test_bei_geschlossenem_hotspot_gibt_es_auch_dem_handy_keine_antwort(aufbau, zustand, methode, pfad):
    port, wlan, _ = aufbau
    if zustand == "anderer_funk":
        wlan.funk = "wlan"
    elif zustand == "kein_funk":
        wlan.funk = None
    elif zustand == "nicht_ok":
        wlan.ok = False  # Host nicht erreichbar
    elif zustand == "ausnahme":
        wlan.wirft = True
    elif zustand == "soll_ohne_ist":
        wlan.aktiv = False  # das Soll sagt Hotspot, hostapd oder die Absender-Sperre fehlen
    else:
        wlan.aktiv = None
    felder = FELDER if methode == "POST" else None
    assert keine_antwort(port, methode, pfad, von=IM_BEREICH, felder=felder)
    assert wlan.wirkungen() == []


def test_hotspot_zu_dann_offen_dieselbe_adresse_bekommt_wieder_eine_antwort(aufbau):
    port, wlan, _ = aufbau
    wlan.aktiv = False
    assert keine_antwort(port, "GET", "/", von=IM_BEREICH)
    wlan.aktiv = True
    assert anfrage(port, "GET", "/")[0] == 200


def test_ohne_wlan_anschluss_startet_die_seite_nicht(monkeypatch):
    with pytest.raises(ValueError):
        start_server(0, lambda: BASIS)


# --- die zweite Linie ---

@pytest.mark.parametrize(("methode", "pfad"), [("GET", "/"), ("GET", "/wlan"), ("POST", "/wlan")])
def test_zweite_linie_gibt_dem_lan_bei_offenem_tor_weder_sitzung_noch_wirkung(aufbau, monkeypatch, methode, pfad):
    port, wlan, server = aufbau
    monkeypatch.setattr(server.RequestHandlerClass, "_tor_offen", lambda self: True)
    felder = FELDER if methode == "POST" else None
    assert keine_antwort(port, methode, pfad, von=LAN, felder=felder)  # keine Seite, kein Set-Cookie, kein Statuscode
    assert wlan.wirkungen() == []


def test_zweite_linie_gilt_auch_fuer_ein_gueltiges_cookie_und_token_aus_dem_hotspot(aufbau, monkeypatch):
    """Eine echte Sitzung des Handys hilft einem Absender im Hausnetz nicht, auch wenn das Tor offen waere."""
    port, wlan, server = aufbau
    status, seite, kopf = anfrage(port, "GET", "/wlan")
    assert status == 200
    sitzung, token = cookie(kopf), csrf(seite)
    with monkeypatch.context() as m:
        m.setattr(server.RequestHandlerClass, "_tor_offen", lambda self: True)
        assert keine_antwort(port, "POST", "/wlan", von=LAN, cookie=sitzung,
                             felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert wlan.wirkungen() == []
    assert wlan_wahl(port, sitzung, token) == 200  # vom Handy selbst wirkt dieselbe Sitzung
    assert ("speichern", "Haus") in wlan.aufrufe


@pytest.mark.parametrize("zustand", ["anderer_funk", "soll_ohne_ist"])
def test_zweite_linie_gilt_auch_bei_geschlossenem_hotspot(aufbau, monkeypatch, zustand):
    port, wlan, server = aufbau
    monkeypatch.setattr(server.RequestHandlerClass, "_tor_offen", lambda self: True)
    if zustand == "anderer_funk":
        wlan.funk = "wlan"
    else:
        wlan.aktiv = False
    for methode, pfad in (("GET", "/"), ("GET", "/wlan"), ("POST", "/wlan")):
        felder = FELDER if methode == "POST" else None
        assert keine_antwort(port, methode, pfad, von=IM_BEREICH, felder=felder)
    assert wlan.wirkungen() == []


def test_wiederholte_aufrufe_ohne_cookie_verdraengen_die_sitzung_eines_anderen_handys_nicht(aufbau):
    port, wlan, _ = aufbau
    status, seite, kopf = anfrage(port, "GET", "/wlan", von=ZWEITER)
    assert status == 200
    sitzung_b, token_b = cookie(kopf), csrf(seite)
    for _ in range(20):
        assert anfrage(port, "GET", "/", von=IM_BEREICH)[0] == 200
    assert wlan_wahl(port, sitzung_b, token_b, von=ZWEITER) == 200
    assert ("speichern", "Haus") in wlan.aufrufe


def test_ein_neuer_aufruf_ohne_cookie_ersetzt_die_eigene_alte_sitzung(aufbau):
    port, wlan, _ = aufbau
    status, seite, kopf = anfrage(port, "GET", "/wlan")
    alt, token = cookie(kopf), csrf(seite)
    assert anfrage(port, "GET", "/")[0] == 200  # derselbe Absender ohne Cookie: eine neue Sitzung, die alte entfaellt
    assert wlan_wahl(port, alt, token) == 401
    assert wlan.wirkungen() == []


# --- die inneren Waechter einzeln: Tor und `_hotspot_pflicht` aus, der jeweilige Waechter allein haelt ---

@pytest.fixture
def ohne_aeussere_linien(monkeypatch, aufbau):
    """Tor und `_hotspot_pflicht` sind ausgeschaltet, der Hotspot ist geschlossen. Was dann noch einen Absender im
    DHCP-Bereich abweist, sind allein die Waechter in `_sitzung_treffer`, `_hotspot_beitritt` und `_wlan_abweisen`."""
    port, wlan, server = aufbau
    status, seite, kopf = anfrage(port, "GET", "/wlan")  # eine gueltige Sitzung des Handys, solange der Hotspot offen ist
    assert status == 200
    sitzung, token = cookie(kopf), csrf(seite)
    monkeypatch.setattr(server.RequestHandlerClass, "_tor_offen", lambda self: True)
    monkeypatch.setattr(server.RequestHandlerClass, "_hotspot_pflicht", lambda self: True)
    wlan.aktiv = False
    wlan.aufrufe.clear()
    return port, wlan, sitzung, token


@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_waechter_im_beitritt_gibt_keine_sitzung_ohne_offenen_hotspot(ohne_aeussere_linien, pfad):
    port, wlan, _, _ = ohne_aeussere_linien
    status, text, kopf = anfrage(port, "GET", pfad)
    assert status == 403 and text == "" and "Set-Cookie" not in kopf
    assert wlan.wirkungen() == []


@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_waechter_in_der_sitzungspruefung_gilt_die_sitzung_nicht_ohne_offenen_hotspot(ohne_aeussere_linien, pfad):
    port, wlan, sitzung, _ = ohne_aeussere_linien
    status, text, kopf = anfrage(port, "GET", pfad, cookie=sitzung)
    assert status == 403 and text == "" and "Set-Cookie" not in kopf
    assert wlan.wirkungen() == []


def test_waechter_in_der_sitzungspruefung_laesst_die_wlan_wahl_nicht_wirken(ohne_aeussere_linien):
    port, wlan, sitzung, token = ohne_aeussere_linien
    assert keine_antwort(port, "POST", "/wlan", von=IM_BEREICH, cookie=sitzung,
                         felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert wlan.wirkungen() == []


def test_waechter_in_der_abweisung_antwortet_nicht_ohne_offenen_hotspot(ohne_aeussere_linien):
    """Ohne Sitzung wird die Eingabe abgewiesen; ausserhalb des offenen Hotspots bleibt auch das ohne Antwort."""
    port, wlan, _, token = ohne_aeussere_linien
    assert keine_antwort(port, "POST", "/wlan", von=IM_BEREICH,
                         felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert wlan.wirkungen() == []


# --- was das Handy im Hotspot sieht ---

def test_startseite_zeigt_den_status_mit_der_uebernahme_und_dem_wlan_link(aufbau):
    port, _, _ = aufbau
    status, seite, kopf = anfrage(port, "GET", "/", kopf={"Accept-Language": "de"})
    assert status == 200 and kopf["Content-Type"].startswith("text/html")
    texte = lokale_texte.alle("de")
    assert texte["zustand.nicht_uebernommen"] in seite  # die Maske der Uebernahme: noch keinem Konto zugeordnet
    assert f'<a href="/wlan">{texte["wlan.link"]}</a>' in seite
    assert "<form" not in seite and 'name="passwort"' not in seite  # keine Anmeldung, kein Code-Feld


def test_wlan_seite_zeigt_die_wlan_wahl(aufbau):
    port, _, _ = aufbau
    status, seite, _ = anfrage(port, "GET", "/wlan", kopf={"Accept-Language": "de"})
    assert status == 200
    assert lokale_texte.alle("de")["wlan.titel"] in seite
    assert 'name="ssid"' in seite and 'name="passwort"' in seite and csrf(seite)


def test_wlan_wahl_mit_csrf_und_origin_wirkt(aufbau):
    port, wlan, _ = aufbau
    status, seite, kopf = anfrage(port, "GET", "/wlan")
    assert wlan_wahl(port, cookie(kopf), csrf(seite), ssid="Haus", passwort="geheim") == 200
    assert ("speichern", "Haus") in wlan.aufrufe


def test_wlan_wahl_ohne_origin_oder_mit_falschem_token_wirkt_nicht(aufbau):
    port, wlan, _ = aufbau
    _, seite, kopf = anfrage(port, "GET", "/wlan")
    sitzung = cookie(kopf)
    assert anfrage(port, "POST", "/wlan", cookie=sitzung, felder={**FELDER, "csrf": "falsch"})[0] == 403
    status, _, _ = anfrage(port, "POST", "/wlan", cookie=sitzung, felder={**FELDER, "csrf": csrf(seite)},
                           kopf={"Origin": "http://fremd.example"})
    assert status in (401, 403)
    assert wlan.wirkungen() == []


@pytest.mark.parametrize(("methode", "pfad"), [("GET", "/anmelden"), ("GET", "/healthz"), ("POST", "/anmelden"),
                                               ("GET", "/code"), ("POST", "/code"), ("GET", "/qr")])
def test_anmeldung_und_healthz_gibt_es_auf_der_seite_nicht(aufbau, methode, pfad):
    port, _, _ = aufbau
    felder = FELDER if methode == "POST" else None
    status, _, kopf = anfrage(port, methode, pfad, felder=felder)
    assert status == 404 and "Set-Cookie" not in kopf and "Location" not in kopf


@pytest.mark.parametrize("herkunft", ["cross-site", "same-site"])
def test_fremde_seite_bekommt_keine_sitzung_und_keinen_inhalt(aufbau, herkunft):
    """Ein Abruf aus einer fremden Seite heraus (Unterressource): ohne Sitzung 403, kein Cookie, kein Inhalt. Das Laden der
    Seite selbst (Captive-Fenster) ist ausgenommen: `test_diagnose_hotspot_zugang.py`."""
    port, _, _ = aufbau
    for pfad in ("/", "/wlan"):
        status, text, kopf = anfrage(port, "GET", pfad, kopf={"Sec-Fetch-Site": herkunft, "Sec-Fetch-Mode": "cors"})
        assert status == 403 and "Set-Cookie" not in kopf and "<table" not in text, pfad
    status, _, kopf = anfrage(port, "GET", "/", kopf={"Sec-Fetch-Site": "none"})  # der Nutzer tippt die Adresse selbst
    assert status == 200 and "Set-Cookie" in kopf


def test_fremder_origin_bekommt_keine_sitzung(aufbau):
    port, _, _ = aufbau
    status, _, kopf = anfrage(port, "GET", "/", kopf={"Origin": "http://fremd.example"})
    assert status == 403 and "Set-Cookie" not in kopf


# --- keine Waisen in den festen Texten ---

QUELLE = Path(__file__).resolve().parents[1] / "src" / "smartheat_gateway"
SCHLUESSEL = r"[a-z0-9_]+(?:\.[a-z0-9_]+)*"


def _referenzen() -> tuple[set[str], set[str]]:
    """(feste Schluessel `t["a.b"]`, Praefixe: `gruppe(sprache, "a")` und `t[f"a.b.{x}"]`) aus dem Quelltext."""
    quelltext = "\n".join(p.read_text(encoding="utf-8") for p in sorted(QUELLE.rglob("*.py")))
    fest = set(re.findall(rf"""\bt\[\s*["']({SCHLUESSEL})["']\s*\]""", quelltext))
    praefixe = set(re.findall(rf"""\bgruppe\(\s*[\w.]+\s*,\s*["']({SCHLUESSEL})["']\s*\)""", quelltext))
    praefixe |= set(re.findall(rf"""\bt\[\s*f["']({SCHLUESSEL})\.\{{""", quelltext))
    return fest, praefixe


def test_die_referenzsuche_findet_etwas():
    fest, praefixe = _referenzen()
    assert {"titel", "wlan.link", "abschnitt.hinweise"} <= fest
    assert {"zustand", "hinweis", "wlan.grund", "wlan.abweisung", "wlan.verbindungsfehler", "wlan.funk"} <= praefixe


def test_jede_verwendete_referenz_gibt_es_in_jeder_sprache():
    katalog = json.loads((QUELLE / "lokale_texte.json").read_text(encoding="utf-8"))
    fest, praefixe = _referenzen()
    for sprache in lokale_texte.SPRACHEN:
        schluessel = set(katalog[sprache])
        assert not fest - schluessel, f"{sprache}: fehlt {sorted(fest - schluessel)}"
        for praefix in praefixe:
            assert any(s.startswith(f"{praefix}.") for s in schluessel), f"{sprache}: keine Texte unter {praefix}."


def test_jeder_schluessel_wird_irgendwo_verwendet():
    katalog = json.loads((QUELLE / "lokale_texte.json").read_text(encoding="utf-8"))
    fest, praefixe = _referenzen()
    for sprache in lokale_texte.SPRACHEN:
        waisen = sorted(s for s in katalog[sprache]
                        if s not in fest and not any(s.startswith(f"{p}.") for p in praefixe))
        assert not waisen, f"{sprache}: nirgends verwendet {waisen}"


def test_beide_sprachen_haben_dieselben_schluessel():
    katalog = json.loads((QUELLE / "lokale_texte.json").read_text(encoding="utf-8"))
    assert set(katalog["de"]) == set(katalog["en"])
