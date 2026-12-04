"""P4: der Kern (smartheat_core) importiert nichts, auch nicht den Vertrag smartheat_device.wire.
Seine Kopien der Vertragslisten sind deshalb hier gepinnt, jede gleich ihrem Gegenstueck in wire.py. Die Pins stehen als
`_VERTRAG_GEPINNT_<NAME> = (wire.<NAME>, <Kopie>)` auf Modulebene (der Leser-Test in test_device_wire.py erkennt sie
daran als gepinnt, nicht als gelesen) und werden danach verglichen. Eine neue Kopie im Kern braucht hier einen Pin.
Das gilt auch fuer die Laufzeit (smartheat_runtime): sie darf smartheat_device nicht importieren (test_modulgrenzen.py).
Die Kopie muss ein anderes Objekt sein als der Vertrag; dass sie aus dem Kern oder der Laufzeit stammt, prueft
test_device_wire.py per AST."""
import pytest

from smartheat_core import bindungsparameter, config_check, plan, safety
from smartheat_device import wire
from smartheat_runtime import dokument_config

_VERTRAG_GEPINNT_ABO = (wire.ABO, config_check.ABO_WERTE)
_VERTRAG_GEPINNT_KREIS_ZUSTAENDE = (wire.KREIS_ZUSTAENDE, config_check.KREIS_ZUSTAENDE)
_VERTRAG_GEPINNT_BINDUNG_GATEWAY_FIELDS = (wire.BINDUNG_GATEWAY_FIELDS, config_check.GATEWAY_BINDUNG_FELDER)
_VERTRAG_GEPINNT_BINDUNG_HA_FIELDS = (wire.BINDUNG_HA_FIELDS, config_check.HA_BINDUNG_FELDER)
_VERTRAG_GEPINNT_BINDUNG_HA_OPTIONAL = (wire.BINDUNG_HA_OPTIONAL, config_check.HA_BINDUNG_OPTIONAL)
_VERTRAG_GEPINNT_TREIBER_FIELDS = (wire.TREIBER_FIELDS, config_check.TREIBER_FELDER)
_VERTRAG_GEPINNT_KREIS_FIELDS = (wire.KREIS_FIELDS, config_check.KREIS_FELDER)
_VERTRAG_GEPINNT_KREIS_OPTIONAL = (wire.KREIS_OPTIONAL, config_check.KREIS_OPTIONAL)
_VERTRAG_GEPINNT_HA_ROLLEN = (wire.HA_ROLLEN, config_check.HA_ROLLEN)
_VERTRAG_GEPINNT_HA_HINWEISE = (wire.HA_HINWEISE, config_check.HA_HINWEISE)
_VERTRAG_GEPINNT_PRUEF_REGELN = (wire.PRUEF_REGELN, config_check.PRUEF_REGELN)
_VERTRAG_GEPINNT_BINDUNGSPARAMETER_FIELDS = (wire.BINDUNGSPARAMETER_FIELDS, bindungsparameter.FELDER)
_VERTRAG_GEPINNT_SCHREIBSCHUTZ_FIELDS = (wire.SCHREIBSCHUTZ_FIELDS, bindungsparameter.SCHREIBSCHUTZ_FELDER)
_VERTRAG_GEPINNT_ZAEHLER = (wire.ZAEHLER, bindungsparameter.ZAEHLER)
_VERTRAG_GEPINNT_ENERGIE_EINHEITEN = (wire.ENERGIE_EINHEITEN, tuple(bindungsparameter.EINHEITEN))

_VERTRAG_GEPINNT_KONFIGURATION_KREIS_FIELDS = (wire.KONFIGURATION_KREIS_FIELDS, config_check.KONFIG_KREIS_FELDER)
_VERTRAG_GEPINNT_KONFIGURATION_KREIS_OPTIONAL = (wire.KONFIGURATION_KREIS_OPTIONAL, config_check.KONFIG_KREIS_OPTIONAL)
_VERTRAG_GEPINNT_KONFIGURATION_RAUM_FIELDS = (wire.KONFIGURATION_RAUM_FIELDS, config_check.RAUM_FELDER)
_VERTRAG_GEPINNT_KONFIGURATION_PROGRAMM = (wire.KONFIGURATION_PROGRAMM, config_check.KONFIG_PROGRAMM)
_VERTRAG_GEPINNT_KONFIGURATION_KREIS_PROGRAMM = (wire.KONFIGURATION_KREIS_PROGRAMM, config_check.KONFIG_KREIS_PROGRAMM)
_VERTRAG_GEPINNT_AUFHEIZDAUER_MIN_FIELDS = (wire.AUFHEIZDAUER_MIN_FIELDS, config_check.AUFHEIZDAUER_ARTEN)
_VERTRAG_GEPINNT_AUFHEIZDAUER_MIN_GRENZE = (wire.AUFHEIZDAUER_MIN_GRENZE, config_check.AUFHEIZDAUER_GRENZE)
_VERTRAG_GEPINNT_AUFHEIZEN_ARTEN = (wire.AUFHEIZEN_ARTEN, config_check.AUFHEIZEN_ARTEN)
_VERTRAG_GEPINNT_ABSENKUNG_K_MIN = (wire.ABSENKUNG_K_MIN, safety.ABSENKUNG_MIN_K)
_VERTRAG_GEPINNT_ABSENKUNG_K_MAX = (wire.ABSENKUNG_K_MAX, safety.ABSENKUNG_MAX_K)
_VERTRAG_GEPINNT_ABSENKUNG_K_STEP = (wire.ABSENKUNG_K_STEP, safety.ABSENKUNG_SCHRITT_K)
_VERTRAG_GEPINNT_SOLL_ARTEN = (wire.SOLL_ARTEN, (
    plan.SOLL_ART_WUNSCH, plan.SOLL_ART_ABSENKUNG, plan.SOLL_ART_AUFHEIZEN, plan.SOLL_ART_ABWESEND,
    plan.SOLL_ART_LEERSTAND, plan.SOLL_ART_UEBERSTEUERT))
_VERTRAG_GEPINNT_WOCHENPLAN_EINTRAG_FIELDS = (wire.WOCHENPLAN_EINTRAG_FIELDS, plan._EINTRAG_FELDER)  # Menge, ohne Reihenfolge
_VERTRAG_GEPINNT_RAUM_ROLLEN =(wire.RAUM_ROLLEN, config_check.RAUM_ROLLEN)
_VERTRAG_GEPINNT_KREISE_MAX = (wire.KREISE_MAX, config_check.KREISE_MAX)
_VERTRAG_GEPINNT_RAEUME_MAX = (wire.RAEUME_MAX, config_check.RAEUME_MAX)
_VERTRAG_GEPINNT_RAUM_FUEHLER_MAX = (wire.RAUM_FUEHLER_MAX, config_check.RAUM_FUEHLER_MAX)
_VERTRAG_GEPINNT_RAUM_SOLL_MIN = (wire.RAUM_SOLL_MIN, config_check.RAUM_ZIEL_MIN)
_VERTRAG_GEPINNT_RAUM_SOLL_MAX = (wire.RAUM_SOLL_MAX, config_check.RAUM_ZIEL_MAX)
_VERTRAG_GEPINNT_RAUM_VERSATZ_MAX = (wire.RAUM_VERSATZ_MAX, config_check.RAUM_VERSATZ_MAX)
_VERTRAG_GEPINNT_KREIS_MAX = (wire.KREIS_MAX, config_check.KREIS_NUMMER_MAX)
_VERTRAG_GEPINNT_WEGE = (wire.WEGE, config_check.WEGE)
_VERTRAG_GEPINNT_WEG_DER_PLATTFORM = (wire.WEG_DER_PLATTFORM, config_check.WEG_DER_PLATTFORM)
_VERTRAG_GEPINNT_WEG_DES_TREIBERS = (wire.WEG_DES_TREIBERS, config_check.WEG_DES_TREIBERS)
_VERTRAG_GEPINNT_PUSH_REGELN_FIELDS = (wire.PUSH_REGELN_FIELDS, config_check.PUSH_REGELN_FELDER)
_VERTRAG_GEPINNT_PUSH_STUNDEN = (wire.PUSH_STUNDEN, config_check.PUSH_STUNDEN)
_VERTRAG_GEPINNT_PUSH_TAGESLIMIT = (wire.PUSH_TAGESLIMIT, config_check.PUSH_TAGESLIMIT)
_VERTRAG_GEPINNT_URSPRUNG_MAX_HEBEL = (wire.URSPRUNG_MAX_HEBEL, config_check.URSPRUNG_MAX_HEBEL)
_VERTRAG_GEPINNT_URSPRUNG_HEBEL_MAX_CHARS = (wire.URSPRUNG_HEBEL_MAX_CHARS, config_check.URSPRUNG_HEBEL_MAX_CHARS)
_VERTRAG_GEPINNT_URSPRUNG_WERT_MAX = (wire.URSPRUNG_WERT_MAX, config_check.URSPRUNG_WERT_MAX)
_VERTRAG_GEPINNT_ABO_LAUFZEIT =(wire.ABO, tuple(dokument_config.ABO))  # Schluessel der Abbildung auf entitlement

PINS = {name: wert for name, wert in sorted(globals().items()) if name.startswith("_VERTRAG_GEPINNT_")}


_WARTET_AUF_FREIGABE = pytest.mark.xfail(
    strict=True, reason="wartet auf Regel-4-Freigabe config_check.py WEG_DES_TREIBERS (Task 4)")


@pytest.mark.parametrize("name", [pytest.param(n, marks=_WARTET_AUF_FREIGABE)
                                  if n == "_VERTRAG_GEPINNT_WEG_DES_TREIBERS" else n for n in PINS])
def test_die_kopie_im_kern_gleicht_dem_vertrag(name):
    vertrag, kopie = PINS[name]
    assert kopie == (frozenset(vertrag) if isinstance(kopie, frozenset) else vertrag), name
    if not isinstance(vertrag, int):  # kleine Zahlen sind in Python ohnehin dasselbe Objekt
        assert kopie is not vertrag, name  # eine Kopie, kein Verweis auf den Vertrag


def test_es_gibt_pins():
    assert PINS
