"""Geraeteseite im offenen Hotspot: der Beitritt zum Hotspot verlangte schon das Passwort vom Etikett, eine zweite Anmeldung
gibt es nicht. Eine Sitzung gibt es nur fuer GET auf Seiten und mit der Antwort auf eine abgewiesene WLAN-Eingabe (ohne
fremden Ursprung), nur an eine Adresse im DHCP-Bereich des Hotspots, nur solange der Host jetzt den Hotspot-Funk meldet,
und sie gilt nur fuer genau diese Adresse. Wer nicht im offenen Hotspot ist, bekommt keine Antwort (Tor und zweite Linie:
`test_diagnose_nur_hotspot.py`). Die Clients binden ihre Quelladresse an Loopback-Adressen (127.0.0.x)."""
import http.client

import pytest
from hotspot_fakes import (
    AUSSERHALB,
    HOST,
    IM_BEREICH,
    ZWEITER,
    anfrage,
    cookie,
    csrf,
    hotspot_server,
    keine_antwort,
    sitzung_holen,
    wlan_wahl,
)

from smartheat_gateway import anmeldung, diagnose


@pytest.fixture
def aufbau(monkeypatch):
    """(port, wlan, server): Hotspot-Bereich 127.0.0.10 bis .50, Hotspot-Netz fuer die Captive-Umleitung offen."""
    with hotspot_server(monkeypatch) as laufend:
        yield laufend


def _wlan_seite(port, von=IM_BEREICH, sitzung=None):
    """(Cookie, CSRF-Token) einer WLAN-Seite; ohne `sitzung` kommt eine neue mit."""
    status, seite, kopf = anfrage(port, "GET", "/wlan", von=von, cookie=sitzung)
    assert status == 200
    return (sitzung or cookie(kopf)), csrf(seite)


@pytest.mark.parametrize(("adresse", "erwartet"), [
    ("10.213.47.10", True), ("10.213.47.50", True), ("::ffff:10.213.47.30", True), ("10.213.47.30%wlan0", True),
    ("10.213.47.1", False), ("10.213.47.9", False), ("10.213.47.51", False), ("10.213.48.20", False),
    ("192.168.1.20", False),
    ("::1", False), ("fe80::1", False), ("kein-ip", False),
])
def test_dhcp_bereich_des_hotspots(adresse, erwartet):
    assert diagnose.im_hotspot_dhcp_bereich(adresse) is erwartet


# --- die Ausgabe der Sitzung ---

@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_im_hotspot_gibt_der_get_die_sitzung_mit_der_seite(aufbau, pfad):
    port, wlan, _ = aufbau
    status, _, kopf = anfrage(port, "GET", pfad)
    assert status == 200 and "Location" not in kopf
    assert kopf["Set-Cookie"].startswith(f"{diagnose.SITZUNG_COOKIE}=")
    assert kopf["Set-Cookie"].split("; ", 1)[1] == diagnose.SITZUNG_ATTRIBUTE
    assert wlan.zustand_aufrufe() >= 1
    assert anfrage(port, "GET", pfad, cookie=cookie(kopf))[0] == 200


def test_die_seite_traegt_das_csrf_token_der_neuen_sitzung(aufbau):
    port, wlan, _ = aufbau
    sitzung, token = _wlan_seite(port)
    assert wlan_wahl(port, sitzung, token) == 200
    assert ("speichern", "Haus") in wlan.aufrufe


@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_ohne_cookie_gibt_es_nie_eine_umleitung_auf_sich_selbst(aufbau, pfad):
    """Eine Captive-Umleitung ist cross-site: WebKit und Firefox schicken SameSite=Strict dann nicht. Jede Antwort
    muss ohne Cookie die Seite sein, sonst liefe die Kette im Kreis."""
    port, _, _ = aufbau
    for _ in range(25):
        status, _, kopf = anfrage(port, "GET", pfad)
        assert status == 200 and "Location" not in kopf


def test_fremde_seitenaufrufe_verdraengen_die_sitzung_erst_am_limit_des_topfs(aufbau):
    """Der Topf haelt HOTSPOT_SITZUNG_MAX Sitzungen, je Adresse eine: Browser A bleibt gueltig, solange hoechstens
    MAX - 1 andere Adressen eine Sitzung anlegen; die naechste verdraengt ihn."""
    port, _, _ = aufbau
    a, token = _wlan_seite(port)
    andere = [f"127.0.0.{21 + i}" for i in range(anmeldung.HOTSPOT_SITZUNG_MAX)]
    for adresse in andere[:-1]:
        assert anfrage(port, "GET", "/", von=adresse)[0] == 200
    assert wlan_wahl(port, a, token) == 200
    anfrage(port, "GET", "/", von=andere[-1])
    assert wlan_wahl(port, a, token) == 401


def test_ohne_passwort_laeuft_der_ganze_weg_der_wlan_wahl(aufbau):
    port, wlan, _ = aufbau
    sitzung = sitzung_holen(port, pfad="/wlan")
    sitzung, token = _wlan_seite(port, sitzung=sitzung)
    assert wlan_wahl(port, sitzung, token) == 200
    assert ("speichern", "Haus") in wlan.aufrufe


def test_eine_abgewiesene_wlan_eingabe_ohne_sitzung_im_hotspot_gibt_eine_neue_sitzung_mit_der_formularseite(aufbau):
    """Das Handy hat das Cookie verloren (Captive-Fenster): statt leerer Antwort eine Seite mit Grund, neuer Sitzung und
    Formular; mit deren Cookie und Token laeuft die Eingabe durch."""
    port, wlan, _ = aufbau
    status, seite, kopf = anfrage(port, "POST", "/wlan", felder={"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"})
    assert status == 401 and kopf["Content-Type"].startswith("text/html")
    assert "<form" in seite and "geheim123" not in seite
    assert wlan.wirkungen() == []
    assert wlan_wahl(port, cookie(kopf), csrf(seite), passwort="geheim123") == 200
    assert ("speichern", "Haus") in wlan.aufrufe


@pytest.mark.parametrize("von", AUSSERHALB)
def test_eine_abgewiesene_wlan_eingabe_ausserhalb_des_bereichs_bekommt_keine_antwort(aufbau, von):
    port, wlan, _ = aufbau
    assert keine_antwort(port, "POST", "/wlan", von=von, felder={"csrf": "alt", "ssid": "a", "passwort": "geheim123"})
    assert wlan.wirkungen() == []


@pytest.mark.parametrize("fremd", [{"Origin": "http://fremd.example"}, {"Origin": "null"},
                                   {"Sec-Fetch-Site": "cross-site"}], ids=["origin", "origin-null", "sec-fetch-site"])
def test_eine_abgewiesene_wlan_eingabe_mit_fremdem_ursprung_ohne_cookie_bekommt_keine_sitzung(aufbau, fremd):
    """Der Beitritt zu einer Hotspot-Sitzung gilt nur ohne fremden Ursprung: die Abweisung bleibt eine Meldung ohne
    Cookie und ohne Formular."""
    port, wlan, _ = aufbau
    status, seite, kopf = anfrage(port, "POST", "/wlan", kopf=fremd,
                                  felder={"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"})
    assert status == 401 and "Set-Cookie" not in kopf and "<form" not in seite and "geheim123" not in seite
    assert wlan.wirkungen() == []


def test_abgewiesene_wlan_eingaben_werden_je_grund_hoechstens_einmal_je_minute_ins_journal_geschrieben(monkeypatch, caplog):
    uhr = [1000.0]
    caplog.set_level("INFO", logger=diagnose.logger.name)
    felder = {"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"}

    def zeilen():
        return [r.getMessage() for r in caplog.records if "abgewiesen" in r.getMessage()]

    with hotspot_server(monkeypatch, jetzt=lambda: uhr[0]) as (port, _, _):
        for _ in range(3):
            assert anfrage(port, "POST", "/wlan", felder=felder)[0] == 401  # Grund "sitzung", ohne Cookie
        assert zeilen() == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 1x)"]
        sitzung = sitzung_holen(port, pfad="/wlan")
        assert anfrage(port, "POST", "/wlan", cookie=sitzung, felder=felder)[0] == 403  # anderer Grund (falsches Token)
        assert zeilen() == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 1x)",
                            "Geraeteseite: WLAN-Eingabe abgewiesen (herkunft, 1x)"]
        uhr[0] += 59.0
        anfrage(port, "POST", "/wlan", felder=felder)
        assert len(zeilen()) == 2
        uhr[0] += 1.0
        anfrage(port, "POST", "/wlan", felder=felder)
    assert zeilen()[2:] == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 4x)"]
    assert not any(IM_BEREICH in z or "geheim123" in z or "alt" in z.split("(")[1] for z in zeilen())


# --- das Laden der Seite aus dem Captive-Fenster und fremde Aufrufe ---

@pytest.mark.parametrize("herkunft", ["cross-site", "same-site", "none"])
@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_das_laden_der_seite_im_hotspot_gilt_auch_als_fremder_aufruf(aufbau, herkunft, pfad):
    """Das Captive-Fenster von Android und iOS ruft die Seite aus der Umleitung mit `Sec-Fetch-Site: cross-site` ab: im
    offenen Hotspot bekommt auch dieser GET die Seite samt Sitzung (die Seite selbst ist ohne Token wertlos)."""
    port, _, _ = aufbau
    status, _, kopf = anfrage(port, "GET", pfad, kopf={"Sec-Fetch-Site": herkunft, "Sec-Fetch-Mode": "navigate"})
    assert status == 200 and "Set-Cookie" in kopf
    status, seite, _ = anfrage(port, "GET", "/wlan", kopf={"Sec-Fetch-Site": herkunft}, cookie=cookie(kopf))
    assert status == 200 and csrf(seite)


@pytest.mark.parametrize("herkunft", ["cross-site", "same-site"])
def test_die_ausnahme_fuers_laden_gilt_nur_im_offenen_hotspot(aufbau, herkunft):
    """Ausserhalb des DHCP-Bereichs (Hausnetz) und ohne offenen Hotspot bekommt der fremde Aufruf keine Antwort."""
    port, wlan, _ = aufbau
    kopf = {"Sec-Fetch-Site": herkunft, "Sec-Fetch-Mode": "navigate"}
    for von in AUSSERHALB:
        for pfad in ("/", "/wlan"):
            assert keine_antwort(port, "GET", pfad, von=von, kopf=kopf), (von, pfad)
    wlan.aktiv = False
    for pfad in ("/", "/wlan"):
        assert keine_antwort(port, "GET", pfad, kopf=kopf), pfad
    wlan.aktiv, wlan.funk = True, "wlan"
    assert keine_antwort(port, "GET", "/", kopf=kopf)
    wlan.funk = "hotspot"  # Gegenprobe: im offenen Hotspot bekommt derselbe Aufruf die Seite
    assert anfrage(port, "GET", "/", kopf=kopf)[0] == 200


@pytest.mark.parametrize("modus", ["cors", "no-cors", "websocket"])
def test_ein_unterressourcen_abruf_einer_fremden_seite_bekommt_keine_sitzung(aufbau, modus):
    """Nur das Laden der Seite (Navigation) ist ausgenommen, nicht ein Abruf aus einer fremden Seite heraus."""
    port, _, _ = aufbau
    status, text, kopf = anfrage(port, "GET", "/", kopf={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": modus})
    assert status == 403 and "Set-Cookie" not in kopf and "<table" not in text


@pytest.mark.parametrize("ziel", ["iframe", "frame", "embed", "object"])
def test_eine_navigation_in_einem_fremden_rahmen_bekommt_keine_sitzung(aufbau, ziel):
    """Ein Rahmen einer fremden Seite navigiert auch (Mode navigate), ist aber kein Dokument: sonst legte jeder Aufruf eine
    Sitzung an und verdraengte die des Kunden. Gegenprobe: das Dokument selbst bekommt sie."""
    port, _, _ = aufbau
    fremd = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    status, text, kopf = anfrage(port, "GET", "/", kopf={**fremd, "Sec-Fetch-Dest": ziel})
    assert status == 403 and "Set-Cookie" not in kopf and "<table" not in text
    status, _, kopf = anfrage(port, "GET", "/", kopf={**fremd, "Sec-Fetch-Dest": "document"})
    assert status == 200 and "Set-Cookie" in kopf


def test_ein_absenden_aus_fremder_seite_bleibt_abgewiesen_auch_mit_der_sitzung_des_captive_fensters(aufbau):
    port, wlan, _ = aufbau
    fremd = {"Sec-Fetch-Site": "cross-site"}
    status, seite, kopf = anfrage(port, "GET", "/wlan", kopf=fremd)
    assert status == 200
    felder = {"csrf": csrf(seite), "ssid": "Haus", "passwort": "geheim123"}
    status, _, _ = anfrage(port, "POST", "/wlan", cookie=cookie(kopf), felder=felder, kopf=fremd)
    assert status == 403 and wlan.wirkungen() == []
    status, _, kopf2 = anfrage(port, "POST", "/wlan", felder=felder, kopf=fremd)  # ohne Cookie: keine neue Sitzung
    assert status == 401 and "Set-Cookie" not in kopf2 and wlan.wirkungen() == []
    status, _, _ = anfrage(port, "POST", "/wlan", cookie=cookie(kopf), felder=felder)  # Gegenprobe: eigener Ursprung
    assert status == 200 and ("speichern", "Haus") in wlan.aufrufe


# --- die Bindung an die Adresse ---

def test_sitzung_ist_an_die_adresse_gebunden(aufbau):
    port, _, _ = aufbau
    sitzung, token = _wlan_seite(port, von=IM_BEREICH)
    assert wlan_wahl(port, sitzung, token, von=ZWEITER) == 401  # das richtige Cookie und Token, von der falschen Adresse
    status, _, kopf = anfrage(port, "GET", "/", von=ZWEITER, cookie=sitzung)  # ein fremdes Cookie zaehlt nicht:
    assert status == 200 and cookie(kopf) != sitzung  # der zweite Client bekommt eine eigene Sitzung
    assert wlan_wahl(port, sitzung, token, von=IM_BEREICH) == 200


def test_bereichsgrenzen_gehoeren_zum_bereich(aufbau):
    port, _, _ = aufbau
    for von in ("127.0.0.10", "127.0.0.50"):
        status, _, kopf = anfrage(port, "GET", "/", von=von)
        assert status == 200 and "Set-Cookie" in kopf


# --- der Funk entscheidet bei jeder Anfrage neu ---

def test_nach_dem_wechsel_des_funks_antwortet_die_seite_auch_auf_derselben_verbindung_nicht_mehr(aufbau):
    port, wlan, _ = aufbau
    sitzung = sitzung_holen(port)
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5, source_address=(IM_BEREICH, 0))
    try:
        assert anfrage(port, "GET", "/", cookie=sitzung, verbindung=verbindung)[0] == 200
        wlan.funk = "wlan"  # das Geraet ist jetzt im Hausnetz; die Verbindung ist noch offen (Keep-alive)
        with pytest.raises((ConnectionError, http.client.BadStatusLine)):
            anfrage(port, "GET", "/", cookie=sitzung, verbindung=verbindung)
    finally:
        verbindung.close()
    assert keine_antwort(port, "GET", "/", von=IM_BEREICH, cookie=sitzung)
    wlan.funk = "hotspot"
    assert anfrage(port, "GET", "/", cookie=sitzung)[0] == 200


def test_eine_hotspot_sitzung_wirkt_nur_solange_das_ist_stimmt(aufbau):
    port, wlan, _ = aufbau
    sitzung, token = _wlan_seite(port)
    wlan.aktiv = False  # der Funk meldet weiter `hotspot`, aber hostapd oder die Tabelle sind weg
    assert keine_antwort(port, "POST", "/wlan", von=IM_BEREICH, cookie=sitzung,
                         felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert wlan.wirkungen() == []
    wlan.aktiv = True
    assert wlan_wahl(port, sitzung, token) == 200


def test_host_nicht_erreichbar_macht_eine_sitzung_wirkungslos(aufbau):
    port, wlan, _ = aufbau
    sitzung, token = _wlan_seite(port)
    wlan.ok = False
    assert keine_antwort(port, "POST", "/wlan", von=IM_BEREICH, cookie=sitzung,
                         felder={"csrf": token, "ssid": "Haus", "passwort": "geheim"})
    assert wlan.wirkungen() == []


# --- die Toepfe ---

def test_hotspot_sitzungen_verdraengen_die_aelteste_erst_am_limit(aufbau):
    port, _, _ = aufbau
    erste, token = _wlan_seite(port)
    for i in range(anmeldung.HOTSPOT_SITZUNG_MAX):
        sitzung_holen(port, von=f"127.0.0.{21 + i}")
    assert wlan_wahl(port, erste, token) == 401  # die aelteste Hotspot-Sitzung ist verdraengt


# --- der Zaehler der Captive-Umleitungen ---

def test_captive_umleitungen_werden_hoechstens_einmal_je_minute_gezaehlt(monkeypatch, caplog):
    uhr = [1000.0]
    caplog.set_level("INFO", logger=diagnose.logger.name)

    def zeilen():
        return [r.getMessage() for r in caplog.records if "Erkennungsabfragen" in r.getMessage()]

    with hotspot_server(monkeypatch, jetzt=lambda: uhr[0]) as (port, _, _):
        for _ in range(3):
            status, _, kopf = anfrage(port, "GET", "/hotspot-detect.html", kopf={"Host": "captive.apple.com"})
            assert (status, kopf["Location"]) == (302, diagnose.UMLEITUNG)
        assert zeilen() == ["Hotspot: 1 Erkennungsabfragen umgeleitet"]
        uhr[0] += 59.0
        anfrage(port, "GET", "/", kopf={"Host": "captive.apple.com"})
        assert len(zeilen()) == 1
        uhr[0] += 1.0
        anfrage(port, "GET", "/", kopf={"Host": "captive.apple.com"})
    assert zeilen() == ["Hotspot: 1 Erkennungsabfragen umgeleitet", "Hotspot: 4 Erkennungsabfragen umgeleitet"]
    assert not any(IM_BEREICH in z or "captive" in z or "hotspot-detect" in z for z in zeilen())
