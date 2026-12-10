"""Gespeichertes WLAN loeschen auf der Geraeteseite: nur aus dem offenen Hotspot, mit der Hotspot-Sitzung, Origin und CSRF und
mit Bestaetigungsschritt. Wer nicht im offenen Hotspot ist, bekommt keine Antwort (Tor: `test_diagnose_nur_hotspot.py`); der
Host prueft Hotspot und Absender noch einmal selbst. Ein Loeschen wirkt wie ein WLAN-Ausfall: an Regelung und Grenzen und an
der Zeitsteuerung des Hotspots aendert die Seite nichts. Die Clients binden ihre Quelladresse an Loopback-Adressen (Hilfen und
Bereich: `hotspot_fakes.py`)."""
import html
import http.client
import urllib.parse

import pytest
from hotspot_fakes import (
    AUSSERHALB,
    BASIS,
    HOST,
    IM_BEREICH,
    FakeWlan,
    anfrage,
    bereich_setzen,
    cookie,
    csrf,
    hotspot_server,
    keine_antwort,
)

from smartheat_gateway import lokale_texte
from smartheat_gateway.diagnose import start_server
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis, HostZustand


def _text(sprache: str, schluessel: str) -> str:
    return html.escape(lokale_texte.alle(sprache)[schluessel])


def _loeschaufrufe(wlan: FakeWlan) -> list[tuple]:
    return [a for a in wlan.aufrufe if a[0] == "loeschen"]


def _sitzung(port, von=IM_BEREICH) -> tuple[str, str]:
    """Cookie und Token der Sitzung, die der GET auf die WLAN-Seite im offenen Hotspot ausgibt."""
    status, seite, kopf = anfrage(port, "GET", "/wlan", von=von)
    assert status == 200
    return cookie(kopf), csrf(seite)


def _loeschen(port, sitzung, *, bestaetigt="ja", token=None, sprache="en", von=IM_BEREICH, **kwargs):
    """POST /wlan/loeschen mit der Sitzung; `token` ersetzt das richtige CSRF-Token (None: das der Sitzung, "" nicht)."""
    felder = {}
    if token != "weglassen":
        felder["csrf"] = sitzung[1] if token is None else token
    if bestaetigt is not None:
        felder["bestaetigt"] = bestaetigt
    return anfrage(port, "POST", "/wlan/loeschen", von=von, cookie=sitzung[0], felder=felder,
                   kopf={"Accept-Language": sprache}, **kwargs)[:2]


def _post_mit_origin(port, sitzung, origin, *, host=HOST, kopf_extra=None):
    """POST mit gewaehltem Origin (None: ohne den Kopf), Host-Header und weiteren Kopfzeilen; `anfrage` setzt den Origin
    sonst immer richtig."""
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5, source_address=(IM_BEREICH, 0))
    try:
        kopf = {"Host": host, "Cookie": sitzung[0], "Content-Type": "application/x-www-form-urlencoded",
                **({"Origin": origin} if origin else {}), **(kopf_extra or {})}
        verbindung.request("POST", "/wlan/loeschen", body=urllib.parse.urlencode(
            {"csrf": sitzung[1], "bestaetigt": "ja"}).encode(), headers=kopf)
        return verbindung.getresponse().status
    finally:
        verbindung.close()


@pytest.fixture
def laufend(monkeypatch):
    """Die Seite im offenen Hotspot mit dem Fake-Host; liefert `(port, wlan)`."""
    with hotspot_server(monkeypatch) as lauf:
        yield lauf.port, lauf.wlan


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
def test_mit_bestaetigung_geht_der_absender_an_den_host_und_die_seite_meldet_das_ergebnis(laufend, sprache):
    port, wlan = laufend
    wlan.loesch_ergebnis = Ergebnis(True, None, HostZustand(("Heimnetz-Mueller",), "hotspot", None, False, True))
    status, seite = _loeschen(port, _sitzung(port), sprache=sprache)
    assert status == 200
    assert _loeschaufrufe(wlan) == [("loeschen", IM_BEREICH)]
    assert _text(sprache, "wlan.loeschen.ergebnis") in seite
    assert _text(sprache, "wlan.loeschen.regelung") in seite  # die Heizung regelt weiter, es ist ein WLAN-Ausfall
    assert "Heimnetz-Mueller" not in seite


def test_ohne_bestaetigung_kommt_nur_die_rueckfrage_und_der_host_wird_nicht_gerufen(laufend):
    port, wlan = laufend
    sitzung = _sitzung(port)
    status, seite = _loeschen(port, sitzung, bestaetigt=None)
    assert status == 200
    assert _loeschaufrufe(wlan) == []
    assert _text("en", "wlan.loeschen.frage") in seite
    assert 'name="bestaetigt" value="ja"' in seite and f'value="{sitzung[1]}"' in seite
    assert 'action="/wlan/loeschen"' in seite


@pytest.mark.parametrize("wert", ["", "nein", "JA", "1", "true"])
def test_nur_ja_bestaetigt(laufend, wert):
    port, wlan = laufend
    assert _loeschen(port, _sitzung(port), bestaetigt=wert)[0] == 200
    assert _loeschaufrufe(wlan) == []


def test_ein_vom_host_abgelehntes_loeschen_zeigt_den_grund(laufend):
    port, wlan = laufend
    wlan.loesch_ergebnis = Ergebnis(False, "absender_fremd", HostZustand(("Haus",), "hotspot", None, False, True))
    status, seite = _loeschen(port, _sitzung(port))
    assert status == 200
    assert _text("en", "wlan.grund.absender_fremd") in seite
    assert _text("en", "wlan.loeschen.ergebnis") not in seite


def test_ein_unerreichbarer_host_beim_loeschen_zeigt_den_grund(laufend):
    port, wlan = laufend
    wlan.loesch_ergebnis = Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND)
    status, seite = _loeschen(port, _sitzung(port))
    assert status == 200 and _text("en", "wlan.grund.host_nicht_erreichbar") in seite
    assert _text("en", "wlan.loeschen.ergebnis") not in seite


def test_die_wlan_seite_bietet_den_loeschknopf_mit_token(laufend):
    port, wlan = laufend
    status, seite, kopf = anfrage(port, "GET", "/wlan", kopf={"Accept-Language": "en"})
    assert status == 200
    assert 'action="/wlan/loeschen"' in seite and _text("en", "wlan.loeschen.knopf") in seite
    assert f'value="{csrf(seite)}"' in seite
    assert 'name="bestaetigt"' not in seite  # erst die Rueckfrage bestaetigt
    assert _loeschaufrufe(wlan) == []


# --- Origin, CSRF, Sitzung ---

@pytest.mark.parametrize("token", ["weglassen", "", "falsch"])
def test_ohne_oder_mit_falschem_token_wird_nicht_geloescht(laufend, token):
    port, wlan = laufend
    assert _loeschen(port, _sitzung(port), token=token)[0] == 403
    assert _loeschaufrufe(wlan) == []


@pytest.mark.parametrize("origin", [None, "http://boese.example", "null", "http://10.0.0.9"])
def test_ohne_oder_mit_fremdem_origin_wird_nicht_geloescht(laufend, origin):
    port, wlan = laufend
    assert _post_mit_origin(port, _sitzung(port), origin) == 403
    assert _loeschaufrufe(wlan) == []


@pytest.mark.parametrize("host,kopf_extra", [
    (HOST, {"Sec-Fetch-Site": "cross-site"}),  # fremde Seite im Browser, Origin sonst richtig
    ("boese.example", None),  # DNS-Rebinding: Host-Header und Origin passen zueinander, der Name ist fremd
])
def test_fremde_seite_und_fremder_host_header_loeschen_nicht(laufend, host, kopf_extra):
    port, wlan = laufend
    assert _post_mit_origin(port, _sitzung(port), f"http://{host}", host=host, kopf_extra=kopf_extra) == 403
    assert _loeschaufrufe(wlan) == []


def test_ohne_sitzung_wird_nicht_geloescht(laufend):
    port, wlan = laufend
    status, _seite = _loeschen(port, ("", "kein-token"))
    assert status == 401
    assert _loeschaufrufe(wlan) == []


def test_eine_sitzung_eines_anderen_absenders_gilt_nicht(laufend):
    port, wlan = laufend
    sitzung = _sitzung(port, von="127.0.0.21")
    status, _seite = _loeschen(port, sitzung)  # dasselbe Cookie von einer anderen Adresse im Bereich
    assert status == 401
    assert _loeschaufrufe(wlan) == []


def test_ein_get_loescht_nicht(laufend):
    port, wlan = laufend
    assert anfrage(port, "GET", "/wlan/loeschen", cookie=_sitzung(port)[0])[0] == 404
    assert _loeschaufrufe(wlan) == []


def test_die_seite_startet_nicht_ohne_anschluss_des_wlan_clients(monkeypatch):
    bereich_setzen(monkeypatch)
    with pytest.raises(ValueError):
        start_server(0, lambda: BASIS, wlan=None)


# --- wer nicht im offenen Hotspot ist, bekommt keine Antwort; der Host bleibt ungerufen ---

@pytest.mark.parametrize("von", AUSSERHALB)
def test_ausserhalb_des_dhcp_bereichs_gibt_es_keine_antwort_und_kein_loeschen(laufend, von):
    port, wlan = laufend
    sitzung = _sitzung(port)  # eine gueltige Sitzung aus dem Hotspot hilft einem Absender ausserhalb nicht
    felder = {"csrf": sitzung[1], "bestaetigt": "ja"}
    assert keine_antwort(port, "POST", "/wlan/loeschen", von=von, cookie=sitzung[0], felder=felder)
    assert _loeschaufrufe(wlan) == []


@pytest.mark.parametrize("aenderung", [
    {"aktiv": False},  # Soll Hotspot, aber nicht wirklich offen
    {"aktiv": None},
    {"funk": "client"},  # anderer Funk
    {"funk": None},
    {"ok": False},  # Host nicht erreichbar
    {"wirft": True},  # Host faellt bei der Frage aus
])
def test_ohne_offenen_hotspot_laut_host_gibt_es_keine_antwort_und_kein_loeschen(laufend, aenderung):
    port, wlan = laufend
    sitzung = _sitzung(port)  # die Sitzung stammt aus dem offenen Hotspot; danach meldet der Host etwas anderes
    for name, wert in aenderung.items():
        setattr(wlan, name, wert)
    felder = {"csrf": sitzung[1], "bestaetigt": "ja"}
    assert keine_antwort(port, "POST", "/wlan/loeschen", von=IM_BEREICH, cookie=sitzung[0], felder=felder)
    assert _loeschaufrufe(wlan) == []


def test_die_rueckfrage_ruft_den_host_nur_zum_lesen(laufend):
    port, wlan = laufend
    _loeschen(port, _sitzung(port), bestaetigt=None)
    assert all(a[0] in ("zustand", "scan") for a in wlan.aufrufe)
