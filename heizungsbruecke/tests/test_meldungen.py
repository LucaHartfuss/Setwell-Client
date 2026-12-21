"""Meldung als Code (smartheat_core.meldungen): Typ, Tabelle der Texte, Rendern und Ablage im Zustand."""
import json
import math
import re

import pytest

from smartheat_core import meldungen
from smartheat_core.meldungen import Meldung

_ZAHLEN = {"anzahl": 3, "limit": 50, "prozent": 12, "roh": 30.0, "begrenzt": 25.0, "wirksam": 21.5}


def _beispiel(code):
    """Parameter, mit denen jede Vorlage des Codes gerendert werden kann."""
    return {name: _ZAHLEN.get(name, "2026-11-30" if name == "ende" else "x") for name in meldungen.TABELLE[code].params}


def test_die_stufe_kommt_aus_der_tabelle():
    assert meldungen.neu("meldung.notbetrieb").stufe == "rot"
    assert meldungen.neu("meldung.batterie_ok", bezeichnung="Bad").stufe == "orange"


def test_jede_stufe_der_tabelle_steht_im_vertrag():
    assert {vorlage.stufe for vorlage in meldungen.TABELLE.values()} <= {"rot", "orange", "gelb"}


@pytest.mark.parametrize(("name", "params"), [
    ("geraet_doppelt", {}), ("update_noetig", {"ende": "2026-12-01"}), ("update_noetig_unbekannt", {}),
    ("gesperrt", {}), ("konfiguration_abgelehnt", {"grund": "ungueltig"}),
])
def test_die_hinweise_des_geraets_sind_codes_der_stufe_rot(name, params):
    meldung = meldungen.neu(f"meldung.{name}", **params)
    assert meldung.stufe == "rot" and meldungen.text(meldung)
    assert meldungen.aus_dict(meldungen.zu_dict(meldung)) == meldung


def test_update_noetig_nennt_das_datum_der_ursprungswerte_und_die_fassung_ohne_datum_keines():
    mit = meldungen.text(meldungen.neu("meldung.update_noetig", ende="2026-12-01"))
    ohne = meldungen.text(meldungen.neu("meldung.update_noetig_unbekannt"))
    assert "01.12.2026" in mit and "Add-on" in mit
    assert not any(ziffer in ohne for ziffer in "0123456789") and "Add-on" in ohne
    with pytest.raises(ValueError):
        meldungen.neu("meldung.update_noetig")  # das Datum ist Pflicht, die Fassung ohne Datum ein eigener Code
    with pytest.raises(ValueError):
        meldungen.neu("meldung.update_noetig", ende="01.12.2026")  # nur ein ISO-Datum


def test_update_noetig_mindest_ist_orange_ohne_parameter_und_ohne_ziffer():
    meldung = meldungen.neu("meldung.update_noetig_mindest")
    assert meldung.stufe == "orange" and meldung.params == {}
    text = meldungen.text(meldung)
    assert "Add-on" in text and "regelt weiter" in text
    assert not any(ziffer in text for ziffer in "0123456789")
    assert meldungen.aus_dict(meldungen.zu_dict(meldung)) == meldung


@pytest.mark.parametrize(("kritisch", "ende", "code", "stufe"), [
    (False, None, "meldung.update_noetig_mindest", "orange"),
    (False, "2026-12-01", "meldung.update_noetig_mindest", "orange"),  # ohne kritischen Eintrag gibt es kein Datum
    (True, None, "meldung.update_noetig_unbekannt", "rot"),
    (True, "2026-12-01", "meldung.update_noetig", "rot"),
])
def test_die_meldung_unter_update_noetig_folgt_dem_kritischen_eintrag_und_dem_datum(kritisch, ende, code, stufe):
    meldung = meldungen.update_noetig(kritisch=kritisch, ende=ende)
    assert (meldung.code, meldung.stufe) == (code, stufe)


def test_wlan_geaendert_ist_ein_gelber_hinweis_ohne_parameter_und_ohne_netzname():
    meldung = meldungen.neu("meldung.wlan_geaendert")
    assert meldung.stufe == "gelb" and meldung.params == {}
    text = meldungen.text(meldung)
    assert "WLAN" in text and "{" not in text
    assert meldungen.aus_dict(meldungen.zu_dict(meldung)) == meldung
    with pytest.raises(ValueError):
        meldungen.neu("meldung.wlan_geaendert", ssid="Netz")  # kein Netzname auf dem Draht


def test_integration_veraltet_ist_orange_ohne_parameter():
    meldung = meldungen.neu("meldung.integration_veraltet")
    assert meldung.stufe == "orange" and meldung.params == {}
    assert "Integration" in meldungen.text(meldung)


def test_jeder_schluessel_der_hinweise_hat_einen_code_in_der_tabelle():
    """Der Befehl hinweis nimmt nur Schluessel aus wire.MELDUNGEN an; jeder hat den Code meldung.<schluessel>."""
    from smartheat_device import wire
    assert all(meldungen.PREFIX + key in meldungen.TABELLE for key in wire.MELDUNGEN)


def test_ein_unbekannter_code_scheitert_laut():
    with pytest.raises(ValueError, match="Code"):
        meldungen.neu("meldung.gibt_es_nicht")


def test_ein_fehlender_oder_fremder_parameter_scheitert_laut():
    with pytest.raises(ValueError, match="Parameter"):
        meldungen.neu("meldung.batterie_ok")
    with pytest.raises(ValueError, match="Parameter"):
        meldungen.neu("meldung.batterie_ok", bezeichnung="Bad", fremd="x")


@pytest.mark.parametrize("wert", [True, math.nan, math.inf, ["x"], None, {"a": 1}])
def test_ein_parameter_ist_nur_text_oder_endliche_zahl(wert):
    with pytest.raises(ValueError, match="Parameter"):
        meldungen.neu("meldung.batterie_ok", bezeichnung=wert)


def test_ein_zu_langer_text_wird_gekuerzt():
    meldung = meldungen.neu("meldung.konfiguration_fehler", grund="g" * 5000)
    assert len(meldung.params["grund"]) == meldungen.MAX_TEXT


def test_die_stufe_muss_zur_tabelle_passen():
    with pytest.raises(ValueError, match="Stufe"):
        Meldung("meldung.notbetrieb", {}, "gelb")


@pytest.mark.parametrize("code", sorted(meldungen.TABELLE))
def test_jede_vorlage_laesst_sich_rendern(code):
    text = meldungen.text(meldungen.neu(code, **_beispiel(code)))
    assert text and "{" not in text and "}" not in text


def test_die_texte_bleiben_wie_bisher():
    assert meldungen.text(meldungen.neu("meldung.manueller_eingriff", was="Vorlauf")) == (
        "SmartHeat: Die Heizungseinstellung wurde in der App verstellt (Vorlauf) und zurückgesetzt. "
        "Einstellungen bitte nur über das Raumthermostat.")
    assert meldungen.text(meldungen.neu("meldung.schreibzaehler", anzahl=10000)) == (
        "SmartHeat: Bisher wurden 10.000 Werte in die Heizung geschrieben. Der Hersteller nennt eine Grenze von "
        "100.000 Schreibvorgängen auf Lebensdauer des Reglers; bitte den Fachbetrieb informieren.")
    assert meldungen.text(meldungen.neu("meldung.abo_inaktiv", ende="2026-11-30")) == (
        "SmartHeat: Abo inaktiv. Die Heizung läuft noch bis 30.11.2026 im Notbetrieb weiter, danach stellt es die "
        "ursprünglichen Werte wieder ein und beendet die Steuerung.")
    assert meldungen.text(meldungen.neu("meldung.schreibbudget_boost", limit=50)).endswith(
        " Ein Boost startet erst morgen wieder.")


def test_der_text_nennt_die_einzahl_und_die_mehrzahl_der_fuehler():
    eins = meldungen.text(meldungen.neu("meldung.raumfuehler_restmittel", fuehler="Bad", anzahl=1))
    zwei = meldungen.text(meldungen.neu("meldung.raumfuehler_restmittel", fuehler="Bad", anzahl=2))
    assert eins == "SmartHeat: Raumfühler Bad liefert keine Werte, Mittelwert aus 1 Fühler."
    assert zwei == "SmartHeat: Raumfühler Bad liefert keine Werte, Mittelwert aus 2 Fühlern."


def test_zahlen_stehen_mit_komma_im_text():
    text = meldungen.text(meldungen.neu("meldung.wunsch_begrenzt", roh=30.0, begrenzt=25.0))
    assert text == "Wunschtemperatur auf 30 °C gestellt, SmartHeat regelt auf 25 °C"
    text = meldungen.text(meldungen.neu("meldung.soll_quelle_aus", wirksam=21.5))
    assert "regelt weiter auf 21,5 °C" in text


def test_die_herkunft_des_wunsches_bestimmt_die_quelle_im_text():
    meldung = meldungen.neu("meldung.wunsch_begrenzt", roh=30.0, begrenzt=25.0, herkunft="thermostat")
    assert meldungen.text(meldung).startswith("Thermostat auf 30 °C gestellt")


def test_der_host_bestimmt_praefix_und_traeger():
    notbetrieb = meldungen.neu("meldung.notbetrieb")
    assert meldungen.text(notbetrieb, praefix="SmartHeat-Gateway").startswith("SmartHeat-Gateway: Server antwortet")
    voll = meldungen.neu("meldung.datentraeger_nicht_beschreibbar")
    assert "des Gateways" in meldungen.text(voll, traeger="des Gateways")
    assert "des Home-Assistant-Systems" in meldungen.text(voll)


@pytest.mark.parametrize("code", sorted(meldungen.TABELLE))
def test_der_host_bestimmt_den_produktnamen(code):
    meldung = meldungen.neu(code, **_beispiel(code))
    assert "SmartHeat" not in meldungen.text(meldung, produkt="Setwell")


def test_ohne_produktname_des_hosts_bleibt_es_bei_smartheat():
    assert meldungen.text(meldungen.neu("meldung.nur_lesen")).startswith("SmartHeat liest nur mit")
    assert meldungen.text(meldungen.neu("meldung.nur_lesen"), produkt="Setwell").startswith("Setwell liest nur mit")


def test_der_zusatz_haengt_den_hinweis_zur_anderen_anlage_an():
    ohne = meldungen.text(meldungen.neu("meldung.abmeldung_boost_aktiv", werte="Vorlauf 45"))
    mit = meldungen.text(meldungen.neu("meldung.abmeldung_boost_aktiv", werte="Vorlauf 45", zusatz="zustand_andere_anlage"))
    assert mit == ohne + " Der Zustand gehört zu einer anderen Anlage, es wurde nichts zurückgeschrieben (zustand_andere_anlage)."


def test_der_hinweis_zum_gelernten_wert_verspricht_kein_weiteres_versuchen():
    text = meldungen.text(meldungen.neu("meldung.abmeldung_wert_gelernt", werte="Heizgrenze 18"))
    assert "Heizgrenze 18" in text and "gelernten Wert" in text
    assert "weiter versucht" not in text


def test_die_ablage_im_zustand_ist_umkehrbar():
    meldung = meldungen.neu("meldung.raumfuehler_restmittel", fuehler="Bad", anzahl=2)
    ablage = meldungen.zu_dict(meldung)
    assert ablage == {"code": "meldung.raumfuehler_restmittel", "params": {"fuehler": "Bad", "anzahl": 2},
                      "stufe": "orange"}
    assert meldungen.aus_dict(ablage) == meldung


@pytest.mark.parametrize("ablage", [
    None, "text", [], {},
    {"code": "meldung.notbetrieb", "params": {}},
    {"code": "meldung.gibt_es_nicht", "params": {}, "stufe": "rot"},
    {"code": "meldung.notbetrieb", "params": {}, "stufe": "gelb"},
    {"code": "meldung.notbetrieb", "params": {"x": 1}, "stufe": "rot"},
    {"code": "meldung.notbetrieb", "params": [], "stufe": "rot"},
    {"code": "meldung.notbetrieb", "params": {}, "stufe": "rot", "text": "alt"},
    {"code": 7, "params": {}, "stufe": "rot"},
])
def test_eine_unbrauchbare_ablage_gibt_none(ablage):
    assert meldungen.aus_dict(ablage) is None


# --- Auf dem Draht (up/notifications): nur Code, Parameter des Katalogs und Stufe; nie Namen (S-12) ---

def test_die_drahtform_laesst_lokale_parameter_weg():
    meldung = meldungen.neu("meldung.raumfuehler_restmittel", fuehler="sensor.wohnzimmer_temp", anzahl=2)
    assert meldungen.draht(meldung) == {"code": "meldung.raumfuehler_restmittel", "params": {"anzahl": 2},
                                        "stufe": "orange"}
    assert "sensor.wohnzimmer_temp" in meldungen.text(meldung)  # lokal bleibt der Name im Text


@pytest.mark.parametrize(("code", "lokal"), [
    ("batterie_schwach", {"bezeichnung": "Fenster Bad"}),
    ("manueller_eingriff", {"was": "climate.zuhause_circuit_0"}),
    ("datenfehler_lokal", {"rollen": "ist (sensor.x)"}),
    ("datenfehler_schreiben", {"detail": "number.vaillant_x"}),
    ("abmeldung_zuruecksetzen_scheitert", {"werte": "number.heizkurve 1,2"}),
    ("abmeldung_wert_gelernt", {"werte": "number.heizkurve 1,2"}),
])
def test_ein_lokaler_parameter_erreicht_den_draht_nie(code, lokal):
    meldung = meldungen.neu(f"meldung.{code}", **lokal)
    assert meldungen.draht(meldung)["params"] == {}
    for wert in lokal.values():
        assert wert not in json.dumps(meldungen.draht(meldung))


def test_die_optionalen_lokalen_parameter_gehen_nicht_auf_den_draht():
    begrenzt = meldungen.neu("meldung.wunsch_begrenzt", roh=30.0, begrenzt=25.0, herkunft="thermostat")
    assert meldungen.draht(begrenzt)["params"] == {"roh": 30.0, "begrenzt": 25.0}
    boost = meldungen.neu("meldung.konfiguration_fehler_boost", grund="abgelehnt", werte="Vorlauf 45",
                          zusatz="zustand_andere_anlage")
    assert meldungen.draht(boost)["params"] == {"grund": "abgelehnt"}


@pytest.mark.parametrize("grund", [
    "Entity sensor.wohnzimmer_temp fehlt", "Grund X", "", "x" * 65, "A", "a.b", "number.heizkurve"])
def test_ein_textwert_ohne_codeform_wird_auf_dem_draht_unbekannt(grund):
    meldung = meldungen.neu("meldung.konfiguration_fehler", grund=grund)
    assert meldungen.draht(meldung)["params"] == {"grund": "unbekannt"}
    assert grund in meldungen.text(meldung)  # lokal bleibt der Grund im Text


def test_ein_wert_in_codeform_bleibt_auf_dem_draht():
    assert meldungen.draht(meldungen.neu("meldung.datenfehler_server", grund="grund_fehlt"))["params"] == {
        "grund": "grund_fehlt"}
    assert meldungen.draht(meldungen.neu("meldung.entity_fehlt", feld="aussentemperatur"))["params"] == {
        "feld": "aussentemperatur"}
    assert meldungen.draht(meldungen.neu("meldung.abo_inaktiv", ende="2026-12-31"))["params"] == {"ende": "2026-12-31"}


@pytest.mark.parametrize("grund", ["ablauf", "kein_angebot"])
def test_die_meldung_updates_veraltet_hat_stufe_orange_und_den_parameter_grund(grund):
    meldung = meldungen.neu("meldung.updates_veraltet", grund=grund)
    assert (meldung.stufe, meldungen.TABELLE["meldung.updates_veraltet"].params) == ("orange", ("grund",))
    assert meldungen.aus_dict(meldungen.zu_dict(meldung)) == meldung
    assert meldungen.text(meldung)


def test_die_erzeugermeldungen_haben_die_stufen_rot_und_gelb_und_den_kennungsparameter():
    stoerung = meldungen.neu("erzeuger.stoerung", roh_text="f_28", quelle="mypyllant")
    hinweis = meldungen.neu("erzeuger.hinweis", roh_text="3", quelle="mypyllant")
    assert (stoerung.stufe, hinweis.stufe) == ("rot", "gelb")
    assert meldungen.TABELLE["erzeuger.stoerung"].params == ("roh_text", "quelle")
    assert meldungen.TABELLE["erzeuger.stoerung"].lokal == ("quelle",)
    assert "f_28" in meldungen.text(stoerung) and "mypyllant" not in meldungen.text(stoerung)


@pytest.mark.parametrize("code", ["erzeuger.stoerung", "erzeuger.hinweis"])
@pytest.mark.parametrize("kennung", ["f_28", "3", "a" * 32, "0"])
def test_die_kennung_geht_in_codeform_auf_den_draht_auch_mit_ziffer_vorn(code, kennung):
    meldung = meldungen.neu(code, roh_text=kennung, quelle="mypyllant")
    assert meldungen.draht(meldung)["params"] == {"roh_text": kennung}  # kein "unbekannt" fuer 3 oder 0


@pytest.mark.parametrize("kennung", ["F.28", "sensor.bad_temp", "a" * 33, "Stoerung im Kessel", ""])
def test_eine_kennung_ausserhalb_der_form_geht_nie_als_text_auf_den_draht(kennung):
    meldung = meldungen.neu("erzeuger.stoerung", roh_text=kennung, quelle="mypyllant")
    assert meldungen.draht(meldung)["params"] == {"roh_text": "unbekannt"}
    assert meldungen.erzeuger_angaben(meldung)["roh"] == "unbekannt"


def test_die_erzeugerangaben_tragen_quelle_und_roh_nur_bei_erzeugermeldungen():
    meldung = meldungen.neu("erzeuger.hinweis", roh_text="w_1", quelle="mypyllant")
    assert meldungen.erzeuger_angaben(meldung) == {"quelle": "mypyllant", "roh": "w_1"}
    assert meldungen.erzeuger_angaben(meldungen.neu("meldung.notbetrieb")) == {}
    fremd = meldungen.neu("erzeuger.stoerung", roh_text="f_1", quelle="Vaillant GmbH")
    assert meldungen.erzeuger_angaben(fremd) == {"quelle": "unbekannt", "roh": "f_1"}


def test_eine_erzeugermeldung_ueberlebt_die_ablage_im_zustand():
    meldung = meldungen.neu("erzeuger.stoerung", roh_text="f_28", quelle="mypyllant")
    assert meldungen.aus_dict(meldungen.zu_dict(meldung)) == meldung


def test_jeder_drahtparameter_ist_eine_zahl_ein_code_oder_ein_datum():
    code_art, datum = re.compile(r"[a-z][a-z0-9_]{0,63}"), re.compile(r"\d{4}-\d{2}-\d{2}")
    for code, vorlage in meldungen.TABELLE.items():
        # Namen als Werte: so scheitert jeder durchgereichte Text an der Form
        params = {name: _ZAHLEN.get(name, "2026-11-30" if name == "ende" else "sensor.bad_temp")
                  for name in vorlage.params}
        draht = meldungen.draht(meldungen.Meldung(code, params, vorlage.stufe))
        assert len(draht["params"]) <= meldungen.MAX_PARAMS
        for wert in draht["params"].values():
            assert (isinstance(wert, (int, float)) or code_art.fullmatch(wert) or datum.fullmatch(wert)), code


def test_die_lokalen_parameter_sind_parameter_der_vorlage():
    for code, vorlage in meldungen.TABELLE.items():
        assert set(vorlage.lokal) <= set(vorlage.params) | set(vorlage.optional), code
