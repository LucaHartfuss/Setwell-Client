"""Werk-Lesen, Passwort-Eintrag, scrypt-Pruefung und Sitzungen (SG-05, S-13, GW 8): die Datei `werk.json` im Container
und die Bausteine der Hotspot-Seite. `test_pruefe_mit_echtem_scrypt` rechnet echt."""
import base64
import hashlib
import json
import time

import pytest

from smartheat_gateway.anmeldung import Sitzungen, passwort_eintrag, werk_lesen

SALZ = bytes(range(16))
EINTRAG = passwort_eintrag("richtiges-Passwort", SALZ)  # einmal echt gerechnet; die Tests unten benutzen den Eintrag nur zum Gueltigsein
WERK = {
    "format": "smartheat-werk-3", "seriennummer": "SHG-0001", "hostname": "smartheat-0001", "passwort": EINTRAG,
    "uebernahme_hash": "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a",
    "bespielt": "2026-10-27", "hardware": "Raspberry Pi 5",
}


class Uhr:
    def __init__(self) -> None:
        self.jetzt = 1000.0

    def __call__(self) -> float:
        return self.jetzt


@pytest.fixture
def uhr():
    return Uhr()


# --- Sitzungen ---------------------------------------------------------------------------------------------------


def test_sitzung_laeuft_nach_einer_stunde_ab(uhr):
    sitzungen = Sitzungen(uhr)
    token = sitzungen.neu()
    assert sitzungen.gueltig(token) is True
    uhr.jetzt += 3599.9
    assert sitzungen.gueltig(token) is True
    uhr.jetzt += 0.1
    assert sitzungen.gueltig(token) is False


@pytest.mark.parametrize("token", [None, "", "x", "A" * 43])
def test_unbekannte_tokens_sind_ungueltig(uhr, token):
    sitzungen = Sitzungen(uhr)
    sitzungen.neu()
    assert sitzungen.gueltig(token) is False


def test_siebzehnte_sitzung_verdraengt_die_aelteste(uhr):
    sitzungen = Sitzungen(uhr)
    tokens = [sitzungen.neu() for _ in range(16)]
    assert all(sitzungen.gueltig(token) for token in tokens)
    siebzehnte = sitzungen.neu()
    assert not sitzungen.gueltig(tokens[0])
    assert all(sitzungen.gueltig(token) for token in [*tokens[1:], siebzehnte])
    assert len(set(tokens) | {siebzehnte}) == 17  # secrets.token_urlsafe(32): 43 Zeichen, jedes Mal neu
    assert all(len(token) == 43 for token in tokens)


def test_hoechstzahl_ist_ein_parameter(uhr):
    sitzungen = Sitzungen(uhr, hoechstens=2)
    aelteste, zweite, dritte = (sitzungen.neu() for _ in range(3))
    assert not sitzungen.gueltig(aelteste)
    assert sitzungen.gueltig(zweite) and sitzungen.gueltig(dritte)


def test_gebundene_sitzung_gilt_nur_fuer_ihre_adresse(uhr):
    sitzungen = Sitzungen(uhr)
    token = sitzungen.neu("192.168.4.20")
    csrf = sitzungen.csrf(token, "192.168.4.20")
    assert csrf is not None
    assert sitzungen.gueltig(token, "192.168.4.20") is True
    assert sitzungen.csrf_gueltig(token, csrf, "192.168.4.20") is True
    for fremd in ("192.168.4.21", None):
        assert sitzungen.csrf(token, fremd) is None
        assert sitzungen.gueltig(token, fremd) is False
        assert sitzungen.csrf_gueltig(token, csrf, fremd) is False


def test_eine_neue_sitzung_ersetzt_die_der_gleichen_adresse(uhr):
    sitzungen = Sitzungen(uhr)
    alt_a, fremd_b = sitzungen.neu("192.168.4.20"), sitzungen.neu("192.168.4.21")
    neu_a = sitzungen.neu("192.168.4.20")
    assert not sitzungen.gueltig(alt_a, "192.168.4.20")
    assert sitzungen.gueltig(neu_a, "192.168.4.20")
    assert sitzungen.gueltig(fremd_b, "192.168.4.21")  # die Sitzung einer anderen Adresse bleibt


def test_wiederholte_sitzungen_einer_adresse_verdraengen_keine_fremde(uhr):
    sitzungen = Sitzungen(uhr, hoechstens=3)
    fremd = sitzungen.neu("192.168.4.21")
    for _ in range(20):
        sitzungen.neu("192.168.4.20")
    assert sitzungen.gueltig(fremd, "192.168.4.21")


def test_ungebundene_sitzungen_ersetzen_einander_nicht(uhr):
    sitzungen = Sitzungen(uhr)
    erste, zweite = sitzungen.neu(), sitzungen.neu()
    assert sitzungen.gueltig(erste) and sitzungen.gueltig(zweite)


def test_ungebundene_sitzung_gilt_von_jeder_adresse(uhr):
    sitzungen = Sitzungen(uhr)
    token = sitzungen.neu()
    assert sitzungen.gueltig(token) is True
    assert sitzungen.gueltig(token, "192.168.4.20") is True


# --- die echte Pruefung ------------------------------------------------------------------------------------------


def test_passwort_eintrag_mit_echtem_scrypt():
    """Kein Fake: Parameter n=131072, r=8, p=1, Hash 32 Byte, Salz 16 Byte, nachgerechnet mit hashlib; ein anderes
    Passwort ergibt einen anderen Hash; unter 5 s Rechenzeit. Gemessen wird die Rechenzeit des Prozesses, nicht die
    Wanduhr: parallele Testlaeufe auf derselben Maschine verlaengern die Wanduhr, nicht den Aufwand von scrypt."""
    beginn = time.process_time()
    eintrag = passwort_eintrag("abc DEF 123", SALZ)
    assert time.process_time() - beginn < 5
    erwartet = hashlib.scrypt(b"abc DEF 123", salt=SALZ, n=131072, r=8, p=1, maxmem=268435456, dklen=32)
    assert eintrag == {"verfahren": "scrypt", "n": 131072, "r": 8, "p": 1, "salz": base64.b64encode(SALZ).decode(),
                       "hash": base64.b64encode(erwartet).decode()}
    assert passwort_eintrag("abc DEF 124", SALZ)["hash"] != eintrag["hash"]


def test_das_salz_hat_16_byte():
    with pytest.raises(ValueError):
        passwort_eintrag("x", bytes(15))


# --- werk.json im Container --------------------------------------------------------------------------------------


def test_werk_lesen_nimmt_das_gueltige_werk_und_lehnt_ein_zusatzfeld_ab(tmp_path):
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps(WERK))
    assert werk_lesen(pfad) == WERK
    pfad.write_text(json.dumps({**WERK, "pilot": "x"}))
    assert werk_lesen(pfad) is None
    assert werk_lesen(tmp_path / "gibt-es-nicht.json") is None


@pytest.mark.parametrize("aenderung", [
    {"format": "smartheat-werk-2"},
    {"uebernahme_hash": WERK["uebernahme_hash"].upper()},
    {"uebernahme_hash": WERK["uebernahme_hash"][:-1]},
    {"uebernahme_hash": WERK["uebernahme_hash"] + "0"},
    {"uebernahme_hash": "g" * 64},
    {"uebernahme_hash": 5},
    {"uebernahme_hash": None},
], ids=lambda a: str(a)[:40])
def test_werk_lesen_lehnt_einen_falschen_uebernahme_hash_und_das_alte_format_ab(tmp_path, aenderung):
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps({**WERK, **aenderung}))
    assert werk_lesen(pfad) is None


@pytest.mark.parametrize("zahl", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_werk_lesen_lehnt_eine_nicht_endliche_zahl_schon_beim_json_ab(tmp_path, caplog, zahl):
    """Auch ein Zahlenliteral, das als unendlich gelesen wuerde, ist kein JSON dieser Datei: abgelehnt als Ganzes,
    nicht erst als falscher Feldtyp."""
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps(WERK).replace('"Raspberry Pi 5"', zahl))
    with caplog.at_level("WARNING"):
        assert werk_lesen(pfad) is None
    assert "kein JSON-Objekt" in caplog.text and "Feld " not in caplog.text


def test_werk_lesen_verlangt_den_uebernahme_hash(tmp_path):
    pfad = tmp_path / "werk.json"
    pfad.write_text(json.dumps({name: wert for name, wert in WERK.items() if name != "uebernahme_hash"}))
    assert werk_lesen(pfad) is None
