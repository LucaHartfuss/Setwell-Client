"""Vertragspruefung der Host-Dienste des Gateways gegen die Kopie im Geraetekern (smartheat_device.wire), die zeichengleich zum Server bleibt
(test_device_wire.py::test_the_copy_is_literal und Contract-Check 49). Der Test importiert den Updater, und der
importiert smartheat_core, smartheat_gateway und smartheat_host; er braucht also den Quellbaum des Gateways, nicht nur
die Standardbibliothek."""
from pathlib import Path
from types import SimpleNamespace

from smartheat_device import wire

from smartheat_host import updater


def _probleme_47(updater, software_errors) -> list[str]:
    """Die Gruende des Gateway-Updaters (REASONS und der Rueckweg ohne Ablehnung
    RETRY_REASON) sind Gruende des Vertrags (SOFTWARE_ERRORS); die Laufzeit meldet sie als up/result (dokument
    software)."""
    allowed = set(software_errors)
    problems = []
    retry = getattr(updater, "RETRY_REASON", None)
    if not isinstance(retry, str):
        problems.append("RETRY_REASON fehlt im Gateway-Updater")
    elif retry not in allowed:
        problems.append(f"RETRY_REASON {retry!r} steht nicht in SOFTWARE_ERRORS")
    reasons = getattr(updater, "REASONS", None)
    if not isinstance(reasons, tuple):
        problems.append("REASONS fehlt im Gateway-Updater")
    else:
        problems += [f"Updater-Grund {reason!r} steht nicht in SOFTWARE_ERRORS" for reason in reasons
                     if reason not in allowed]
    return problems


def test_check_47_gruende_des_updaters_sind_gruende_des_vertrags():
    assert updater.REASONS and updater.RETRY_REASON in updater.REASONS
    assert _probleme_47(updater, wire.SOFTWARE_ERRORS) == []


def test_die_gruende_des_systemwechsels_sind_gruende_des_vertrags_und_die_alten_bleiben():
    system = (updater.SYSTEM_DOWNLOAD, updater.SYSTEM_INSTALLATION, updater.SYSTEM_FEHLSTART, updater.SYSTEM_UNGESUND,
              updater.SYSTEM_NETZPROBE)
    assert system == ("system_download", "system_installation", "system_fehlstart", "system_ungesund", "system_netzprobe")
    assert set(system) <= set(updater.REASONS) and set(system) <= set(wire.SOFTWARE_ERRORS)
    # das Container-Update meldet weiter die bisherigen Gruende
    assert {"manifest_ungueltig", "start_fehlgeschlagen", "ungesund", "server_unerreichbar"} <= set(updater.REASONS)


def test_die_werte_der_einstellung_updates_sind_die_des_vertrags():
    from smartheat_host import kanal

    assert kanal.UPDATES_FUNKTIONEN == wire.UPDATES_FUNKTIONEN
    assert kanal.UPDATES_SICHERHEIT == wire.UPDATES_SICHERHEIT
    assert updater.EINSTELLUNG_AUS in wire.SOFTWARE_ERRORS


def test_check_47_meldet_gruende_ausserhalb_des_vertrags():
    problems = _probleme_47(updater, ("manifest_ungueltig",))
    assert "RETRY_REASON 'server_unerreichbar' steht nicht in SOFTWARE_ERRORS" in problems
    assert "Updater-Grund 'ungesund' steht nicht in SOFTWARE_ERRORS" in problems
    assert "Updater-Grund 'manifest_ungueltig' steht nicht in SOFTWARE_ERRORS" not in problems


def test_check_47_meldet_fehlende_konstanten():
    assert _probleme_47(SimpleNamespace(), wire.SOFTWARE_ERRORS) == [
        "RETRY_REASON fehlt im Gateway-Updater", "REASONS fehlt im Gateway-Updater"]


def test_led_liest_das_code_fenster_so_wie_die_laufzeit_es_schreibt(tmp_path):
    """Schreiber (smartheat_gateway.geraet_host.ZustandsDatei, Container) und Leser (led.state_from_file, Host) der
    Datei agent_state.json: `code_fenster` als echtes bool neben `zustand`; ein offenes Fenster zeigt code_sichtbar,
    ein geschlossenes den Zustand."""
    import json

    from smartheat_gateway.geraet_host import ZustandsDatei
    from smartheat_host import led

    pfad = tmp_path / "agent_state.json"
    datei = ZustandsDatei(pfad, lambda: "2027-01-15T07:00:00+00:00", lambda: 0.0)
    datei.update("nicht_uebernommen", True)
    assert json.loads(pfad.read_text())["code_fenster"] is True
    assert led.state_from_file(pfad) == "code_sichtbar"
    datei.update("nicht_uebernommen", False)
    assert json.loads(pfad.read_text())["code_fenster"] is False
    assert led.state_from_file(pfad) == "nicht_uebernommen"
    datei.update("nicht_uebernommen")  # ohne Angabe: kein Fenster
    assert led.state_from_file(pfad) == "nicht_uebernommen"


def test_der_hotspot_liest_uebernommen_so_wie_die_laufzeit_es_schreibt(tmp_path):
    """Schreiber (ZustandsDatei, Container) und Leser (wlan.uebernommen_lesen, Host) von `uebernommen` in agent_state.json:
    ein echtes bool; false heisst nicht uebernommen, die Voreinstellung der Laufzeit uebernommen."""
    from smartheat_gateway.geraet_host import ZustandsDatei
    from smartheat_host import wlan

    pfad = tmp_path / "agent_state.json"
    datei = ZustandsDatei(pfad, lambda: "2027-01-15T07:00:00+00:00", lambda: 0.0)
    datei.update("nicht_uebernommen", uebernommen=False)
    assert wlan.uebernommen_lesen(pfad) is False
    datei.update("nicht_uebernommen", uebernommen=True)
    assert wlan.uebernommen_lesen(pfad) is True
    datei.update("startet")  # vor dem ersten Takt der Anzeige
    assert wlan.uebernommen_lesen(pfad) is True


def test_der_hotspot_oeffnet_kein_fenster_wenn_der_schreiber_uebernommen_unbekannt_laesst(tmp_path):
    """Der Schreiber meldet bei unbekanntem Stand `uebernommen: true` (Test im Container); fehlt oder ist das Feld Null, liest der
    Host ebenfalls uebernommen: unbekannt zykelt nie. Nur ein echtes `false` heisst nicht uebernommen."""
    import json

    from smartheat_host import wlan

    pfad = tmp_path / "agent_state.json"
    for inhalt in ({"zustand": "startet", "uebernommen": None}, {"zustand": "startet"}, {"uebernommen": True}):
        pfad.write_text(json.dumps(inhalt))
        assert wlan.uebernommen_lesen(pfad) is True
    pfad.write_text(json.dumps({"uebernommen": False}))
    assert wlan.uebernommen_lesen(pfad) is False


def test_die_konstanten_des_wlan_clients_sind_die_des_host_servers():
    """Der Client im Container (smartheat_gateway.wlan_uebergabe) kopiert die Konstanten der Gegenstelle; er darf das
    Host-Paket nicht importieren."""
    from smartheat_gateway import wlan_uebergabe as client
    from smartheat_host import wlan_uebergabe as host

    for name in ("STANDARD_PFAD", "BEFEHL_MAX_BYTES", "NETZE_MAX", "ART_SCAN", "ART_ZUSTAND", "ART_SPEICHERN",
                 "ART_VERBINDEN", "ART_UEBERNAHME_FEHLER", "UEBERNAHME_GRUENDE"):
        assert getattr(client, name) == getattr(host, name), name
    quelle = Path(client.__file__).read_text(encoding="utf-8")
    assert "import smartheat_host" not in quelle and "from smartheat_host" not in quelle


def test_der_container_liest_die_wechseldatei_so_wie_der_wlan_dienst_sie_schreibt(tmp_path):
    """Schreiber (Host-Dienst) und Leser (Geraete-Host im Container) von host/wlan_wechsel.json: Dateiname und Feld `zaehler`."""
    from smartheat_gateway import geraet_host
    from smartheat_host import wlan_dienst

    assert geraet_host.WECHSEL_DATEI == wlan_dienst.WECHSEL_DATEI
    dienst = wlan_dienst.Dienst.__new__(wlan_dienst.Dienst)
    dienst._wechsel_datei = tmp_path / wlan_dienst.WECHSEL_DATEI
    dienst._wechsel_datei.parent.mkdir()
    dienst._wechsel_schreiben()
    dienst._wechsel_schreiben()
    from smartheat_core import dateien
    inhalt = dateien.lesen_json(tmp_path / geraet_host.WECHSEL_DATEI)
    assert geraet_host.GatewayDeviceHost._zaehler(inhalt) == 2


def test_die_adresse_des_hotspots_im_container_ist_die_des_hosts():
    """Die Geraeteseite im Container laesst die WLAN-Wahl nur aus dem Hotspot-Netz zu und kopiert dessen Adresse."""
    from smartheat_gateway import diagnose
    from smartheat_host import wlan

    assert diagnose.HOTSPOT_ADRESSE == wlan.HOTSPOT_ADRESSE


def test_der_dhcp_bereich_im_container_ist_der_des_hosts():
    """Die Geraeteseite nennt dem Besucher den Bereich, aus dem der Hotspot Adressen vergibt; der Host schreibt ihn in die
    dnsmasq-Konfiguration."""
    import ipaddress

    from smartheat_gateway import diagnose
    from smartheat_host import wlan, wlan_funk

    netz = ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).network
    assert netz.network_address + wlan_funk.DHCP_VON == diagnose.HOTSPOT_DHCP_VON
    assert netz.network_address + wlan_funk.DHCP_BIS == diagnose.HOTSPOT_DHCP_BIS


def test_die_frist_der_erfolgsseite_ist_die_des_verbindungsversuchs_im_host():
    """Die Erfolgsseite sagt, nach etwa wie vielen Sekunden der Hotspot wieder aufgeht: der Host haelt den Versuch so lange."""
    from smartheat_gateway import diagnose
    from smartheat_host import wlan

    assert diagnose.VERBINDUNG_MAX_S == wlan.VERBINDUNG_MAX_S


def test_der_wlan_client_spricht_mit_dem_echten_host_server():
    """Jede Art einmal: Client (Container) gegen UebergabeServer mit Uebergabe (Host), Funk als Attrappe."""
    import os
    import shutil
    import tempfile
    import threading

    from smartheat_gateway.wlan_uebergabe import HostZustand, WlanUebergabe
    from smartheat_host import wlan
    from smartheat_host.wlan_uebergabe import Uebergabe, UebergabeServer

    class Funk:
        def __init__(self):
            self.aufrufe = []

        def scan(self):
            return ["Eins", "Zwei"]

        def verbinden(self, ssid, passwort):
            self.aufrufe.append(("verbinden", ssid, len(passwort)))

        def profil_ersetzen(self, ssid, passwort):
            raise AssertionError("kein Profil vor dem Erfolg")

    funk = Funk()
    uebergabe = Uebergabe(funk)
    uebergabe.hotspot_ist_quelle(lambda: True)
    uebergabe.entscheidung_melden(wlan.Entscheidung(wlan.FUNK_HOTSPOT, "Grund"))
    ordner = Path(tempfile.mkdtemp(prefix="w"))  # kurz genug fuer AF_UNIX
    server = UebergabeServer(ordner / "w.sock", uebergabe, erlaubte_uid=os.getuid(), lese_frist_s=1.0)
    server.oeffnen()
    ende = threading.Event()

    def bedienen():
        while not ende.is_set():
            server.bedienen(0.05)

    thread = threading.Thread(target=bedienen, daemon=True)
    thread.start()
    try:
        client = WlanUebergabe(pfad=ordner / "w.sock", frist_s=2.0)
        scan = client.scan()
        assert scan.ok and scan.zustand == HostZustand(("Eins", "Zwei"), wlan.FUNK_HOTSPOT, None, False, True)
        assert client.verbinden().grund == "kein_kandidat"  # eine Ablehnung des Hosts kommt mit ihrem Grund an
        speichern = client.speichern("Heimnetz", "geheimes-passwort-123")
        assert speichern.ok and speichern.zustand.kandidat is True
        assert client.verbinden().ok and funk.aufrufe == []  # die Antwort kommt vor dem Funk-Versuch
        uebergabe.versuch_ausfuehren()  # den fuehrt der Takt des Dienstes aus
        assert funk.aufrufe == [("verbinden", "Heimnetz", 21)]  # Laenge der Passphrase, nicht eines abgeleiteten Schluessels
        assert client.uebernahme_fehler("abgelehnt").ok
    finally:
        ende.set()
        thread.join(timeout=10)
        server.schliessen()
        shutil.rmtree(ordner, ignore_errors=True)
    assert uebergabe.uebernahme_fehler_abholen() == "abgelehnt"
