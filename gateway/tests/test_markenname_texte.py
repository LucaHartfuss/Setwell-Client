"""Kundensichtbare Texte des Gateways nennen den Produktnamen Setwell, nicht SmartHeat."""
import pytest
from world import GatewayWorld

from smartheat_gateway import lokale_texte
from smartheat_gateway.diagnose import render_html
from smartheat_gateway.drivers.base import DRIVER_ERROR_TEXTE
from smartheat_gateway.geraet_host import GatewayDeviceHost
from smartheat_gateway.texts import SHG_TEXTS


@pytest.fixture
def world(data_dir, monkeypatch, clock):
    world = GatewayWorld(data_dir, monkeypatch, clock)
    yield world
    world.close()


def test_der_meldungspraefix_des_gateways_heisst_setwell():
    assert SHG_TEXTS.delivery_prefix == "Setwell-Gateway"


def test_die_lokalen_meldungstexte_der_treiber_nennen_kein_smartheat():
    assert [t for t in DRIVER_ERROR_TEXTE.values() if "smartheat" in t.lower()] == []
    assert "Setwell-Portal" in DRIVER_ERROR_TEXTE["nicht_angemeldet"]


def test_der_texte_katalog_der_geraeteseite_nennt_kein_smartheat():
    for sprache in ("de", "en"):
        assert [k for k, t in lokale_texte.alle(sprache).items() if "smartheat" in t.lower()] == []


def test_die_geraeteseite_nennt_in_den_meldungen_des_geraets_den_produktnamen_setwell(world):
    """Ganzer Weg: der Geraetekern rendert mit den Texten des Hosts, Snapshot und Seite zeigen sie."""
    world.start_runtime()
    world.device.soll_quelle_aus(True, 21.0)
    world.device.schritt()
    (meldung,) = world.geraet.snapshot()["meldungen"]
    assert "Setwell regelt weiter" in meldung["text"] and "smartheat" not in meldung["text"].lower()
    assert "smartheat" not in render_html(world.geraet.snapshot(), "de").lower()


def test_das_gateway_traegt_seine_texte_in_den_geraetehost_ein():
    assert GatewayDeviceHost.texts is SHG_TEXTS and SHG_TEXTS.produkt == "Setwell"
