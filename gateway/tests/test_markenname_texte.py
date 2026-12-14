"""Kundensichtbare Texte des Gateways nennen den Produktnamen Setwell, nicht SmartHeat."""
from smartheat_gateway import lokale_texte
from smartheat_gateway.drivers.base import DRIVER_ERROR_TEXTE
from smartheat_gateway.texts import SHG_TEXTS


def test_der_meldungspraefix_des_gateways_heisst_setwell():
    assert SHG_TEXTS.delivery_prefix == "Setwell-Gateway"


def test_die_lokalen_meldungstexte_der_treiber_nennen_kein_smartheat():
    assert [t for t in DRIVER_ERROR_TEXTE.values() if "smartheat" in t.lower()] == []
    assert "Setwell-Portal" in DRIVER_ERROR_TEXTE["nicht_angemeldet"]


def test_der_texte_katalog_der_geraeteseite_nennt_kein_smartheat():
    for sprache in ("de", "en"):
        assert [k for k, t in lokale_texte.alle(sprache).items() if "smartheat" in t.lower()] == []


def test_der_meldungstext_des_gateways_nennt_den_produktnamen_setwell():
    from smartheat_core import meldungen

    assert SHG_TEXTS.produkt == "Setwell"
    for meldung in (meldungen.neu("meldung.nur_lesen"), meldungen.neu("meldung.geraet_doppelt"),
                    meldungen.neu("meldung.soll_quelle_aus", wirksam=20.0)):
        assert "smartheat" not in SHG_TEXTS.text(meldung).lower()
    assert SHG_TEXTS.text(meldungen.neu("meldung.nur_lesen")).startswith("Setwell liest nur mit")
