"""Die WLAN-Seite im Hotspot ist erreichbar, waehrend die Laufzeit die Anlage regelt: eine Flut paralleler Aufrufe aus dem
Hotspot-Bereich haelt die Regelung nicht auf, ein Absender aus dem Hausnetz bekommt keine Antwort, ein uebergrosser Kopf
wird ohne Antwort geschlossen, es gibt hoechstens `HOTSPOT_SITZUNG_MAX` Sitzungen, und kein Geheimnis gelangt ins Log.
Die Verbindungen laufen ueber echte Sockets auf 127.0.0.1 (der Hotspot-Bereich liegt in dieser Welt auf 127.0.0.10 bis
127.0.0.50) gegen den Server, den die Laufzeit selbst startet."""
import logging

import pytest
from anlagen import konfiguration
from welt_diagnose import Flut, seite_holen, sitzung_aus, wlan_senden

from smartheat_gateway.anmeldung import HOTSPOT_SITZUNG_MAX

PARALLEL = 30
KANARIE_SSID = "KANARIE-netz-2e8a51"  # Name des Heimnetzes (Kanarienwert)
KANARIE_PASSWORT = "KANARIE-wlan-7d1f3b"  # WLAN-Passwort des Kunden (Kanarienwert)
WERTE = ({"curve": 0.9, "level": -5.0, "room_setpoint": 21.0}, {"curve": 0.9, "level": -5.0, "room_setpoint": 23.0})


@pytest.mark.akzeptanz("AK-G9-05")
def test_hotspot_flut_stoert_die_regelung_nicht_und_haelt_die_grenzen(welt, caplog):
    caplog.set_level(logging.DEBUG)
    port, wlan = welt.diagnose_vorbereiten()
    welt.starten()
    welt.verbinden()
    welt.einrichten(1, konfiguration("viessmann_vicare"))
    welt.bis_nach_tagestick(22.0)

    def zyklus(nr: int) -> bool:
        """Ein Tag, eine Antwort des Dienstes mit anderem Wunschwert; ob die Laufzeit den Hebel geschrieben hat."""
        vorher = welt.anlagenstand()["geschrieben_um"].get("room_setpoint")
        seq = welt.neuer_tag_mit_tick(22.0)
        welt.vom_server("down/setpoints", {"schema": 5, "kreis": 1, "seq": seq, "ts": welt.uhr.wand().isoformat(),
                                           "status": "ok", "reason": None, "levers": WERTE[nr % 2], "learned": {}})
        welt.runde(2)
        stand = welt.anlagenstand()
        soll = WERTE[nr % 2]["room_setpoint"]
        return stand["geschrieben_um"].get("room_setpoint") != vorher and stand["hebel"]["room_setpoint"] == soll

    assert zyklus(0)  # die Regelung schreibt vor der Flut
    flut = Flut(port, PARALLEL)
    zyklen = geschrieben = 0
    while flut.laeuft():  # die Laufzeit arbeitet weiter, solange die Flut laeuft
        zyklen += 1
        geschrieben += zyklus(zyklen)
    flut.warten()
    assert zyklen >= 1 and geschrieben == zyklen, (zyklen, geschrieben)  # jede Antwort wurde waehrend der Flut geschrieben

    # der Hotspot-Bereich wird bedient (jeder Aufruf bekommt die Seite samt Sitzung), alles andere bleibt ohne Antwort
    assert [code for code, _ in flut.antworten] == [200] * PARALLEL, flut.antworten
    assert all(cookie and cookie.startswith("shg_sitzung=") for _, cookie in flut.antworten)
    assert flut.lan_antwort == b"", flut.lan_antwort[:80]  # Absender im Hausnetz: Verbindung zu, ohne Antwort
    assert flut.kopf_antwort == b"", flut.kopf_antwort[:80]  # der Kopf von 6 MB: Verbindung zu, ohne Antwort

    # hoechstens HOTSPOT_SITZUNG_MAX Sitzungen: bei MAX + 2 Aufrufen aus MAX + 2 verschiedenen Adressen nacheinander
    # gelten nur die juengsten MAX (die juengsten zuerst geprueft, denn eine ungueltige Sitzung legt beim Abweisen eine neue an)
    sitzungen = []
    for nr in range(HOTSPOT_SITZUNG_MAX + 2):
        code, kopf, koerper = seite_holen(port, f"127.0.0.{21 + nr}")
        assert code == 200
        sitzungen.append(sitzung_aus(kopf, koerper))
    codes = [wlan_senden(port, f"127.0.0.{21 + nr}", cookie, csrf, KANARIE_SSID, KANARIE_PASSWORT)
             for nr, (cookie, csrf) in reversed(list(enumerate(sitzungen)))]
    assert codes == [200] * HOTSPOT_SITZUNG_MAX + [401] * 2, codes
    assert wlan.gespeichert == [(KANARIE_SSID, KANARIE_PASSWORT)] * HOTSPOT_SITZUNG_MAX  # nur gueltige Sitzungen schreiben

    # hoechstens eine Sitzung je Adresse: holt eine Adresse mehrfach, gilt nur ihre juengste (diese zuerst geprueft)
    absender = "127.0.0.40"
    mehrfach = []
    for _ in range(3):
        code, kopf, koerper = seite_holen(port, absender)
        assert code == 200
        mehrfach.append(sitzung_aus(kopf, koerper))
    codes = [wlan_senden(port, absender, cookie, csrf, KANARIE_SSID, KANARIE_PASSWORT)
             for cookie, csrf in reversed(mehrfach)]
    assert codes == [200, 401, 401], codes
    sitzungen += mehrfach

    # kein Geheimnis im Log: weder WLAN-Passwort noch Sitzung noch CSRF-Token
    protokoll = caplog.text
    assert caplog.records  # das Log wird erfasst
    geheimnisse = [KANARIE_PASSWORT] + [wert for paar in sitzungen for wert in paar]
    geheimnisse += [cookie.partition("=")[2].partition(";")[0] for _, cookie in flut.antworten]
    for geheimnis in geheimnisse:
        assert geheimnis not in protokoll
