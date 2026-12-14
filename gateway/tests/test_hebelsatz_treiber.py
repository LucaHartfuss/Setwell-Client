"""Das Gateway lehnt ein Konfigurationsdokument ab, dessen Hebelsatz der Treiber nicht bedient, und zwar vor dem
Einrasten: sonst sperrte die Rastung den falschen Hebelsatz ein und das Gateway startete danach nicht mehr."""
import pytest
from bindung_beispiele import BINDINGS
from configs import THERMOSTAT, konfiguration
from fake_vicare.server import DEVICE, GATEWAY, INSTALLATION
from rastung_beispiele import rastung_aus

from smartheat_core import rastung
from smartheat_device import wire
from smartheat_device.documents import DocumentStore
from smartheat_gateway import config
from smartheat_gateway.paths import Paths
from smartheat_gateway.version import GATEWAY_VERSION

ADRESSE = "192.168.7.23"
VICARE = {"installation_id": INSTALLATION, "gateway_serial": GATEWAY, "device_id": DEVICE, "heizkreis": 0,
          "lever_set": "viessmann_vicare"}
NICHT_ERLAUBT = {"feld": "hebelsatz", "regel": "nicht_erlaubt"}


def _weishaupt(hebelsatz: str) -> dict:
    treiber = {"id": "weishaupt_modbus", "parameter": {"adresse": ADRESSE, "heizkreis": 0}}
    return konfiguration(hebelsatz=hebelsatz, bindung={"treiber": treiber, "thermostat": THERMOSTAT})


def _speicher(paths: Paths) -> DocumentStore:
    return DocumentStore(paths.device_dir, host="gateway", software_version=GATEWAY_VERSION,
                         treiber_pruefen=lambda bindung: config.treiber_pruefen(paths, bindung))


def _senden(speicher: DocumentStore, version: int, inhalt: dict):
    return speicher.empfangen("konfiguration", {"schema": wire.SCHEMA, "version": version, **inhalt})


def test_ein_hebelsatz_den_der_treiber_nicht_kann_wird_abgelehnt_und_nicht_eingerastet(tmp_path):
    paths = Paths(tmp_path)
    ergebnis = _senden(_speicher(paths), 1, _weishaupt("weishaupt_wwp"))
    assert (ergebnis.ok, ergebnis.uebernommen) == (False, False)
    assert ergebnis.details == NICHT_ERLAUBT
    assert not paths.rastung.exists()


def test_der_hebelsatz_des_treibers_wird_angenommen_und_eingerastet(tmp_path):
    paths = Paths(tmp_path)
    ergebnis = _senden(_speicher(paths), 1, _weishaupt("weishaupt_wwp_basis"))
    assert (ergebnis.ok, ergebnis.uebernommen) == (True, True), ergebnis.details
    assert [kreis.hebelsatz for kreis in rastung.lesen(paths.rastung).kreise] == ["weishaupt_wwp_basis"]


def test_eine_bestehende_rastung_bleibt_bei_einem_abgelehnten_dokument_unveraendert(tmp_path):
    # Die Rastung (aus einem frueher angenommenen Dokument) nennt schon denselben Hebelsatz: nur die Treiberpruefung lehnt ab.
    paths = Paths(tmp_path)
    dokument = _weishaupt("weishaupt_wwp")
    rastung.schreiben(paths.rastung, rastung_aus(dokument), "2026-12-13T10:00:00+00:00")
    vorher = paths.rastung.read_bytes()
    ergebnis = _senden(_speicher(paths), 1, dokument)
    assert (ergebnis.ok, ergebnis.uebernommen, ergebnis.grund) == (False, False, "treiber_parameter")
    assert ergebnis.details == NICHT_ERLAUBT
    assert paths.rastung.read_bytes() == vorher


@pytest.mark.parametrize("hebelsatz", sorted(BINDINGS))
def test_die_simulation_nimmt_den_hebelsatz_ihres_parameters_an_und_keinen_anderen(tmp_path, hebelsatz):
    treiber = {"id": "simulation", "parameter": {"lever_set": hebelsatz, "heizkreis": 0}}
    assert config.treiber_pruefen(Paths(tmp_path), {"treiber": treiber, "hebelsatz": hebelsatz}) is None
    anderer = "viessmann_vicare" if hebelsatz != "viessmann_vicare" else "weishaupt_wwp"
    assert config.treiber_pruefen(Paths(tmp_path), {"treiber": treiber, "hebelsatz": anderer}) == NICHT_ERLAUBT


def test_vicare_nimmt_nur_seinen_hebelsatz_an(tmp_path):
    treiber = {"id": "vicare_cloud", "parameter": VICARE}
    assert config.treiber_pruefen(Paths(tmp_path), {"treiber": treiber, "hebelsatz": "viessmann_vicare"}) is None
    assert config.treiber_pruefen(Paths(tmp_path), {"treiber": treiber, "hebelsatz": "vaillant_vrc720"}) == NICHT_ERLAUBT


@pytest.mark.parametrize("zusatz", [{}, {"hebelsatz": None}, {"hebelsatz": 7}, {"hebelsatz": ["viessmann_vicare"]}])
def test_ohne_gueltigen_hebelsatz_lehnt_die_pruefung_ab(tmp_path, zusatz):
    treiber = {"id": "simulation", "parameter": {"lever_set": "viessmann_vicare", "heizkreis": 0}}
    assert config.treiber_pruefen(Paths(tmp_path), {"treiber": treiber, **zusatz}) == NICHT_ERLAUBT
