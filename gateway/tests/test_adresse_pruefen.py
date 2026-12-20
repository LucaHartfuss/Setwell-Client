"""Adresse der Waermepumpe im Geraet: dieselbe Grenzfall-Tabelle wie am Server (daten/adresse_grenzfaelle.json, textgleiche
Kopie von tools/contracts im Kern-Repo; das prueft dort ein Test), dazu der Anschluss an die Treiberpruefung."""
import json
from pathlib import Path

import pytest

from smartheat_gateway import config
from smartheat_gateway.drivers.weishaupt_modbus.adresse import CODES, AdresseFehler, adresse_pruefen
from smartheat_gateway.paths import Paths

TABELLE = json.loads((Path(__file__).parent / "daten" / "adresse_grenzfaelle.json").read_text(encoding="utf-8"))["faelle"]


@pytest.mark.parametrize("fall", TABELLE, ids=[f"{index}-{fall['ergebnis']}" for index, fall in enumerate(TABELLE)])
def test_grenzfall(fall):
    if fall["ergebnis"] == "ok":
        assert adresse_pruefen(fall["wert"]) == fall["wert"]
        return
    with pytest.raises(AdresseFehler) as ablehnung:
        adresse_pruefen(fall["wert"])
    assert ablehnung.value.code == fall["ergebnis"]


def test_die_tabelle_deckt_alle_codes_und_den_ok_fall_ab():
    assert {fall["ergebnis"] for fall in TABELLE} == {"ok", *CODES}


def test_die_meldung_nennt_nie_die_adresse():
    with pytest.raises(AdresseFehler) as ablehnung:
        adresse_pruefen("172.30.0.5")
    assert "172" not in str(ablehnung.value)
    assert "Docker" in ablehnung.value.hinweis or "Gateway" in ablehnung.value.hinweis


@pytest.mark.parametrize(("wert", "regel"), [
    ("127.0.0.1", "nicht_erlaubt"), ("172.30.0.5", "nicht_erlaubt"), ("wp.local", "ungueltig"), (None, "ungueltig"),
])
def test_die_treiberpruefung_weist_eine_unzulaessige_adresse_ab(tmp_path, wert, regel):
    paths = Paths(tmp_path)
    ablehnung = config.treiber_pruefen(paths, {"treiber": {"id": "simulation", "parameter": {"adresse": wert}}})
    assert ablehnung == {"feld": "parameter", "regel": regel}
    assert not paths.sim_dir.exists()


def test_die_treiberpruefung_prueft_nur_den_parameter_adresse(tmp_path):
    # Eine zulaessige Adresse besteht die Adresspruefung; was der Treiber mit dem Parameter tut, entscheidet er selbst
    # (die Simulation ignoriert ihn). Ohne den Parameter wird nichts an der Adresse geprueft.
    paths = Paths(tmp_path)
    hebelsatz = "viessmann_vicare"  # die Simulation ohne `lever_set` nimmt diesen
    assert config.treiber_pruefen(paths, {"treiber": {"id": "simulation", "parameter": {"adresse": "192.168.1.10"}},
                                          "hebelsatz": hebelsatz}) is None
    assert config.treiber_pruefen(paths, {"treiber": {"id": "simulation", "parameter": {}}, "hebelsatz": hebelsatz}) is None
