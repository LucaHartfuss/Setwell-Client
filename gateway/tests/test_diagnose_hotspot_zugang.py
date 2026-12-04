"""Geraeteseite im offenen Hotspot ohne zweite Anmeldung: der Beitritt zum Hotspot verlangte schon das Passwort vom
Etikett. Eine Sitzung gibt es nur fuer GET auf Seiten und mit der Antwort auf eine abgewiesene WLAN-Eingabe (ohne
fremden Ursprung), nur an eine Adresse im DHCP-Bereich des Hotspots, nur solange
der Host jetzt den Hotspot-Funk meldet, und sie gilt nur fuer genau diese Adresse. Im LAN bleibt die Passwort-Anmeldung.
Die Clients binden ihre Quelladresse an Loopback-Adressen (127.0.0.x); der DHCP-Bereich ist dafuer umgestellt."""
import http.client
import ipaddress
import re
import urllib.parse
from pathlib import Path

import pytest

from smartheat_gateway import anmeldung, diagnose
from smartheat_gateway.anmeldung import Zugang
from smartheat_gateway.diagnose import start_server
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis, HostZustand

HOST = "127.0.0.1"
IM_BEREICH = "127.0.0.20"
ZWEITER = "127.0.0.21"
AUSSERHALB = ("127.0.0.1", "127.0.0.9", "127.0.0.51", "127.0.0.200")  # unter, vor, hinter dem Bereich, Hausnetz
BASIS = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "device_state": "nicht_uebernommen", "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None,
    "zigbee_stick": True, "host": {}, "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}


class FakeWlan:
    """Der Host: meldet auf `zustand()` den eingestellten Funk (oder Fehler, oder wirft) und zeichnet alle Aufrufe auf."""

    def __init__(self) -> None:
        self.aufrufe: list[tuple] = []
        self.funk: str | None = "hotspot"
        self.aktiv: bool | None = True  # das Ist des Hosts (None: das Feld fehlt, die Klasse nimmt dann False)
        self.ok = True
        self.wirft = False

    def _ergebnis(self) -> Ergebnis:
        if self.ok:
            return Ergebnis(True, None, HostZustand(("Haus",), self.funk, None, False, bool(self.aktiv)))
        return Ergebnis(False, "host_nicht_erreichbar", LEERER_ZUSTAND)

    def zustand(self) -> Ergebnis:
        self.aufrufe.append(("zustand",))
        if self.wirft:
            raise OSError("Host weg")
        return self._ergebnis()

    def scan(self) -> Ergebnis:
        self.aufrufe.append(("scan",))
        return self._ergebnis()

    def speichern(self, ssid, passwort):
        self.aufrufe.append(("speichern", ssid))
        return self._ergebnis()

    def verbinden(self) -> Ergebnis:
        self.aufrufe.append(("verbinden",))
        return self._ergebnis()

    def zustand_aufrufe(self) -> int:
        return self.aufrufe.count(("zustand",))


@pytest.fixture
def aufbau(monkeypatch):
    """(port, wlan, zugang): Hotspot-Bereich 127.0.0.10 bis .50, Hotspot-Netz fuer die WLAN-Seite offen."""
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.10"))
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.50"))
    monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: True)
    wlan = FakeWlan()
    zugang = Zugang(Path("/gibt/es/nicht/werk.json"))
    server = start_server(0, lambda: BASIS, zugang=zugang, wlan=wlan)
    yield server.server_address[1], wlan, zugang
    server.shutdown()
    server.server_close()


def _anfrage(port, methode, pfad, *, von=IM_BEREICH, cookie=None, felder=None, kopf=None, verbindung=None):
    eigene = verbindung is None
    verbindung = verbindung or http.client.HTTPConnection(HOST, port, timeout=5, source_address=(von, 0))
    try:
        kopfzeilen = {"Host": HOST, **({"Cookie": cookie} if cookie else {})}
        body = None
        if felder is not None:
            body = urllib.parse.urlencode(felder).encode()
            kopfzeilen["Content-Type"] = "application/x-www-form-urlencoded"
            kopfzeilen["Origin"] = f"http://{HOST}"
        verbindung.request(methode, pfad, body=body, headers={**kopfzeilen, **(kopf or {})})
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read().decode(), antwort.headers
    finally:
        if eigene:
            verbindung.close()


def _cookie(antwort_kopf) -> str:
    return antwort_kopf["Set-Cookie"].split(";")[0]


def _sitzung_holen(port, von=IM_BEREICH, pfad="/") -> str:
    status, _, kopf = _anfrage(port, "GET", pfad, von=von)
    assert status == 200  # die Sitzung kommt mit der Seite, nie per Umleitung
    return _cookie(kopf)


def _csrf(seite: str) -> str:
    treffer = re.search(r'name="csrf" value="([^"]+)"', seite)
    assert treffer
    return treffer.group(1)


def _fremd(port, cookie, von) -> list[int]:
    """Statuscodes von GET auf einen unbekannten Pfad (gueltig: 404; ungueltig: 303 zur Anmeldung, nie eine Sitzung),
    POST auf den frueheren Pfad /code (gueltig: 404; ungueltige Sitzung: 401) und POST /wlan ohne gueltiges CSRF-Token
    (gueltig: 403; ungueltige Sitzung: 401)."""
    return [_anfrage(port, "GET", "/gibt-es-nicht", von=von, cookie=cookie)[0],
            _anfrage(port, "POST", "/code", von=von, cookie=cookie, felder={"csrf": "x"})[0],
            _anfrage(port, "POST", "/wlan", von=von, cookie=cookie, felder={"csrf": "x", "ssid": "a", "passwort": "b"})[0]]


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
    status, text, kopf = _anfrage(port, "GET", pfad)
    assert status == 200 and "Location" not in kopf
    assert kopf["Set-Cookie"].startswith(f"{diagnose.SITZUNG_COOKIE}=")
    assert kopf["Set-Cookie"].split("; ", 1)[1] == diagnose.SITZUNG_ATTRIBUTE
    assert 'name="passwort"' not in text or pfad == "/wlan"  # nicht die Anmeldeseite (die WLAN-Seite hat ein WLAN-Passwort)
    assert wlan.zustand_aufrufe() >= 1
    assert _anfrage(port, "GET", pfad, cookie=_cookie(kopf))[0] == 200


def test_die_seite_traegt_das_csrf_token_der_neuen_sitzung(aufbau):
    port, wlan, _ = aufbau
    status, seite, kopf = _anfrage(port, "GET", "/wlan")
    assert status == 200
    status, _, _ = _anfrage(port, "POST", "/wlan", cookie=_cookie(kopf),
                            felder={"csrf": _csrf(seite), "ssid": "Haus", "passwort": "geheim"})
    assert status == 200
    assert ("speichern", "Haus") in wlan.aufrufe


def test_anmelden_im_hotspot_leitet_ohne_sitzung_auf_die_startseite(aufbau):
    port, _, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/anmelden")
    assert (status, kopf["Location"], "Set-Cookie" in kopf) == (303, "/", False)


@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_ohne_cookie_gibt_es_nie_eine_umleitung_auf_sich_selbst(aufbau, pfad):
    """Eine Captive-Umleitung ist cross-site: WebKit und Firefox schicken SameSite=Strict dann nicht. Jede Antwort
    muss ohne Cookie die Seite sein, sonst liefe die Kette im Kreis."""
    port, _, _ = aufbau
    for _ in range(25):
        status, _, kopf = _anfrage(port, "GET", pfad)
        assert status == 200 and "Location" not in kopf


def test_fremde_seitenaufrufe_verdraengen_die_sitzung_erst_am_limit_des_topfs(aufbau):
    """Der Topf haelt HOTSPOT_SITZUNG_MAX Sitzungen: Browser A bleibt gueltig, solange zwischen seinem GET und dem POST
    hoechstens MAX - 1 Seitenaufrufe ohne Cookie liegen (jeder legt eine Sitzung an); der naechste verdraengt ihn."""
    port, wlan, _ = aufbau
    _, seite, kopf = _anfrage(port, "GET", "/wlan")
    a, felder = _cookie(kopf), {"csrf": _csrf(seite), "ssid": "Haus", "passwort": "geheim"}
    for _ in range(anmeldung.HOTSPOT_SITZUNG_MAX - 1):
        assert _anfrage(port, "GET", "/")[0] == 200
    assert _anfrage(port, "POST", "/wlan", cookie=a, felder=felder)[0] == 200
    for _ in range(anmeldung.HOTSPOT_SITZUNG_MAX):
        _anfrage(port, "GET", "/")
    assert _anfrage(port, "POST", "/wlan", cookie=a, felder=felder)[0] == 401


def test_ohne_passwort_laeuft_der_ganze_weg_der_wlan_wahl(aufbau):
    port, wlan, _ = aufbau
    cookie = _sitzung_holen(port, pfad="/wlan")
    status, seite, _ = _anfrage(port, "GET", "/wlan", cookie=cookie)
    assert status == 200
    status, _, _ = _anfrage(port, "POST", "/wlan", cookie=cookie,
                            felder={"csrf": _csrf(seite), "ssid": "Haus", "passwort": "geheim"})
    assert status == 200
    assert ("speichern", "Haus") in wlan.aufrufe


def test_eine_abgewiesene_wlan_eingabe_ohne_sitzung_im_hotspot_gibt_eine_neue_sitzung_mit_der_formularseite(aufbau):
    """Das Handy hat das Cookie verloren (Captive-Fenster): statt leerer Antwort eine Seite mit Grund, neuer Sitzung und
    Formular; mit deren Cookie und Token laeuft die Eingabe durch."""
    port, wlan, _ = aufbau
    status, seite, kopf = _anfrage(port, "POST", "/wlan", felder={"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"})
    assert status == 401 and kopf["Content-Type"].startswith("text/html")
    assert "<form" in seite and "geheim123" not in seite
    assert [a for a in wlan.aufrufe if a[0] != "zustand"] == []
    status, _, _ = _anfrage(port, "POST", "/wlan", cookie=_cookie(kopf),
                            felder={"csrf": _csrf(seite), "ssid": "Haus", "passwort": "geheim123"})
    assert status == 200 and ("speichern", "Haus") in wlan.aufrufe


def test_eine_abgewiesene_wlan_eingabe_ausserhalb_des_bereichs_bekommt_keine_sitzung(aufbau):
    port, _, _ = aufbau
    status, seite, kopf = _anfrage(port, "POST", "/wlan", von=AUSSERHALB[0], felder={"csrf": "alt", "ssid": "a",
                                                                                    "passwort": "geheim123"})
    assert status == 401 and "<form" not in seite and "Set-Cookie" not in kopf


@pytest.mark.parametrize("fremd", [{"Origin": "http://fremd.example"}, {"Origin": "null"},
                                   {"Sec-Fetch-Site": "cross-site"}], ids=["origin", "origin-null", "sec-fetch-site"])
def test_eine_abgewiesene_wlan_eingabe_mit_fremdem_ursprung_ohne_cookie_bekommt_keine_sitzung(aufbau, fremd):
    """Der Beitritt zu einer Hotspot-Sitzung gilt nur ohne fremden Ursprung: die Abweisung bleibt eine Meldung ohne
    Cookie und ohne Formular."""
    port, wlan, _ = aufbau
    status, seite, kopf = _anfrage(port, "POST", "/wlan", kopf=fremd,
                                   felder={"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"})
    assert status == 401 and "Set-Cookie" not in kopf and "<form" not in seite and "geheim123" not in seite
    assert [a for a in wlan.aufrufe if a[0] != "zustand"] == []


def test_abgewiesene_wlan_eingaben_werden_je_grund_hoechstens_einmal_je_minute_ins_journal_geschrieben(monkeypatch, caplog):
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.10"))
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.50"))
    monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: True)
    uhr = [1000.0]
    server = start_server(0, lambda: BASIS, zugang=Zugang(Path("/gibt/es/nicht/werk.json")), wlan=FakeWlan(),
                          jetzt=lambda: uhr[0])
    port = server.server_address[1]
    caplog.set_level("INFO", logger=diagnose.logger.name)
    felder = {"csrf": "alt", "ssid": "Haus", "passwort": "geheim123"}

    def zeilen():
        return [r.getMessage() for r in caplog.records if "abgewiesen" in r.getMessage()]

    try:
        for _ in range(3):
            assert _anfrage(port, "POST", "/wlan", felder=felder)[0] == 401  # Grund "sitzung", ohne Cookie
        assert zeilen() == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 1x)"]
        cookie = _sitzung_holen(port, pfad="/wlan")
        assert _anfrage(port, "POST", "/wlan", cookie=cookie, felder=felder)[0] == 403  # anderer Grund (Cookie, falsches Token)
        assert zeilen() == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 1x)",
                            "Geraeteseite: WLAN-Eingabe abgewiesen (herkunft, 1x)"]
        uhr[0] += 59.0
        _anfrage(port, "POST", "/wlan", felder=felder)
        assert len(zeilen()) == 2
        uhr[0] += 1.0
        _anfrage(port, "POST", "/wlan", felder=felder)
    finally:
        server.shutdown()
        server.server_close()
    assert zeilen()[2:] == ["Geraeteseite: WLAN-Eingabe abgewiesen (sitzung, 4x)"]
    assert not any(IM_BEREICH in z or "geheim123" in z or "alt" in z.split("(")[1] for z in zeilen())


def test_sitzung_ist_an_die_adresse_gebunden(aufbau):
    port, _, _ = aufbau
    cookie = _sitzung_holen(port, von=IM_BEREICH)
    assert _fremd(port, cookie, IM_BEREICH)[0] == 404
    assert _fremd(port, cookie, ZWEITER) == [303, 401, 401]
    status, _, kopf = _anfrage(port, "GET", "/", von=ZWEITER, cookie=cookie)  # ein fremdes Cookie zaehlt nicht:
    assert status == 200 and _cookie(kopf) != cookie  # der zweite Client bekommt eine eigene Sitzung


def test_gebundene_sitzung_ist_auch_fuer_post_nur_fuer_ihre_adresse_gueltig(aufbau):
    port, _, _ = aufbau
    cookie = _sitzung_holen(port, von=IM_BEREICH)
    _, seite, _ = _anfrage(port, "GET", "/wlan", von=IM_BEREICH, cookie=cookie)
    csrf = _csrf(seite)  # das richtige Token, aber von der falschen Adresse
    assert _anfrage(port, "POST", "/code", von=ZWEITER, cookie=cookie, felder={"csrf": csrf})[0] == 401
    felder = {"csrf": csrf, "ssid": "Haus", "passwort": "geheim"}
    assert _anfrage(port, "POST", "/wlan", von=ZWEITER, cookie=cookie, felder=felder)[0] == 401
    assert _anfrage(port, "POST", "/wlan", von=IM_BEREICH, cookie=cookie, felder=felder)[0] == 200


@pytest.mark.parametrize("von", AUSSERHALB)
def test_ausserhalb_des_dhcp_bereichs_braucht_es_das_passwort(aufbau, von):
    port, wlan, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/", von=von)
    assert (status, kopf["Location"], kopf.get("Set-Cookie")) == (303, "/anmelden", None)
    assert _anfrage(port, "GET", "/wlan", von=von)[2].get("Set-Cookie") is None
    status, _, kopf = _anfrage(port, "GET", "/anmelden", von=von)
    assert (status, kopf.get("Set-Cookie")) == (200, None)  # die Anmeldeseite, nie eine Sitzung ohne Passwort
    assert wlan.zustand_aufrufe() == 0  # ein Client im LAN loest keinen Host-Aufruf aus


def test_bereichsgrenzen_gehoeren_zum_bereich(aufbau):
    port, _, _ = aufbau
    for von in ("127.0.0.10", "127.0.0.50"):
        status, _, kopf = _anfrage(port, "GET", "/", von=von)
        assert status == 200 and "Set-Cookie" in kopf


@pytest.mark.parametrize("zustand", ["anderer_funk", "kein_funk", "nicht_ok", "ausnahme"])
def test_ohne_hotspot_funk_braucht_es_das_passwort(aufbau, zustand):
    port, wlan, _ = aufbau
    if zustand == "anderer_funk":
        wlan.funk = "wlan"
    elif zustand == "kein_funk":
        wlan.funk = None
    elif zustand == "nicht_ok":
        wlan.ok, wlan.funk = False, "hotspot"
    else:
        wlan.wirft = True
    status, _, kopf = _anfrage(port, "GET", "/")
    assert (status, kopf["Location"], "Set-Cookie" in kopf) == (303, "/anmelden", False)


def test_nach_dem_wechsel_des_funks_ist_die_sitzung_ungueltig_auch_auf_derselben_verbindung(aufbau):
    port, wlan, _ = aufbau
    cookie = _sitzung_holen(port)
    verbindung = http.client.HTTPConnection(HOST, port, timeout=5, source_address=(IM_BEREICH, 0))
    try:
        assert _anfrage(port, "GET", "/gibt-es-nicht", cookie=cookie, verbindung=verbindung)[0] == 404
        wlan.funk = "wlan"  # das Geraet ist jetzt im Hausnetz; die Verbindung ist noch offen (Keep-alive)
        assert _anfrage(port, "GET", "/gibt-es-nicht", cookie=cookie, verbindung=verbindung)[0] == 303
        assert _anfrage(port, "GET", "/", cookie=cookie, verbindung=verbindung)[2]["Location"] == "/anmelden"
    finally:
        verbindung.close()
    assert _fremd(port, cookie, IM_BEREICH) == [303, 401, 401]
    wlan.funk = "hotspot"
    assert _fremd(port, cookie, IM_BEREICH)[0] == 404  # der Funk entscheidet bei jeder Anfrage neu


def test_soll_hotspot_ohne_ist_braucht_es_das_passwort(aufbau):
    """Das Soll `hotspot` allein genuegt nicht: ist der Hotspot nicht wirklich offen (Oeffnen gescheitert, Absender-Sperre
    fehlt, wlan0 haengt im Hausnetz), gibt die Seite keine Sitzung ohne Passwort aus."""
    port, wlan, _ = aufbau
    wlan.funk, wlan.aktiv = "hotspot", False
    status, _, kopf = _anfrage(port, "GET", "/")
    assert (status, kopf["Location"], "Set-Cookie" in kopf) == (303, "/anmelden", False)
    assert wlan.zustand_aufrufe() >= 1  # der Host wurde gefragt, die Antwort reichte nicht


def test_eine_hotspot_sitzung_ist_ungueltig_sobald_das_ist_kippt(aufbau):
    port, wlan, _ = aufbau
    cookie = _sitzung_holen(port)
    assert _fremd(port, cookie, IM_BEREICH)[0] == 404
    wlan.aktiv = False  # der Funk meldet weiter `hotspot`, aber hostapd oder die Tabelle sind weg
    assert _fremd(port, cookie, IM_BEREICH) == [303, 401, 401]
    wlan.aktiv = True
    assert _fremd(port, cookie, IM_BEREICH)[0] == 404


def test_fehlendes_ist_feld_zaehlt_als_falsch(aufbau):
    port, wlan, _ = aufbau
    wlan.aktiv = None
    status, _, kopf = _anfrage(port, "GET", "/")
    assert (status, kopf["Location"], "Set-Cookie" in kopf) == (303, "/anmelden", False)


def test_host_nicht_erreichbar_macht_eine_sitzung_ungueltig(aufbau):
    port, wlan, _ = aufbau
    cookie = _sitzung_holen(port)
    wlan.ok = False
    assert _fremd(port, cookie, IM_BEREICH) == [303, 401, 401]


# --- was keine Sitzung ausgibt ---

def _ohne_sitzung(antwort) -> bool:
    return "Set-Cookie" not in antwort[2]


def test_healthz_404_und_post_geben_keine_sitzung(aufbau):
    port, _, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/healthz")
    assert status == 401 and _ohne_sitzung((status, "", kopf))
    status, _, kopf = _anfrage(port, "GET", "/gibt-es-nicht")
    assert status == 303 and kopf["Location"] == "/anmelden" and _ohne_sitzung((status, "", kopf))
    for pfad in ("/", "/anmelden", "/code"):  # POST /wlan: die abgewiesene Eingabe bringt eine Sitzung mit (eigener Test)
        antwort = _anfrage(port, "POST", pfad, felder={"csrf": "x", "passwort": "falsch"})
        assert antwort[0] in (401, 429, 503) and _ohne_sitzung(antwort), pfad


@pytest.mark.parametrize("herkunft", ["cross-site", "same-site", "none"])
@pytest.mark.parametrize("pfad", ["/", "/wlan"])
def test_das_laden_der_seite_im_hotspot_gilt_auch_als_fremder_aufruf(aufbau, herkunft, pfad):
    """Das Captive-Fenster von Android und iOS ruft die Seite aus der Umleitung mit `Sec-Fetch-Site: cross-site` ab: im
    offenen Hotspot bekommt auch dieser GET die Seite samt Sitzung (die Seite selbst ist ohne Token wertlos)."""
    port, _, _ = aufbau
    status, seite, kopf = _anfrage(port, "GET", pfad, kopf={"Sec-Fetch-Site": herkunft, "Sec-Fetch-Mode": "navigate"})
    assert status == 200 and "Set-Cookie" in kopf
    assert _csrf(_anfrage(port, "GET", "/wlan", kopf={"Sec-Fetch-Site": herkunft}, cookie=_cookie(kopf))[1])


@pytest.mark.parametrize("herkunft", ["cross-site", "same-site"])
def test_die_ausnahme_fuers_laden_gilt_nur_im_offenen_hotspot(aufbau, herkunft):
    """Ausserhalb des DHCP-Bereichs (Hausnetz) und ohne offenen Hotspot bleibt der fremde Aufruf ohne Sitzung."""
    port, wlan, _ = aufbau
    kopf = {"Sec-Fetch-Site": herkunft}
    for von in AUSSERHALB:
        for pfad in ("/", "/wlan"):
            status, _, antwort = _anfrage(port, "GET", pfad, von=von, kopf=kopf)
            assert (status, antwort["Location"], "Set-Cookie" in antwort) == (303, "/anmelden", False), (von, pfad)
    wlan.aktiv = False
    for pfad in ("/", "/wlan"):
        status, _, antwort = _anfrage(port, "GET", pfad, kopf=kopf)
        assert (status, antwort["Location"], "Set-Cookie" in antwort) == (303, "/anmelden", False), pfad
    wlan.aktiv, wlan.funk = True, "heim"
    status, _, antwort = _anfrage(port, "GET", "/", kopf=kopf)
    assert (status, antwort["Location"], "Set-Cookie" in antwort) == (303, "/anmelden", False)


@pytest.mark.parametrize("modus", ["cors", "no-cors", "websocket"])
def test_ein_unterressourcen_abruf_einer_fremden_seite_bekommt_keine_sitzung(aufbau, modus):
    """Nur das Laden der Seite (Navigation) ist ausgenommen, nicht ein Abruf aus einer fremden Seite heraus."""
    port, _, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/", kopf={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": modus})
    assert status == 303 and "Set-Cookie" not in kopf


@pytest.mark.parametrize("ziel", ["iframe", "frame", "embed", "object"])
def test_eine_navigation_in_einem_fremden_rahmen_bekommt_keine_sitzung(aufbau, ziel):
    """Ein Rahmen einer fremden Seite navigiert auch (Mode navigate), ist aber kein Dokument: sonst legte jeder Aufruf eine
    Sitzung an und verdraengte die des Kunden. Gegenprobe: das Dokument selbst bekommt sie."""
    port, _, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/", kopf={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                                       "Sec-Fetch-Dest": ziel})
    assert status == 303 and "Set-Cookie" not in kopf
    status, _, kopf = _anfrage(port, "GET", "/", kopf={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                                       "Sec-Fetch-Dest": "document"})
    assert status == 200 and "Set-Cookie" in kopf


def test_ein_absenden_aus_fremder_seite_bleibt_abgewiesen_auch_mit_der_sitzung_des_captive_fensters(aufbau):
    port, wlan, _ = aufbau
    fremd = {"Sec-Fetch-Site": "cross-site"}
    status, seite, kopf = _anfrage(port, "GET", "/wlan", kopf=fremd)
    assert status == 200
    felder = {"csrf": _csrf(seite), "ssid": "Haus", "passwort": "geheim123"}
    status, _, _ = _anfrage(port, "POST", "/wlan", cookie=_cookie(kopf), felder=felder, kopf=fremd)
    assert status == 403 and [a for a in wlan.aufrufe if a[0] not in ("zustand", "scan")] == []
    status, _, kopf2 = _anfrage(port, "POST", "/wlan", felder=felder, kopf=fremd)  # ohne Cookie: keine neue Sitzung
    assert status == 401 and "Set-Cookie" not in kopf2
    status, _, _ = _anfrage(port, "POST", "/wlan", cookie=_cookie(kopf), felder=felder)  # Gegenprobe: eigener Ursprung
    assert status == 200 and ("speichern", "Haus") in wlan.aufrufe


def test_fremder_origin_bekommt_keine_sitzung(aufbau):
    port, _, _ = aufbau
    status, _, kopf = _anfrage(port, "GET", "/", kopf={"Origin": "http://fremd.example"})
    assert status == 303 and kopf["Location"] == "/anmelden" and "Set-Cookie" not in kopf


def test_ohne_wlan_anschluss_oder_zugang_gibt_es_keine_sitzung(monkeypatch):
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_VON", ipaddress.IPv4Address("127.0.0.10"))
    monkeypatch.setattr(diagnose, "HOTSPOT_DHCP_BIS", ipaddress.IPv4Address("127.0.0.50"))
    server = start_server(0, lambda: BASIS, zugang=Zugang(Path("/gibt/es/nicht/werk.json")))
    try:
        status, _, kopf = _anfrage(server.server_address[1], "GET", "/")
        assert (status, kopf["Location"], "Set-Cookie" in kopf) == (303, "/anmelden", False)
    finally:
        server.shutdown()
        server.server_close()


# --- die Toepfe ---

def test_neun_hotspot_sitzungen_verdraengen_keine_passwort_sitzung(aufbau):
    port, _, zugang = aufbau
    passwort = f"{diagnose.SITZUNG_COOKIE}={zugang.sitzungen.neu()}"
    erste = _sitzung_holen(port)
    for _ in range(anmeldung.HOTSPOT_SITZUNG_MAX):
        _sitzung_holen(port)
    assert _anfrage(port, "GET", "/gibt-es-nicht", cookie=passwort)[0] == 404
    assert _anfrage(port, "GET", "/gibt-es-nicht", cookie=erste)[0] == 303  # die aelteste Hotspot-Sitzung ist verdraengt


# --- der Zaehler der Captive-Umleitungen ---

def test_captive_umleitungen_werden_hoechstens_einmal_je_minute_gezaehlt(monkeypatch, caplog):
    monkeypatch.setattr(diagnose, "im_hotspot_netz", lambda adresse: True)
    uhr = [1000.0]
    server = start_server(0, lambda: BASIS, zugang=Zugang(Path("/gibt/es/nicht/werk.json")), jetzt=lambda: uhr[0])
    port = server.server_address[1]
    caplog.set_level("INFO", logger=diagnose.logger.name)
    try:
        for _ in range(3):
            status, _, kopf = _anfrage(port, "GET", "/hotspot-detect.html", kopf={"Host": "captive.apple.com"})
            assert (status, kopf["Location"]) == (302, diagnose.UMLEITUNG)
        zeilen = [r.getMessage() for r in caplog.records if "Erkennungsabfragen" in r.getMessage()]
        assert zeilen == ["Hotspot: 1 Erkennungsabfragen umgeleitet"]
        uhr[0] += 59.0
        _anfrage(port, "GET", "/", kopf={"Host": "captive.apple.com"})
        assert len([r for r in caplog.records if "Erkennungsabfragen" in r.getMessage()]) == 1
        uhr[0] += 1.0
        _anfrage(port, "GET", "/", kopf={"Host": "captive.apple.com"})
    finally:
        server.shutdown()
        server.server_close()
    zeilen = [r.getMessage() for r in caplog.records if "Erkennungsabfragen" in r.getMessage()]
    assert zeilen == ["Hotspot: 1 Erkennungsabfragen umgeleitet", "Hotspot: 4 Erkennungsabfragen umgeleitet"]
    assert not any(IM_BEREICH in z or "captive" in z or "hotspot-detect" in z for z in zeilen)


def test_passwort_sitzung_gilt_weiter_von_jeder_adresse(aufbau):
    port, wlan, zugang = aufbau
    passwort = f"{diagnose.SITZUNG_COOKIE}={zugang.sitzungen.neu()}"
    for von in (IM_BEREICH, "127.0.0.1", "127.0.0.200"):
        assert _anfrage(port, "GET", "/gibt-es-nicht", von=von, cookie=passwort)[0] == 404
    wlan.funk = "wlan"
    assert _anfrage(port, "GET", "/gibt-es-nicht", cookie=passwort)[0] == 404
