"""Geraeteseite auf dem Geraetekern - Zustand statt Uebernahmestatus, Hinweise, eigene Meldungen, abgelehnte
Konfiguration, nie ein Uebernahme-Code. Die Seite antwortet nur einem Handy im offenen Hotspot (Tor, Sitzung und WLAN-Wahl:
test_diagnose_nur_hotspot.py, test_diagnose_hotspot_zugang.py); die Tests hier fragen als Handy im Hotspot (IM_BEREICH). Schutz
gegen DNS-Rebinding und fremde Clients, Grenzen der Verbindungen und Sprache der Seite; der gesonderte Gesundheitsserver
(`nur_health`) braucht weder Hotspot noch Sitzung."""
import contextlib
import http.client
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from geraet_fakes import geraet_fuer
from hotspot_fakes import IM_BEREICH, FakeWlan, bereich_setzen, sitzung_holen

from smartheat_core import dateien
from smartheat_device import wire
from smartheat_device.host import Anzeige
from smartheat_gateway import diagnose as diagnostics
from smartheat_gateway import lokale_texte
from smartheat_gateway.anmeldung import passwort_eintrag
from smartheat_gateway.diagnose import (
    host_allowed,
    parse_hostnames,
    render_html,
    seite,
    start_server,
)
from smartheat_gateway.paths import Paths

ZUSTAND_TEXTE = lokale_texte.gruppe("de", "zustand")
SNAPSHOT = {
    "geraet": "shg-abcdefghijklmnop", "zustand": "nicht_uebernommen", "eingerichtet": False,
    "versionen": {"gateway": "0.6.0"}, "server_ok": True, "laufzeit": None, "zigbee_stick": True, "host": {},
    "hinweise": [], "meldungen": [], "konfiguration_abgelehnt": None,
}


@contextlib.contextmanager
def _seite_server(monkeypatch, snapshot_fn=lambda: SNAPSHOT, **kwargs):
    """Die Seite mit dem Fake-Host im offenen Hotspot (DHCP-Bereich auf Loopback gesetzt); liefert `(port, wlan)`."""
    bereich_setzen(monkeypatch)
    wlan = FakeWlan()
    server = start_server(0, snapshot_fn, wlan=wlan, **kwargs)
    try:
        yield SimpleNamespace(port=server.server_address[1], wlan=wlan)
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def _gesundheit_server(snapshot_fn=lambda: SNAPSHOT, hostnames=frozenset()):
    """Der Gesundheitsserver (nur /healthz, kein Hotspot-Tor); liefert den Port."""
    server = start_server(0, snapshot_fn, hostnames, nur_health=True)
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _http(port: int, methode: str, pfad: str, *, host: str = "127.0.0.1", body: bytes | None = None,
          kopf: dict | None = None, von: str = IM_BEREICH, timeout: float = 5) -> tuple[int, bytes, http.client.HTTPMessage]:
    """Eine Anfrage als Handy im Hotspot (Quelladresse `von`) ohne Sitzung; liefert Status, Koerper und Kopfzeilen."""
    verbindung = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout, source_address=(von, 0))
    try:
        verbindung.request(methode, pfad, body=body, headers={"Host": host, **(kopf or {})})
        antwort = verbindung.getresponse()
        return antwort.status, antwort.read(), antwort.headers
    finally:
        verbindung.close()


def _verbinden(port: int) -> socket.socket:
    """Eine offene Verbindung als Handy im Hotspot (ein Absender im Hausnetz bekaeme nie eine Antwort)."""
    return socket.create_connection(("127.0.0.1", port), timeout=5, source_address=(IM_BEREICH, 0))


def _anzeige(zustand="regelt", **felder) -> Anzeige:
    werte = {"zustand": zustand, "server_ok": True, "device_state": "uebernommen", "eingerichtet": True,
             "hinweise": (), "meldungen": (), "konfiguration_abgelehnt": None}
    return Anzeige(**{**werte, **felder})


@pytest.fixture
def geraet(data_dir, clock, tmp_path):
    from fake_z2m import FakeZigbee2Mqtt
    from fakes import FakeBus

    from smartheat_gateway.zigbee import ZigbeeMirror
    bus = FakeBus()
    FakeZigbee2Mqtt(bus).bridge(online=True)
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    paths = Paths(data_dir)
    dateien.schreiben_json(paths.data.parent / "host" / "status.json",
               {"netz": True, "dns": True, "zeit_synchron": False, "wlan_passwort": "test-wlan-secret"}, modus=dateien.LESBAR)
    return geraet_fuer(paths, mirror, None)


def test_every_state_has_a_text():
    assert set(ZUSTAND_TEXTE) == set(wire.ZUSTAENDE)


def test_the_page_has_no_script_no_image_only_the_wlan_link_and_no_device_id():
    """Die Seite hat nur den Link zur WLAN-Wahl, kein Script, kein Bild; ein Code und die Geraete-ID stehen nie darauf."""
    page = render_html(SNAPSHOT)
    assert "<script" not in page and "<svg" not in page and "<img" not in page
    assert re.findall(r'href="([^"]*)"', page) == ["/wlan"]
    assert "shg-abcdefghijklmnop" not in page and "claim code" not in page.lower()


@pytest.mark.parametrize("zustand", ["gesperrt", "update_noetig"])
def test_blocking_states_are_explained_on_the_page(zustand):
    page = render_html({**SNAPSHOT, "zustand": zustand}, "de")
    assert ZUSTAND_TEXTE[zustand] in page and lokale_texte.gruppe("en", "zustand")[zustand] not in page


def _hinweis(key, **felder):
    return {"key": key, "code": f"meldung.{key}", "params": {}, "stufe": "rot", **felder}


def test_page_lists_hints_own_messages_and_a_rejected_configuration():
    data = {**SNAPSHOT, "eingerichtet": True, "zustand": "regelt",
            "hinweise": [_hinweis("geraet_doppelt")],
            "meldungen": [{"key": "wunsch_begrenzt", "text": "Wunsch auf 26 °C begrenzt"}],
            "konfiguration_abgelehnt": {"code": "meldung.konfiguration_abgelehnt", "params": {"grund": "<heute>"},
                                        "stufe": "rot"}}
    page = render_html(data, "de")
    assert lokale_texte.alle("de")["hinweis.geraet_doppelt"] in page and "Wunsch auf 26 °C begrenzt" in page
    assert lokale_texte.alle("de")["hinweis.konfiguration_abgelehnt"] in page
    assert "&lt;heute&gt;" in page and "<heute>" not in page
    assert lokale_texte.alle("en")["hinweis.geraet_doppelt"] in render_html(data, "en")


def test_page_shows_the_code_of_a_hint_without_local_text():
    page = render_html({**SNAPSHOT, "hinweise": [_hinweis("neu<er>", code="meldung.neu<er>")]}, "de")
    assert "meldung.neu&lt;er&gt;" in page and "<er>" not in page


def test_every_hint_code_of_the_device_has_a_text_in_both_languages():
    for sprache in ("de", "en"):
        namen = set(lokale_texte.gruppe(sprache, "hinweis"))
        assert namen == {*wire.MELDUNGEN, "konfiguration_abgelehnt"}


def test_the_page_over_http_has_no_healthz(monkeypatch):
    with _seite_server(monkeypatch) as server:
        status, body, kopf = _http(server.port, "GET", "/")
        page = body.decode()
        assert status == 200 and "shg-abcdefghijklmnop" not in page and 'http-equiv="refresh"' in page
        assert kopf["Cache-Control"] == "no-store"
        assert _http(server.port, "GET", "/healthz")[:2] == (404, b"")


def test_healthz_of_the_health_server_over_http():
    with _gesundheit_server() as port:
        status, body, _ = _http(port, "GET", "/healthz")
        assert status == 200
        assert json.loads(body) == {"server_ok": True, "runtime_status": None, "zustand": "nicht_uebernommen"}


def test_the_page_extract_takes_only_known_host_fields(geraet):
    geraet.letzte_anzeige = _anzeige()
    data = seite(geraet)
    assert data["host"] == {"netz": True, "dns": True, "zeit_synchron": False}
    assert "test-wlan-secret" not in json.dumps(data)


FUNK = [
    {"ieee": "0x00124b0000001a2b", "art": "fuehler", "linkquality": 120, "alter_s": 3},
    {"ieee": "0x00124b00000000c4", "art": "thermostat", "linkquality": 55, "alter_s": 3},
    {"ieee": "0x00124b00000000d5", "art": "thermostat", "linkquality": 12, "alter_s": 9},
    {"ieee": "0x00124b00000000e6", "art": "fuehler", "linkquality": None, "alter_s": None},
]


def test_the_page_shows_the_radio_section_with_the_rating_in_both_languages():
    de = render_html({**SNAPSHOT, "funk": FUNK}, "de")
    assert "<h2>Funkgeräte</h2>" in de
    for erwartet in ("Fühler …1a2b", "120 (gut)", "Thermostat …00c4", "55 (mittel)", "12 (schwach)", "keine Angabe"):
        assert erwartet in de
    en = render_html({**SNAPSHOT, "funk": FUNK}, "en")
    assert "<h2>Radio devices</h2>" in en
    for erwartet in ("Sensor …1a2b", "120 (good)", "Thermostat …00c4", "55 (fair)", "12 (weak)", "no data"):
        assert erwartet in en


def test_the_rating_thresholds_are_30_and_80():
    funk = [{"ieee": f"0x00124b00000{nummer:05x}", "art": "fuehler", "linkquality": wert, "alter_s": 0}
            for nummer, wert in enumerate((0, 29, 30, 79, 80, 255))]
    seite_de = render_html({**SNAPSHOT, "funk": funk}, "de")
    for erwartet in ("0 (schwach)", "29 (schwach)", "30 (mittel)", "79 (mittel)", "80 (gut)", "255 (gut)"):
        assert erwartet in seite_de


def test_the_radio_section_escapes_the_device_id_and_ignores_bad_entries():
    funk = [{"ieee": "x<script>", "art": "fuehler", "linkquality": 90, "alter_s": 1},
            {"ieee": "0x00124b0000000001", "art": "fuehler", "linkquality": True, "alter_s": 1},
            {"ieee": "0x00124b0000000002", "art": "unbekannt", "linkquality": 90, "alter_s": 1}, "kein-dict"]
    html_text = render_html({**SNAPSHOT, "funk": funk}, "de")
    assert "<script>" not in html_text and "…ipt&gt;" in html_text
    assert html_text.count("<tr><th>Fühler") == 2 and "(gut)" in html_text and "True" not in html_text


@pytest.mark.parametrize("funk", [None, [], "x", 5])
def test_without_a_radio_list_there_is_no_radio_section(funk):
    daten = dict(SNAPSHOT) if funk is None else {**SNAPSHOT, "funk": funk}
    for sprache in ("de", "en"):
        assert "Funkgeräte" not in render_html(daten, sprache) and "Radio devices" not in render_html(daten, sprache)


def test_the_radio_section_has_at_most_32_rows():
    funk = [{"ieee": f"0x00124b00000{nummer:05x}", "art": "fuehler", "linkquality": 100, "alter_s": 0} for nummer in range(40)]
    assert render_html({**SNAPSHOT, "funk": funk}, "de").count("(gut)") == 32


def test_a_value_older_than_an_hour_or_without_age_is_shown_as_no_data():
    funk = [{"ieee": "0x00124b0000000001", "art": "fuehler", "linkquality": 120, "alter_s": 3600},
            {"ieee": "0x00124b0000000002", "art": "fuehler", "linkquality": 120, "alter_s": 3601},
            {"ieee": "0x00124b0000000003", "art": "fuehler", "linkquality": 120, "alter_s": None},
            {"ieee": "0x00124b0000000004", "art": "fuehler", "linkquality": 120, "alter_s": True}]
    text = render_html({**SNAPSHOT, "funk": funk}, "de")
    assert text.count("120 (gut)") == 1 and text.count("keine Angabe") == 3


def test_the_page_extract_carries_the_radio_list_of_the_snapshot(geraet):
    geraet.letzte_anzeige = _anzeige()
    assert seite(geraet)["funk"] == []


def test_without_a_device_the_page_still_renders(geraet):
    geraet.device = None
    data = seite(geraet)
    assert data["zustand"] == "startet"
    assert "<title>Setwell-Gateway</title>" in render_html(data) and "SmartHeat" not in render_html(data)


@pytest.mark.parametrize("address, allowed", [
    ("127.0.0.1", True), ("192.168.178.20", True), ("10.0.0.5", True), ("fd12:3456::1", True), ("fe80::1", True),
    ("::ffff:192.168.1.5", True), ("::1", True),
    ("8.8.8.8", False), ("2a00:1450:4001::1", False), ("::ffff:8.8.8.8", False), ("kaputt", False),
])
def test_only_local_clients_may_see_the_page(address, allowed):
    # Nur lokale Clients sehen die Seite (Nutzer-Entscheidung).
    assert diagnostics.client_allowed(address) is allowed


def test_docker_bridge_and_zone_scoped_clients_are_local():
    # Der veroeffentlichte Docker-Port zeigt dem Handler je nach Pfad die Bridge-Adresse (172.16/12) oder den Link-Local mit Zone.
    assert diagnostics.client_allowed("172.17.0.1") and diagnostics.client_allowed("172.31.255.254")
    assert diagnostics.client_allowed("fe80::1%eth0")
    assert not diagnostics.client_allowed("172.32.0.1")


def test_foreign_client_gets_403_without_content_on_every_route(monkeypatch):
    monkeypatch.setattr(diagnostics, "client_allowed", lambda address: False)
    with _seite_server(monkeypatch) as server:
        for path in ("/", "/wlan", "/unbekannt"):
            assert _http(server.port, "GET", path, host=f"127.0.0.1:{server.port}")[:2] == (403, b""), path
    with _gesundheit_server() as port:
        assert _http(port, "GET", "/healthz", host=f"127.0.0.1:{port}")[:2] == (403, b"")


def test_dns_rebinding_host_is_refused_on_the_health_server():
    with _gesundheit_server(hostnames=parse_hostnames("shg.lan")) as port:
        status, body, headers = _http(port, "GET", "/healthz", host=f"evil.example:{port}")
        assert status == 403 and body == b"" and headers["Cache-Control"] == "no-store"
        for host in (f"192.168.2.40:{port}", f"[::1]:{port}", "localhost", f"SHG.lan:{port}"):
            assert _http(port, "GET", "/healthz", host=host)[0] == 200, host


_WERK_EINTRAG = None


def _werk_mit_hostname(tmp_path: Path, hostname: str = "shg-lan") -> Path:
    """Eine gueltige Kopie von werk.json: der Hostname der Seite kommt allein von dort."""
    global _WERK_EINTRAG
    if _WERK_EINTRAG is None:
        _WERK_EINTRAG = passwort_eintrag("richtiges-Passwort", bytes(range(16)))
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps({
        "format": "smartheat-werk-3", "seriennummer": "SHG-0001", "hostname": hostname, "passwort": _WERK_EINTRAG,
        "uebernahme_hash": "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a",
        "bespielt": "2026-10-27", "hardware": "Raspberry Pi 5"}), encoding="utf-8")
    return pfad


def test_die_seite_nimmt_keine_hostnamen_aus_der_umgebung_an(monkeypatch):
    """`hostnames` (SHG_DIAG_HOSTNAMES) gilt nur fuer den Gesundheitsserver; auf der Seite waere es still wirkungslos."""
    bereich_setzen(monkeypatch)
    with pytest.raises(ValueError):
        start_server(0, lambda: SNAPSHOT, ["shg.lan"], wlan=FakeWlan())


def test_dns_rebinding_host_is_refused_on_the_page_outside_the_hotspot_net(monkeypatch, tmp_path):
    """Ausserhalb des Hotspot-Netzes gibt es keine Captive-Umleitung: ein fremder Host ist 403 ohne Inhalt."""
    with _seite_server(monkeypatch, werk_pfad=_werk_mit_hostname(tmp_path)) as server:
        monkeypatch.setattr(diagnostics, "im_hotspot_netz", lambda adresse: False)
        status, body, headers = _http(server.port, "GET", "/", host=f"evil.example:{server.port}")
        assert status == 403 and body == b"" and headers["Cache-Control"] == "no-store"
        for host in (f"192.168.2.40:{server.port}", f"[::1]:{server.port}", "localhost", f"SHG-lan:{server.port}"):
            assert _http(server.port, "GET", "/", host=host)[0] == 200, host


@pytest.mark.parametrize(("header", "allowed"), [
    ("192.168.2.40", True), ("192.168.2.40:80", True), ("[fe80::1]:8080", True), ("[::1]", True),
    ("localhost:8080", True), ("shg.lan", True), ("SHG.LAN.", True),
    ("evil.example", False), ("evil.example:80", False), ("192.168.2.40.evil.example", False),
    ("[evil.example]:80", False), ("[::1]x", False), ("::1", False), ("192.168.2.40:abc", False), ("", False),
    (None, False),
])
def test_host_allowed(header, allowed):
    assert host_allowed(header, parse_hostnames(" shg.lan , ,")) is allowed


# --- Captive Portal: Handys fragen nach festen Adressen; im Hotspot fuehrt jeder fremde Host auf die Seite des Geraets ---

PROBE_HOSTS = [
    "captive.apple.com", "connectivitycheck.gstatic.com", "www.msftconnecttest.com", "detectportal.firefox.com",
    "clients3.google.com", "irgendwas.example",
]
PROBE_PFADE = ["/hotspot-detect.html", "/generate_204", "/connecttest.txt", "/canonical.html", "/", "/healthz", "/wlan"]


@pytest.fixture
def portal_server(monkeypatch, tmp_path):
    """Die Seite fuer Handys im Hotspot-Netz (die Netzpruefung ist gesetzt) mit dem Hostnamen shg-lan aus werk.json."""
    with _seite_server(monkeypatch, werk_pfad=_werk_mit_hostname(tmp_path)) as server:
        yield server


@pytest.mark.parametrize("host", PROBE_HOSTS)
@pytest.mark.parametrize("pfad", PROBE_PFADE)
def test_hotspot_client_with_a_foreign_host_is_redirected_to_the_device_without_content(portal_server, host, pfad):
    status, body, headers = _http(portal_server.port, "GET", pfad, host=host)
    assert status == 302 and body == b""
    assert headers["Location"] == "http://10.213.47.1/"
    assert headers["Cache-Control"] == "no-store" and "Set-Cookie" not in headers


def test_the_redirect_target_is_the_hotspot_address_of_the_device():
    assert diagnostics.UMLEITUNG == f"http://{diagnostics.HOTSPOT_NETZ[1]}/" == "http://10.213.47.1/"


def test_a_session_does_not_change_the_redirect_and_leaks_nothing(portal_server):
    sitzung = sitzung_holen(portal_server.port)
    status, body, headers = _http(portal_server.port, "GET", "/", host="captive.apple.com", kopf={"Cookie": sitzung})
    assert (status, body, headers["Location"]) == (302, b"", "http://10.213.47.1/")
    assert "Set-Cookie" not in headers


@pytest.mark.parametrize("host", ["10.213.47.1", "10.213.47.1:80", "192.168.2.40", "localhost", "shg-lan"])
def test_hotspot_client_with_an_own_host_gets_the_page_as_before(portal_server, host):
    status, body, headers = _http(portal_server.port, "GET", "/", host=host)
    assert status == 200 and "Location" not in headers and b"<table>" in body


@pytest.mark.parametrize("methode", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
def test_a_foreign_host_is_never_redirected_for_other_methods_than_get(portal_server, methode):
    """Ein POST mit fremdem Host erreicht die WLAN-Wahl nicht (kein Host-Aufruf mit Wirkung); die anderen Methoden gibt es nicht."""
    post = methode == "POST"
    status, body, headers = _http(portal_server.port, methode, "/wlan", host="captive.apple.com",
                                  body=b"ssid=Haus&passwort=x" if post else None,
                                  kopf={"Content-Type": "application/x-www-form-urlencoded"} if post else None)
    assert status == (403 if post else 501) and body == b"" and "Location" not in headers
    assert portal_server.wlan.wirkungen() == []


def test_outside_the_hotspot_net_a_foreign_host_stays_refused_without_redirect(portal_server, monkeypatch):
    monkeypatch.setattr(diagnostics, "im_hotspot_netz", lambda adresse: False)
    for pfad in PROBE_PFADE:
        status, body, headers = _http(portal_server.port, "GET", pfad, host="captive.apple.com")
        assert (status, body) == (403, b"") and "Location" not in headers, pfad


def test_a_non_local_client_gets_no_redirect_either(portal_server, monkeypatch):
    monkeypatch.setattr(diagnostics, "client_allowed", lambda adresse: False)
    status, body, headers = _http(portal_server.port, "GET", "/", host="captive.apple.com")
    assert (status, body) == (403, b"") and "Location" not in headers


# --- Angreifer im Hotspot: nur lesend, kein Zustand aendert sich, langsame und viele Verbindungen blockieren nicht ---


@pytest.fixture(scope="module")
def _lan_server_module():
    """Ein Server fuer alle Tests dieses Abschnitts (das Binden dauert wegen getfqdn rund 1,4 s)."""
    calls: list[int] = []

    def snapshot() -> dict:
        calls.append(1)
        return SNAPSHOT

    with pytest.MonkeyPatch.context() as monkeypatch:
        bereich_setzen(monkeypatch)
        server = start_server(0, snapshot, wlan=FakeWlan())
        try:
            yield SimpleNamespace(port=server.server_address[1], calls=calls)
        finally:
            server.shutdown()
            server.server_close()


@pytest.fixture
def lan_server(_lan_server_module):
    """Echter Server auf 127.0.0.1; `calls` zaehlt, wie oft der Zustand der Seite gelesen wurde (nur GET auf /);
    `sockets` sind offene Verbindungen des Tests, die danach geschlossen werden."""
    _lan_server_module.calls.clear()
    sockets: list[socket.socket] = []
    try:
        yield SimpleNamespace(port=_lan_server_module.port, calls=_lan_server_module.calls, sockets=sockets)
    finally:
        for offen in sockets:
            offen.close()


def _anfrage(port: int, method: str, path: str, body: bytes | None = None, timeout: float = 5) -> tuple[int, bytes]:
    kopf = {"Content-Type": "application/json"} if body else None
    status, antwort, _ = _http(port, method, path, body=body, kopf=kopf, timeout=timeout)
    return status, antwort


@pytest.mark.parametrize(("method", "body"), [
    ("POST", b'{"zustand": "regelt"}'), ("PUT", b'{"zustand": "regelt"}'), ("DELETE", None),
    ("PATCH", b'{"zustand": "regelt"}'), ("HEAD", None), ("OPTIONS", None)])
def test_other_methods_than_get_are_not_executed(lan_server, method, body):
    """POST, PUT, DELETE, PATCH, HEAD und OPTIONS: 501 ohne Zustandslesen und ohne die Geraete-ID; GET antwortet
    200 und liest den Zustand (Gegenprobe: vorher war nichts gelesen)."""
    assert lan_server.calls == []
    status, antwort = _anfrage(lan_server.port, method, "/", body)
    assert status == 501
    assert b"shg-abcdefghijklmnop" not in antwort
    assert lan_server.calls == []
    assert _anfrage(lan_server.port, "GET", "/")[0] == 200
    assert lan_server.calls == [1]


@pytest.mark.parametrize("path", ["/x", "/healthz", "/healthz/", "/index.html", "/admin", "/HEALTHZ", "/anmelden", "/../etc/passwd",
                                  "/%2e%2e/etc/passwd"])
def test_unknown_paths_answer_404_without_content_and_without_reading_the_state(lan_server, path):
    assert _anfrage(lan_server.port, "GET", path) == (404, b"")
    assert lan_server.calls == []
    assert _anfrage(lan_server.port, "GET", "/")[0] == 200
    assert lan_server.calls == [1]


def test_a_silent_or_half_sent_connection_does_not_block_a_second_request(lan_server):
    """Ein Client, der nichts sendet, und einer, der die Anfrage nie beendet: die naechste Anfrage wird trotzdem
    beantwortet (Frist 2 s; ein Server mit nur einem Faden bliebe am ersten Client haengen)."""
    lan_server.sockets.append(_verbinden(lan_server.port))
    halb = _verbinden(lan_server.port)
    lan_server.sockets.append(halb)
    halb.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n")  # kein Zeilenende am Kopf: nie fertig
    beginn = time.monotonic()
    status, antwort = _anfrage(lan_server.port, "GET", "/", timeout=2)
    assert status == 200 and b"<table>" in antwort
    assert time.monotonic() - beginn < 2
    halb.sendall(b"\r\n")  # der langsame Client darf seine Anfrage beenden und wird ebenfalls beantwortet
    assert halb.recv(12).startswith(b"HTTP/1.0 200")


def test_fifty_silent_connections_leave_the_page_answering(lan_server):
    """Eine Flut von 50 gleichzeitigen Verbindungen ohne Anfrage haelt den Server nicht von der Seite ab."""
    for _ in range(50):
        lan_server.sockets.append(_verbinden(lan_server.port))
    beginn = time.monotonic()
    status, antwort = _anfrage(lan_server.port, "GET", "/", timeout=2)
    assert status == 200 and b"<table>" in antwort
    assert time.monotonic() - beginn < 2


def test_fifty_simultaneous_requests_are_all_answered(monkeypatch):
    """50 Anfragen auf die Seite, deren Zustandslesen erst endet, wenn alle 50 zugleich im Handler sind (Barriere): ein
    Server mit nur einem Faden lieferte nie alle 50 und scheitert an der Frist; alle bekommen 200."""
    barriere = threading.Barrier(50, timeout=10)

    def snapshot() -> dict:
        barriere.wait()
        return SNAPSHOT

    ergebnisse: list[int] = []

    def frage(port: int) -> None:
        try:
            ergebnisse.append(_anfrage(port, "GET", "/", timeout=15)[0])
        except (OSError, http.client.HTTPException):
            ergebnisse.append(-1)

    with _seite_server(monkeypatch, snapshot) as server:
        faeden = [threading.Thread(target=frage, args=(server.port,)) for _ in range(50)]
        try:
            for faden in faeden:
                faden.start()
            for faden in faeden:
                faden.join(timeout=30)
            assert ergebnisse == [200] * 50
        finally:
            barriere.abort()


# --- Obergrenzen: Verbindungsfrist und gleichzeitige Verbindungen (BR-GW-3) ---


@pytest.fixture
def server_mit_grenzen(monkeypatch):
    """Fabrik: Server auf 127.0.0.1 mit eigenem Port, kleiner Verbindungsfrist und kleiner Obergrenze, damit die Tests
    nicht Sekunden warten. `nur_health` startet den Gesundheitsserver."""
    gestartet: list = []
    sockets: list[socket.socket] = []

    def starten(frist: float, maximum: int, *, nur_health: bool = False):
        monkeypatch.setattr(diagnostics, "VERBINDUNG_FRIST_SECONDS", frist)
        monkeypatch.setattr(diagnostics, "MAX_VERBINDUNGEN", maximum)
        bereich_setzen(monkeypatch)
        server = start_server(0, lambda: SNAPSHOT, nur_health=nur_health, wlan=None if nur_health else FakeWlan())
        gestartet.append(server)
        return SimpleNamespace(port=server.server_address[1], sockets=sockets)

    try:
        yield starten
    finally:
        for offen in sockets:
            offen.close()
        for server in gestartet:
            server.shutdown()
            server.server_close()


@pytest.fixture
def kurze_grenzen(server_mit_grenzen):
    return server_mit_grenzen(0.5, 3)


def _geschlossen(verbindung: socket.socket, frist: float) -> bool:
    """Wahr, wenn der Server die Verbindung binnen `frist` schliesst (recv liefert b'')."""
    verbindung.settimeout(frist)
    try:
        return verbindung.recv(1) == b""
    except TimeoutError:
        return False
    except ConnectionError:
        return True


def test_a_silent_connection_is_closed_after_the_connection_deadline(kurze_grenzen):
    stumm = _verbinden(kurze_grenzen.port)
    kurze_grenzen.sockets.append(stumm)
    assert _geschlossen(stumm, 3)


def test_a_connection_that_drips_the_header_is_closed_after_the_deadline_too(kurze_grenzen):
    """Ein Byte alle 0,2 s hielte jede Leseoperation einzeln unter der Frist: sie gilt fuer die ganze Verbindung."""
    tropf = _verbinden(kurze_grenzen.port)
    kurze_grenzen.sockets.append(tropf)
    beginn = time.monotonic()
    try:
        for byte in b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Langsam: " + b"a" * 100:
            tropf.sendall(bytes([byte]))
            time.sleep(0.2)
            if time.monotonic() - beginn > 4:
                break
    except OSError:
        pass  # der Server hat geschlossen
    assert time.monotonic() - beginn < 3


def test_connections_over_the_limit_are_closed_at_once_and_a_freed_slot_serves_again(server_mit_grenzen):
    server = server_mit_grenzen(2.0, 3)  # grosse Frist: der Test haengt nicht an der Geschwindigkeit des Runners
    belegt = [_verbinden(server.port) for _ in range(3)]
    server.sockets.extend(belegt)
    time.sleep(0.1)  # die drei Verbindungen sind im Server angenommen
    zuviel = _verbinden(server.port)
    server.sockets.append(zuviel)
    assert _geschlossen(zuviel, 1.0)  # vor Ablauf der Frist von 2 s der belegten Verbindungen
    # Gegenprobe: nach Ablauf der Frist sind die Plaetze frei, eine Anfrage wird beantwortet
    assert all(_geschlossen(verbindung, 5) for verbindung in belegt)
    assert _anfrage(server.port, "GET", "/")[0] == 200


def test_the_health_server_answers_while_every_place_of_the_diagnostic_page_is_taken(server_mit_grenzen):
    """S-10: ein Gast im LAN fuellt die Plaetze der Diagnoseseite (Port 80). Compose-Healthcheck und Updater fragen den
    Gesundheitsserver mit eigenen Plaetzen (nur auf dem Loopback des Hosts veroeffentlicht) und bekommen weiter 200."""
    diagnose = server_mit_grenzen(5.0, 3)
    health = server_mit_grenzen(5.0, 3, nur_health=True)
    belegt = [_verbinden(diagnose.port) for _ in range(3)]
    diagnose.sockets.extend(belegt)
    time.sleep(0.1)
    zuviel = _verbinden(diagnose.port)
    diagnose.sockets.append(zuviel)
    assert _geschlossen(zuviel, 1.0)  # die Plaetze der Diagnoseseite sind erschoepft (Gegenprobe)
    status, antwort = _anfrage(health.port, "GET", "/healthz", timeout=2)
    assert status == 200 and json.loads(antwort)["server_ok"] is True


@pytest.mark.parametrize("path", ["/", "/x", "/index.html"])
def test_the_health_server_serves_nothing_but_healthz(server_mit_grenzen, path):
    health = server_mit_grenzen(5.0, 3, nur_health=True)
    assert _anfrage(health.port, "GET", path) == (404, b"")


def test_geraete_id_kommt_nie_in_eine_antwort_und_kein_code_entsteht(geraet, monkeypatch):
    """S-2, S-13: auch an einem nicht uebernommenen Geraet steht die Geraete-ID in keiner Antwort - nicht auf der Seite,
    nicht auf /wlan, nicht auf /healthz des Gesundheitsservers; einen Code gibt es nicht."""
    geraet.letzte_anzeige = _anzeige("nicht_uebernommen", device_state="nicht_uebernommen", eingerichtet=False)
    kennung = geraet.device.identity.device_id
    assert not {"code", "geraet", "code_hinweis"} & set(seite(geraet))
    with _seite_server(monkeypatch, lambda: seite(geraet)) as server:
        for pfad in ("/", "/wlan", "/healthz", "/anmelden", "/x"):
            status, koerper, kopf = _http(server.port, "GET", pfad)
            assert kennung.encode() not in koerper + str(kopf).encode(), pfad
        assert _http(server.port, "GET", "/")[0] == 200
    with _gesundheit_server(lambda: seite(geraet)) as port:
        status, koerper, kopf = _http(port, "GET", "/healthz")
        assert status == 200 and kennung.encode() not in koerper + str(kopf).encode()


def test_a_client_that_resets_the_connection_leaves_no_traceback_but_a_real_error_does(capsys):
    """Trennt oder setzt ein Client mitten in der Antwort zurueck (ConnectionError, TimeoutError), schreibt der Server
    keinen Traceback ins Journal; jeder andere Fehler im Handler, auch ein sonstiger OSError (Datei, Platte), bleibt
    sichtbar (Gegenprobe)."""
    server = start_server(0, lambda: SNAPSHOT, wlan=FakeWlan())
    try:
        for fehler in (ConnectionResetError("weg"), BrokenPipeError("weg"), ConnectionAbortedError("Budget"),
                       TimeoutError("zu lang")):
            try:
                raise fehler
            except OSError:
                server.handle_error(None, ("192.168.2.5", 40000))
        assert capsys.readouterr().err == ""
        for fehler in (ValueError("echter Fehler"), PermissionError("kein Zugriff"), OSError(28, "Platte voll")):
            try:
                raise fehler
            except Exception:
                server.handle_error(None, ("192.168.2.5", 40000))
            ausgabe = capsys.readouterr().err
            assert "Traceback" in ausgabe and str(fehler) in ausgabe
    finally:
        server.shutdown()
        server.server_close()


# --- Lesebudget je Verbindung gegen die Kopfzeilen-Flut (A-01, S-13) ---


def _get_mit_fuellung(fuellzeilen: int, zeilenlaenge: int = 60) -> bytes:
    """Eine GET-Anfrage auf die Seite mit `fuellzeilen` Kopfzeilen X-Fuell."""
    zeilen = [b"GET / HTTP/1.1", b"Host: 127.0.0.1"]
    zeilen += [b"X-Fuell: " + b"a" * zeilenlaenge] * fuellzeilen
    return b"\r\n".join(zeilen) + b"\r\n\r\n"


def _gesamt_anfrage(laenge: int) -> bytes:
    """Dieselbe Anfrage mit einer einzigen Fuellzeile, so gewaehlt, dass sie genau `laenge` Byte lang ist."""
    leer = len(_get_mit_fuellung(1, 0))
    anfrage = _get_mit_fuellung(1, laenge - leer)
    assert len(anfrage) == laenge
    return anfrage


def _antwort_status(verbindung: socket.socket) -> int | None:
    """Statuscode der Antwort oder None, wenn der Server ohne Antwort schliesst oder zuruecksetzt."""
    verbindung.settimeout(5)
    try:
        kopf = verbindung.recv(32)
    except ConnectionError:
        return None
    return int(kopf.split()[1]) if kopf.startswith(b"HTTP/") else None


@pytest.mark.parametrize(("mehr", "angenommen"), [(0, True), (1, False)])
def test_a_request_is_read_up_to_exactly_the_budget_per_connection(lan_server, mehr, angenommen):
    """Randwert: eine Anfrage von genau 16384 Byte wird beantwortet, ein Byte mehr schliesst die Verbindung
    ohne Antwort (Gegenprobe: ohne Budget bekaeme auch die laengere Anfrage 200)."""
    anfrage = _gesamt_anfrage(16384 + mehr)  # das Budget aus der Spec, nicht aus der Konstante gelesen
    verbindung = _verbinden(lan_server.port)
    lan_server.sockets.append(verbindung)
    verbindung.sendall(anfrage)
    assert _antwort_status(verbindung) == (200 if angenommen else None)


def test_a_header_flood_closes_the_connection_without_traceback_and_the_next_request_is_answered(lan_server, capfd):
    """98 Zeilen zu je 65 KB (das Maximum von http.client): der Server liest nur bis zum Budget, schliesst ohne Antwort und
    ohne Traceback im Journal; die naechste Anfrage wird beantwortet."""
    verbindung = _verbinden(lan_server.port)
    lan_server.sockets.append(verbindung)
    with contextlib.suppress(OSError):  # der Server hat schon geschlossen
        verbindung.sendall(_get_mit_fuellung(98, 65000))
    assert _antwort_status(verbindung) is None
    assert _anfrage(lan_server.port, "GET", "/")[0] == 200
    assert capfd.readouterr().err == ""


def test_a_flood_of_connections_with_huge_headers_keeps_the_memory_of_the_process_small(monkeypatch):
    """32 Verbindungen gleichzeitig, je 98 Kopfzeilen zu 65 KB (rund 6,4 MB): ohne Budget haelt der Server je Verbindung die
    ganze Anfrage (Spitze > 200 MB, im Feld ueber 3 GB bei 64 Verbindungen); mit dem Budget bleibt die Spitze der Python-
    Allokationen unter 16 MB (gemessen rund 3 MB, ohne Budget rund 125 MB). tracemalloc statt RSS: stabil und unabhaengig vom Allokator."""
    import tracemalloc
    tracemalloc.start()
    anfrage = _get_mit_fuellung(98, 65000)
    los = threading.Barrier(32, timeout=20)

    with _seite_server(monkeypatch) as server:
        def flut() -> None:
            try:
                with _verbinden(server.port) as verbindung:
                    los.wait()
                    verbindung.sendall(anfrage)
            except (OSError, threading.BrokenBarrierError):
                pass  # der Server hat frueh geschlossen: gewollt

        faeden = [threading.Thread(target=flut) for _ in range(32)]
        try:
            tracemalloc.reset_peak()
            basis = tracemalloc.get_traced_memory()[0]
            for faden in faeden:
                faden.start()
            for faden in faeden:
                faden.join(timeout=60)
            spitze = tracemalloc.get_traced_memory()[1] - basis
        finally:
            tracemalloc.stop()
    assert not any(faden.is_alive() for faden in faeden)
    assert spitze < 16 * 1024 * 1024, spitze


# --- Sprache der Seite: Accept-Language waehlt nur de oder en, der Kopf wird nie ausgegeben ---

LANG_RE = re.compile(r'<html lang="(de|en)">')
VOLL = {**SNAPSHOT, "eingerichtet": True, "zustand": "regelt", "seriennummer": "SHG-0001",
        "host": {"netz": True, "dns": False, "zeit_synchron": None}, "laufzeit": "ok",
        "hinweise": [_hinweis("gesperrt")], "meldungen": [{"key": "b", "text": "Meldungstext"}],
        "konfiguration_abgelehnt": {"code": "meldung.konfiguration_abgelehnt", "params": {"grund": "g"}, "stufe": "rot"}}


@pytest.mark.parametrize(("kopf", "erwartet"), [
    (None, "en"), ("", "en"), ("de", "de"), ("DE", "de"), ("en", "en"), ("de-AT", "de"), ("en-GB", "en"),
    ("de-DE,de;q=0.9,en;q=0.8", "de"), ("en;q=0.4, de;q=0.9", "de"), ("de;q=0.4, en;q=0.9", "en"),
    ("fr, en;q=0.5", "en"), ("fr, de;q=0.5", "de"), ("fr", "en"), ("*", "en"), ("de;q=0", "en"),
    ("de;q=0, en;q=0.1", "en"), ("de;q=abc", "en"), ("de;q=1.5", "en"), ("deutsch", "en"), ("d e", "en"),
    ("de;q=0.5, en;q=0.5", "de"), ("en;q=0.5, de;q=0.5", "en"), (" de ; q=0.7 ", "de"),
    ("x" * 5000 + ", de", "en"), (",".join(["fr"] * 400) + ", de", "en"), ("de\x00", "en"),
])
def test_accept_language_waehlt_nur_de_oder_en(kopf, erwartet):
    assert lokale_texte.sprache_waehlen(kopf) == erwartet


@pytest.mark.parametrize(("davor", "erwartet"), [(31, "de"), (32, "en"), (40, "en")])
def test_accept_language_zaehlt_nur_die_ersten_32_eintraege(davor, erwartet):
    kopf = ",".join(["fr"] * davor + ["de"])
    assert len(kopf) < lokale_texte.KOPF_MAX_ZEICHEN
    assert lokale_texte.sprache_waehlen(kopf) == erwartet


def test_schluessel_de_gleich_en_und_nur_einfache_platzhalter():
    de, en = lokale_texte.alle("de"), lokale_texte.alle("en")
    assert de.keys() == en.keys() and de
    for sprache in (de, en):
        for schluessel, text in sprache.items():
            assert text.strip(), schluessel
            assert "{" not in text.replace("{sekunden}", "") and "}" not in text.replace("{sekunden}", ""), schluessel
            # {produkt} ist eingesetzt; {sekunden} setzt die Erfolgsseite ein
            assert "<" not in text and "&" not in text, schluessel
    assert de["titel"] == en["titel"] == "Setwell-Gateway"  # Tab-Titel im Browser des Kunden
    rohe = json.loads((Path(lokale_texte.__file__).parent / "lokale_texte.json").read_text(encoding="utf-8"))
    assert set(rohe) == {"de", "en"}
    for sprache in rohe.values():
        for text in sprache.values():
            assert set(re.findall(r"\{[^}]*\}", text)) <= {"{produkt}", "{sekunden}"}


def test_im_nur_lese_betrieb_sagt_die_seite_liest_nur_statt_regelt():
    for sprache in ("de", "en"):
        regelt = lokale_texte.gruppe(sprache, "zustand")["regelt"]
        liest = lokale_texte.alle(sprache)["zustand_nur_lesen"]
        normal = render_html({**SNAPSHOT, "zustand": "regelt"}, sprache)
        nur_lesen = render_html({**SNAPSHOT, "zustand": "regelt", "nur_lesen": True}, sprache)
        assert regelt in normal and liest not in normal
        assert liest in nur_lesen and regelt not in nur_lesen
        andere = render_html({**SNAPSHOT, "zustand": "stoerung", "nur_lesen": True}, sprache)
        assert liest not in andere
    assert "schreibt nichts" in lokale_texte.alle("de")["zustand_nur_lesen"]


def test_jeder_zustand_hat_einen_text_in_beiden_sprachen():
    for sprache in ("de", "en"):
        assert set(lokale_texte.gruppe(sprache, "zustand")) == set(wire.ZUSTAENDE)


def _gerippe(page: str) -> list[str]:
    """Nur die Tags in Reihenfolge, ohne Text und ohne den Wert von lang."""
    return [re.sub(r' lang="(de|en)"', "", tag) for tag in re.findall(r"<[^>]+>", page)]


def test_de_und_en_zeigen_dieselben_angaben_in_derselben_Gestalt():
    """Keine neue Angabe auf der Seite: gleiche Tags, gleiche Werte (Seriennummer, Geraete-ID), nur die Sprache."""
    for data in (VOLL, SNAPSHOT, {**SNAPSHOT, "zustand": "keine_verbindung"}):
        de, en = render_html(data, "de"), render_html(data, "en")
        assert _gerippe(de) == _gerippe(en)
        assert LANG_RE.search(de).group(1) == "de" and LANG_RE.search(en).group(1) == "en"
        assert de != en
        for wert in ("shg-abcdefghijklmnop", "SHG-0001"):
            assert (wert in de) == (wert in en) and de.count(wert) == en.count(wert)
        for text in ("Hinweistext", "Meldungstext", "Ablehnungstext"):
            assert (text in de) == (text in en)
        assert "{produkt}" not in de and "{produkt}" not in en


def test_die_seite_ohne_sprache_ist_englisch_und_mit_de_deutsch():
    assert LANG_RE.search(render_html(VOLL)).group(1) == "en"
    assert "Eingerichtet" not in render_html(VOLL) and "Set up" in render_html(VOLL)
    de = render_html(VOLL, "de")
    assert "Eingerichtet" in de and ">ja<" in de and ">nein<" in de and ">unbekannt<" in de
    en = render_html(VOLL, "en")
    assert ">yes<" in en and ">no<" in en and ">unknown<" in en and "ja" not in re.sub(r"<[^>]+>", " ", en).split()


def _mit_sprache(port: int, pfad: str, accept: str | None) -> tuple[int, str]:
    status, body, _ = _http(port, "GET", pfad, kopf=None if accept is None else {"Accept-Language": accept})
    return status, body.decode()


@pytest.mark.parametrize(("accept", "erwartet"), [
    (None, "en"), ("de", "de"), ("de-DE,de;q=0.9,en;q=0.8", "de"), ("fr, en;q=0.5", "en"), ("fr", "en"),
    ("en, de;q=0.1", "en"),
])
def test_die_seite_folgt_dem_kopf_ueber_http(lan_server, accept, erwartet):
    for pfad in ("/", "/wlan"):
        status, page = _mit_sprache(lan_server.port, pfad, accept)
        assert status == 200 and LANG_RE.search(page).group(1) == erwartet


@pytest.mark.parametrize("fremd", [
    '"><script>alert(1)</script>', "xx-ZZ-evil", "de\"; onload=\"x", "FR-ch;q=0.9, <b>fett</b>", "../../etc/passwd",
])
def test_der_sprachkopf_wird_nie_ausgegeben(lan_server, fremd):
    for pfad in ("/", "/wlan"):
        status, page = _mit_sprache(lan_server.port, pfad, fremd)
        assert status == 200 and LANG_RE.search(page).group(1) == "en"
        assert fremd not in page and "evil" not in page and "<script" not in page and "fett" not in page
    assert "Accept-Language" not in page


# --- Hinweis auf das uebernehmende Konto: dauerhaft ---

def test_die_seite_zeigt_uebernommen_und_die_maske_dauerhaft(geraet):
    stande = (
        (_anzeige("nicht_uebernommen", device_state="nicht_uebernommen", eingerichtet=False), False),
        (_anzeige("wartet_auf_einrichtung", eingerichtet=False, konto_hinweis="a***@e***.com"), True),
        (_anzeige("regelt", konto_hinweis="a***@e***.com"), True),
        (_anzeige("keine_verbindung", server_ok=False, konto_hinweis="a***@e***.com"), True),
    )
    for anzeige, uebernommen in stande:
        geraet.letzte_anzeige = anzeige
        seite_de = render_html(seite(geraet), "de")
        assert ("übernommen · a***@e***.com" in seite_de) is uebernommen, anzeige.zustand
        assert ("claimed · a***@e***.com" in render_html(seite(geraet), "en")) is uebernommen


def test_die_seite_vor_der_uebernahme_und_ohne_anzeige_zeigt_keine_uebernahme(geraet):
    geraet.letzte_anzeige = None
    assert "übernommen" not in render_html(seite(geraet), "de")
    geraet.letzte_anzeige = _anzeige("nicht_uebernommen", device_state="nicht_uebernommen", eingerichtet=False)
    data = seite(geraet)
    assert data["konto_hinweis"] is None and data["device_state"] == "nicht_uebernommen"
    assert "übernommen" not in render_html(data, "de").replace(ZUSTAND_TEXTE["nicht_uebernommen"], "")


def test_uebernommen_ohne_hinweis_zeigt_nur_uebernommen(geraet):
    geraet.letzte_anzeige = _anzeige("regelt")
    seite_de = render_html(seite(geraet), "de")
    assert "<td>übernommen</td>" in seite_de and "·" not in seite_de
    assert "<td>claimed</td>" in render_html(seite(geraet), "en")


def test_nach_der_freigabe_zeigt_die_seite_keinen_hinweis_mehr(geraet):
    geraet.letzte_anzeige = _anzeige("regelt", konto_hinweis="a***@e***.com")
    assert "a***@e***.com" in render_html(seite(geraet), "de")
    geraet.letzte_anzeige = _anzeige("nicht_uebernommen", device_state="nicht_uebernommen", eingerichtet=False)
    assert "a***@e***.com" not in render_html(seite(geraet), "de")


def test_der_hinweis_wird_wie_jedes_feld_maskiert_und_ist_nicht_im_diagnostics_auszug(geraet):
    geraet.letzte_anzeige = _anzeige("regelt", konto_hinweis='a***@<b onload="x">***.com')
    page = render_html(seite(geraet), "de")
    assert "<b onload" not in page and "&lt;b onload=&quot;x&quot;&gt;" in page
    assert "konto_hinweis" not in geraet.snapshot()


def test_render_html_kennt_einen_auszug_ohne_die_neuen_felder():
    assert "übernommen" not in render_html(SNAPSHOT, "de").replace(ZUSTAND_TEXTE["nicht_uebernommen"], "")
