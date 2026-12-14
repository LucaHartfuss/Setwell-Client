"""Laufzeitstart: Zaehlung der Starts der Laufzeit seit dem Start des Geraets aus der Kernel-boot_id."""
import json
import os
import time

import pytest

from smartheat_core import dateien
from smartheat_device import wire
from smartheat_gateway.laufzeitstart import LaufzeitStart, erfassen

BOOT = "0f0e0d0c-0b0a-4908-8706-050403020100"
ANDERER = "11111111-2222-4333-8444-555555555555"
MAX = wire.DIAGNOSE_ZAEHLER_MAX["laufzeit_starts"]


def _datei(tmp_path):
    return tmp_path / "data" / "laufzeit_start.json"


def _ablegen(datei, inhalt):
    datei.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(inhalt, bytes):
        datei.write_bytes(inhalt)
    else:
        datei.write_text(inhalt if isinstance(inhalt, str) else json.dumps(inhalt))


def _inhalt(datei):
    return json.loads(datei.read_text())


def test_ohne_datei_ist_es_der_erste_start_des_geraets(tmp_path):
    datei = _datei(tmp_path)
    start = erfassen(datei, lambda: BOOT)
    assert (start.neustart, start.starts) == (False, 0)
    assert _inhalt(datei) == {"boot": BOOT, "laufzeit_starts": 0}
    assert oct(datei.stat().st_mode & 0o777) == "0o600"


def test_ein_anderer_boot_beginnt_neu(tmp_path):
    datei = _datei(tmp_path)
    _ablegen(datei, {"boot": ANDERER, "laufzeit_starts": 7})
    start = erfassen(datei, lambda: BOOT)
    assert (start.neustart, start.starts) == (False, 0)
    assert _inhalt(datei) == {"boot": BOOT, "laufzeit_starts": 0}


def test_derselbe_boot_zaehlt_weiter(tmp_path):
    datei = _datei(tmp_path)
    erfassen(datei, lambda: BOOT)
    zweiter = erfassen(datei, lambda: BOOT)
    dritter = erfassen(datei, lambda: BOOT)
    assert (zweiter.neustart, zweiter.starts) == (True, 1)
    assert (dritter.neustart, dritter.starts) == (True, 2)
    assert _inhalt(datei) == {"boot": BOOT, "laufzeit_starts": 2}


def test_der_zaehler_saettigt_am_vertragsmaximum(tmp_path):
    datei = _datei(tmp_path)
    _ablegen(datei, {"boot": BOOT, "laufzeit_starts": MAX - 1})
    assert erfassen(datei, lambda: BOOT).starts == MAX
    assert erfassen(datei, lambda: BOOT).starts == MAX
    _ablegen(datei, {"boot": BOOT, "laufzeit_starts": 10 ** 9})
    assert erfassen(datei, lambda: BOOT).starts == MAX
    assert _inhalt(datei)["laufzeit_starts"] == MAX


def test_die_zeit_des_erfassens_ist_die_kernel_uhr(tmp_path):
    vorher = time.monotonic()
    start = erfassen(_datei(tmp_path), lambda: BOOT)
    assert vorher <= start.monotonic_s <= time.monotonic()


def test_ohne_eigene_boot_id_ist_alles_unbekannt_und_nichts_geschrieben(tmp_path):
    datei = _datei(tmp_path)
    for boot in (None, ""):
        start = erfassen(datei, lambda boot=boot: boot)
        assert (start.neustart, start.starts) == (None, None)
    assert not datei.exists()


def test_eine_werfende_boot_id_wirft_nicht(tmp_path):
    def kaputt():
        raise RuntimeError("geheim")
    start = erfassen(_datei(tmp_path), kaputt)
    assert (start.neustart, start.starts) == (None, None)
    assert not _datei(tmp_path).exists()


@pytest.mark.parametrize("inhalt", ["", "{kaputt", "[1]", "null", '{"boot": 5, "laufzeit_starts": 1}', "{}",
                                    f'{{"boot": "{BOOT}"}}', f'{{"boot": "{BOOT}", "laufzeit_starts": -1}}',
                                    f'{{"boot": "{BOOT}", "laufzeit_starts": true}}',
                                    f'{{"boot": "{BOOT}", "laufzeit_starts": "3"}}', b"\xff\xfe\n"])
def test_eine_kaputte_datei_ist_unbekannt_und_wird_neu_geschrieben(tmp_path, inhalt, caplog):
    datei = _datei(tmp_path)
    _ablegen(datei, inhalt)
    start = erfassen(datei, lambda: BOOT)
    assert (start.neustart, start.starts) == (None, None)
    assert _inhalt(datei) == {"boot": BOOT, "laufzeit_starts": 0}  # sonst bliebe es fuer immer unbekannt
    assert erfassen(datei, lambda: BOOT).starts == 1
    assert BOOT not in caplog.text


def test_eine_zu_grosse_datei_ist_kaputt(tmp_path):
    datei = _datei(tmp_path)
    _ablegen(datei, json.dumps({"boot": BOOT, "laufzeit_starts": 1, "x": "a" * 20000}))
    assert erfassen(datei, lambda: BOOT).starts is None
    assert _inhalt(datei)["laufzeit_starts"] == 0


def test_ein_symlink_wird_nicht_gefolgt(tmp_path):
    datei = _datei(tmp_path)
    ziel = tmp_path / "fremd.json"
    ziel.write_text(json.dumps({"boot": BOOT, "laufzeit_starts": 5}))
    datei.parent.mkdir(parents=True)
    os.symlink(ziel, datei)
    start = erfassen(datei, lambda: BOOT)
    assert (start.neustart, start.starts) == (None, None)
    assert json.loads(ziel.read_text()) == {"boot": BOOT, "laufzeit_starts": 5}  # das Ziel blieb unberuehrt
    assert not datei.is_symlink() and _inhalt(datei) == {"boot": BOOT, "laufzeit_starts": 0}


def test_ein_fifo_blockiert_nicht(tmp_path):
    datei = _datei(tmp_path)
    datei.parent.mkdir(parents=True)
    os.mkfifo(datei)
    assert erfassen(datei, lambda: BOOT).starts is None


def test_scheitert_das_schreiben_gibt_es_genau_einen_versuch_und_starts_ist_unbekannt(tmp_path, monkeypatch, caplog):
    datei = _datei(tmp_path)
    erfassen(datei, lambda: BOOT)
    versuche = []

    def schreibgeschuetzt(pfad, wert, *, modus):
        versuche.append(wert)
        raise OSError(30, "geheim")
    monkeypatch.setattr(dateien, "schreiben_json", schreibgeschuetzt)
    start = erfassen(datei, lambda: BOOT)
    assert (start.neustart, start.starts) == (True, None)
    assert len(versuche) == 1
    assert "geheim" not in caplog.text and len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


def test_scheitert_das_schreiben_im_neuen_boot_ist_starts_unbekannt(tmp_path, monkeypatch):
    def schreibgeschuetzt(*_a, **_k):
        raise OSError(30, "read-only")
    monkeypatch.setattr(dateien, "schreiben_json", schreibgeschuetzt)
    start = erfassen(_datei(tmp_path), lambda: BOOT)
    assert (start.neustart, start.starts) == (False, None)


def test_ein_schreibgeschuetzter_ordner_wirft_nicht(tmp_path):
    ordner = tmp_path / "ro"
    ordner.mkdir()
    ordner.chmod(0o500)
    try:
        start = erfassen(ordner / "laufzeit_start.json", lambda: BOOT)
    finally:
        ordner.chmod(0o700)
    if os.geteuid() != 0:
        assert start.starts is None


def test_die_ergebniswerte_sind_unveraenderlich():
    start = LaufzeitStart(neustart=True, starts=1, monotonic_s=1.0)
    with pytest.raises(AttributeError):
        start.starts = 2  # type: ignore[misc]
