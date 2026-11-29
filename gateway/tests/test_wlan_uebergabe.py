"""Socket-Client des Containers zur WLAN-Uebergabe an den Host: eine Verbindung je Anfrage, nie eine Ausnahme nach oben,
nie das Passwort im Log oder im Ergebnis. Die Gegenstelle ist hier ein kleiner Test-Server (echter Unix-Socket in einem
kurzen Verzeichnis unter TMPDIR); der Vertrag mit dem echten Host-Server steht in host/tests/test_vertrag_im_host.py."""
import json
import logging
import time
from pathlib import Path

import pytest
from wlan_server import GUTER_ZUSTAND, gut

from smartheat_gateway import wlan_uebergabe
from smartheat_gateway.wlan_uebergabe import HOST_NICHT_ERREICHBAR, Ergebnis, HostZustand, WlanUebergabe

PASSWORT = "geheimes-passwort-123"

def client(ordner, frist_s=1.0):
    return WlanUebergabe(pfad=ordner / "w.sock", frist_s=frist_s)


# --- gute Antworten ---

def test_scan_schickt_art_scan_und_gibt_den_zustand_zurueck(ordner, wlan_host):
    s = wlan_host(gut())
    ergebnis = client(ordner).scan()
    assert json.loads(s.anfragen[0]) == {"art": "scan"}
    assert ergebnis == Ergebnis(True, None, HostZustand(("Eins", "Zwei"), "hotspot", None, False, True))


def test_zustand_schickt_art_zustand_und_gibt_den_zustand_zurueck(ordner, wlan_host):
    s = wlan_host(gut())
    ergebnis = client(ordner).zustand()
    assert json.loads(s.anfragen[0]) == {"art": "zustand"}
    assert ergebnis == Ergebnis(True, None, HostZustand(("Eins", "Zwei"), "hotspot", None, False, True))


def test_hotspot_aktiv_ist_das_ist_des_hosts_und_fehlt_es_gilt_es_als_falsch(ordner, wlan_host):
    wlan_host(gut(hotspot_aktiv=False))
    ergebnis = client(ordner).zustand()
    assert ergebnis.ok and ergebnis.zustand.funk == "hotspot" and ergebnis.zustand.hotspot_aktiv is False


def test_fehlt_hotspot_aktiv_in_der_antwort_gilt_es_als_falsch(ordner, wlan_host):
    roh = {k: v for k, v in GUTER_ZUSTAND.items() if k != "hotspot_aktiv"}
    wlan_host(lambda zeile: json.dumps({"ok": True, "zustand": roh}).encode() + b"\n")
    ergebnis = client(ordner).zustand()
    assert ergebnis.ok and ergebnis.zustand.funk == "hotspot" and ergebnis.zustand.hotspot_aktiv is False


def test_hotspot_aktiv_kein_bool_ist_eine_ungueltige_antwort(ordner, wlan_host):
    wlan_host(gut(hotspot_aktiv=1))
    assert client(ordner).zustand() == Ergebnis(False, HOST_NICHT_ERREICHBAR, HostZustand((), None, None, False))


def test_speichern_schickt_ssid_und_passwort(ordner, wlan_host):
    s = wlan_host(gut(kandidat=True))
    ergebnis = client(ordner).speichern("Heimnetz", PASSWORT)
    assert json.loads(s.anfragen[0]) == {"art": "speichern", "ssid": "Heimnetz", "passwort": PASSWORT}
    assert ergebnis.ok is True and ergebnis.zustand.kandidat is True


def test_verbinden_und_uebernahme_fehler(ordner, wlan_host):
    s = wlan_host(gut())
    c = client(ordner)
    assert c.verbinden().ok is True
    assert c.uebernahme_fehler("abgelehnt").ok is True
    assert [json.loads(a) for a in s.anfragen] == [{"art": "verbinden"},
                                                   {"art": "uebernahme_fehler", "grund": "abgelehnt"}]


def test_scan_wartet_auf_einen_host_der_sechs_sekunden_braucht(ordner, wlan_host):
    """Der Scan unter hostapd dauert bis zu 20 s; die Standardfrist muss ihn abwarten (kein `frist_s` uebersteuert)."""
    antwort = gut()

    def langsam(zeile):
        time.sleep(6.0)
        return antwort(zeile)

    wlan_host(langsam)
    ergebnis = WlanUebergabe(pfad=ordner / "w.sock").scan()
    assert ergebnis.ok is True and ergebnis.zustand.netze == ("Eins", "Zwei")


def test_die_fristen_je_art_decken_den_scan_und_halten_den_rest_kurz():
    assert wlan_uebergabe.FRIST_SCAN_S >= 25.0
    for art in (wlan_uebergabe.ART_SPEICHERN, wlan_uebergabe.ART_VERBINDEN, wlan_uebergabe.ART_UEBERNAHME_FEHLER):
        assert wlan_uebergabe.FRISTEN_S[art] <= 5.0
    assert wlan_uebergabe.FRISTEN_S[wlan_uebergabe.ART_SCAN] == wlan_uebergabe.FRIST_SCAN_S
    assert wlan_uebergabe.FRISTEN_S[wlan_uebergabe.ART_ZUSTAND] == wlan_uebergabe.FRIST_ZUSTAND_S <= 2.0


def test_verbinden_kehrt_sofort_zurueck_und_haengt_nicht_am_versuch(ordner, wlan_host):
    """Der Host antwortet auf `verbinden` sofort; der Client wartet nicht auf den Versuch (bis ~90 s)."""
    wlan_host(gut())
    start = time.monotonic()
    assert WlanUebergabe(pfad=ordner / "w.sock").verbinden().ok is True
    assert time.monotonic() - start < 1.0


def test_verbinden_gibt_bei_einem_nicht_antwortenden_host_nach_der_kurzen_frist_auf(ordner, wlan_host):
    """Der Host bedient den Socket waehrend eines Versuchs nicht: die kurze Frist, nicht die des Scans."""
    wlan_host(None, warten=True)
    start = time.monotonic()
    _unerreichbar(WlanUebergabe(pfad=ordner / "w.sock").verbinden())
    assert time.monotonic() - start < wlan_uebergabe.FRIST_SCAN_S - 5.0


def test_ein_unbekannter_grund_geht_nicht_an_den_host(ordner, wlan_host):
    s = wlan_host(gut())
    ergebnis = client(ordner).uebernahme_fehler("irgendwas")
    assert ergebnis.ok is False and ergebnis.grund == "grund_ungueltig" and s.anfragen == []


def test_die_ablehnung_des_hosts_kommt_mit_grund_und_zustand(ordner, wlan_host):
    antwort = json.dumps({"ok": False, "grund": "kein_fenster", "zustand": GUTER_ZUSTAND}).encode() + b"\n"
    wlan_host(lambda _zeile: antwort)
    ergebnis = client(ordner).speichern("Heimnetz", PASSWORT)
    assert ergebnis.ok is False and ergebnis.grund == "kein_fenster" and ergebnis.zustand.funk == "hotspot"


def test_zu_grosse_anfrage_geht_nicht_an_den_host(ordner, wlan_host):
    s = wlan_host(gut())
    ergebnis = client(ordner).speichern("a" * 32, "p" * 2000)
    assert ergebnis.ok is False and ergebnis.grund == "zu_gross" and s.anfragen == []


def test_sonderzeichen_im_passwort_bleiben_eine_zeile(ordner, wlan_host):
    s = wlan_host(gut())
    client(ordner).speichern("Netz", 'pa"ss\näü\\wort')
    assert s.anfragen[0].count(b"\n") == 1
    assert json.loads(s.anfragen[0])["passwort"] == 'pa"ss\näü\\wort'


# --- Fehler: nie eine Ausnahme, immer host_nicht_erreichbar ---

def _unerreichbar(ergebnis):
    assert ergebnis == Ergebnis(False, HOST_NICHT_ERREICHBAR, HostZustand((), None, None, False))


def test_fehlender_socket(ordner):
    _unerreichbar(client(ordner).scan())


def test_keine_antwort_nach_der_frist(ordner, wlan_host):
    wlan_host(None, warten=True)
    _unerreichbar(client(ordner, frist_s=0.3).scan())


def test_verbindung_ohne_antwort_geschlossen(ordner, wlan_host):
    wlan_host(lambda _zeile: None)
    _unerreichbar(client(ordner).scan())


@pytest.mark.parametrize("roh", [
    b"kein json\n",
    b"[1, 2]\n",
    b'{"ok": "ja", "zustand": {}}\n',
    b'{"ok": true}\n',
    b'{"ok": true, "zustand": {"netze": "x", "funk": null, "verbindungsfehler": null, "kandidat": false}}\n',
    b'{"ok": true, "zustand": {"netze": [1], "funk": null, "verbindungsfehler": null, "kandidat": false}}\n',
    b'{"ok": true, "zustand": {"netze": [], "funk": 3, "verbindungsfehler": null, "kandidat": false}}\n',
    b'{"ok": true, "zustand": {"netze": [], "funk": null, "verbindungsfehler": null, "kandidat": 1}}\n',
    b'{"ok": false, "zustand": {"netze": [], "funk": null, "verbindungsfehler": null, "kandidat": false}}\n',
    b'{"ok": true, "zustand": {"netze": [], "funk": null, "verbindungsfehler": null, "kandidat": false}}',
])
def test_kaputte_antwort(ordner, wlan_host, roh):
    wlan_host(lambda _zeile: roh)
    _unerreichbar(client(ordner).scan())


def test_zu_lange_antwort(ordner, wlan_host):
    netze = ["x" * 32] * 3000  # weit ueber der Obergrenze
    roh = json.dumps({"ok": True, "zustand": {**GUTER_ZUSTAND, "netze": netze}}).encode() + b"\n"
    assert len(roh) > wlan_uebergabe.ANTWORT_MAX_BYTES
    wlan_host(lambda _zeile: roh)
    _unerreichbar(client(ordner).scan())


def test_zu_viele_netze(ordner, wlan_host):
    wlan_host(gut(netze=["n"] * (wlan_uebergabe.NETZE_MAX + 1)))
    _unerreichbar(client(ordner).scan())


def test_eine_antwort_bis_zur_obergrenze_wird_gelesen(ordner, wlan_host):
    netze = ["x" * 32] * wlan_uebergabe.NETZE_MAX
    wlan_host(gut(netze=netze))
    assert client(ordner).scan().zustand.netze == tuple(netze)


def test_das_passwort_steht_nie_im_log_und_nie_im_ergebnis(ordner, wlan_host, caplog):
    caplog.set_level(logging.DEBUG)
    c = client(ordner)
    ergebnisse = [c.speichern("Heimnetz", PASSWORT)]  # kein Socket
    wlan_host(lambda _zeile: b"kaputt: " + PASSWORT.encode() + b"\n")
    ergebnisse.append(c.speichern("Heimnetz", PASSWORT))
    assert PASSWORT not in caplog.text and PASSWORT not in repr(ergebnisse)
    assert "Heimnetz" not in caplog.text


def test_kein_befehl_des_servers_erreicht_den_client():
    quelle = (Path(wlan_uebergabe.__file__).parent / "befehle.py").read_text(encoding="utf-8")
    assert "wlan_uebergabe" not in quelle and "WlanUebergabe" not in quelle


def test_eine_unerwartete_ausnahme_geht_nicht_nach_oben(ordner, monkeypatch):
    def kaputt(*_args, **_kwargs):
        raise RuntimeError("unerwartet " + PASSWORT)

    monkeypatch.setattr(wlan_uebergabe.socket, "socket", kaputt)
    _unerreichbar(client(ordner).speichern("Heimnetz", PASSWORT))
