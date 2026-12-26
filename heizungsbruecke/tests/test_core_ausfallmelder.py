"""Ausfallmelder: Meldung beim Ausfall, einmal am Tag, und bei der Rueckkehr erst nach einer Stunde am Stueck."""
from smartheat_core.ausfallmelder import Ausfallmelder

TAG = 86400


def test_ein_dauerausfall_meldet_sich_einmal_am_tag():
    melder = Ausfallmelder()

    assert [t for t in range(0, 2 * TAG + 1, 30) if melder.fehlt("vorlauf", t)] == [0, TAG, 2 * TAG]


def test_ein_flackernder_wert_meldet_sich_nicht_oefter_als_ein_dauerausfall():
    melder = Ausfallmelder()
    zeilen = [t for t in range(0, TAG, 300) if (melder.fehlt if t % 600 == 0 else melder.da)("vorlauf", t)]

    assert zeilen == [0]


def test_die_rueckkehr_zaehlt_nach_einer_stunde_und_der_naechste_ausfall_ist_neu():
    melder = Ausfallmelder()
    assert melder.fehlt("vorlauf", 0) and not melder.da("vorlauf", 3599)
    assert melder.da("vorlauf", 3600) and not melder.da("vorlauf", 3601)
    assert melder.fehlt("vorlauf", 3700)


def test_schluessel_zaehlen_getrennt():
    melder = Ausfallmelder()
    assert melder.fehlt((1, "vorlauf"), 0) and melder.fehlt((2, "vorlauf"), 0)
    assert not melder.da((3, "vorlauf"), 9999)
