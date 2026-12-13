"""lesen.frisch_json: eine frische, sichere JSON-Datei oder None. Dateien in tmp_path, Uhr ist ein Parameter."""
import json
import os

import pytest

from smartheat_host import lesen

JETZT = 1_000_000.0


def _datei(tmp_path, inhalt, alter=10.0):
    pfad = tmp_path / "stand.json"
    pfad.write_text(inhalt if isinstance(inhalt, str) else json.dumps(inhalt))
    os.utime(pfad, (JETZT - alter, JETZT - alter))
    return pfad


def test_eine_frische_datei_liefert_den_geparsten_inhalt(tmp_path):
    assert lesen.frisch_json(_datei(tmp_path, {"a": 1}), JETZT, 60) == {"a": 1}


def test_genau_die_grenze_ist_noch_frisch_eine_sekunde_mehr_nicht(tmp_path):
    assert lesen.frisch_json(_datei(tmp_path, {"a": 1}, alter=60), JETZT, 60) == {"a": 1}
    assert lesen.frisch_json(_datei(tmp_path, {"a": 1}, alter=61), JETZT, 60) is None


def test_ein_stempel_in_der_zukunft_ist_nicht_frisch(tmp_path):
    assert lesen.frisch_json(_datei(tmp_path, {"a": 1}, alter=-1), JETZT, 60) is None


@pytest.mark.parametrize("inhalt", ["kaputt{", "", "x" * 70000])
def test_kaputte_oder_zu_grosse_datei_ist_none(tmp_path, inhalt):
    assert lesen.frisch_json(_datei(tmp_path, inhalt), JETZT, 60) is None


def test_ein_gueltiges_objekt_ueber_64_kib_ist_none(tmp_path):
    assert lesen.frisch_json(_datei(tmp_path, {"a": "x" * 70000}), JETZT, 60) is None


def test_fehlende_datei_verzeichnis_und_symlink_sind_none(tmp_path):
    assert lesen.frisch_json(tmp_path / "fehlt.json", JETZT, 60) is None
    assert lesen.frisch_json(tmp_path, JETZT, 60) is None
    ziel = _datei(tmp_path, {"a": 1})
    link = tmp_path / "link.json"
    link.symlink_to(ziel)
    assert lesen.frisch_json(link, JETZT, 60) is None


def test_ein_nicht_objekt_wird_unveraendert_geliefert(tmp_path):
    assert lesen.frisch_json(_datei(tmp_path, [1, 2]), JETZT, 60) == [1, 2]
