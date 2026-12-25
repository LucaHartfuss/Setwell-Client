"""Zeitsteuerung der WLAN-Einrichtung: reine Logik ueber Zustand und eine Test-Uhr (`sekunden` stellt der Test vor).

Randwerte: je Grenze eine Sekunde davor und genau an der Grenze; jede Folge laeuft ueber mindestens zwei Zyklen."""
import dataclasses
import json
import os
import time

import pytest

from smartheat_host import wlan

MIN = 60


class Lauf:
    """Fuehrt den Zustand mit; `schritt(t, **aenderung)` merkt sich die Eingaben fuer die folgenden Schritte."""

    def __init__(self, **eingaben):
        self.zustand = wlan.Zustand(laufzeit_seit=0.0)  # die Laufzeit lebt seit dem Start, auch wenn der erste Takt spaeter kommt
        self.eingaben = {"kabel": False, "wlan": False, "profil": False, "uebernommen": False, "probestart": False,
                         "kollision": False, "laufzeit": True, "client": False}
        self.eingaben.update(eingaben)
        self.entscheidung = None

    def schritt(self, t, *, versuch=None, **aenderung):
        self.eingaben.update(aenderung)
        e = self.eingaben
        eingabe = wlan.Eingabe(sekunden=t, kabel_adresse=e["kabel"], wlan_adresse=e["wlan"], profil_gespeichert=e["profil"],
                               uebernommen=e["uebernommen"], probestart=e["probestart"], netz_kollision=e["kollision"],
                               laufzeit_lebt=e["laufzeit"], versuch=versuch, hotspot_client=e["client"])
        self.zustand, self.entscheidung = wlan.schritt(self.zustand, eingabe)
        return self.entscheidung

    def funk(self, t, **kw):
        return self.schritt(t, **kw).funk


def pruefe_folge(lauf, folge):
    for t, soll in folge:
        assert lauf.funk(t) == soll, f"t={t}"


H, C = wlan.FUNK_HOTSPOT, wlan.FUNK_CLIENT


def test_die_zeitwerte_stehen_wie_in_der_spec():
    assert (wlan.ERSTSTART_WARTEN_S, wlan.SUCHE_S) == (2 * MIN, 5 * MIN)
    assert not hasattr(wlan, "ERSTSTART_FENSTER_S")
    assert (wlan.PROFIL_WARTEN_S, wlan.PROFIL_FENSTER_S) == (10 * MIN, 10 * MIN)
    assert wlan.NACH_UEBERNAHME_S == 30 * MIN
    assert not hasattr(wlan, "UEBERNAHME_FEHLER_FENSTER_S")
    assert "uebernahme_fehler" not in {f.name for f in dataclasses.fields(wlan.Eingabe)}
    assert "uebernahme_fehler_bis" not in {f.name for f in dataclasses.fields(wlan.Zustand)}
    assert wlan.VERBINDUNG_MAX_S == 90  # HS-32
    from smartheat_host import wlan_funk as f
    assert (f.IWD_BEREIT_FRIST_S + f.NETZ_SUCHE_FRIST_S + f.SCAN_WARTEN_S + f.VERBINDEN_FRIST_S
            + f.ADRESSE_FRIST_S) <= wlan.VERBINDUNG_MAX_S


# --- HS-9: erster Start ohne gespeichertes WLAN ---------------------------------------------------------------------

def test_erster_start_ohne_wlan_wartet_2_min_und_bleibt_dann_dauerhaft_offen_ohne_suche():
    lauf = Lauf()
    pruefe_folge(lauf, [(0, wlan.FUNK_NICHTS), (119, wlan.FUNK_NICHTS), (120, H)])
    for minuten in (30, 31, 35, 36, 40, 70, 100, 600):
        entscheidung = lauf.schritt(minuten * MIN)
        assert entscheidung.funk == H, f"min={minuten}"
        assert "such" not in entscheidung.grund.lower()


def test_profil_geloescht_waehrend_der_suche_oeffnet_sofort_das_dauerfenster():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(1100, H), (1300, C)])  # Suche zwischen zwei Fenstern
    pruefe_folge(lauf, [(1301, C)])
    assert lauf.funk(1302, profil=False) == H
    for t in (1500, 2200, 3000, 9000):
        entscheidung = lauf.schritt(t)
        assert entscheidung.funk == H, f"t={t}"
        assert "such" not in entscheidung.grund.lower()


def test_profil_geloescht_waehrend_eines_fensters_haelt_es_offen_ohne_suche():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(700, H)])
    assert lauf.funk(1150, profil=False) == H
    for t in (1250, 1400, 2400, 9000):
        assert lauf.funk(t) == H, f"t={t}"


def test_profil_geloescht_nach_uebernahme_haelt_die_30_min_grenze():
    lauf = Lauf(uebernommen=True, profil=True)
    pruefe_folge(lauf, [(1300, C)])
    assert lauf.funk(1302, profil=False) == H
    pruefe_folge(lauf, [(1799, H), (1800, wlan.FUNK_NICHTS), (5000, wlan.FUNK_NICHTS)])


def test_ohne_gespeichertes_wlan_oeffnet_nach_einem_netzverlust_das_fenster_ohne_ende():
    lauf = Lauf(wlan=True)
    pruefe_folge(lauf, [(0, wlan.FUNK_NICHTS), (5000, wlan.FUNK_NICHTS)])
    lauf.schritt(6000, wlan=False)
    pruefe_folge(lauf, [(6119, wlan.FUNK_NICHTS), (6120, H), (8000, H), (12000, H)])


def test_mit_gespeichertem_wlan_nach_10_min_fenster_10_min_dazwischen_5_min_suche():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [
        (0, C), (599, C), (600, H),
        (1199, H), (1200, C),
        (1499, C), (1500, H),
        (2099, H), (2100, C),
        (2399, C), (2400, H),
        (2999, H), (3000, C),
    ])


def test_der_grund_nennt_die_phase_lesbar():
    lauf = Lauf()
    assert "wartet" in lauf.schritt(10).grund.lower()
    assert "offen" in lauf.schritt(200).grund.lower()
    assert "such" in Lauf(profil=True).schritt(1300).grund.lower()
    assert lauf.schritt(200).grund


def test_verbindungsverlust_vor_der_uebernahme_zaehlt_ab_dem_verlust():
    lauf = Lauf(profil=True, wlan=True)
    pruefe_folge(lauf, [(0, C), (4999, C)])
    lauf.schritt(5000, wlan=False)
    pruefe_folge(lauf, [(5599, C), (5600, H)])


def test_netz_dazwischen_setzt_die_wartezeit_zurueck():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(0, C), (500, C)])
    lauf.schritt(550, wlan=True)  # Netz kurz da
    lauf.schritt(560, wlan=False)  # wieder weg
    pruefe_folge(lauf, [(1159, C), (1160, H)])


def test_internet_dns_oder_serverausfall_zaehlen_nicht_nur_adressen():
    # Mit Adresse (Kabel oder WLAN) gilt Netz da, egal was dahinter ist: die Logik kennt nur die Adressen.
    for kw in ({"kabel": True}, {"wlan": True}):
        lauf = Lauf(**kw)
        pruefe_folge(lauf, [(0, wlan.FUNK_NICHTS), (120, wlan.FUNK_NICHTS), (2000, wlan.FUNK_NICHTS),
                            (4020, wlan.FUNK_NICHTS)])


# --- HS-9: nach der Uebernahme ---------------------------------------------------------------------------------------

def test_nach_uebernahme_ohne_wlan_oeffnet_nur_in_den_ersten_30_min_nach_dem_start():
    lauf = Lauf(uebernommen=True)
    pruefe_folge(lauf, [
        (0, wlan.FUNK_NICHTS), (119, wlan.FUNK_NICHTS), (120, H),
        (1799, H), (1800, wlan.FUNK_NICHTS),
        (2220, wlan.FUNK_NICHTS), (4020, wlan.FUNK_NICHTS), (4320, wlan.FUNK_NICHTS), (9000, wlan.FUNK_NICHTS),
    ])


def test_nach_uebernahme_mit_wlan_gilt_derselbe_zyklus_nur_bis_minute_30():
    lauf = Lauf(uebernommen=True, profil=True)
    pruefe_folge(lauf, [
        (599, C), (600, H), (1199, H), (1200, C), (1499, C), (1500, H), (1799, H), (1800, C),
        (2100, C), (2400, C), (3000, C), (5000, C),
    ])


def test_nach_uebernahme_oeffnet_ein_verbindungsverlust_im_betrieb_nie():
    lauf = Lauf(uebernommen=True, profil=True, wlan=True)
    pruefe_folge(lauf, [(0, C), (3000, C)])
    lauf.schritt(3001, wlan=False)
    for t in (3600, 3601, 4000, 6000, 9000, 20000):
        assert lauf.funk(t) != H, f"t={t}"


def test_nach_uebernahme_oeffnet_ein_verlust_in_den_ersten_30_min_nicht_wenn_das_netz_schon_da_war():
    lauf = Lauf(uebernommen=True, profil=True, wlan=True)
    lauf.schritt(10)
    lauf.schritt(100, wlan=False)
    for t in (700, 1000, 1799, 1800):
        assert lauf.funk(t) != H, f"t={t}"


def test_nach_uebernahme_schliesst_ein_netz_den_hotspot_der_ersten_30_min():
    lauf = Lauf(uebernommen=True)
    assert lauf.funk(500) == H
    assert lauf.funk(1000, kabel=True) != H


def test_vor_der_uebernahme_oeffnet_der_verlust_im_betrieb_nach_der_wartezeit():
    lauf = Lauf(uebernommen=False, profil=True, wlan=True)
    pruefe_folge(lauf, [(0, C), (7000, C)])
    lauf.schritt(8000, wlan=False)
    pruefe_folge(lauf, [(8599, C), (8600, H)])


# --- HS-7: das Kabel hat Vorrang -------------------------------------------------------------------------------------

@pytest.mark.parametrize("uebernommen", [False, True])
@pytest.mark.parametrize("profil", [False, True])
def test_mit_kabel_oeffnet_der_hotspot_nie(uebernommen, profil):
    lauf = Lauf(kabel=True, uebernommen=uebernommen, profil=profil)
    for t in (0, 119, 120, 600, 1000, 1919, 1920, 2220, 4020, 9000):
        assert lauf.funk(t) != H, f"t={t}"
    assert "kabel" in lauf.entscheidung.grund.lower()


def test_ein_kabel_bei_offenem_hotspot_schliesst_ihn():
    lauf = Lauf()
    assert lauf.funk(125) == H
    assert lauf.funk(130, kabel=True) != H
    assert "kabel" in lauf.entscheidung.grund.lower()
    # Kabel wieder ab: das Netz fehlt von neuem, die Wartezeit zaehlt ab dem Verlust
    assert lauf.funk(500, kabel=False) == wlan.FUNK_NICHTS
    pruefe_folge(lauf, [(500 + 119, wlan.FUNK_NICHTS), (500 + 120, H)])


def test_das_kabel_schliesst_auch_das_fenster_nach_einem_verbindungsfehler():
    lauf = Lauf()
    lauf.schritt(100, versuch=wlan.VERSUCH_PASSWORT_FALSCH)
    assert lauf.funk(101) == H
    assert lauf.funk(102, kabel=True) != H


# --- Probestart und Netzprobe ----------------------------------------------------------------------------------------

def test_waehrend_probestart_oeffnet_kein_fenster_und_ein_offenes_schliesst():
    lauf = Lauf()
    assert lauf.funk(125) == H
    assert lauf.funk(200, probestart=True) != H
    assert "probestart" in lauf.entscheidung.grund.lower()
    assert lauf.funk(5000, probestart=True) != H


def test_nach_dem_probestart_zaehlt_die_wartezeit_ab_dessen_ende():
    lauf = Lauf()
    lauf.schritt(300, probestart=True)  # letzte Beobachtung des Probestarts
    assert lauf.funk(400, probestart=False) == wlan.FUNK_NICHTS
    assert lauf.funk(419) == wlan.FUNK_NICHTS  # 2 min nach der letzten Beobachtung noch nicht
    assert lauf.funk(420) == H


def test_probestart_sperrt_auch_den_verbindungsfehler():
    lauf = Lauf(probestart=True)
    assert lauf.funk(100, versuch=wlan.VERSUCH_NETZ_FEHLT) != H


# --- HS-10 / HS-14: Verbindungsversuch -------------------------------------------------------------------------------

def test_liegt_ein_netz_des_geraets_im_hotspot_netz_oeffnet_kein_fenster():
    """Fail-closed (Planung 2026-11-28): kein Zyklus-Fenster, kein Fenster nach einem Fehlschlag; ein
    offenes Fenster schliesst, der Grund nennt keine Adresse."""
    lauf = Lauf(profil=True, wlan=True, kollision=True)
    assert lauf.funk(1, versuch=wlan.VERSUCH_PASSWORT_FALSCH) == C
    assert "." not in lauf.entscheidung.grund and "Netz" in lauf.entscheidung.grund
    offen = Lauf()
    assert offen.funk(2 * MIN) == H
    assert offen.funk(2 * MIN + 1, kollision=True) != H
    assert offen.funk(2 * MIN + 2, kollision=False) == H


@pytest.mark.parametrize("adressen, soll", [
    (["192.168.178.20/24"], False), ([], False), (["10.213.47.9/24"], True), (["10.213.0.5/16"], True),
    (["10.213.48.1/24"], False), (["192.168.1.2/24", "10.0.0.1/8"], True), (["fe80::1/64"], False),
    (["kaputt"], True)])
def test_kollision_erkennt_ueberlappende_netze_und_ist_im_zweifel_wahr(adressen, soll):
    assert wlan.HOTSPOT_ADRESSE == "10.213.47.1/24"
    assert wlan.netz_kollision(adressen) is soll


@pytest.mark.parametrize("fehler, wort", [(wlan.VERSUCH_PASSWORT_FALSCH, "passwort"), (wlan.VERSUCH_NETZ_FEHLT, "netz")])
def test_ein_fehlschlag_oeffnet_den_hotspot_sofort_mit_lesbarem_grund_und_ersetzt_das_profil_nicht(fehler, wort):
    lauf = Lauf(profil=True)
    lauf.schritt(0)
    e = lauf.schritt(720, versuch=fehler)
    assert e.funk == H
    assert e.profil_ersetzen is False
    assert e.verbindungsfehler == fehler
    assert wort in e.grund.lower()
    assert "fehlgeschlagen" in e.grund.lower()
    # ohne weiteres Ereignis bleibt der Hotspot und der Fehler lesbar
    e = lauf.schritt(721)
    assert e.funk == H and e.verbindungsfehler == fehler and e.profil_ersetzen is False


def test_der_fehlschlag_oeffnet_auch_ausserhalb_des_zyklus_und_endet_nach_dem_fenster():
    lauf = Lauf(profil=True)  # kein Netz; um Minute 20 ist der Zyklus in der Suche zwischen zwei Fenstern
    pruefe_folge(lauf, [(1199, H), (1200, C)])
    assert lauf.funk(1250, versuch=wlan.VERSUCH_PASSWORT_FALSCH) == H
    assert lauf.funk(1499) == H


def test_erfolg_meldet_profil_ersetzen_einmal_und_oeffnet_nichts():
    lauf = Lauf()
    e = lauf.schritt(520, versuch=wlan.VERSUCH_ERFOLG)
    assert e.profil_ersetzen is True
    assert e.funk != H
    assert e.verbindungsfehler is None


def test_profil_ersetzen_nur_beim_erfolg():
    lauf = Lauf()
    for t, v in [(10, None), (30, wlan.VERSUCH_PASSWORT_FALSCH), (40, wlan.VERSUCH_NETZ_FEHLT)]:
        assert lauf.schritt(t, versuch=v).profil_ersetzen is False


def test_fehlschlag_nach_uebernahme_und_den_ersten_30_min_oeffnet_nicht():
    lauf = Lauf(uebernommen=True, profil=True)
    assert lauf.funk(2000, versuch=wlan.VERSUCH_NETZ_FEHLT) != H


def test_uebernommen_ausdruecklich_zaehlt_nur_ein_echtes_true_in_frischer_datei(tmp_path):
    pfad = tmp_path / "agent_state.json"
    jetzt = lambda: os.path.getmtime(pfad) + 10  # noqa: E731
    for inhalt, soll in (({"uebernommen": True}, True), ({"uebernommen": False}, False), ({"uebernommen": None}, False),
                         ({"zustand": "startet"}, False), ({"uebernommen": "ja"}, False)):
        pfad.write_text(json.dumps(inhalt))
        assert wlan.uebernommen_ausdruecklich(pfad, jetzt) is soll, inhalt
    pfad.write_text(json.dumps({"uebernommen": True}))
    assert wlan.uebernommen_ausdruecklich(pfad, lambda: os.path.getmtime(pfad) + wlan.STAND_ALTER_MAX_S + 1) is False
    pfad.write_text("kaputt{")
    assert wlan.uebernommen_ausdruecklich(pfad, jetzt) is False
    assert wlan.uebernommen_ausdruecklich(tmp_path / "fehlt.json") is False


def test_eine_datei_mit_stempel_in_der_zukunft_ist_nicht_frisch(tmp_path):
    # Wanduhr nach einem Stromabbruch hinter st_mtime (fake-hwclock): negatives Alter ist Zweifel, nicht frisch
    jetzt = 1_000_000.0
    pfad = _datei(tmp_path, {"uebernommen": True, "zustand": "startet"})
    os.utime(pfad, (jetzt + 100, jetzt + 100))
    assert wlan.laufzeit_lebt(pfad, lambda: jetzt) is False
    assert wlan.uebernommen_ausdruecklich(pfad, lambda: jetzt) is False  # Zweifel: nicht uebernommen
    pfad.write_text(json.dumps({"uebernommen": False}))
    os.utime(pfad, (jetzt + 100, jetzt + 100))
    assert wlan.uebernommen_lesen(pfad, lambda: jetzt) is True  # Zweifel: uebernommen


def test_laufzeit_lebt_nur_bei_frischer_lesbarer_datei_mit_objekt(tmp_path):
    jetzt = 1_000_000.0
    pfad = _datei(tmp_path, {"zustand": "startet"})
    os.utime(pfad, (jetzt - 300, jetzt - 300))
    assert wlan.laufzeit_lebt(pfad, lambda: jetzt) is True  # genau 5 min: noch frisch
    os.utime(pfad, (jetzt - 301, jetzt - 301))
    assert wlan.laufzeit_lebt(pfad, lambda: jetzt) is False
    assert wlan.laufzeit_lebt(_datei(tmp_path, {}), lambda: time.time()) is True
    for inhalt in ("kaputt{", "", "[1, 2]", "null", "5"):
        assert wlan.laufzeit_lebt(_datei(tmp_path, inhalt)) is False, inhalt
    assert wlan.laufzeit_lebt(tmp_path / "fehlt.json") is False
    assert wlan.laufzeit_lebt(tmp_path) is False
    assert wlan.laufzeit_lebt(_datei(tmp_path, '{"x": "' + "a" * 70000 + '"}')) is False


def test_ohne_lebende_laufzeit_oeffnet_kein_hotspot_auch_nicht_nach_einem_fehlschlag():
    for profil in (False, True):
        lauf = Lauf(profil=profil, laufzeit=False)
        assert lauf.schritt(0).grund == "Laufzeit fehlt: kein Hotspot"
        assert all(lauf.funk(t) != H for t in range(60, 4000, 60))
        assert lauf.funk(4100, versuch=wlan.VERSUCH_PASSWORT_FALSCH) != H
        assert lauf.funk(4110) != H


def test_der_hotspot_wartet_2_min_ab_dem_ersten_stand_der_laufzeit():
    lauf = Lauf(laufzeit=False)
    assert lauf.funk(0) != H and lauf.funk(500) != H
    assert lauf.funk(600, laufzeit=True) != H
    assert lauf.funk(600 + 2 * MIN - 1) != H
    assert lauf.funk(600 + 2 * MIN) == H


def test_ein_toter_takt_der_laufzeit_setzt_die_wartezeit_zurueck():
    lauf = Lauf()
    assert lauf.funk(0) != H and lauf.funk(100) != H
    assert lauf.funk(200, laufzeit=False) != H
    assert lauf.funk(300, laufzeit=True) != H
    assert lauf.funk(300 + 2 * MIN - 1) != H
    assert lauf.funk(300 + 2 * MIN) == H


def test_ein_netz_dazwischen_setzt_die_wartezeit_weiter_zurueck():
    lauf = Lauf(laufzeit=False)
    lauf.funk(0)
    lauf.funk(1000, laufzeit=True)
    lauf.funk(1050, wlan=True)
    assert lauf.funk(1100, wlan=False) != H
    assert lauf.funk(1100 + 2 * MIN) == H


def test_ein_erfolg_loescht_den_alten_fehler():
    lauf = Lauf()
    lauf.schritt(200, versuch=wlan.VERSUCH_NETZ_FEHLT)
    assert lauf.schritt(210, versuch=wlan.VERSUCH_ERFOLG).verbindungsfehler is None


def test_hoechstens_fuenf_fehlschlaege_verlaengern_das_fenster_danach_laeuft_es_zum_ende_aus():
    lauf = Lauf(profil=True)
    for t in (100, 200, 300, 400, 500):  # jeder verlaengert: das Fenster reicht bis 500 + 10 min
        assert lauf.funk(t, versuch=wlan.VERSUCH_PASSWORT_FALSCH) == H
    assert lauf.funk(900, versuch=wlan.VERSUCH_PASSWORT_FALSCH) == H  # der sechste verlaengert nicht mehr
    pruefe_folge(lauf, [(1099, H), (1100, H)])  # das regulaere Fenster (ab 600) laeuft bis 1200
    pruefe_folge(lauf, [(1199, H), (1200, C)])  # mit Verlaengerung stuende hier noch H (bis 1500)


def test_nach_dem_ende_des_fensters_zaehlen_die_fehlschlaege_neu():
    lauf = Lauf(profil=True)
    for t in (100, 200, 300, 400, 500, 900):
        lauf.funk(t, versuch=wlan.VERSUCH_NETZ_FEHLT)
    assert lauf.funk(1250) == C  # die Suche zwischen zwei Fenstern: nichts mehr offen
    assert lauf.funk(1300, versuch=wlan.VERSUCH_NETZ_FEHLT) == H  # ein neuer Lauf von Fehlschlaegen
    assert lauf.funk(1499) == H


def test_ein_fehlschlag_oeffnet_nicht_mehr_wenn_das_heim_wlan_inzwischen_verbunden_ist():
    lauf = Lauf(profil=True)
    assert lauf.funk(700, versuch=wlan.VERSUCH_PASSWORT_FALSCH) == H
    e = lauf.schritt(710, wlan=True)  # die Altprofile sind zurueck und iwd verbindet sich
    assert e.funk == C and "Netz vorhanden" in e.grund


def test_die_grundtexte_enthalten_weder_ssid_noch_adresse():
    lauf = Lauf()
    for t, kw in [(10, {}), (200, {}), (2000, {}), (300, {"versuch": wlan.VERSUCH_PASSWORT_FALSCH}), (301, {"kabel": True})]:
        grund = lauf.schritt(t, **kw).grund
        assert grund and "ssid" not in grund.lower()


# --- Lesefunktion "uebernommen" --------------------------------------------------------------------------------------

def _datei(tmp_path, inhalt, alter=0.0):
    pfad = tmp_path / "agent_state.json"
    pfad.write_text(inhalt if isinstance(inhalt, str) else json.dumps(inhalt))
    stempel = time.time() - alter
    os.utime(pfad, (stempel, stempel))
    return pfad


def test_nur_ein_echtes_false_gilt_als_nicht_uebernommen(tmp_path):
    assert wlan.uebernommen_lesen(_datei(tmp_path, {"zustand": "regelt", "uebernommen": False})) is False
    assert wlan.uebernommen_lesen(_datei(tmp_path, {"zustand": "regelt", "uebernommen": True})) is True


@pytest.mark.parametrize("wert", ["false", 0, None, "", [], {}, "nein"])
def test_andere_werte_als_false_gelten_als_uebernommen(tmp_path, wert):
    assert wlan.uebernommen_lesen(_datei(tmp_path, {"uebernommen": wert})) is True


@pytest.mark.parametrize("inhalt", ["{}", '{"zustand": "regelt"}', "kein json", "", "[1, 2]", "null", '{"uebernommen": fals',
                                    "\x00\x01"])
def test_fehlendes_feld_oder_kaputte_datei_gilt_als_uebernommen(tmp_path, inhalt):
    assert wlan.uebernommen_lesen(_datei(tmp_path, inhalt)) is True


def test_fehlende_datei_gilt_als_uebernommen(tmp_path):
    assert wlan.uebernommen_lesen(tmp_path / "gibt_es_nicht.json") is True


def test_verzeichnis_oder_zu_grosse_datei_gilt_als_uebernommen(tmp_path):
    assert wlan.uebernommen_lesen(tmp_path) is True
    gross = _datei(tmp_path, '{"uebernommen": false, "x": "' + "a" * 70000 + '"}')
    assert wlan.uebernommen_lesen(gross) is True


def test_symlink_gilt_als_uebernommen(tmp_path):
    ziel = _datei(tmp_path, {"uebernommen": False})
    link = tmp_path / "link.json"
    link.symlink_to(ziel)
    assert wlan.uebernommen_lesen(link) is True


def test_eine_datei_aelter_als_5_min_gilt_als_uebernommen(tmp_path):
    jetzt = 1_000_000.0
    pfad = _datei(tmp_path, {"uebernommen": False})
    os.utime(pfad, (jetzt - 300, jetzt - 300))
    assert wlan.uebernommen_lesen(pfad, lambda: jetzt) is False  # genau 5 min: noch frisch
    os.utime(pfad, (jetzt - 301, jetzt - 301))
    assert wlan.uebernommen_lesen(pfad, lambda: jetzt) is True
    os.utime(pfad, (jetzt - 299, jetzt - 299))
    assert wlan.uebernommen_lesen(pfad, lambda: jetzt) is False


# --- Hotspot-Fenster mit angemeldetem Geraet -------------------------------------------------------------------------

NACHLAUF = 30 * MIN


def test_der_nachlauf_betraegt_30_min():
    assert wlan.HOTSPOT_NACHLAUF_S == 30 * MIN
    assert "hotspot_client" in {f.name for f in dataclasses.fields(wlan.Eingabe)}


def test_angemeldetes_geraet_haelt_das_fenster_ueber_das_regulaere_ende_offen():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(599, C), (600, H), (700, H)])
    lauf.eingaben["client"] = True
    pruefe_folge(lauf, [(1000, H), (1199, H), (1200, H), (1201, H), (1300, H)])


def test_ohne_angemeldetes_geraet_endet_das_fenster_nach_der_uhr():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(600, H), (1199, H), (1200, C), (1300, C)])


def test_der_deckel_von_30_min_greift_trotz_angemeldetem_geraet():
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1199, H), (1200, H)])
    # die regulaeren Fenster ab 1500 und 2400 verlaengern den Deckel nicht: er zaehlt ab dem ersten regulaeren Ende
    pruefe_folge(lauf, [(1500, H), (2100, H), (2399, H), (1200 + NACHLAUF - 1, H)])
    assert lauf.funk(1200 + NACHLAUF) != H
    assert lauf.funk(1200 + NACHLAUF + 1) != H  # das Geraet ist noch da: kein neuer Nachlauf


def test_nach_dem_deckel_oeffnet_das_naechste_regulaere_fenster_wieder_und_zaehlt_neu():
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1200, H), (3000, C), (3100, C), (3300, H), (3900, H), (3900 + NACHLAUF - 1, H)])
    assert lauf.funk(3900 + NACHLAUF) != H


def test_verlaesst_das_geraet_das_fenster_nach_dem_regulaeren_ende_schliesst_es():
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1200, H), (1300, H)])
    assert lauf.funk(1302, client=False) != H


def test_ein_geraet_nach_dem_regulaeren_ende_oeffnet_das_geschlossene_fenster_nicht():
    lauf = Lauf(profil=True)
    pruefe_folge(lauf, [(600, H), (1200, C)])
    assert lauf.funk(1210, client=True) != H


def test_ein_geraet_im_wartefenster_oeffnet_nichts():
    assert Lauf(profil=True, client=True).funk(100) != H


def test_ohne_gespeichertes_wlan_ist_das_dauerfenster_unveraendert_offen():
    lauf = Lauf(profil=False, client=True)
    pruefe_folge(lauf, [(119, wlan.FUNK_NICHTS), (120, H), (5000, H)])


@pytest.mark.parametrize("hart", ["kabel", "probestart", "kollision"])
def test_kabel_probestart_und_kollision_schliessen_trotz_angemeldetem_geraet(hart):
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1200, H)])
    assert lauf.funk(1300, **{hart: True}) != H


def test_nach_uebernahme_haelt_ein_geraet_das_fenster_ueber_minute_30_hoechstens_30_min():
    lauf = Lauf(uebernommen=True, client=True)
    pruefe_folge(lauf, [(0, wlan.FUNK_NICHTS), (120, H), (1799, H), (1800, H), (3000, H), (1800 + NACHLAUF - 1, H)])
    assert lauf.funk(1800 + NACHLAUF) != H
    assert lauf.funk(1800 + NACHLAUF + 5) != H


def test_nach_uebernahme_ohne_geraet_endet_das_fenster_bei_minute_30():
    lauf = Lauf(uebernommen=True)
    pruefe_folge(lauf, [(120, H), (1799, H), (1800, wlan.FUNK_NICHTS)])


def test_nach_uebernahme_ein_netz_im_nachlauf_schliesst_trotz_geraet():
    lauf = Lauf(uebernommen=True, client=True)
    pruefe_folge(lauf, [(120, H), (1800, H)])
    assert lauf.funk(2000, kabel=True) != H


def test_nach_uebernahme_ein_netz_vor_minute_30_verhindert_den_nachlauf():
    lauf = Lauf(uebernommen=True, client=True)
    lauf.schritt(10, wlan=True)
    lauf.schritt(100, wlan=False)
    for t in (700, 1800, 1801):
        assert lauf.funk(t) != H, f"t={t}"


def test_ohne_lebende_laufzeit_haelt_ein_angemeldetes_geraet_den_hotspot_nicht_offen():
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1199, H), (1200, H)])
    assert lauf.funk(1300, laufzeit=False) != H
    # nach uebernahme gilt dasselbe im Nachlauf nach Minute 30
    lauf = Lauf(uebernommen=True, client=True)
    pruefe_folge(lauf, [(120, H), (1800, H)])
    assert lauf.funk(1900, laufzeit=False) != H


def test_der_nachlauf_meldet_den_grund_des_fensters():
    lauf = Lauf(profil=True, client=True)
    pruefe_folge(lauf, [(600, H), (1300, H)])
    assert lauf.entscheidung.hotspot_grund == wlan.VERSUCH_NETZ_FEHLT
    lauf = Lauf(uebernommen=True, client=True)
    pruefe_folge(lauf, [(120, H), (1900, H)])
    assert lauf.entscheidung.hotspot_grund == "kein_profil"


def test_die_logik_ruft_keine_uhr_auf():
    import inspect
    quelltext = inspect.getsource(wlan.schritt)
    for name in ("time.", "monotonic", "datetime"):
        assert name not in quelltext


# --- hotspot_grund: der Code, den die Diagnose je Oeffnung meldet ---

def test_hotspot_grund_ohne_profil_und_nicht_uebernommen_ist_einrichtung():
    lauf = Lauf()
    e = lauf.schritt(wlan.ERSTSTART_WARTEN_S)
    assert (e.funk, e.hotspot_grund) == (H, "einrichtung")


def test_hotspot_grund_ohne_profil_nach_der_uebernahme_ist_kein_profil():
    lauf = Lauf(uebernommen=True)
    e = lauf.schritt(wlan.ERSTSTART_WARTEN_S)
    assert (e.funk, e.hotspot_grund) == (H, "kein_profil")


def test_hotspot_grund_im_fenster_mit_profil_ist_netz_fehlt():
    lauf = Lauf(profil=True)
    e = lauf.schritt(wlan.PROFIL_WARTEN_S)
    assert (e.funk, e.hotspot_grund) == (H, "netz_fehlt")


@pytest.mark.parametrize("versuch", [wlan.VERSUCH_PASSWORT_FALSCH, wlan.VERSUCH_NETZ_FEHLT])
def test_hotspot_grund_nach_einem_fehlschlag_ist_dessen_code(versuch):
    lauf = Lauf(profil=True)
    e = lauf.schritt(250, versuch=versuch)
    assert (e.funk, e.hotspot_grund) == (H, versuch)
    assert lauf.schritt(260).hotspot_grund == versuch  # solange das Fenster nach dem Fehlschlag gilt


def test_hotspot_grund_fehlt_ohne_hotspot():
    lauf = Lauf(profil=True)
    assert lauf.schritt(10).hotspot_grund is None
    assert lauf.schritt(20, kabel=True).hotspot_grund is None
