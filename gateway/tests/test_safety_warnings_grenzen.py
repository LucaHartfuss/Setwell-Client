"""Grenzfaelle der Sicherheitswarnungen gegen die lokalen Sicherheitswerte (abgeleitet, nicht hart kodiert)."""
import pytest

from smartheat_core.safety import LOCAL_SAFETY
from smartheat_gateway.safety_warnings import compute

_SYSTEM = "Heizkoerper"
_LOW, _HIGH = LOCAL_SAFETY[("viessmann_vicare", _SYSTEM)].ranges["curve"]
_MITTE = (_LOW + _HIGH) / 2


def _curve(wert, low=_LOW, high=_HIGH, lever_set="viessmann_vicare"):
    return {"lever_set": lever_set, "hebel": {"curve": {"wert": wert, "min": low, "max": high, "schritt": 0.1}}}


def test_a_value_below_the_local_lower_limit_is_warned():
    assert compute(_curve(_LOW - 0.1))[_SYSTEM] == ["curve"]


def test_a_value_above_the_local_upper_limit_is_warned():
    assert compute(_curve(_HIGH + 0.1))[_SYSTEM] == ["curve"]


def test_values_exactly_on_the_local_limits_are_not_warned():
    assert compute(_curve(_LOW))[_SYSTEM] == []
    assert compute(_curve(_HIGH))[_SYSTEM] == []


def test_a_plant_maximum_below_the_local_upper_limit_is_warned_although_the_value_is_inside():
    assert compute(_curve(_MITTE, high=_HIGH - 0.1))[_SYSTEM] == ["curve"]


def test_a_plant_minimum_above_the_local_lower_limit_is_warned_although_the_value_is_inside():
    assert compute(_curve(_MITTE, low=_LOW + 0.1))[_SYSTEM] == ["curve"]


def test_a_plant_range_exactly_the_local_range_is_not_warned():
    assert compute(_curve(_MITTE, low=_LOW, high=_HIGH))[_SYSTEM] == []


def test_a_lever_missing_in_the_candidate_gives_no_entry_and_no_error():
    erwartet = {"Heizkoerper": [], "Fussbodenheizung": []}
    assert compute({"lever_set": "viessmann_vicare", "hebel": {}}) == erwartet
    assert compute({"lever_set": "viessmann_vicare"}) == erwartet


def test_a_curve_value_allowed_for_radiators_but_not_for_underfloor_heating_is_warned_only_there():
    """Anlagenbereich weit genug, damit nur der Wert die Warnung ausloest."""
    heizkoerper = LOCAL_SAFETY[("viessmann_vicare", "Heizkoerper")].ranges["curve"]
    fussboden = LOCAL_SAFETY[("viessmann_vicare", "Fussbodenheizung")].ranges["curve"]
    breit = {"low": 0.0, "high": 2.0}
    assert heizkoerper[0] <= 1.0 <= heizkoerper[1] and not fussboden[0] <= 1.0 <= fussboden[1]
    assert compute(_curve(1.0, **breit)) == {"Heizkoerper": [], "Fussbodenheizung": ["curve"]}
    assert heizkoerper[0] > 0.3 >= fussboden[0] and fussboden[1] >= 0.3
    assert compute(_curve(0.3, **breit)) == {"Heizkoerper": ["curve"], "Fussbodenheizung": []}


def test_a_nan_value_is_warned_in_every_distribution_system():
    assert compute(_curve(float("nan")))[_SYSTEM] == ["curve"]
    assert all(hebel == ["curve"] for hebel in compute(_curve(float("nan"), low=0.0, high=2.0)).values())


@pytest.mark.parametrize("hebel", [
    {"min": _LOW, "max": _HIGH, "schritt": 0.1},
    {"wert": None, "min": _LOW, "max": _HIGH, "schritt": 0.1},
], ids=["fehlt", "none"])
def test_a_candidate_without_a_readable_value_never_passes_as_safe(hebel):
    """Abbruch (heute, die Aufrufer liefern immer eine Zahl) oder Warnung ist recht, nur nicht "keine Warnung"."""
    try:
        warnungen = compute({"lever_set": "viessmann_vicare", "hebel": {"curve": hebel}})
    except (KeyError, TypeError):
        return
    assert warnungen and all(liste == ["curve"] for liste in warnungen.values())


def test_an_unknown_lever_set_has_no_warnings():
    assert compute(_curve(_HIGH + 5.0, lever_set="gibt_es_nicht")) == {}
