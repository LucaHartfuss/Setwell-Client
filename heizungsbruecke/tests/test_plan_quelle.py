"""Eingabe des geltenden Solls aus den Dokumenten und die Rechnung mit Rueckfall auf den Wunsch (plan_quelle.py)."""
import logging
from datetime import UTC, datetime

import pytest

from smartheat_core.plan import SollErgebnis
from smartheat_runtime.plan_quelle import (
    PlanEingabe,
    betriebsart_lage,
    eingabe_des_geraets,
    geltendes_soll,
    plan_eingabe,
)

JETZT = datetime(2026, 11, 2, 23, 30, tzinfo=UTC)
PLAN = [{"tag": tag, "warm_ab": "06:30", "kuehl_ab": "22:30"} for tag in range(1, 8)]


def _konfiguration(zeitzone="Europe/Berlin", **kreis):
    return {"zeitzone": zeitzone, "kreise": [{"kreis": 2, "aufheizen": "boost", "absenkung_k": 3}, {"kreis": 1, **kreis}]}


def _bedienung(**kreis):
    return {"kreise": [{"kreis": 1, "modus": "manuell", "raum_soll": 20.0}, {"kreis": 2, "modus": "manuell", **kreis}]}


def test_die_eingabe_nimmt_je_kreis_den_eigenen_eintrag_und_die_zone_der_anlage():
    eingabe = plan_eingabe(_konfiguration(), _bedienung(raum_soll=22.0), 2)

    assert eingabe == PlanEingabe(
        zone="Europe/Berlin",
        bedienung={"kreis": 2, "modus": "manuell", "raum_soll": 22.0},
        konfiguration={"kreis": 2, "aufheizen": "boost", "absenkung_k": 3},
    )


@pytest.mark.parametrize("konfiguration", [
    {"kreise": [{"kreis": 1}]},  # keine Zone: ein Dokument vor der Betriebsart
    _konfiguration(zeitzone=""), _konfiguration(zeitzone=None), _konfiguration(zeitzone=3),
    {"zeitzone": "Europe/Berlin", "kreise": [{"kreis": 7}]},  # der Kreis fehlt
    {"zeitzone": "Europe/Berlin", "kreise": [{"kreis": True}]},
    {"zeitzone": "Europe/Berlin"}, None, [], "x",
])
def test_ohne_zone_oder_kreis_gibt_es_keine_eingabe(konfiguration):
    assert plan_eingabe(konfiguration, _bedienung(), 1) is None


@pytest.mark.parametrize("bedienung", [None, {}, {"kreise": []}, {"kreise": "x"}, {"kreise": [{"kreis": 5}]},
                                       {"kreise": [{"kreis": True, "raum_soll": 20.0}]}, []])
def test_ohne_bedienung_des_kreises_gibt_es_keine_eingabe(bedienung):
    assert plan_eingabe(_konfiguration(), bedienung, 1) is None


def test_ohne_plan_ist_das_soll_der_wunsch_und_ohne_soll_quelle_kein_soll():
    assert geltendes_soll(None, 21.0, JETZT, uhr_vertrauenswuerdig=True, soll_quelle_aus=False) == \
        SollErgebnis(21.0, "wunsch", None)
    assert geltendes_soll(None, 21.0, JETZT, uhr_vertrauenswuerdig=True, soll_quelle_aus=True) == \
        SollErgebnis(None, None, None)


def test_mit_plan_rechnet_die_funktion_und_nimmt_den_gemerkten_wunsch_statt_des_dokuments():
    eingabe = plan_eingabe(_konfiguration(absenkung_k=3), _bedienung(raum_soll=17.0, wochenplan=PLAN), 2)
    assert eingabe is not None

    # 23:30 UTC ist in Berlin nach 22:30: kuehle Phase; `raum_soll` des Dokuments (17) zaehlt nicht, der Wunsch 21 schon.
    erg = geltendes_soll(eingabe, 21.0, JETZT, uhr_vertrauenswuerdig=True, soll_quelle_aus=False)

    assert (erg.soll, erg.soll_art) == (18.0, "absenkung")


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", None])
def test_eine_unbrauchbare_eingabe_faellt_auf_den_wunsch_zurueck_ohne_werte_im_log(zone, caplog):
    eingabe = PlanEingabe(zone=zone, bedienung={"kreis": 1, "modus": "manuell", "raum_soll": 21.0}, konfiguration={})

    with caplog.at_level(logging.DEBUG, logger="smartheat_runtime.plan_quelle"):
        erg = geltendes_soll(eingabe, 21.0, JETZT, uhr_vertrauenswuerdig=True, soll_quelle_aus=False)

    assert erg == SollErgebnis(21.0, "wunsch", None)
    assert "Mars" not in caplog.text and "ValueError" in caplog.text


def test_bei_soll_quelle_aus_gibt_es_auch_mit_plan_kein_soll():
    eingabe = plan_eingabe(_konfiguration(), _bedienung(wochenplan=PLAN), 2)

    assert geltendes_soll(eingabe, 21.0, JETZT, uhr_vertrauenswuerdig=True, soll_quelle_aus=True) == \
        SollErgebnis(None, None, None)


def test_die_eingabe_des_geraets_liest_beide_dokumente_bei_jedem_aufruf():
    class Geraet:
        konfig, bedien = _konfiguration(), (_bedienung(raum_soll=22.0), False)

        def konfiguration(self):
            return self.konfig

        def bedienung(self):
            return self.bedien

    geraet = Geraet()

    assert eingabe_des_geraets(geraet, 2).bedienung["raum_soll"] == 22.0
    geraet.bedien = (_bedienung(raum_soll=19.0), True)
    assert eingabe_des_geraets(geraet, 2).bedienung["raum_soll"] == 19.0
    geraet.bedien = (None, False)
    assert eingabe_des_geraets(geraet, 2) is None


class _Speicher:
    def __init__(self, ueb, gesetzt=None):
        self.ueb, self.gesetzt = ueb, gesetzt

    def uebersteuerung(self):
        return self.ueb

    def uebersteuerung_gesetzt(self):
        return self.gesetzt if self.ueb is not None else None


class _Dokumente:
    def __init__(self, **kreis):
        self.kreis = kreis

    def konfiguration(self):
        return {"zeitzone": "Europe/Berlin",
                "kreise": [{"kreis": 1, "absenkung_k": 3, "aufheizdauer_min": {"plan": 60, "weg": 0}}]}

    def bedienung(self):
        return ({"kreise": [{"kreis": 1, "modus": "manuell", **self.kreis}]}, False)


def test_die_lokale_uebersteuerung_gilt_in_der_planeingabe_wenn_der_server_keine_kennt():
    ueber = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(), 1, _Speicher(ueber))
    assert eingabe.bedienung["uebersteuerung"] == ueber
    assert "uebersteuerung" not in eingabe_des_geraets(_Dokumente(), 1, _Speicher(None)).bedienung
    assert "uebersteuerung" not in eingabe_des_geraets(_Dokumente(), 1).bedienung


def test_die_lokale_uebersteuerung_bringt_ihren_setzzeitpunkt_mit():
    ueber = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(), 1, _Speicher(ueber, "2026-11-02T23:00:00Z"))
    assert eingabe.bedienung["uebersteuerung"] == {**ueber, "gesetzt": "2026-11-02T23:00:00Z"}
    assert ueber == {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}  # der Speicher bleibt unberuehrt


def test_die_gespiegelte_uebersteuerung_des_servers_geht_der_lokalen_vor():
    server = {"temp": 20.0, "bis": "2026-11-03T04:30:00Z"}
    lokal = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(lokal, "2026-11-02T23:00:00Z"))
    assert eingabe.bedienung["uebersteuerung"] == server  # andere Temperatur: der Eintrag des Servers, ohne Setzzeitpunkt
    server = {"temp": 19.0, "bis": "2026-11-03T04:35:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(lokal, "2026-11-02T23:00:00Z"))
    assert eingabe.bedienung["uebersteuerung"] == server  # anderes Ende: ebenso


def test_die_gespiegelte_uebersteuerung_des_servers_bekommt_den_lokalen_setzzeitpunkt_wenn_sie_dieselbe_ist():
    server = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    lokal = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(lokal, "2026-11-02T23:00:00Z"))
    assert eingabe.bedienung["uebersteuerung"] == {**server, "gesetzt": "2026-11-02T23:00:00Z"}
    ohne = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(lokal, None))
    assert ohne.bedienung["uebersteuerung"] == server
    ohne_lokal = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(None))
    assert ohne_lokal.bedienung["uebersteuerung"] == server


def test_ein_setzzeitpunkt_im_eintrag_des_servers_gilt_nie():
    server = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z", "gesetzt": "2026-11-03T04:00:00Z"}
    lokal = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    for speicher in (_Speicher(None), _Speicher(lokal, None), None):
        eingabe = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, speicher)
        assert "gesetzt" not in eingabe.bedienung["uebersteuerung"]
    eingabe = eingabe_des_geraets(_Dokumente(uebersteuerung=server), 1, _Speicher(lokal, "2026-11-02T23:00:00Z"))
    assert eingabe.bedienung["uebersteuerung"]["gesetzt"] == "2026-11-02T23:00:00Z"


def test_die_lokale_uebersteuerung_wirkt_im_soll_und_endet_zum_aufheizbeginn():
    ueber = {"temp": 19.0, "bis": "2026-11-03T04:30:00Z"}
    eingabe = eingabe_des_geraets(_Dokumente(wochenplan=PLAN), 1, _Speicher(ueber))
    assert eingabe is not None
    vorher = geltendes_soll(eingabe, 21.0, _zeit("2026-11-02T23:00:00Z"), uhr_vertrauenswuerdig=True,
                            soll_quelle_aus=False)
    assert (vorher.soll, vorher.soll_art) == (19.0, "uebersteuert")
    nachher = geltendes_soll(eingabe, 21.0, _zeit("2026-11-03T05:00:00Z"), uhr_vertrauenswuerdig=True,
                             soll_quelle_aus=False)
    assert nachher.soll_art != "uebersteuert"


# --- Rueckkehr: was das Geraet aus den Dokumenten rechnet, ohne Server und ohne Portal ---

def _zeit(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _soll(jetzt, aufheizdauer, **bedienung):
    """Das geltende Soll von Kreis 1 (Wunsch 21 Grad, Absenkung 3 K, Plan warm 06:30 und kuehl 22:30 Ortszeit)."""
    konfiguration = {"zeitzone": "Europe/Berlin",
                     "kreise": [{"kreis": 1, "absenkung_k": 3, "aufheizdauer_min": aufheizdauer}]}
    dokument = {"kreise": [{"kreis": 1, "modus": "manuell", "wochenplan": PLAN, **bedienung}]}
    eingabe = plan_eingabe(konfiguration, dokument, 1)
    erg = geltendes_soll(eingabe, 21.0, _zeit(jetzt), uhr_vertrauenswuerdig=True, soll_quelle_aus=False)
    return erg.soll, erg.soll_art, erg.naechster_wechsel


def test_rueckkehr_in_der_kuehlen_phase_uebersteuerung_endet_zum_aufheizbeginn():
    aufheizdauer = {"plan": 60, "weg": 0}
    ueber = {"temp": 20.0, "bis": "2026-11-03T04:30:00Z"}  # Aufheizbeginn: 05:30 Uhr UTC (warm) minus 60 Minuten
    assert _soll("2026-11-02T23:00:00Z", aufheizdauer, uebersteuerung=ueber) == (20.0, "uebersteuert",
                                                                                _zeit("2026-11-03T04:30:00Z"))
    assert _soll("2026-11-03T04:30:00Z", aufheizdauer, uebersteuerung=ueber) == (21.0, "aufheizen",
                                                                                _zeit("2026-11-03T05:30:00Z"))


def test_rueckkehr_aus_dem_leerstand_in_warmer_phase_heizt_vorher_auf_das_warme_soll():
    leerstand = {"von": "2026-11-01T00:00:00Z", "bis": "2026-11-20T10:00:00Z", "temp": 16.0, "aufheizen_ab": None}
    aufheizdauer = {"plan": 0, "weg": 120}
    kwargs = {"modus": "leerstand", "leerstand": leerstand}
    assert _soll("2026-11-20T07:59:59Z", aufheizdauer, **kwargs) == (16.0, "leerstand", _zeit("2026-11-20T08:00:00Z"))
    assert _soll("2026-11-20T08:00:00Z", aufheizdauer, **kwargs) == (21.0, "aufheizen", _zeit("2026-11-20T10:00:00Z"))
    assert _soll("2026-11-20T10:00:00Z", aufheizdauer, **kwargs) == (21.0, "wunsch", _zeit("2026-11-20T21:30:00Z"))


def test_rueckkehr_aus_dem_leerstand_in_kuehler_phase_heizt_nur_auf_die_absenktemperatur():
    leerstand = {"von": "2026-11-01T00:00:00Z", "bis": "2026-11-20T22:30:00Z", "temp": 16.0, "aufheizen_ab": None}
    kwargs = {"modus": "leerstand", "leerstand": leerstand}
    aufheizdauer = {"plan": 0, "weg": 120}
    assert _soll("2026-11-20T20:30:00Z", aufheizdauer, **kwargs) == (18.0, "aufheizen", _zeit("2026-11-20T22:30:00Z"))
    assert _soll("2026-11-20T22:30:00Z", aufheizdauer, **kwargs) == (18.0, "absenkung", _zeit("2026-11-21T05:30:00Z"))


def test_abwesend_endet_zur_gespeicherten_zeit_ohne_server_und_ohne_aufheizbeginn_vom_server():
    abwesend = {"bis": "2026-11-10T16:00:00Z", "temp": 17.0, "aufheizen_ab": None}
    kwargs = {"modus": "abwesend", "abwesend": abwesend}
    aufheizdauer = {"plan": 0, "weg": 0}
    assert _soll("2026-11-10T15:59:59Z", aufheizdauer, **kwargs) == (17.0, "abwesend", _zeit("2026-11-10T16:00:00Z"))
    assert _soll("2026-11-10T16:00:00Z", aufheizdauer, **kwargs) == (21.0, "wunsch", _zeit("2026-11-10T21:30:00Z"))


def test_uebersteuerung_im_leerstand_endet_nach_vier_stunden_und_laengere_gilt_nicht():
    leerstand = {"von": "2026-11-01T00:00:00Z", "bis": "2026-11-20T10:00:00Z", "temp": 16.0, "aufheizen_ab": None}
    aufheizdauer = {"plan": 0, "weg": 0}

    def im_leerstand(jetzt, bis, gesetzt="2026-11-05T12:00:00Z"):
        return _soll(jetzt, aufheizdauer, modus="leerstand", leerstand=leerstand,
                     uebersteuerung={"temp": 19.0, "bis": bis, "gesetzt": gesetzt})

    assert im_leerstand("2026-11-05T12:00:00Z", "2026-11-05T16:00:00Z") == (19.0, "uebersteuert",
                                                                           _zeit("2026-11-05T16:00:00Z"))
    assert im_leerstand("2026-11-05T16:00:00Z", "2026-11-05T16:00:00Z") == (16.0, "leerstand",
                                                                           _zeit("2026-11-20T10:00:00Z"))
    assert im_leerstand("2026-11-05T12:00:00Z", "2026-11-05T16:00:01Z") == (16.0, "leerstand",
                                                                           _zeit("2026-11-20T10:00:00Z"))
    # zehn Stunden gesetzt gilt auch kurz vor dem Ende nicht
    assert im_leerstand("2026-11-05T20:00:00Z", "2026-11-05T22:00:00Z") == (16.0, "leerstand",
                                                                           _zeit("2026-11-20T10:00:00Z"))


def _betriebsart(jetzt, vertrauen=True, wunsch=21.0, **bedienung):
    konfiguration = {"zeitzone": "Europe/Berlin",
                     "kreise": [{"kreis": 1, "absenkung_k": 3, "aufheizdauer_min": {"plan": 0, "weg": 0}}]}
    dokument = {"kreise": [{"kreis": 1, "modus": "manuell", "wochenplan": PLAN, **bedienung}]}
    return betriebsart_lage(plan_eingabe(konfiguration, dokument, 1), wunsch, _zeit(jetzt),
                            uhr_vertrauenswuerdig=vertrauen)


LEERSTAND = {"von": "2026-11-01T00:00:00Z", "bis": "2026-11-20T10:00:00Z", "temp": 16.0, "aufheizen_ab": None}
ABWESEND = {"bis": "2026-11-20T10:00:00Z", "temp": 16.0, "aufheizen_ab": None}


def test_im_leerstand_ist_die_betriebsart_leerstand_und_danach_gilt_der_plan():
    warm = _betriebsart("2026-11-05T12:00:00Z", modus="leerstand", leerstand=LEERSTAND)
    kuehl = _betriebsart("2026-11-05T22:00:00Z", modus="leerstand", leerstand=LEERSTAND)

    assert warm.art == "leerstand" and (warm.danach.soll, warm.danach.soll_art) == (21.0, "wunsch")
    assert kuehl.art == "leerstand" and (kuehl.danach.soll, kuehl.danach.soll_art) == (18.0, "absenkung")
    assert kuehl.danach.naechster_wechsel is not None


def test_in_away_ist_die_betriebsart_abwesend():
    away = _betriebsart("2026-11-05T12:00:00Z", modus="abwesend", abwesend=ABWESEND)

    assert away.art == "abwesend" and away.danach.soll_art == "wunsch"


def test_eine_uebersteuerung_im_leerstand_aendert_die_betriebsart_nicht():
    ueber = {"temp": 19.0, "bis": "2026-11-05T16:00:00Z", "gesetzt": "2026-11-05T12:00:00Z"}
    lage = _betriebsart("2026-11-05T12:00:00Z", modus="leerstand", leerstand=LEERSTAND, uebersteuerung=ueber)

    assert lage.art == "leerstand" and lage.danach.soll_art == "wunsch"


@pytest.mark.parametrize("jetzt, bedienung", [
    ("2026-11-05T12:00:00Z", {}),  # kein Leerstand, kein Away
    ("2026-11-05T22:00:00Z", {}),  # kuehle Phase des Plans allein
    ("2026-10-30T12:00:00Z", {"modus": "leerstand", "leerstand": LEERSTAND}),  # vor dem Beginn
    ("2026-11-21T12:00:00Z", {"modus": "abwesend", "abwesend": ABWESEND}),  # nach dem Ende
    ("2026-11-05T12:00:00Z", {"modus": "manuell", "leerstand": LEERSTAND}),  # Modus nicht Leerstand
])
def test_ohne_laufende_betriebsart_gibt_es_keine(jetzt, bedienung):
    assert _betriebsart(jetzt, **bedienung) is None


def test_ohne_vertrauenswuerdige_uhr_ohne_wunsch_und_ohne_eingabe_gibt_es_keine_betriebsart():
    leerstand = {"modus": "leerstand", "leerstand": LEERSTAND}

    assert _betriebsart("2026-11-05T12:00:00Z", vertrauen=False, **leerstand) is None
    assert _betriebsart("2026-11-05T12:00:00Z", wunsch=None, **leerstand) is None
    assert betriebsart_lage(None, 21.0, _zeit("2026-11-05T12:00:00Z"), uhr_vertrauenswuerdig=True) is None


def test_im_leerstand_traegt_die_betriebsart_sein_ende_und_bei_away_keines():
    leerstand = _betriebsart("2026-11-05T12:00:00Z", modus="leerstand", leerstand=LEERSTAND)
    away = _betriebsart("2026-11-05T12:00:00Z", modus="abwesend", abwesend=ABWESEND)

    assert leerstand.bis == datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    assert away.art == "abwesend" and away.bis is None


def test_unbrauchbare_dokumentwerte_geben_keine_betriebsart_statt_eines_fehlers():
    eingabe = PlanEingabe(zone="Nirgendwo/Fern", bedienung={"modus": "leerstand", "leerstand": LEERSTAND},
                          konfiguration={})

    assert betriebsart_lage(eingabe, 21.0, _zeit("2026-11-05T12:00:00Z"), uhr_vertrauenswuerdig=True) is None
