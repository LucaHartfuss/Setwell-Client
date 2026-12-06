"""json_strikt: nicht endliche Konstanten werden an jeder Stelle abgelehnt, alles andere liest wie json.loads."""
import json

import pytest

from smartheat_device.json_strikt import dumps_strikt, loads_strikt

WOERTER = ["NaN", "Infinity", "-Infinity"]


@pytest.mark.parametrize("wort", WOERTER)
@pytest.mark.parametrize("vorlage", ["{wort}", "[1, {wort}]", '{{"a": {wort}}}', '{{"a": [{{"b": [{wort}]}}]}}'])
def test_nicht_endliche_konstante_an_jeder_stelle_wirft_value_error(wort, vorlage):
    with pytest.raises(ValueError):
        loads_strikt(vorlage.format(wort=wort))


def test_bytes_werden_gleich_streng_gelesen():
    with pytest.raises(ValueError):
        loads_strikt(b'{"a": NaN}')
    with pytest.raises(ValueError):
        loads_strikt(b'{"a": 1e400}')


UEBERLAUF = ["1e400", "-1e400", "1e999", "-1e999", "1E400", "1.5e+400", "0.1e1000"]


@pytest.mark.parametrize("zahl", UEBERLAUF)
@pytest.mark.parametrize("vorlage", ["{zahl}", "[1, {zahl}]", '{{"a": {zahl}}}', '{{"a": [{{"b": [{zahl}]}}]}}'])
def test_ueberlauf_zahl_an_jeder_stelle_wirft_value_error(zahl, vorlage):
    """`json.loads` liest `1e400` als `inf`: auch diese Schreibweise ist keine endliche Zahl."""
    with pytest.raises(ValueError):
        loads_strikt(vorlage.format(zahl=zahl))


def test_der_ueberlauf_fehlertext_nennt_weder_zahl_noch_andere_werte():
    with pytest.raises(ValueError) as fehler:
        loads_strikt('{"geheim": "abc123", "x": 1e400}')
    text = str(fehler.value)
    assert "abc123" not in text and "geheim" not in text and "1e400" not in text


@pytest.mark.parametrize("zahl", ["1e308", "-1e308", "-0.0", "0.0", "1.5", "1e-400", "2.5E+3", "1.7976931348623157e308"])
def test_gueltige_gleitkommazahlen_bleiben_unveraendert(zahl):
    gelesen = loads_strikt(f'{{"x": [{zahl}]}}')
    assert gelesen == json.loads(f'{{"x": [{zahl}]}}')
    assert type(gelesen["x"][0]) is float


def test_der_fehlertext_nennt_nie_andere_werte_der_nachricht():
    with pytest.raises(ValueError) as fehler:
        loads_strikt('{"geheim": "abc123", "x": Infinity}')
    assert "abc123" not in str(fehler.value) and "geheim" not in str(fehler.value)


@pytest.mark.parametrize("text", ['{"a": 1.5, "b": [0, -2, 1e300], "c": null, "d": "NaN"}', "[]", '"text"', "true"])
def test_gueltiges_json_liest_wie_json_loads(text):
    assert loads_strikt(text) == json.loads(text)


def test_grosse_ganzzahlen_bleiben_unveraendert():
    zahl = 10**400
    assert loads_strikt(f'{{"x": {zahl}}}') == {"x": zahl}
    assert loads_strikt(f"[{-zahl}]") == [-zahl]


def test_kaputtes_json_bleibt_ein_value_error():
    with pytest.raises(ValueError):
        loads_strikt("{kaputt")


@pytest.mark.parametrize("wert", [float("nan"), float("inf"), float("-inf")])
def test_dumps_strikt_lehnt_nicht_endliche_zahlen_ab(wert):
    with pytest.raises(ValueError):
        dumps_strikt({"a": [wert]})


def test_dumps_strikt_schreibt_endliche_zahlen_wie_json_dumps():
    wert = {"a": [1, 2.5, None], "b": "x"}
    assert dumps_strikt(wert) == json.dumps(wert)
    assert dumps_strikt(wert, sort_keys=True) == json.dumps(wert, sort_keys=True)
