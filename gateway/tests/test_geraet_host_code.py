"""Uebernahme-Code des Gateways nur auf Anforderung der Geraeteseite (S-2): `code_anfordern` im Seiten-Thread, nur fuer ein
nicht uebernommenes, bereites Geraet; hoechstens ein neuer Code je 60 s, das erneute Anzeigen ist nicht gedrosselt; das
Fenster (15 min) und die Drossel stehen nur im Speicher. Die Zustandsdatei traegt `uebernommen`, `code_bereit` und
`code_fehler`; ein Fehlergrund des Geraetekerns geht je Wechsel einmal an den Rueckruf."""
import json
import threading

import pytest
import world as welt_modul
from geraet_welt import Welt
from wlan_server import gut

from smartheat_device import bootstrap
from smartheat_device.host import Anzeige
from smartheat_gateway import geraet_host as gh
from smartheat_gateway.diagnose import render_html, seite
from smartheat_gateway.geraet_host import ZustandsDatei
from smartheat_gateway.wlan_uebergabe import WlanUebergabe


@pytest.fixture
def welt(tmp_path, clock):
    return Welt(tmp_path, clock)


def _anzeige(zustand="nicht_uebernommen", **changes):
    values = dict(zustand=zustand, server_ok=True, device_state="nicht_uebernommen", eingerichtet=False,
                  hinweise=(), meldungen=(), konfiguration_abgelehnt=None)
    values.update(changes)
    return Anzeige(**values)


def _takt(welt, anzeige=None):
    welt.host.anzeigen(anzeige or _anzeige())


def _datei(welt):
    return json.loads(welt.paths.agent_state.read_text())


# --- code_anfordern: wann kein Code entsteht ---

def test_ohne_anfrage_nie_ein_code(welt, clock):
    for _ in range(5):
        _takt(welt)
        clock.advance(400.0)
    assert welt.device.code_aufrufe == 0 and welt.host.code_sichtbar() is False
    assert _datei(welt)["code_fenster"] is False and _datei(welt)["code_bereit"] is False


def test_uebernommen_gibt_keinen_code(welt):
    _takt(welt, _anzeige("wartet_auf_einrichtung", device_state="uebernommen"))
    assert welt.host.code_anfordern() is None and welt.device.code_aufrufe == 0


def test_vor_der_ersten_anzeige_ist_das_geraet_nicht_bereit(welt):
    assert welt.host.code_anfordern() is None and welt.device.code_aufrufe == 0


def test_ohne_geraetekern_ist_das_geraet_nicht_bereit(tmp_path, clock):
    welt = Welt(tmp_path, clock)
    host = gh.GatewayDeviceHost(welt.paths, welt.mirror, host_dir=welt.host_dir, clock=clock)
    host.letzte_anzeige = _anzeige()
    assert host.code_anfordern() is None


def test_ein_gesperrtes_geraet_gibt_keinen_code(welt):
    _takt(welt, _anzeige("gesperrt", device_state="gesperrt"))
    assert welt.host.code_anfordern() is None and welt.device.code_aufrufe == 0


# --- code_anfordern: Erzeugen, Drossel, Fenster ---

def test_der_erste_aufruf_erzeugt_den_code_und_oeffnet_das_fenster(welt):
    _takt(welt)
    code = welt.host.code_anfordern()
    assert code == welt.device.uebernahme_code and welt.device.code_aufrufe == 1
    _takt(welt)
    assert welt.host.code_sichtbar() is True
    assert _datei(welt)["code_fenster"] is True and _datei(welt)["code_bereit"] is False  # anhaengig: Server kennt ihn nicht
    welt.device.code_angenommen = True
    _takt(welt)
    assert _datei(welt)["code_bereit"] is True  # sofort nach der Annahme, nicht im Minutentakt
    data = seite(welt.host, welt.device)
    assert data["code"] == welt.device.identity.claim_code and data["geraet"] == welt.device.identity.device_id
    assert "ABCDEFGHIJKLMNOP" in render_html(data)


@pytest.mark.parametrize("abstand", [0.0, 30.0, 59.9])
def test_erneutes_anzeigen_binnen_60s_liefert_denselben_code(welt, clock, abstand):
    _takt(welt)
    erster = welt.host.code_anfordern()
    clock.advance(abstand)
    assert welt.host.code_anfordern() == erster
    assert welt.device.code_aufrufe == 1


@pytest.mark.parametrize("abstand", [60.0, 61.0, 600.0])
def test_nach_60s_entsteht_ein_neuer_code(welt, clock, abstand):
    _takt(welt)
    erster = welt.host.code_anfordern()
    clock.advance(abstand)
    zweiter = welt.host.code_anfordern()
    assert zweiter != erster and zweiter == welt.device.uebernahme_code and welt.device.code_aufrufe == 2


def test_erneutes_anzeigen_verlaengert_das_fenster(welt, clock):
    _takt(welt)
    welt.host.code_anfordern()
    clock.advance(50.0)
    welt.host.code_anfordern()
    clock.advance(gh.CODE_FENSTER_SEKUNDEN - 1.0)
    _takt(welt)
    assert welt.host.code_sichtbar() is True
    clock.advance(2.0)
    _takt(welt)
    assert welt.host.code_sichtbar() is False and _datei(welt)["code_fenster"] is False


def test_ein_fehlergrund_ohne_code_wird_nicht_ausgegeben(welt):
    _takt(welt)
    welt.host.code_anfordern()
    welt.device.uebernahme_code = None  # abgelehnt: der Geraetekern gibt keinen Code mehr frei
    welt.device.code_fehler_grund = "abgelehnt"
    assert welt.host.code_anfordern() is None


@pytest.mark.parametrize("zustand", ["startet", "gesperrt"])
def test_code_nur_solange_code_zeigen(welt, zustand):
    _takt(welt)
    welt.host.code_anfordern()
    _takt(welt, _anzeige(zustand))
    assert welt.host.code_sichtbar() is False and _datei(welt)["code_fenster"] is False
    assert seite(welt.host, welt.device)["code"] is None


def test_ein_geraet_das_uebernommen_wird_schliesst_das_sichtbare_fenster(welt):
    _takt(welt)
    welt.host.code_anfordern()
    _takt(welt)
    assert welt.host.code_sichtbar() is True
    _takt(welt, _anzeige("wartet_auf_einrichtung", device_state="uebernommen"))
    assert welt.host.code_sichtbar() is False and _datei(welt)["code_fenster"] is False
    assert seite(welt.host, welt.device)["code"] is None


def test_ohne_anfrage_keine_geraete_id_und_kein_code_auf_der_seite(welt):
    _takt(welt)
    data = seite(welt.host, welt.device)
    assert data["code"] is None and data["geraet"] is None
    page = render_html(data)
    assert "ABCDEFGHIJKLMNOP" not in page and "shg-aaaaaaaaaaaaaaaa" not in page


def test_gleichzeitige_anfragen_erzeugen_hoechstens_einen_code(welt):
    _takt(welt)
    ergebnisse = []
    threads = [threading.Thread(target=lambda: ergebnisse.append(welt.host.code_anfordern())) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert welt.device.code_aufrufe == 1 and len(set(ergebnisse)) == 1


# --- Fehlerrueckruf ---

def test_ein_fehlergrund_geht_je_wechsel_einmal_an_den_rueckruf(tmp_path, clock):
    gemeldet = []
    welt = Welt(tmp_path, clock, uebernahme_fehler_melden=gemeldet.append)
    for _ in range(3):
        _takt(welt)
    assert gemeldet == []
    welt.device.code_fehler_grund = "abgelehnt"
    for _ in range(3):
        _takt(welt)
    assert gemeldet == ["abgelehnt"] and _datei(welt)["code_fehler"] is True
    welt.device.code_fehler_grund = "frist_abgelaufen"  # Wechsel auf einen anderen Grund
    _takt(welt)
    _takt(welt)
    assert gemeldet == ["abgelehnt", "frist_abgelaufen"]
    welt.device.code_fehler_grund = None  # ein neuer Code loescht den Grund, nichts wird gemeldet
    _takt(welt)
    assert gemeldet == ["abgelehnt", "frist_abgelaufen"] and _datei(welt)["code_fehler"] is False
    welt.device.code_fehler_grund = "abgelehnt"  # derselbe Grund nach einem Wechsel ist wieder ein Wechsel
    _takt(welt)
    assert gemeldet == ["abgelehnt", "frist_abgelaufen", "abgelehnt"]


def test_der_fehlergrund_geht_ueber_den_wlan_client_an_den_host(tmp_path, clock, ordner, wlan_host):
    """Der Rueckruf des Betriebs ist `WlanUebergabe.uebernahme_fehler`: je Wechsel eine Anfrage an den Host."""
    host = wlan_host(gut())
    client = WlanUebergabe(pfad=ordner / "w.sock", frist_s=1.0)
    welt = Welt(tmp_path, clock, uebernahme_fehler_melden=client.uebernahme_fehler)
    for _ in range(3):
        _takt(welt)
    assert host.anfragen == []
    welt.device.code_fehler_grund = "frist_abgelaufen"
    for _ in range(3):
        _takt(welt)
    assert [json.loads(a) for a in host.anfragen] == [{"art": "uebernahme_fehler", "grund": "frist_abgelaufen"}]


def test_ein_unerreichbarer_host_stoert_die_anzeige_nicht(tmp_path, clock, ordner):
    client = WlanUebergabe(pfad=ordner / "fehlt.sock", frist_s=1.0)
    welt = Welt(tmp_path, clock, uebernahme_fehler_melden=client.uebernahme_fehler)
    welt.device.code_fehler_grund = "abgelehnt"
    _takt(welt)
    _takt(welt)
    assert _datei(welt)["code_fehler"] is True


def test_ein_scheiternder_rueckruf_stoert_die_anzeige_nicht(tmp_path, clock):
    def kaputt(grund):
        raise RuntimeError("kaputt")

    welt = Welt(tmp_path, clock, uebernahme_fehler_melden=kaputt)
    welt.device.code_fehler_grund = "abgelehnt"
    _takt(welt)
    _takt(welt)
    assert _datei(welt)["code_fehler"] is True


# --- code_bereit: erst nach der Annahme durch den Server ---

def test_code_bereit_gilt_erst_nach_der_annahme_und_nicht_bei_einem_uebernommenen_geraet(welt):
    welt.device.uebernahme_code = "ABCDEFGHIJKLMNOP"  # ein Code liegt vor, der Server kennt den Hash noch nicht
    _takt(welt)
    assert _datei(welt)["code_bereit"] is False
    welt.device.code_angenommen = True
    _takt(welt)
    assert _datei(welt)["code_bereit"] is True and _datei(welt)["code_fehler"] is False
    _takt(welt, _anzeige("regelt", device_state="uebernommen", eingerichtet=True))
    assert _datei(welt)["code_bereit"] is False  # uebernommen


def test_ein_fehlergrund_zeigt_code_fehler_und_nicht_code_bereit(welt):
    welt.device.code_fehler_grund = "frist_abgelaufen"  # der Geraetekern nimmt dabei code_angenommen zurueck
    _takt(welt)
    assert _datei(welt)["code_bereit"] is False and _datei(welt)["code_fehler"] is True


def test_bereit_und_fehler_der_led_datei_kommen_aus_einer_einzigen_abfrage_des_geraetekerns(welt, monkeypatch):
    """code_bereit und code_fehler stammen aus code_status (eine Sperre), nicht aus zwei getrennten Lesungen."""
    monkeypatch.setattr(type(welt.device), "code_status", property(lambda self: (True, None)))
    welt.device.code_angenommen, welt.device.code_fehler_grund = False, "abgelehnt"  # die Einzelwerte zaehlen nicht
    _takt(welt)
    assert _datei(welt)["code_bereit"] is True and _datei(welt)["code_fehler"] is False


# --- Zustandsdatei ---

def test_die_zustandsdatei_traegt_die_drei_felder(tmp_path):
    pfad = tmp_path / "agent_state.json"
    datei = ZustandsDatei(pfad, lambda: "2027-01-15T07:00:00+00:00", lambda: 0.0)
    datei.update("startet")
    assert json.loads(pfad.read_text()) == {
        "zustand": "startet", "seit": "2027-01-15T07:00:00+00:00", "ts": "2027-01-15T07:00:00+00:00",
        "code_fenster": False, "uebernommen": True, "code_bereit": False, "code_fehler": False}
    datei.update("startet", uebernommen=False, code_bereit=True, code_fehler=True)  # jedes Feld ein eigener Wechsel
    gelesen = json.loads(pfad.read_text())
    assert (gelesen["uebernommen"], gelesen["code_bereit"], gelesen["code_fehler"]) == (False, True, True)


def test_uebernommen_folgt_dem_geraetestand(welt):
    assert not welt.paths.agent_state.exists()
    _takt(welt, _anzeige(device_state=None))  # frisches Geraet, nie registriert
    assert _datei(welt)["uebernommen"] is False
    _takt(welt, _anzeige("wartet_auf_einrichtung", device_state="uebernommen"))
    assert _datei(welt)["uebernommen"] is True
    _takt(welt, _anzeige("gesperrt", device_state="gesperrt"))
    assert _datei(welt)["uebernommen"] is True  # im Zweifel uebernommen: kein Hotspot fuer ein gesperrtes Geraet


def test_ein_gesperrtes_geraet_gilt_als_uebernommen_auch_wenn_die_platte_nicht_uebernommen_haelt(welt):
    """Gesperrt steht nur im Speicher, `device_state` bleibt auf der Platte `nicht_uebernommen`: kein Hotspot-Fenster."""
    _takt(welt, _anzeige("gesperrt", device_state="nicht_uebernommen"))
    assert _datei(welt)["uebernommen"] is True


def test_ein_eingerichtetes_geraet_gilt_als_uebernommen_auch_ohne_bekannten_stand(welt):
    _takt(welt, _anzeige("regelt", device_state=None, eingerichtet=True))
    assert _datei(welt)["uebernommen"] is True


@pytest.mark.parametrize("inhalt", ["{kaputt", "[]", '{"device_state": "unbekannter_wert"}', '{"device_state": null}'])
def test_ein_unlesbarer_stand_des_geraets_ist_unbekannt_und_gilt_als_uebernommen(welt, inhalt):
    """Unbekannt ist nicht `nicht_uebernommen`: eine unlesbare Stand-Datei darf das Erststart-Fenster nicht oeffnen."""
    welt.paths.device_dir.mkdir(parents=True, exist_ok=True)
    (welt.paths.device_dir / bootstrap.STATE_FILE).write_text(inhalt)
    _takt(welt, _anzeige("startet", device_state=None))
    assert _datei(welt)["uebernommen"] is True


def test_ein_frisches_geraet_ohne_stand_datei_bleibt_nicht_uebernommen(welt):
    """Ein Neugeraet hat vor dem ersten Serverkontakt keine Stand-Datei und braucht das Fenster (Erststart ohne WLAN)."""
    welt.paths.device_dir.mkdir(parents=True, exist_ok=True)
    _takt(welt, _anzeige("startet", device_state=None))
    assert _datei(welt)["uebernommen"] is False


# --- echter Geraetekern: Code ohne Netz, Netz kommt spaeter ---

class _Bootstrap:
    """Server des Bootstraps: erst unerreichbar, dann nimmt er jeden Code an."""

    def __init__(self, welt) -> None:
        self.welt, self.erreichbar, self.hashes = welt, False, []

    def register(self, **kwargs):
        if not self.erreichbar:
            raise bootstrap.Unavailable("register: HTTP 503")
        self.hashes.append(self.welt.device.uebernahme_code)
        return bootstrap.Antwort("nicht_uebernommen", self.welt.zugang)

    def certificate(self):
        raise AssertionError("kein Zertifikat in diesem Test")


def test_ein_code_ohne_netz_wird_nach_der_rueckkehr_des_netzes_registriert(data_dir, monkeypatch, clock):
    welt = welt_modul.GatewayWorld(data_dir, monkeypatch, clock)
    server = _Bootstrap(welt)
    monkeypatch.setattr(welt_modul, "KeinBootstrap", lambda: server)
    for name in (bootstrap.CERTIFICATE_FILE, bootstrap.ENDPOINT_FILE, bootstrap.STATE_FILE):
        (welt.paths.device_dir / name).unlink()  # die Welt legt einen Zugang ab; dieses Geraet ist frisch und nie registriert
    try:
        welt.start_runtime()
        welt.run()
        code = welt.geraet.code_anfordern()
        assert code is not None and welt.device.uebernahme_code == code  # sofort gueltig, ohne Netz
        welt.advance(1.0)
        assert server.hashes == [] and welt.device.uebernahme_code == code
        assert welt.device.code_angenommen is False  # anhaengig: die LED zeigt noch nicht "bereit"
        server.erreichbar = True  # Kabel oder Netz kommt
        welt.advance(bootstrap.RETRY_MAX_SECONDS)
        assert server.hashes == [code] and welt.device.identity.claim_code == code
        assert welt.device.code_angenommen is True
        assert welt.device.code_fehler_grund is None
        welt.advance(bootstrap.RETRY_MAX_SECONDS)
        assert server.hashes == [code]  # genau einmal
    finally:
        welt.close()
