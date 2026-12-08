import base64
import hashlib
import logging
import os
import stat

import pytest

import werk_erzeugen
from smartheat_gateway import anmeldung
from smartheat_host import werk

PASSWORT = "Testpasswort-12345"  # erfunden, nur fuer diese Tests
UEBERNAHME_HASH = "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a"  # erfundener Testvektor
ARGS = ["--seriennummer", "P-0001", "--hostname", "setwell-p-0001", "--bespielt", "2026-11-24",
        "--uebernahme-hash", UEBERNAHME_HASH]


def _eingabe(*antworten):
    folge = iter(antworten)
    return lambda _frage: next(folge)


def _lauf(ziel, *extra, eingabe=None, args=ARGS):
    return werk_erzeugen.main([*args, *extra, str(ziel)], passwort_eingabe=eingabe or _eingabe(PASSWORT, PASSWORT))


def test_datei_besteht_den_leser_und_das_passwort_passt(tmp_path):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel) == 0
    daten = werk.lesen(ziel)
    assert daten is not None
    assert daten["seriennummer"] == "P-0001"
    assert daten["hostname"] == "setwell-p-0001"
    assert daten["bespielt"] == "2026-11-24"
    assert daten["hardware"] == "Raspberry Pi 5"
    eintrag = daten["passwort"]
    salz = base64.b64decode(eintrag["salz"], validate=True)
    assert eintrag == anmeldung.passwort_eintrag(PASSWORT, salz)  # Hash mit dem festen scrypt-Verfahren nachgerechnet
    assert eintrag["hash"] != anmeldung.passwort_eintrag(PASSWORT + "x", salz)["hash"]


def test_datei_traegt_den_pmk_des_hotspots_aus_passwort_und_ssid(tmp_path):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel) == 0
    daten = werk.lesen(ziel)
    assert daten["format"] == "smartheat-werk-3"
    assert base64.b64decode(daten["pmk"]) == hashlib.pbkdf2_hmac("sha1", PASSWORT.encode(), b"Setwell-0001", 4096, 32)
    assert PASSWORT not in ziel.read_text()


def test_datei_traegt_den_uebernahme_hash_und_der_leser_gibt_ihn_zurueck(tmp_path):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel) == 0
    assert werk.lesen(ziel)["uebernahme_hash"] == UEBERNAHME_HASH


def test_ohne_uebernahme_hash_kein_lauf_und_keine_datei(tmp_path, capsys):
    ziel = tmp_path / "werk.json"
    args = [a for a in ARGS if a not in ("--uebernahme-hash", UEBERNAHME_HASH)]
    with pytest.raises(SystemExit) as fehler:
        _lauf(ziel, args=args)
    assert fehler.value.code == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("wert", [
    UEBERNAHME_HASH.upper(), UEBERNAHME_HASH[:-1], UEBERNAHME_HASH + "0", "", "g" * 64, " " + UEBERNAHME_HASH[1:],
    UEBERNAHME_HASH + "\n",
], ids=["gross", "63", "65", "leer", "kein-hex", "leerzeichen", "zeilenende"])
def test_falscher_uebernahme_hash_ohne_datei_und_ohne_den_wert_in_der_meldung(tmp_path, capsys, wert):
    ziel = tmp_path / "werk.json"
    args = [*ARGS, "--uebernahme-hash", wert]  # argparse nimmt den letzten Wert
    assert _lauf(ziel, args=args) == 2
    assert list(tmp_path.iterdir()) == []
    ausgabe = capsys.readouterr()
    assert "uebernahme_hash" in ausgabe.err
    assert wert.strip() not in ausgabe.out + ausgabe.err or wert.strip() == ""


def test_datei_hat_modus_0600_und_kein_temp_rest(tmp_path):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel) == 0
    assert stat.S_IMODE(ziel.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["werk.json"]


def test_salz_ist_je_aufruf_neu(tmp_path):
    erste, zweite = tmp_path / "a.json", tmp_path / "b.json"
    assert _lauf(erste) == 0
    assert _lauf(zweite) == 0
    assert werk.lesen(erste)["passwort"]["salz"] != werk.lesen(zweite)["passwort"]["salz"]


def test_bespielt_standard_ist_heute(tmp_path):
    ziel = tmp_path / "werk.json"
    args = ["--seriennummer", "P-0001", "--hostname", "setwell-p-0001", "--uebernahme-hash", UEBERNAHME_HASH]
    assert _lauf(ziel, args=args) == 0
    assert werk.lesen(ziel)["bespielt"] == werk_erzeugen.date.today().isoformat()


@pytest.mark.parametrize("feld, wert", [
    ("--seriennummer", "p-0001"),
    ("--seriennummer", "AB"),
    ("--hostname", "Setwell_P"),
    ("--hostname", "x" * 64),
    ("--bespielt", "2026-13-40"),
    ("--hardware", "x" * 33),
])
def test_ungueltige_werte_ohne_datei(tmp_path, capsys, feld, wert):
    ziel = tmp_path / "werk.json"
    args = [*ARGS, feld, wert]  # argparse nimmt den letzten Wert
    assert _lauf(ziel, args=args) == 2
    assert list(tmp_path.iterdir()) == []
    assert PASSWORT not in capsys.readouterr().err


def test_ungleiche_passwoerter_ohne_datei(tmp_path):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel, eingabe=_eingabe(PASSWORT, PASSWORT + "x")) == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("passwort", ["", "kurz", "elf-zeichen"])
def test_zu_kurzes_passwort_ohne_datei(tmp_path, passwort):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel, eingabe=_eingabe(passwort, passwort)) == 2
    assert list(tmp_path.iterdir()) == []


def test_zu_langes_passwort_ohne_datei(tmp_path):
    """Eine WPA2-Passphrase hat hoechstens 63 Zeichen."""
    ziel = tmp_path / "werk.json"
    lang = "a" * 64
    assert _lauf(ziel, eingabe=_eingabe(lang, lang)) == 2
    assert list(tmp_path.iterdir()) == []
    assert _lauf(ziel, eingabe=_eingabe("a" * 63, "a" * 63)) == 0


@pytest.mark.parametrize("passwort", ["Passwörter-12345", "Passwort-12345\n", "Passwort\t-12345"])
def test_passwort_nur_aus_druckbaren_ascii_zeichen(tmp_path, passwort):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel, eingabe=_eingabe(passwort, passwort)) == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("nummer", ["SHG-0001", "P-12", "P0001"])
def test_seriennummer_ohne_ssid_ohne_datei(tmp_path, nummer):
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel, args=["--seriennummer", nummer, "--hostname", "setwell-x",
                             "--uebernahme-hash", UEBERNAHME_HASH]) == 2
    assert list(tmp_path.iterdir()) == []


def test_passwort_nicht_in_ausgabe_und_log(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    assert _lauf(tmp_path / "werk.json") == 0
    ausgabe = capsys.readouterr()
    assert PASSWORT not in ausgabe.out + ausgabe.err + caplog.text
    daten = (tmp_path / "werk.json").read_text()
    assert PASSWORT not in daten


def test_passwort_nicht_als_argument(tmp_path, capsys):
    with pytest.raises(SystemExit) as fehler:
        werk_erzeugen.main([*ARGS, "--passwort", PASSWORT, str(tmp_path / "werk.json")],
                           passwort_eingabe=_eingabe(PASSWORT, PASSWORT))
    assert fehler.value.code == 2
    assert PASSWORT not in capsys.readouterr().err


def test_symlink_am_ziel_wird_ersetzt_nicht_befolgt(tmp_path):
    fremd = tmp_path / "fremd.txt"
    fremd.write_text("unveraendert")
    ziel = tmp_path / "werk.json"
    os.symlink(fremd, ziel)
    assert _lauf(ziel) == 0
    assert fremd.read_text() == "unveraendert"
    assert not ziel.is_symlink()
    assert werk.lesen(ziel) is not None


def test_leser_lehnt_das_ergebnis_ab_keine_datei(tmp_path, monkeypatch):
    monkeypatch.setattr(werk_erzeugen.werk, "lesen", lambda pfad: None)
    ziel = tmp_path / "werk.json"
    assert _lauf(ziel) == 1
    assert list(tmp_path.iterdir()) == []


def test_ordner_fehlt_nicht_anlegen(tmp_path):
    ziel = tmp_path / "gibt-es-nicht" / "werk.json"
    assert _lauf(ziel) == 2
    assert not (tmp_path / "gibt-es-nicht").exists()


def _handweg(ziel, capsys, args=ARGS):
    """Handweg ohne Eingabefunktion; liefert Rueckgabewert, das angezeigte Passwort (oder None) und die Ausgabe."""
    capsys.readouterr()
    rc = werk_erzeugen.main([*args, str(ziel)])
    ausgabe = capsys.readouterr()
    zeilen = [z for z in ausgabe.out.splitlines() if z.startswith("Geraetepasswort")]
    return rc, (zeilen[0].rsplit(" ", 1)[1] if zeilen else None), ausgabe


def test_handweg_zeigt_erzeugtes_passwort_das_zur_datei_passt(tmp_path, capsys):
    ziel = tmp_path / "werk.json"
    rc, passwort, ausgabe = _handweg(ziel, capsys)
    assert rc == 0
    assert passwort is not None
    assert len(passwort) == werk_erzeugen.PASSWORT_LAENGE == 13
    assert set(passwort) <= set(werk_erzeugen.PASSWORT_ZEICHEN)
    daten = werk.lesen(ziel)
    assert daten["passwort"] == anmeldung.passwort_eintrag(passwort, base64.b64decode(daten["passwort"]["salz"]))
    assert base64.b64decode(daten["pmk"]) == hashlib.pbkdf2_hmac("sha1", passwort.encode(), b"Setwell-0001", 4096, 32)
    assert "nirgends gespeichert" in ausgabe.out
    assert passwort not in ziel.read_text()
    assert passwort not in ausgabe.err


def test_handweg_fragt_nicht_per_getpass(tmp_path, capsys, monkeypatch):
    import getpass

    def _verboten(*_a, **_k):
        raise AssertionError("keine Passwortabfrage am Handweg")

    monkeypatch.setattr(getpass, "getpass", _verboten)
    assert _handweg(tmp_path / "werk.json", capsys)[0] == 0


def test_handweg_passwort_je_aufruf_neu(tmp_path, capsys):
    erstes = _handweg(tmp_path / "a.json", capsys)[1]
    zweites = _handweg(tmp_path / "b.json", capsys)[1]
    assert erstes is not None
    assert erstes != zweites


def test_handweg_passwort_nicht_im_log(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    rc, passwort, _ = _handweg(tmp_path / "werk.json", capsys)
    assert rc == 0
    assert passwort is not None
    assert passwort not in caplog.text


def test_handweg_ordner_fehlt_kein_passwort(tmp_path, capsys):
    rc, passwort, ausgabe = _handweg(tmp_path / "fehlt" / "werk.json", capsys)
    assert rc == 2
    assert passwort is None
    assert ausgabe.out == ""


def test_handweg_ungueltiger_wert_kein_passwort(tmp_path, capsys):
    rc, passwort, ausgabe = _handweg(tmp_path / "werk.json", capsys, args=[*ARGS, "--seriennummer", "p-0001"])
    assert rc == 2
    assert passwort is None
    assert ausgabe.out == ""


def test_handweg_leser_lehnt_ab_kein_passwort(tmp_path, capsys, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    erzeugt = []
    echt = werk_erzeugen.passwort_erzeugen

    def _merken():
        erzeugt.append(echt())
        return erzeugt[-1]

    monkeypatch.setattr(werk_erzeugen, "passwort_erzeugen", _merken)
    monkeypatch.setattr(werk_erzeugen.werk, "lesen", lambda pfad: None)
    rc, passwort, ausgabe = _handweg(tmp_path / "werk.json", capsys)
    assert rc == 1
    assert passwort is None
    assert erzeugt
    assert erzeugt[0] not in ausgabe.out + ausgabe.err + caplog.text
    assert list(tmp_path.iterdir()) == []


def test_passwort_erzeugen_laenge_und_zeichen():
    for _ in range(50):
        passwort = werk_erzeugen.passwort_erzeugen()
        assert len(passwort) == 13
        assert set(passwort) <= set(werk_erzeugen.PASSWORT_ZEICHEN)
    assert not set("0O1lIo") & set(werk_erzeugen.PASSWORT_ZEICHEN)


def test_passwort_ohne_grossbuchstaben_mit_mindestens_60_bit():
    # Etikett-Passwort am Handy abtippen: keine Umschalttaste, keine Verwechsler; 32 Zeichen = 5 Bit je Zeichen
    zeichen = werk_erzeugen.PASSWORT_ZEICHEN
    assert zeichen == zeichen.lower()
    assert len(set(zeichen)) == len(zeichen) == 32
    assert werk_erzeugen.PASSWORT_LAENGE * 5 >= 65
