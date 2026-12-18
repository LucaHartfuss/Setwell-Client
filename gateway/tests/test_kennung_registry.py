"""Kennung der Gateway-Kreise: die Treiber nennen dieselben Anlagenparameter wie die Tabelle des Geraets."""
import pytest

from smartheat_core import kennung
from smartheat_gateway.drivers import registry


def test_jeder_treiber_hat_einen_eintrag_und_seine_identitaetsparameter_sind_anlage_plus_heizkreis():
    assert set(registry.DRIVERS) == set(kennung.TREIBER)
    for treiber_id, klasse in registry.DRIVERS.items():
        _, namen, konstante = kennung.TREIBER[treiber_id]
        identitaet = tuple(klasse.IDENTITY_PARAMETERS)
        assert identitaet[-1] == "heizkreis", treiber_id
        if konstante is None:
            assert identitaet == (*namen, "heizkreis"), treiber_id
        else:  # fester Anlagenteil: die Identitaet nennt mehr (Adresse), die Kennung nutzt sie nicht
            assert namen == () and len(identitaet) > 1, treiber_id


def test_die_kennung_des_treibers_enthaelt_weder_treiber_noch_weg():
    text = registry.plant_id({"id": "vicare_cloud", "parameter": {
        "installation_id": 5, "gateway_serial": "G", "device_id": "0", "heizkreis": 1}})
    assert text == '{"anlage":"5-G-0","hersteller":"viessmann","nummer":1}'


def test_die_kennung_der_waermepumpe_enthaelt_die_adresse_nicht():
    text = registry.plant_id({"id": "weishaupt_modbus", "parameter": {"adresse": "192.168.1.10", "heizkreis": 0}})
    assert text == '{"anlage":"waermepumpe","hersteller":"weishaupt","nummer":0}'


def test_fehlt_ein_anlagenparameter_scheitert_die_kennung_laut():
    with pytest.raises(kennung.KennungFehler):
        registry.plant_id({"id": "simulation", "parameter": {"heizkreis": 0}})
