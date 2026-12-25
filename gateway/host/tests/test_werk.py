"""werk.json auf der Partition werk: strenge Pruefung (lesen) und der Dienst, der die geprueften Werte ohne den PMK fuer
den Container nach SHG_ROOT/host/werk.json kopiert und den fluechtigen Hostnamen setzt (main). Die Regeln stehen so, dass der
Container sie mit eigenem Code spiegeln kann: dieselben Faelle laufen gegen beide."""
import base64
import copy
import hashlib
import json
import logging
import os
import subprocess

import pytest

from smartheat_gateway import anmeldung
from smartheat_host import werk

SALZ = base64.b64encode(bytes(range(16))).decode()
HASH = base64.b64encode(bytes(range(32))).decode()
PMK = base64.b64encode(bytes(range(100, 132))).decode()
UEBERNAHME_HASH = "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a"
GUT = {
    "format": "smartheat-werk-3",
    "seriennummer": "SHG-0001",
    "hostname": "smartheat-0001",
    "passwort": {"verfahren": "scrypt", "n": 131072, "r": 8, "p": 1, "salz": SALZ, "hash": HASH},
    "pmk": PMK,
    "uebernahme_hash": UEBERNAHME_HASH,
    "bespielt": "2026-10-27",
    "hardware": "Raspberry Pi 5",
}
KOPIE = {name: wert for name, wert in GUT.items() if name != "pmk"}  # was der Container sieht


def _schreiben(pfad, daten):
    text = daten if isinstance(daten, (str, bytes)) else json.dumps(daten)
    pfad.write_bytes(text if isinstance(text, bytes) else text.encode())
    return pfad


def _lesen(tmp_path, daten):
    return werk.lesen(_schreiben(tmp_path / "werk.json", daten))


def _ohne(daten, *pfad):
    kopie = copy.deepcopy(daten)
    ziel = kopie
    for schluessel in pfad[:-1]:
        ziel = ziel[schluessel]
    del ziel[pfad[-1]]
    return kopie


def _mit(daten, wert, *pfad):
    kopie = copy.deepcopy(daten)
    ziel = kopie
    for schluessel in pfad[:-1]:
        ziel = ziel[schluessel]
    ziel[pfad[-1]] = wert
    return kopie


def test_gueltige_werk_json_wird_gelesen(tmp_path):
    assert _lesen(tmp_path, GUT) == GUT


@pytest.mark.parametrize("pfad", [
    ("format",), ("seriennummer",), ("hostname",), ("passwort",), ("pmk",), ("uebernahme_hash",), ("bespielt",),
    ("hardware",), ("passwort", "verfahren"), ("passwort", "n"), ("passwort", "r"), ("passwort", "p"), ("passwort", "salz"),
    ("passwort", "hash"),
], ids=lambda pfad: ".".join(pfad))
def test_jedes_pflichtfeld_fehlt_allein_macht_die_datei_ungueltig(tmp_path, pfad):
    assert _lesen(tmp_path, _ohne(GUT, *pfad)) is None


@pytest.mark.parametrize("pfad, wert", [
    (("format",), 1), (("format",), "smartheat-werk-1"), (("format",), "smartheat-werk-4"), (("format",), None),
    (("uebernahme_hash",), UEBERNAHME_HASH.upper()), (("uebernahme_hash",), UEBERNAHME_HASH[:-1]),
    (("uebernahme_hash",), UEBERNAHME_HASH + "0"), (("uebernahme_hash",), UEBERNAHME_HASH + "\n"),
    (("uebernahme_hash",), "g" + UEBERNAHME_HASH[1:]), (("uebernahme_hash",), ""), (("uebernahme_hash",), None),
    (("uebernahme_hash",), 5), (("uebernahme_hash",), [UEBERNAHME_HASH]), (("uebernahme_hash",), "٥" * 64),
    (("pmk",), 5), (("pmk",), None), (("pmk",), [PMK]), (("pmk",), PMK[:-4]), (("pmk",), PMK + "\n"),
    (("pmk",), base64.b64encode(bytes(31)).decode()), (("pmk",), base64.b64encode(bytes(33)).decode()),
    (("seriennummer",), 1234), (("seriennummer",), None), (("hostname",), 1), (("hostname",), ["a"]),
    (("passwort",), "scrypt"), (("passwort",), []), (("bespielt",), 20261027), (("hardware",), 5),
    (("passwort", "verfahren"), "argon2"), (("passwort", "verfahren"), 1),
    (("passwort", "n"), "131072"), (("passwort", "n"), 131072.0), (("passwort", "n"), True),
    (("passwort", "r"), "8"), (("passwort", "r"), 8.0), (("passwort", "r"), True),
    (("passwort", "p"), "1"), (("passwort", "p"), 1.0), (("passwort", "p"), True),
    (("passwort", "salz"), 5), (("passwort", "hash"), None), (("passwort", "hash"), [HASH]),
], ids=lambda x: str(x))
def test_falscher_typ_oder_wert_in_einem_feld_macht_die_datei_ungueltig(tmp_path, pfad, wert):
    assert _lesen(tmp_path, _mit(GUT, wert, *pfad)) is None


def test_das_alte_format_1_wird_abgelehnt_ohne_uebergang(tmp_path, caplog):
    """Format 1 hatte keinen PMK: die Datei ist ungueltig, das Gateway meldet sich nicht an."""
    alt = {**KOPIE, "format": "smartheat-werk-1"}
    with caplog.at_level(logging.WARNING):
        assert _lesen(tmp_path, alt) is None
    assert "Felder" in caplog.text
    assert _lesen(tmp_path, {**GUT, "format": "smartheat-werk-1"}) is None


def test_das_alte_format_2_wird_abgelehnt_mit_eigener_meldung_ohne_inhalt(tmp_path, caplog):
    """Format 2 hatte keinen Uebernahme-Hash: das Geraet muss neu bespielt werden; die Meldung nennt nur das."""
    alt = {name: wert for name, wert in GUT.items() if name != "uebernahme_hash"}
    alt["format"] = "smartheat-werk-2"
    with caplog.at_level(logging.WARNING):
        assert _lesen(tmp_path, alt) is None
        assert _lesen(tmp_path, {**GUT, "format": "smartheat-werk-2"}) is None
    assert "werk-2" in caplog.text and "neu bespielen" in caplog.text
    assert "Feld" not in caplog.text
    assert PMK not in caplog.text and HASH not in caplog.text and UEBERNAHME_HASH not in caplog.text


@pytest.mark.parametrize("pfad, wert", [
    (("n",), 65536), (("n",), 131073), (("r",), 4), (("r",), 16), (("p",), 2), (("p",), 0),
], ids=lambda x: str(x))
def test_andere_scrypt_parameter_sind_ungueltig(tmp_path, pfad, wert):
    assert _lesen(tmp_path, _mit(GUT, wert, "passwort", *pfad)) is None


@pytest.mark.parametrize("ort", [(), ("passwort",)], ids=["oben", "passwort"])
def test_ein_zusaetzliches_feld_macht_die_datei_ungueltig(tmp_path, ort):
    assert _lesen(tmp_path, _mit(GUT, "x", *ort, "pilot")) is None


@pytest.mark.parametrize("hostname, gueltig", [
    ("smartheat-0001", True), ("a", True), ("a" * 63, True), ("0-9", True), ("-", True),
    ("", False), ("a" * 64, False), ("Smartheat", False), ("smartHeat-1", False), ("smart_heat", False),
    ("smart.heat", False), ("smart heat", False), ("smartheat\n", False), ("smärtheat", False), ("smаrt", False),
])
def test_hostname_nur_kleinbuchstaben_ziffern_und_bindestrich_bis_63_zeichen(tmp_path, hostname, gueltig):
    daten = _mit(GUT, hostname, "hostname")
    assert (_lesen(tmp_path, daten) is not None) == gueltig


@pytest.mark.parametrize("nummer, gueltig", [
    ("ABCD", True), ("A" * 32, True), ("A-1-2", True), ("0000", True),
    ("ABC", False), ("A" * 33, False), ("abcd", False), ("ABC_1", False), ("ABCD\n", False), ("AB CD", False),
    ("", False), ("ÄBCD", False),
])
def test_seriennummer_grossbuchstaben_ziffern_bindestrich_4_bis_32_zeichen(tmp_path, nummer, gueltig):
    assert (_lesen(tmp_path, _mit(GUT, nummer, "seriennummer")) is not None) == gueltig


@pytest.mark.parametrize("name, laenge, gueltig", [
    ("salz", 16, True), ("salz", 15, False), ("salz", 17, False), ("salz", 0, False), ("salz", 32, False),
    ("hash", 32, True), ("hash", 31, False), ("hash", 33, False), ("hash", 16, False), ("hash", 0, False),
])
def test_salz_hat_16_und_hash_32_byte(tmp_path, name, laenge, gueltig):
    wert = base64.b64encode(bytes(laenge)).decode()
    assert (_lesen(tmp_path, _mit(GUT, wert, "passwort", name)) is not None) == gueltig


@pytest.mark.parametrize("laenge, gueltig", [(32, True), (31, False), (33, False), (16, False), (0, False)])
def test_pmk_hat_32_byte(tmp_path, laenge, gueltig):
    assert (_lesen(tmp_path, _mit(GUT, base64.b64encode(bytes(laenge)).decode(), "pmk")) is not None) == gueltig


@pytest.mark.parametrize("name, wert", [
    ("salz", "!!!!"), ("salz", SALZ[:-1]), ("salz", SALZ + "\n"), ("salz", " " + SALZ),
    ("salz", base64.urlsafe_b64encode(b"\xfb\xff" * 8).decode()),  # URL-sicheres Alphabet statt Standard
    ("salz", SALZ.rstrip("=") + "A"),  # nicht kanonisch / falsche Laenge
    ("hash", "kein base64"), ("hash", HASH[:-2]), ("hash", HASH + "\n"), ("hash", "ä" * 44),
])
def test_salz_und_hash_sind_kanonisches_base64(tmp_path, name, wert):
    assert _lesen(tmp_path, _mit(GUT, wert, "passwort", name)) is None


def test_nicht_kanonisches_base64_wird_abgelehnt(tmp_path):
    """16 Byte mit gesetzten Restbits im letzten Zeichen dekodieren gleich, sind aber ein anderer Text."""
    kanonisch = base64.b64encode(bytes(16)).decode()
    assert kanonisch.endswith("==") and kanonisch[-3] == "A"
    verfaelscht = kanonisch[:-3] + "B" + "=="
    assert base64.b64decode(verfaelscht, validate=True) == bytes(16)
    assert _lesen(tmp_path, _mit(GUT, verfaelscht, "passwort", "salz")) is None


@pytest.mark.parametrize("text, gueltig", [
    ("2026-10-27", True), ("2000-02-29", True), ("0001-01-01", True),
    ("2026-13-01", False), ("2026-00-10", False), ("2026-02-30", False), ("2025-02-29", False),
    ("2026-1-1", False), ("20261027", False), ("2026-10-27T00:00", False), ("2026-10-27\n", False), ("", False),
    ("٢026-10-27", False),
])
def test_bespielt_ist_ein_gueltiges_datum_jjjj_mm_tt(tmp_path, text, gueltig):
    assert (_lesen(tmp_path, _mit(GUT, text, "bespielt")) is not None) == gueltig


@pytest.mark.parametrize("hardware, gueltig", [("", True), ("x" * 32, True), ("x" * 33, False)])
def test_hardware_hoechstens_32_zeichen(tmp_path, hardware, gueltig):
    assert (_lesen(tmp_path, _mit(GUT, hardware, "hardware")) is not None) == gueltig


@pytest.mark.parametrize("text, gueltig", [
    ("x" * 32, True), ("x" * 33, False), ("\u00e4" * 32, True), ("\u00e4" * 33, False), ("\U0001f600" * 32, True),
])
def test_hardware_zaehlt_zeichen_nicht_byte(tmp_path, text, gueltig):
    """Mit Nicht-ASCII-Zeichen liegt die Datei in Bytes ueber der Zeichenzahl: die Grenze zaehlt Zeichen."""
    roh = json.dumps(_mit(GUT, text, "hardware"), ensure_ascii=False).encode()
    assert (_lesen(tmp_path, roh) is not None) == gueltig


@pytest.mark.parametrize("zahl", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_nicht_endliche_zahl_scheitert_schon_beim_lesen_des_json(tmp_path, caplog, zahl):
    """Auch ein Zahlenliteral, das als unendlich gelesen wuerde, ist kein JSON dieser Datei: abgelehnt als Ganzes,
    nicht erst als falscher Feldtyp."""
    roh = json.dumps(GUT).replace('"Raspberry Pi 5"', zahl).encode()
    with caplog.at_level(logging.WARNING):
        assert _lesen(tmp_path, roh) is None
    assert "kein JSON-Objekt" in caplog.text and "Feld " not in caplog.text


def test_genau_4_kib_sind_erlaubt_ein_byte_mehr_nicht(tmp_path):
    text = json.dumps(GUT)
    voll = (text + " " * (werk.MAX_BYTES - len(text))).encode()
    assert len(voll) == 4096 == werk.MAX_BYTES
    assert _lesen(tmp_path, voll) == GUT
    assert _lesen(tmp_path, voll + b" ") is None


def test_eine_riesige_datei_wird_nicht_gelesen(tmp_path):
    pfad = tmp_path / "werk.json"
    with open(pfad, "wb") as handle:
        handle.truncate(64 * 1024 * 1024)
    assert werk.lesen(pfad) is None


def test_ein_symlink_ist_ungueltig_auch_auf_eine_gute_datei(tmp_path):
    echt = _schreiben(tmp_path / "echt.json", GUT)
    link = tmp_path / "werk.json"
    link.symlink_to(echt)
    assert werk.lesen(link) is None
    assert werk.lesen(echt) == GUT


def test_ein_ordner_und_eine_fifo_sind_ungueltig(tmp_path):
    ordner = tmp_path / "ordner"
    ordner.mkdir()
    assert werk.lesen(ordner) is None
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert werk.lesen(fifo) is None  # kein Haengen am Oeffnen


@pytest.mark.parametrize("roh", [
    b"", b"{", b"[]", b"null", b'"text"', b"1", b'{"format": "smartheat-werk-1"}', b"\xff\xfe{}", b"\x00",
    b'{"a": NaN}',
])
def test_kein_json_objekt_ist_ungueltig(tmp_path, roh):
    assert _lesen(tmp_path, roh) is None


def test_ein_doppelter_schluessel_ist_ungueltig(tmp_path):
    text = json.dumps(GUT)
    doppelt = text[:-1] + ', "hostname": "anderer"}'
    assert json.loads(doppelt)["hostname"] == "anderer"  # json.loads nimmt still den letzten Wert
    assert _lesen(tmp_path, doppelt) is None


def test_fehlende_datei_ist_none_ohne_warnung(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        assert werk.lesen(tmp_path / "gibt-es-nicht.json") is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_ungueltige_datei_meldet_eine_warnung_ohne_inhalt(tmp_path, caplog):
    daten = _mit(_mit(GUT, "GEHEIMNIS-SALZ", "passwort", "salz"), "Smartheat-GROSS", "hostname")
    with caplog.at_level(logging.WARNING):
        assert _lesen(tmp_path, daten) is None
    warnungen = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnungen) == 1
    text = warnungen[0].getMessage() + str(warnungen[0].args)
    for inhalt in ("GEHEIMNIS", "Smartheat-GROSS", HASH, "SHG-0001", "smartheat-0001"):
        assert inhalt not in text
    assert "ungueltig" in text


def test_ein_ungueltiger_pmk_steht_nicht_im_protokoll(tmp_path, caplog):
    falsch = PMK[:-4] + "\n"
    with caplog.at_level(logging.DEBUG):
        assert _lesen(tmp_path, _mit(GUT, falsch, "pmk")) is None
    assert "pmk" in caplog.text and PMK[:-4] not in caplog.text


def test_eine_gueltige_datei_legt_den_pmk_nicht_ins_protokoll(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        assert _lesen(tmp_path, GUT) == GUT
    assert PMK not in caplog.text


@pytest.mark.parametrize("roh", [b'{"geheim": "TOPSECRET"',b"TOPSECRET", b'{"format": "TOPSECRET"}'])
def test_auch_kaputtes_json_gibt_keinen_inhalt_ins_protokoll(tmp_path, caplog, roh):
    with caplog.at_level(logging.WARNING):
        assert _lesen(tmp_path, roh) is None
    assert [r for r in caplog.records if r.levelno == logging.WARNING]
    assert all("TOPSECRET" not in r.getMessage() for r in caplog.records)


# --- Dienst ------------------------------------------------------------------------------------------------------


class Befehle:
    def __init__(self, returncode=0, fehler=None):
        self.aufrufe, self.returncode, self.fehler = [], returncode, fehler

    def __call__(self, befehl, **kwargs):
        self.aufrufe.append((list(befehl), kwargs))
        if self.fehler:
            raise self.fehler
        return subprocess.CompletedProcess(befehl, self.returncode, "", "")


@pytest.fixture
def umgebung(tmp_path, monkeypatch):
    wurzel = tmp_path / "daten"
    (wurzel / "host").mkdir(parents=True)
    monkeypatch.setenv("SHG_ROOT", str(wurzel))
    return wurzel, tmp_path / "werk.json"


def test_start_kopiert_die_geprueften_werte_und_setzt_den_hostnamen(umgebung):
    wurzel, pfad = umgebung
    _schreiben(pfad, GUT)
    befehle = Befehle()
    assert werk.main(["start"], pfad=pfad, run=befehle) == 0
    kopie = wurzel / "host" / "werk.json"
    assert json.loads(kopie.read_text()) == KOPIE
    assert PMK not in kopie.read_text() and "pmk" not in kopie.read_text()
    assert (kopie.stat().st_mode & 0o777) == 0o644
    assert [aufruf for aufruf, _ in befehle.aufrufe] == [["hostnamectl", "--transient", "hostname", "smartheat-0001"]]
    assert befehle.aufrufe[0][1]["timeout"] > 0


def test_die_kopie_entsteht_aus_einer_positivliste_ein_neues_feld_gelangt_nicht_hinein(umgebung, monkeypatch):
    """Ein kuenftiges Feld der Partition werk erreicht den Container erst, wenn jemand es in die Liste aufnimmt."""
    wurzel, pfad = umgebung
    monkeypatch.setattr(werk, "_FELDER", werk._FELDER | {"neu"})
    monkeypatch.setattr(werk, "_problem", lambda daten: None)
    _schreiben(pfad, {**GUT, "neu": "GEHEIM-NEU"})
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    text = (wurzel / "host" / "werk.json").read_text()
    assert json.loads(text) == KOPIE and "GEHEIM-NEU" not in text and PMK not in text


def test_die_positivliste_ist_genau_die_felder_ohne_pmk():
    assert werk.KOPIE_FELDER == frozenset(KOPIE) == set(GUT) - {"pmk"}


def test_die_kopie_enthaelt_den_uebernahme_hash_aber_nie_den_pmk(umgebung):
    wurzel, pfad = umgebung
    _schreiben(pfad, GUT)
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    kopie = json.loads((wurzel / "host" / "werk.json").read_text())
    assert kopie["uebernahme_hash"] == UEBERNAHME_HASH and "pmk" not in kopie


def test_start_kopiert_nie_etwas_ueber_die_geprueften_werte_hinaus(umgebung):
    """Die Kopie entsteht aus den geprueften Werten, nicht aus den Rohbytes: Leerraum und Reihenfolge der Quelle
    gelangen nicht in die Kopie (kein Unterschieben zwischen Pruefung und Kopie)."""
    wurzel, pfad = umgebung
    _schreiben(pfad, json.dumps(GUT, indent=3) + "\n\n\n")
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    assert json.loads((wurzel / "host" / "werk.json").read_text()) == KOPIE
    assert "\n\n" not in (wurzel / "host" / "werk.json").read_text()


@pytest.mark.parametrize("daten", [
    None, b"kein json", _mit(GUT, "GROSS", "hostname"), _ohne(GUT, "hardware"), _mit(GUT, "x", "pilot"),
], ids=["fehlt", "kein-json", "hostname", "pflichtfeld", "zusatzfeld"])
def test_ungueltig_oder_fehlend_loescht_die_alte_kopie_und_laesst_den_hostnamen(umgebung, daten):
    wurzel, pfad = umgebung
    kopie = wurzel / "host" / "werk.json"
    kopie.write_text(json.dumps(KOPIE))
    if daten is not None:
        _schreiben(pfad, daten)
    befehle = Befehle()
    assert werk.main(["start"], pfad=pfad, run=befehle) == 0
    assert not kopie.exists() and befehle.aufrufe == []


def test_ungueltig_ohne_alte_kopie_ist_kein_fehler(umgebung):
    wurzel, pfad = umgebung
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    assert not (wurzel / "host" / "werk.json").exists()


def test_ungueltig_loescht_einen_symlink_als_kopie_nicht_sein_ziel(umgebung, tmp_path):
    wurzel, pfad = umgebung
    fremd = tmp_path / "fremd.txt"
    fremd.write_text("bleibt")
    (wurzel / "host" / "werk.json").symlink_to(fremd)
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    assert not (wurzel / "host" / "werk.json").is_symlink() and fremd.read_text() == "bleibt"


def test_gueltig_ersetzt_einen_symlink_als_kopie_statt_ihm_zu_folgen(umgebung, tmp_path):
    wurzel, pfad = umgebung
    fremd = tmp_path / "fremd.txt"
    fremd.write_text("bleibt")
    (wurzel / "host" / "werk.json").symlink_to(fremd)
    _schreiben(pfad, GUT)
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    assert fremd.read_text() == "bleibt"
    assert not (wurzel / "host" / "werk.json").is_symlink()


def test_die_neue_kopie_ersetzt_die_alte(umgebung):
    wurzel, pfad = umgebung
    (wurzel / "host" / "werk.json").write_text("alt")
    _schreiben(pfad, _mit(GUT, "anderer-name", "hostname"))
    assert werk.main(["start"], pfad=pfad, run=Befehle()) == 0
    assert json.loads((wurzel / "host" / "werk.json").read_text())["hostname"] == "anderer-name"


@pytest.mark.parametrize("fehler", [None, OSError("kein hostnamectl"), subprocess.TimeoutExpired("hostnamectl", 10)],
                         ids=["rc1", "oserror", "timeout"])
def test_scheitert_der_hostname_endet_der_dienst_mit_1_die_kopie_bleibt(umgebung, fehler):
    wurzel, pfad = umgebung
    _schreiben(pfad, GUT)
    assert werk.main(["start"], pfad=pfad, run=Befehle(returncode=1, fehler=fehler)) == 1
    assert json.loads((wurzel / "host" / "werk.json").read_text()) == KOPIE


@pytest.mark.parametrize("argv", [[], ["stop"], ["start", "x"], ["--help"]])
def test_nur_start_ist_ein_gueltiger_aufruf(umgebung, argv, capsys):
    wurzel, pfad = umgebung
    _schreiben(pfad, GUT)
    befehle = Befehle()
    assert werk.main(argv, pfad=pfad, run=befehle) == 2
    assert befehle.aufrufe == [] and not (wurzel / "host" / "werk.json").exists()
    assert "start" in capsys.readouterr().err


def test_der_dienst_nutzt_den_standardpfad_auf_werk():
    assert str(werk.WERK_PFAD) == "/werk/werk.json" and werk.MAX_BYTES == 4096


# --- Spiegel im Container (smartheat_gateway.anmeldung.werk_lesen): dieselben Faelle, dieselbe Entscheidung ----------

# Der Host prueft die ganze Datei (mit PMK), der Container die Kopie ohne PMK: dieselben Aenderungen am Gut-Fall laufen
# gegen beide; wo der Host gueltig entscheidet, muss der Container genau die Kopie der Werte liefern, sonst beide ungueltig.
_PFADE = [("format",), ("seriennummer",), ("hostname",), ("passwort",), ("uebernahme_hash",), ("bespielt",),
          ("hardware",),
          ("passwort", "verfahren"), ("passwort", "n"), ("passwort", "r"), ("passwort", "p"), ("passwort", "salz"),
          ("passwort", "hash")]
_WERTE = [
    (("format",), 1), (("format",), "smartheat-werk-1"), (("format",), "smartheat-werk-2"),
    (("uebernahme_hash",), UEBERNAHME_HASH.upper()), (("uebernahme_hash",), UEBERNAHME_HASH[:-1]),
    (("uebernahme_hash",), UEBERNAHME_HASH + "a"), (("uebernahme_hash",), UEBERNAHME_HASH + "\n"),
    (("uebernahme_hash",), 5), (("uebernahme_hash",), None), (("uebernahme_hash",), "٥" * 64),
    (("uebernahme_hash",), "0" * 64), (("seriennummer",), "abcd"), (("seriennummer",), "ABC"),
    (("seriennummer",), "A" * 33), (("seriennummer",), "ABCD\n"), (("hostname",), "Smartheat"), (("hostname",), ""),
    (("hostname",), "a" * 64), (("hostname",), "smart.heat"), (("hostname",), "smartheat\n"), (("hostname",), "a" * 63),
    (("passwort",), "scrypt"), (("bespielt",), "2026-02-30"), (("bespielt",), "2026-1-1"), (("bespielt",), "2000-02-29"),
    (("hardware",), "x" * 32), (("hardware",), "x" * 33), (("hardware",), 5),
    (("passwort", "verfahren"), "argon2"), (("passwort", "n"), 65536), (("passwort", "n"), True),
    (("passwort", "n"), 131072.0), (("passwort", "r"), 4), (("passwort", "p"), 2), (("passwort", "p"), True),
    (("passwort", "salz"), SALZ + "\n"), (("passwort", "salz"), SALZ[:-1]), (("passwort", "salz"), "!!!!"),
    (("passwort", "hash"), HASH[:-2]), (("passwort", "hash"), base64.b64encode(bytes(33)).decode()),
    (("passwort", "salz"), base64.b64encode(bytes(16)).decode()[:-3] + "B=="),
    (("passwort", "salz"), 5), (("passwort", "hash"), "\u00e4" * 44), (("passwort", "hash"), [HASH]),
    (("passwort", "verfahren"), 1), (("passwort", "n"), "131072"), (("passwort", "r"), 8.0), (("passwort", "r"), True),
    (("bespielt",), 20261027), (("bespielt",), "2026-13-01"), (("bespielt",), "2026-10-27\n"),
    (("seriennummer",), 1234), (("hostname",), 1), (("hostname",), "sm\u00e4rt"), (("hardware",), None),
    (("passwort",), []), (("format",), None),
]
def _roh(voll: dict) -> list[bytes]:
    text = json.dumps(voll).encode()
    return [text[:-1] + b" " * (4096 - len(text)) + b"}", text + b" " * (4096 - len(text)),
            text + b" " * (4097 - len(text)), text + b" " * (4095 - len(text)),
            b"", b"{", b"[]", b"null", b"\xff\xfe{}", b'{"a": NaN}', text + b" " * 4000,
            text, json.dumps(voll).replace('"hostname"', '"hostname": "x", "hostname"').encode(),
            json.dumps(voll, ensure_ascii=False).replace("Raspberry Pi 5", "\u00e4" * 32).encode()]


def _faelle(gut: dict) -> list[bytes]:
    faelle = [json.dumps(gut).encode()]
    faelle += [json.dumps(_ohne(gut, *pfad)).encode() for pfad in _PFADE]
    faelle += [json.dumps(_mit(gut, wert, *pfad)).encode() for pfad, wert in _WERTE]
    faelle += [json.dumps(_mit(gut, "x", *ort, "pilot")).encode() for ort in ((), ("passwort",))]
    return faelle + _roh(gut)


def test_der_container_spiegel_entscheidet_in_jedem_fall_wie_der_host(tmp_path):
    """Der Container prueft die Kopie von werk.json mit eigenem Code (Paketgrenze); dieselben Faelle laufen gegen beide
    und muessen gleich entscheiden: gueltig mit denselben Werten (ohne PMK) oder ungueltig."""
    host_pfad, kopie_pfad = tmp_path / "werk.json", tmp_path / "kopie.json"
    host_faelle, kopie_faelle = _faelle(GUT), _faelle(KOPIE)
    assert len(host_faelle) == len(kopie_faelle)
    gueltig = 0
    for host_roh, kopie_roh in zip(host_faelle, kopie_faelle, strict=True):
        host_pfad.write_bytes(host_roh)
        kopie_pfad.write_bytes(kopie_roh)
        host = werk.lesen(host_pfad)
        erwartet = None if host is None else {name: wert for name, wert in host.items() if name != "pmk"}
        assert anmeldung.werk_lesen(kopie_pfad) == erwartet, host_roh[:80]
        gueltig += host is not None
    assert 0 < gueltig < len(host_faelle)


def test_der_container_spiegel_lehnt_die_datei_mit_pmk_und_das_alte_format_ab(tmp_path):
    pfad = _schreiben(tmp_path / "werk.json", GUT)
    assert anmeldung.werk_lesen(pfad) is None
    assert anmeldung.werk_lesen(_schreiben(tmp_path / "alt.json", {**KOPIE, "format": "smartheat-werk-1"})) is None
    assert anmeldung.werk_lesen(_schreiben(tmp_path / "kopie.json", KOPIE)) == KOPIE


# --- SSID und PMK des Hotspots ----------------------------------------------------------------------------------


def test_pmk_nach_ieee_802_11i_anhang_h4():
    """Pruefvektor des Standards: Passphrase "password", SSID "IEEE"."""
    erwartet = bytes.fromhex("f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e")
    assert hashlib.pbkdf2_hmac("sha1", b"password", b"IEEE", 4096, 32) == erwartet  # Vektor stimmt mit der Bibliothek
    assert werk._pmk_aus("password", "IEEE") == erwartet


def test_ssid_aus_der_seriennummer():
    assert werk.ssid("P-0001") == "Setwell-0001"
    assert werk.ssid("P-1234") == "Setwell-1234"


@pytest.mark.parametrize("nummer", ["P-", "P", "P-12345678901234567890123456789", "p-0001", "P-00 1", ""])
def test_ssid_lehnt_ungeeignete_seriennummern_ab(nummer):
    with pytest.raises(ValueError):
        werk.ssid(nummer)


def test_pmk_aus_passwort_und_seriennummer_nutzt_die_abgeleitete_ssid():
    erwartet = hashlib.pbkdf2_hmac("sha1", b"Etikett-Passwort", b"Setwell-0001", 4096, 32)
    assert werk.pmk("Etikett-Passwort", "P-0001") == erwartet
    assert werk.pmk("Etikett-Passwort", "P-0002") != erwartet


def test_der_container_spiegel_lehnt_symlink_ordner_fifo_und_riesendatei_ab(tmp_path):
    echt = _schreiben(tmp_path / "echt.json", KOPIE)
    link = tmp_path / "link.json"
    link.symlink_to(echt)
    ordner = tmp_path / "ordner"
    ordner.mkdir()
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    gross = tmp_path / "gross.json"
    with open(gross, "wb") as handle:
        handle.truncate(64 * 1024 * 1024)
    for pfad in (link, ordner, fifo, gross, tmp_path / "fehlt.json"):
        assert anmeldung.werk_lesen(pfad) is None and werk.lesen(pfad) is None, pfad
    assert anmeldung.werk_lesen(echt) == KOPIE
    assert werk.lesen(_schreiben(tmp_path / "voll.json", GUT)) == GUT
