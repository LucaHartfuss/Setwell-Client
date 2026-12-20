"""Das Gate liest die Betriebsart aus den Schichten des fertigen Images (nicht aus dem Quellbaum), das Test-Image ohne
Sperre entsteht nur per Bau-Argument im Dockerfile, und keine Compose-Datei kann die Sperre schalten."""
import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from oci_helper import BETRIEBSART, betriebsart_quelle, make_oci_archive, schicht

import image_sperre
from build_bundle import build
from image_sperre import SperreFehlt, pruefe_sperre
from verify_bundle import BundleRejected, verify

GW = Path(__file__).resolve().parents[2]
COMPOSE = GW / "compose" / "docker-compose.yml"
MOSQUITTO_CONF = GW / "compose" / "mosquitto.conf"
DOCKERFILE = GW / "Dockerfile"
QUELLE = GW / "src" / "smartheat_gateway" / "betriebsart.py"


def _archiv(tmp_path, **kwargs) -> Path:
    pfad = tmp_path / "image.oci.tar"
    make_oci_archive(pfad, **kwargs)
    return pfad


def _bundle(tmp_path, archiv: Path) -> Path:
    aus = tmp_path / "bundle"
    build(COMPOSE, MOSQUITTO_CONF, archiv, "0.2.0", aus, art="funktion")
    return aus


# --- Lesen der Betriebsart aus dem fertigen Image -----------------------------------------------------------------------
def test_image_mit_sperre_wird_angenommen(tmp_path):
    pruefe_sperre(_archiv(tmp_path, gesperrt=True))


def test_gzip_schicht_und_attestierung_werden_gelesen(tmp_path):
    schichten = [schicht({BETRIEBSART: betriebsart_quelle(True)}, gzip_komprimiert=True)]
    pruefe_sperre(_archiv(tmp_path, schichten=schichten, attestierung=True))


@pytest.mark.parametrize("fall", ["ohne_sperre", "ohne_datei", "unlesbar", "zwei_zuweisungen", "andere_schreibweise"])
def test_image_ohne_gueltige_sperre_wird_abgelehnt(tmp_path, fall):
    if fall == "ohne_sperre":
        archiv = _archiv(tmp_path, gesperrt=False)
    elif fall == "ohne_datei":
        archiv = _archiv(tmp_path, gesperrt=None)
    else:
        quelle = {"unlesbar": b"GESPERRT = (", "zwei_zuweisungen": b"GESPERRT = True\nGESPERRT = False\n",
                  "andere_schreibweise": b"GESPERRT = not False\n"}[fall]
        archiv = _archiv(tmp_path, schichten=[schicht({BETRIEBSART: quelle})])
    with pytest.raises(SperreFehlt):
        pruefe_sperre(archiv)


def test_die_letzte_schicht_gilt(tmp_path):
    entsperrt = schicht({BETRIEBSART: betriebsart_quelle(False)})
    gesperrt = schicht({BETRIEBSART: betriebsart_quelle(True)})
    pruefe_sperre(_archiv(tmp_path, schichten=[entsperrt, gesperrt]))
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, schichten=[gesperrt, entsperrt]))


def test_eine_geloeschte_datei_zaehlt_als_fehlend(tmp_path):
    gesperrt = schicht({BETRIEBSART: betriebsart_quelle(True)})
    geloescht = schicht({"app/src/smartheat_gateway/.wh.betriebsart.py": b""})
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, schichten=[gesperrt, geloescht]))


def test_jedes_image_im_archiv_wird_geprueft_auch_neben_einer_attestierung(tmp_path):
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, gesperrt=False, attestierung=True))


def test_die_echte_quelle_besteht_das_gate(tmp_path):
    """Der Quelltext des Standes traegt die Sperre im Format, das das Gate liest."""
    schichten = [schicht({BETRIEBSART: QUELLE.read_bytes()})]
    pruefe_sperre(_archiv(tmp_path, schichten=schichten))


# --- Fremde Schreibzugriffe und mitgelieferte .pyc ----------------------------------------------------------------------
QUELLBAEUME = [GW / "src", GW.parent / "heizungsbruecke" / "src"]
FREMDES_MODUL = "app/src/smartheat_gateway/fremd.py"


def _mit_zusatz(tmp_path, dateien: dict[str, bytes]) -> Path:
    gesperrt = schicht({BETRIEBSART: betriebsart_quelle(True), **dateien})
    return _archiv(tmp_path, schichten=[gesperrt])


@pytest.mark.parametrize("quelle", [
    b"GESPERRT = False\n",
    b"from smartheat_gateway import betriebsart\nbetriebsart.GESPERRT = False\n",
    b"import smartheat_gateway.betriebsart as b\nb.GESPERRT = False\n",
    b"from smartheat_gateway import betriebsart\nsetattr(betriebsart, 'GESPERRT', False)\n",
    b"def f():\n    global GESPERRT\n    GESPERRT = False\n",
    b"GESPERRT = (\n",
])
def test_fremdes_modul_das_die_sperre_beschreibt_oder_nicht_lesbar_ist_wird_abgelehnt(tmp_path, quelle):
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_mit_zusatz(tmp_path, {FREMDES_MODUL: quelle}))


@pytest.mark.parametrize("name", [
    "app/src/smartheat_gateway/__pycache__/betriebsart.cpython-312.pyc",
    "app/src/smartheat_gateway/betriebsart.pyc",
    "app/src/smartheat_core/__pycache__/x.cpython-312.pyc",
])
def test_mitgelieferte_pyc_unter_app_werden_abgelehnt(tmp_path, name):
    with pytest.raises(SperreFehlt, match="pyc"):
        pruefe_sperre(_mit_zusatz(tmp_path, {name: b"\x00"}))


def test_pyc_ausserhalb_von_app_stoert_nicht(tmp_path):
    pruefe_sperre(_mit_zusatz(tmp_path, {"usr/local/lib/python3.12/__pycache__/x.cpython-312.pyc": b"\x00"}))


def test_eine_geloeschte_pyc_stoert_nicht(tmp_path):
    pyc = "app/src/smartheat_gateway/__pycache__/x.cpython-312.pyc"
    unten = schicht({BETRIEBSART: betriebsart_quelle(True), pyc: b"\x00"})
    oben = schicht({"app/src/smartheat_gateway/__pycache__/.wh.x.cpython-312.pyc": b""})
    pruefe_sperre(_archiv(tmp_path, schichten=[unten, oben]))


def test_ein_fremdes_modul_in_einer_geloeschten_schicht_stoert_nicht(tmp_path):
    unten = schicht({BETRIEBSART: betriebsart_quelle(True), FREMDES_MODUL: b"GESPERRT = False\n"})
    oben = schicht({"app/src/smartheat_gateway/.wh.fremd.py": b""})
    pruefe_sperre(_archiv(tmp_path, schichten=[unten, oben]))


def test_ein_fremdes_modul_das_nur_liest_stoert_nicht(tmp_path):
    lesen = b"from smartheat_gateway.betriebsart import GESPERRT as gesperrt\nprint(gesperrt)\n"
    pruefe_sperre(_mit_zusatz(tmp_path, {FREMDES_MODUL: lesen}))


# --- Nicht regulaere Eintraege spaeterer Schichten -------------------------------------------------------------------------
def _schicht_mit(eintraege: list[tuple[str, str, bytes | str]]) -> bytes:
    """Schicht aus (Art, Name, Inhalt bzw. Ziel): Art `datei`, `ordner`, `symlink`, `hardlink`."""
    puffer = io.BytesIO()
    with tarfile.open(fileobj=puffer, mode="w") as tar:
        for art, name, inhalt in eintraege:
            info = tarfile.TarInfo(name)
            if art == "datei":
                info.size = len(inhalt)
                tar.addfile(info, io.BytesIO(inhalt))
                continue
            info.type = {"ordner": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}[art]
            if art != "ordner":
                info.linkname = str(inhalt)
            tar.addfile(info)
    return puffer.getvalue()


def _unten() -> bytes:
    return _schicht_mit([("datei", BETRIEBSART, betriebsart_quelle(True))])


@pytest.mark.parametrize("art", ["symlink", "hardlink"])
def test_ein_link_in_einer_spaeteren_schicht_an_der_betriebsart_wird_abgelehnt(tmp_path, art):
    oben = _schicht_mit([(art, BETRIEBSART, "app/src/smartheat_gateway/andere.py")])
    with pytest.raises(SperreFehlt, match="Link"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_link_auf_einen_ordner_unter_app_wird_abgelehnt(tmp_path):
    oben = _schicht_mit([("symlink", "app/src/smartheat_gateway", "/fremd")])
    with pytest.raises(SperreFehlt, match="Link"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_ordner_an_der_stelle_der_betriebsart_ersetzt_die_datei(tmp_path):
    oben = _schicht_mit([("ordner", BETRIEBSART, b"")])
    with pytest.raises(SperreFehlt, match="nicht nachweisbar"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_eine_datei_an_der_stelle_eines_ordners_entfernt_dessen_inhalt(tmp_path):
    unten = _schicht_mit([("datei", BETRIEBSART, betriebsart_quelle(True)),
                          ("datei", "app/src/paket/x.py", b"GESPERRT = False\n")])
    oben = _schicht_mit([("datei", "app/src/paket", b"kein python")])
    pruefe_sperre(_archiv(tmp_path, schichten=[unten, oben]))


def test_ein_ordnereintrag_einer_spaeteren_schicht_laesst_den_inhalt_bestehen(tmp_path):
    oben = _schicht_mit([("ordner", "app/src/smartheat_gateway/", b"")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_link_ausserhalb_von_app_stoert_nicht(tmp_path):
    oben = _schicht_mit([("symlink", "usr/bin/python", "python3.12")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


# --- Namen: nur kanonische Pfade, Wurzel-Eintraege, Opaque-Whiteout an der Wurzel ---------------------------------------
NICHT_KANONISCH = ["app/src/./smartheat_gateway/betriebsart.py", "app//src/smartheat_gateway/betriebsart.py",
                   "app/x/../src/smartheat_gateway/betriebsart.py", "x/../app/src/smartheat_gateway/betriebsart.py",
                   "././app/src/smartheat_gateway/betriebsart.py", "app/src/smartheat_gateway/../smartheat_gateway/betriebsart.py"]


@pytest.mark.parametrize("name", NICHT_KANONISCH)
def test_ein_nicht_kanonischer_name_wird_abgelehnt(tmp_path, name):
    oben = _schicht_mit([("datei", name, betriebsart_quelle(False))])
    with pytest.raises(SperreFehlt, match="kanonisch"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("name", ["app/src/./smartheat_gateway/.wh.betriebsart.py", "app//src/smartheat_gateway/.wh..wh..opq",
                                  "x/../app/.wh.src"])
def test_ein_nicht_kanonischer_whiteout_name_wird_abgelehnt(tmp_path, name):
    oben = _schicht_mit([("datei", name, b"")])
    with pytest.raises(SperreFehlt, match="kanonisch"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_nicht_kanonischer_name_ausserhalb_von_app_wird_ebenfalls_abgelehnt(tmp_path):
    oben = _schicht_mit([("datei", "usr/./lib/x", b"")])
    with pytest.raises(SperreFehlt, match="kanonisch"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_der_wurzelordner_einer_schicht_stoert_nicht(tmp_path):
    oben = _schicht_mit([("ordner", "./", b""), ("datei", "usr/x", b"")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("art", ["symlink", "hardlink", "datei"])
@pytest.mark.parametrize("name", ["./", ".", "/"])
def test_die_wurzel_als_link_oder_datei_wird_abgelehnt(tmp_path, art, name):
    oben = _schicht_mit([(art, name, "app" if art != "datei" else b"")])
    with pytest.raises(SperreFehlt, match="Wurzel"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("art", ["symlink", "hardlink"])
def test_app_selbst_als_link_wird_abgelehnt(tmp_path, art):
    oben = _schicht_mit([(art, "app", "/fremd")])
    with pytest.raises(SperreFehlt, match="Link"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("eigene", [[], [("datei", BETRIEBSART, betriebsart_quelle(True))]])
def test_opaque_an_der_wurzel_wird_abgelehnt(tmp_path, eigene):
    oben = _schicht_mit([("datei", ".wh..wh..opq", b""), *eigene])
    with pytest.raises(SperreFehlt, match="Opaque-Markierung an der Wurzel"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_der_echte_quellbaum_besteht_das_gate(tmp_path):
    """Kein Modul des Quellbaums schreibt die Sperre: das Gate lehnt das echte Image nicht fälschlich ab."""
    dateien = {f"app/src/{p.relative_to(wurzel).as_posix()}": p.read_bytes()
               for wurzel in QUELLBAEUME for p in wurzel.rglob("*.py") if "__pycache__" not in p.parts}
    dateien[BETRIEBSART] = QUELLE.read_bytes()
    pruefe_sperre(_archiv(tmp_path, schichten=[schicht(dateien)]))


# --- Erweiterungsmodule unter app/ ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", [
    "app/src/smartheat_gateway/x.so", "app/src/smartheat_gateway/x.abi3.so",
    "app/src/smartheat_gateway/x.cpython-312-x86_64-linux-gnu.so", "app/src/smartheat_gateway/x.pyd",
    "app/src/smartheat_gateway/x.SO",
])
def test_ein_erweiterungsmodul_unter_app_wird_abgelehnt(tmp_path, name):
    with pytest.raises(SperreFehlt, match="Erweiterungsmodul"):
        pruefe_sperre(_mit_zusatz(tmp_path, {name: b"\x7fELF"}))


def test_ein_erweiterungsmodul_ausserhalb_von_app_oder_geloescht_stoert_nicht(tmp_path):
    pruefe_sperre(_mit_zusatz(tmp_path, {"usr/lib/x.so": b"\x7fELF"}))
    unten = schicht({BETRIEBSART: betriebsart_quelle(True), "app/x.so": b"\x7fELF"})
    oben = schicht({"app/.wh.x.so": b""})
    pruefe_sperre(_archiv(tmp_path, schichten=[unten, oben]))


def _kopierte_paketordner() -> list[Path]:
    """Die Quellordner, die das Dockerfile nach /app/src kopiert (nicht ganz src/: dort liegen auch Entwickler-Artefakte
    wie `*.egg-info` von `pip install -e`, die nie ins Image kommen)."""
    dockerfile = (GW / "Dockerfile").read_text()
    return [GW.parent / quelle for quelle in re.findall(r"^COPY (\S+) \./src/\S+$", dockerfile, re.MULTILINE)]


def test_das_echte_image_hat_unter_app_nur_py_json_und_pem():
    """Die Negativliste der Erweiterungen bricht den echten Aufbau nicht: die kopierten Paketordner haben keine solche
    Datei."""
    ordner = _kopierte_paketordner()
    assert {p.name for p in ordner} == {"smartheat_core", "smartheat_runtime", "smartheat_device", "smartheat_gateway"}
    assert all(p.is_dir() for p in ordner)
    endungen = {p.suffix for wurzel in ordner for p in wurzel.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    assert endungen <= {".py", ".json", ".pem"}


# --- Das Archiv selbst: Pruefsumme, doppelte Eintraege, Herkunftsnachweise ---------------------------------------------------
def _umschreiben(quelle: Path, ersetze) -> Path:
    """Schreibt das Archiv neu; `ersetze(name, daten)` gibt die Eintraege (Name, Inhalt) zurueck, die an die Stelle treten."""
    ziel = quelle.with_name("neu.oci.tar")
    with tarfile.open(quelle) as alt, tarfile.open(ziel, "w") as neu:
        for mitglied in alt:
            daten = alt.extractfile(mitglied).read()
            for name, inhalt in ersetze(mitglied.name, daten):
                info = tarfile.TarInfo(name)
                info.size = len(inhalt)
                neu.addfile(info, io.BytesIO(inhalt))
    return ziel


def test_ein_blob_dessen_inhalt_nicht_zum_digest_passt_wird_abgelehnt(tmp_path):
    echt = schicht({BETRIEBSART: betriebsart_quelle(True)})
    archiv = _archiv(tmp_path, gesperrt=False)

    def ersetze(name, daten):
        return [(name, echt if name.startswith("blobs/") and b"GESPERRT" in daten else daten)]
    with pytest.raises(SperreFehlt, match="SHA-256"):
        pruefe_sperre(_umschreiben(archiv, ersetze))


@pytest.mark.parametrize("zweiter_name", ["blobs/sha256/{h}", "./blobs/sha256/{h}"])
def test_ein_doppelter_blob_eintrag_wird_abgelehnt_auch_mit_gleichem_inhalt(tmp_path, zweiter_name):
    archiv = _archiv(tmp_path, gesperrt=True)

    def ersetze(name, daten):
        if name.startswith("blobs/") and b"GESPERRT" in daten:
            return [(name, daten), (zweiter_name.format(h=name.rpartition("/")[2]), daten)]
        return [(name, daten)]
    with pytest.raises(SperreFehlt, match="doppelt"):
        pruefe_sperre(_umschreiben(archiv, ersetze))


def _mit_zweitem_manifest(tmp_path, annotations: dict, platform: dict | None) -> Path:
    """Archiv mit einem gesperrten Image und einem zweiten Manifest, dessen Schicht NICHT gesperrt ist."""
    pfad = tmp_path / "zwei.oci.tar"
    with tarfile.open(pfad, "w") as tar:
        def blob(daten: bytes) -> str:
            digest = hashlib.sha256(daten).hexdigest()
            info = tarfile.TarInfo(f"blobs/sha256/{digest}")
            info.size = len(daten)
            tar.addfile(info, io.BytesIO(daten))
            return f"sha256:{digest}"

        def manifest(daten: bytes) -> str:
            return blob(json.dumps({"layers": [{"digest": blob(daten)}]}).encode())
        gut = manifest(schicht({BETRIEBSART: betriebsart_quelle(True)}))
        schlecht = manifest(schicht({BETRIEBSART: betriebsart_quelle(False)}))
        zweites = {"digest": schlecht, "annotations": annotations, **({"platform": platform} if platform else {})}
        index = blob(json.dumps({"manifests": [{"digest": gut}, zweites]}).encode())
        wurzel = json.dumps({"manifests": [{"digest": index}]}).encode()
        info = tarfile.TarInfo("index.json")
        info.size = len(wurzel)
        tar.addfile(info, io.BytesIO(wurzel))
    return pfad


NACHWEIS = {"vnd.docker.reference.type": "attestation-manifest"}
UNBEKANNT = {"architecture": "unknown", "os": "unknown"}


def test_ein_echter_herkunftsnachweis_wird_uebersprungen(tmp_path):
    pruefe_sperre(_mit_zweitem_manifest(tmp_path, NACHWEIS, UNBEKANNT))


@pytest.mark.parametrize("annotations,platform", [
    (NACHWEIS, None), (NACHWEIS, {"architecture": "arm64", "os": "linux"}), ({}, UNBEKANNT),
    (NACHWEIS, {"architecture": "unknown", "os": "linux"}),
])
def test_ein_manifest_mit_nur_einem_der_beiden_nachweismerkmale_wird_wie_ein_image_geprueft(tmp_path, annotations, platform):
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_mit_zweitem_manifest(tmp_path, annotations, platform))


# --- Betriebsart: dieselben Schreibregeln wie fuer fremde Module -------------------------------------------------------------
@pytest.mark.parametrize("quelle", [
    b'GESPERRT = True\nglobals()["GESPERRT"] = False\n',
    b"GESPERRT = True\nglobals().update(GESPERRT=False)\n",
    b'GESPERRT = True\nNAME = "GESPERRT"\n',
    b"from os import *\nGESPERRT = True\n",
    b"GESPERRT = True\ndef f():\n    global GESPERRT\n",
    b"GESPERRT = True\nimport os as GESPERRT\n",
    b"GESPERRT = True\nGESPERRT: bool = False\n",
    b"GESPERRT = True\nGESPERRT += 1\n",
    b"GESPERRT = True\nclass GESPERRT:\n    pass\n",
    b"GESPERRT = True\ntry:\n    pass\nexcept Exception as GESPERRT:\n    pass\n",
    b"GESPERRT = True\nmatch 1:\n    case GESPERRT:\n        pass\n",
    b"GESPERRT = True\nmatch {}:\n    case {**GESPERRT}:\n        pass\n",
])
def test_die_betriebsart_mit_weiterem_schreibweg_auf_den_namen_wird_abgelehnt(tmp_path, quelle):
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, schichten=[schicht({BETRIEBSART: quelle})]))


def test_die_betriebsart_mit_doku_text_und_lesendem_zugriff_wird_angenommen(tmp_path):
    quelle = b'"""GESPERRT ist fest."""\nGESPERRT = True\n\n\ndef f():\n    return GESPERRT\n'
    pruefe_sperre(_archiv(tmp_path, schichten=[schicht({BETRIEBSART: quelle})]))


# --- Weitere Schreibwege in fremden Modulen --------------------------------------------------------------------------------
@pytest.mark.parametrize("quelle", [
    b"import os as GESPERRT\n",
    b"def f():\n    global GESPERRT\n",
    b"x = dict(GESPERRT=False)\n",
    b"from os import *\n",
    b"def GESPERRT():\n    pass\n",
    b"class GESPERRT:\n    pass\n",
    b"try:\n    pass\nexcept Exception as GESPERRT:\n    pass\n",
    b"match 1:\n    case GESPERRT:\n        pass\n",
    b"x = 1\x00\n",
])
def test_weitere_schreibwege_und_nul_byte_in_fremdem_modul_werden_abgelehnt(tmp_path, quelle):
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_mit_zusatz(tmp_path, {FREMDES_MODUL: quelle}))


def test_ein_fuehrendes_dot_dot_vor_app_wird_abgelehnt(tmp_path):
    oben = _schicht_mit([("datei", "../app/src/smartheat_gateway/betriebsart.py", betriebsart_quelle(True))])
    with pytest.raises(SperreFehlt, match="kanonisch"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


# --- PAX-Kopfzeilen und GNU-Langnamen ----------------------------------------------------------------------------------------
def _rohschicht(eintraege: list[tuple[bytes, bytes, bytes]]) -> bytes:
    """Schicht aus Rohbloecken (Typ, Name, Inhalt) ohne tarfile-Schreiber: Kopf per TarInfo, Inhalt aufgefuellt."""
    ausgabe = b""
    for typ, name, inhalt in eintraege:
        info = tarfile.TarInfo(name.decode())
        info.size = len(inhalt)
        info.type = typ
        ausgabe += info.tobuf(tarfile.GNU_FORMAT) + inhalt + b"\0" * (-len(inhalt) % 512)
    return ausgabe + b"\0" * 1024


def _pax(schluessel: bytes, wert: bytes) -> bytes:
    satz = b" " + schluessel + b"=" + wert + b"\n"
    laenge = len(satz) + 1
    while len(str(laenge)) + len(satz) != laenge:
        laenge = len(str(laenge)) + len(satz)
    return str(laenge).encode() + satz


def test_ein_globaler_pax_kopf_wird_abgelehnt(tmp_path):
    puffer = io.BytesIO()
    with tarfile.open(fileobj=puffer, mode="w", format=tarfile.PAX_FORMAT, pax_headers={"path": "app/x.py"}) as tar:
        info = tarfile.TarInfo(BETRIEBSART)
        quelle = betriebsart_quelle(True)
        info.size = len(quelle)
        tar.addfile(info, io.BytesIO(quelle))
    with pytest.raises(SperreFehlt, match="globale"):
        pruefe_sperre(_archiv(tmp_path, schichten=[puffer.getvalue()]))


def test_gnu_langname_zusammen_mit_pax_path_wird_abgelehnt(tmp_path):
    quelle = betriebsart_quelle(True)
    roh = _rohschicht([(tarfile.GNUTYPE_LONGNAME, b"././@LongLink", b"app/x.py\0"),
                       (tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"path", b"app/src/smartheat_gateway/betriebsart.py")),
                       (tarfile.REGTYPE, b"kurz", quelle)])
    with pytest.raises(SperreFehlt, match="Langname"):
        pruefe_sperre(_archiv(tmp_path, schichten=[roh]))


def test_ein_gnu_langname_allein_und_ein_pax_path_allein_stoeren_nicht(tmp_path):
    lang = "usr/lib/" + "x" * 150 + "/y"
    gnu = _rohschicht([(tarfile.GNUTYPE_LONGNAME, b"././@LongLink", lang.encode() + b"\0"),
                       (tarfile.REGTYPE, b"kurz", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), gnu]))
    pax = _schicht_mit([("datei", lang, b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), pax]))


# --- Symlinks im ganzen Image ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("link,ziel", [
    ("x", "app/src/smartheat_gateway"), ("x", "/app/src/smartheat_gateway"), ("x", "app"),
    ("a/x", "../app/src/smartheat_gateway"), ("x", "../../../app"), ("x", "../.."),
])
def test_ein_eintrag_unter_einem_symlink_der_in_app_zielt_oder_unbestimmbar_ist_wird_abgelehnt(tmp_path, link, ziel):
    mitte = _schicht_mit([("symlink", link, ziel)])
    oben = _schicht_mit([("datei", f"{link}/betriebsart.py", betriebsart_quelle(False))])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_symlink_und_sein_eintrag_in_derselben_schicht_wird_abgelehnt(tmp_path):
    oben = _schicht_mit([("symlink", "x", "/app/src"), ("datei", "x/smartheat_gateway/betriebsart.py", b"x")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_eine_kette_von_symlinks_wird_aufgeloest(tmp_path):
    mitte = _schicht_mit([("symlink", "a", "b"), ("symlink", "b", "/app")])
    oben = _schicht_mit([("datei", "a/src/smartheat_gateway/betriebsart.py", b"x")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_eine_schleife_von_symlinks_wird_abgelehnt(tmp_path):
    mitte = _schicht_mit([("symlink", "a", "b"), ("symlink", "b", "a")])
    oben = _schicht_mit([("datei", "a/x", b"x")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_ordner_ueber_einem_symlink_nach_app_wird_abgelehnt(tmp_path):
    mitte = _schicht_mit([("symlink", "x", "/app")])
    oben = _schicht_mit([("ordner", "x", b"")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_symlinks_mit_harmlosem_ziel_stoeren_nicht(tmp_path):
    """Wie /bin -> usr/bin im Basis-Image: Eintraege unter dem echten Pfad `usr/bin/...` landen ausserhalb von app/."""
    basis = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin"), ("symlink", "usr/bin/python", "python3.12")])
    oben = _schicht_mit([("datei", "usr/bin/sh", b"x"), ("datei", "usr/bin/python3.12", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), basis, oben]))


def test_ein_eintrag_ueber_einen_symlink_im_elternpfad_wird_abgelehnt_auch_bei_harmlosem_ziel(tmp_path):
    """Die Laufzeit folgt `bin -> usr/bin`; Schichten tragen nur kanonische Pfade, `bin/sh` kommt in echten Images nicht vor."""
    basis = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin")])
    oben = _schicht_mit([("datei", "bin/sh", b"x")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), basis, oben]))


@pytest.mark.parametrize("zusammen", [False, True], ids=["zwei-schichten", "eine-schicht"])
def test_ein_link_ueber_einen_verlinkten_ordner_nach_app_wird_abgelehnt(tmp_path, zusammen):
    """`bin -> usr/bin`; `bin/l -> /app` ist in Wahrheit `usr/bin/l`; ein Eintrag unter `usr/bin/l/` landet in app/."""
    basis = [("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin")]
    mitte = [("symlink", "bin/l", "/app")]
    oben = [("datei", f"usr/bin/l/{BETRIEBSART[len('app/'):]}", FALSCH)]
    schichten = [_unten(), _schicht_mit([*basis, *mitte, *oben])] if zusammen else \
        [_unten(), _schicht_mit(basis), _schicht_mit(mitte), _schicht_mit(oben)]
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=schichten))


@pytest.mark.parametrize("name", ["bin/.wh.x", "bin/sub/.wh..wh..opq"])
def test_ein_whiteout_oder_opaque_ueber_einen_verlinkten_ordner_wird_abgelehnt(tmp_path, name):
    basis = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin")])
    oben = _schicht_mit([("datei", name, b"")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), basis, oben]))


@pytest.mark.parametrize("name", ["usr/bin/.wh.x", "usr/bin/sub/.wh..wh..opq"])
def test_ein_whiteout_oder_opaque_unter_dem_echten_pfad_stoert_nicht(tmp_path, name):
    basis = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin")])
    oben = _schicht_mit([("datei", name, b"")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), basis, oben]))


def test_ein_geloeschter_oder_ersetzter_symlink_zaehlt_nicht_mehr(tmp_path):
    mitte = _schicht_mit([("symlink", "x", "/app"), ("symlink", "y", "/app")])
    weg = _schicht_mit([("datei", ".wh.x", b""), ("symlink", "y", "/usr")])
    oben = _schicht_mit([("datei", "x/a", b"x"), ("ordner", "y", b""), ("datei", "y/b", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, weg, oben]))


def test_ein_symlink_gilt_ueber_mehrere_schichten(tmp_path):
    mitte = _schicht_mit([("symlink", "x", "/app")])
    leer = _schicht_mit([("datei", "irgendwas", b"x")])
    oben = _schicht_mit([("datei", "x/a", b"x")])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, leer, oben]))


def test_ein_ersetzter_symlink_oder_ordner_fuehrt_keinen_alten_link_weiter(tmp_path):
    """Ein Ordner an der Stelle eines Symlinks und eine Datei an der Stelle eines Ordners mit Link loeschen diese Links."""
    eins = _schicht_mit([("symlink", "y", "x"), ("symlink", "z/l", "/app")])
    zwei = _schicht_mit([("ordner", "y", b""), ("datei", "z", b"datei")])
    drei = _schicht_mit([("symlink", "x", "/app"), ("ordner", "z", b"")])
    vier = _schicht_mit([("datei", "y/f", b"x"), ("datei", "z/l/q", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), eins, zwei, drei, vier]))


_ZIEL_BETRIEBSART = BETRIEBSART[len("app/"):]


def test_ein_hardlink_auf_einen_symlink_nach_app_wird_abgelehnt(tmp_path):
    """Die Laufzeit legt den Hardlink ohne Aufloesen des Ziels an: `h` wird selbst ein Symlink nach /app."""
    mitte = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "usr/bin/l", "/app")])
    oben = _schicht_mit([("hardlink", "h", "usr/bin/l"), ("datei", f"h/{_ZIEL_BETRIEBSART}", FALSCH)])
    with pytest.raises(SperreFehlt, match="Hardlink auf einen Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_hardlink_auf_einen_symlink_wird_abgelehnt_gleich_wohin_er_zeigt(tmp_path):
    mitte = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "usr/bin/l", "python3.12")])
    oben = _schicht_mit([("hardlink", "h", "usr/bin/l")])
    with pytest.raises(SperreFehlt, match="Hardlink auf einen Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_hardlink_mit_ziel_ueber_einen_verlinkten_elternordner_wird_abgelehnt(tmp_path):
    """`bin -> usr/bin`: das Ziel `bin/l` ist in Wahrheit der Symlink `usr/bin/l`."""
    mitte = _schicht_mit([("ordner", "usr/bin", b""), ("symlink", "bin", "usr/bin"), ("symlink", "usr/bin/l", "/app")])
    oben = _schicht_mit([("hardlink", "h", "bin/l"), ("datei", f"h/{_ZIEL_BETRIEBSART}", FALSCH)])
    with pytest.raises(SperreFehlt, match="Symlink im Elternpfad"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


@pytest.mark.parametrize("ziel", ["usr/../app/x", "usr//bin/l", "usr/bin/../l"])
def test_ein_hardlink_mit_nicht_kanonischem_ziel_wird_abgelehnt(tmp_path, ziel):
    mitte = _schicht_mit([("ordner", "usr/bin", b""), ("datei", "usr/bin/l", b"x")])
    oben = _schicht_mit([("hardlink", "h", ziel)])
    with pytest.raises(SperreFehlt, match="nicht kanonisch"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_hardlink_auf_eine_normale_datei_ausserhalb_von_app_stoert_nicht(tmp_path):
    mitte = _schicht_mit([("ordner", "usr/bin", b""), ("datei", "usr/bin/l", b"x")])
    oben = _schicht_mit([("hardlink", "usr/bin/h", "usr/bin/l"), ("hardlink", "h2", "usr/bin/l")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


@pytest.mark.parametrize("digest", ["sha512:" + "a" * 128, "sha256:../../index", "sha256:" + "A" * 64, "sha256:abc", "kein-digest"])
def test_nur_kleingeschriebene_sha256_digests_werden_gelesen(tmp_path, digest):
    with tarfile.open(_archiv(tmp_path, gesperrt=True)) as tar, pytest.raises(SperreFehlt, match="kein sha256-Digest"):
        image_sperre._blob(tar, digest)


# --- Kopfketten, Rest der Schicht, veraltete Links, Manifest-Art, Paket statt Datei ---------------------------------------
GNU_LANG = b"././@LongLink"
FALSCH = betriebsart_quelle(False)


@pytest.mark.parametrize("vorspann", [
    [(tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"GNU.sparse.name", b"usr/harmlos"))],
    [(tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"GNU.sparse.major", b"1"))],
    [(tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"comment", b"x"))],
    [(tarfile.GNUTYPE_LONGNAME, GNU_LANG, b"usr/harmlos\0"), (tarfile.GNUTYPE_LONGNAME, GNU_LANG, BETRIEBSART.encode() + b"\0")],
    [(tarfile.GNUTYPE_LONGLINK, GNU_LANG, b"usr/a\0"), (tarfile.GNUTYPE_LONGLINK, GNU_LANG, b"usr/b\0")],
    [(tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"path", b"usr/harmlos")),
     (tarfile.XHDTYPE, b"PaxHeader/x", _pax(b"path", BETRIEBSART.encode()))],
], ids=["sparse-name", "sparse-major", "unbekannter-schluessel", "zwei-langnamen", "zwei-langlinks", "zwei-pax"])
def test_eine_kopfkette_die_python_und_go_verschieden_liest_wird_abgelehnt(tmp_path, vorspann):
    oben = _rohschicht([*vorspann, (tarfile.REGTYPE, b"kurz", FALSCH)])
    with pytest.raises(SperreFehlt, match="Kopf|PAX|Langname"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_sparse_eintrag_wird_abgelehnt(tmp_path):
    oben = _rohschicht([(tarfile.GNUTYPE_SPARSE, BETRIEBSART.encode(), b"")])
    with pytest.raises(SperreFehlt, match="Sparse"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_pax_schluessel_der_positivliste_stoeren_nicht(tmp_path):
    pax = b"".join(_pax(k, v) for k, v in [(b"path", b"usr/lib/" + b"x" * 150), (b"mtime", b"1700000000.5"), (b"uid", b"0"),
                                         (b"uname", b"root"), (b"SCHILY.xattr.security.capability", b"x")])
    oben = _rohschicht([(tarfile.XHDTYPE, b"PaxHeader/x", pax), (tarfile.REGTYPE, b"kurz", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_ein_header_den_python_verwirft_aber_go_annimmt_wird_abgelehnt(tmp_path):
    """Python bricht an einem Kopf mit ungueltiger Pruefsumme still ab; der Rest der Schicht waere unbesehen."""
    block = bytearray(_rohschicht([(tarfile.REGTYPE, BETRIEBSART.encode(), FALSCH)]))
    block[148:156] = b"\0" + block[149:156]
    oben = _rohschicht([(tarfile.REGTYPE, b"usr/x", b"x")])[:-1024] + bytes(block)
    with pytest.raises(SperreFehlt, match="Rest"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("zusammen", [False, True], ids=["zwei-schichten", "eine-schicht"])
def test_ein_veralteter_link_verdeckt_keinen_echten_link_nach_app(tmp_path, zusammen):
    """`y -> usr` wird durch den Ordner `y` ersetzt; `y/z -> /app` ist dann echt, der alte Link darf nicht weiter aufloesen."""
    unten = [("symlink", "y", "usr")]
    oben = [("ordner", "y", b""), ("symlink", "y/z", "/app"), ("datei", f"y/z/{BETRIEBSART[len('app/'):]}", FALSCH)]
    schichten = [_unten(), _schicht_mit([*unten, *oben])] if zusammen else [_unten(), _schicht_mit(unten), _schicht_mit(oben)]
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=schichten))


def test_eine_datei_ersetzt_sofort_die_links_darunter(tmp_path):
    """Datei `a` entfernt `a/l`; ein neuer Ordner `a` mit Datei darunter ist dann ohne Link."""
    mitte = _schicht_mit([("symlink", "a/l", "/app"), ("datei", "a", b"x"), ("ordner", "a", b"")])
    oben = _schicht_mit([("datei", "a/l/q", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def _archiv_mit_dokument(tmp_path, dokument: dict, medientyp: str | None) -> Path:
    """Archiv, dessen einziges Manifest-Dokument `dokument` ist (Verweis aus index.json mit `medientyp`); `<M1>` steht fuer
    ein gesperrtes Manifest, `<L>` fuer eine NICHT gesperrte Schicht."""
    pfad = tmp_path / "dokument.oci.tar"
    with tarfile.open(pfad, "w") as tar:
        def blob(daten: bytes) -> str:
            digest = hashlib.sha256(daten).hexdigest()
            info = tarfile.TarInfo(f"blobs/sha256/{digest}")
            info.size = len(daten)
            tar.addfile(info, io.BytesIO(daten))
            return f"sha256:{digest}"
        gut = blob(json.dumps({"layers": [{"digest": blob(schicht({BETRIEBSART: betriebsart_quelle(True)}))}]}).encode())
        schlecht = blob(schicht({BETRIEBSART: FALSCH}))
        digest = blob(json.dumps(dokument).replace("<M1>", gut).replace("<L>", schlecht).encode())
        wurzel = json.dumps({"manifests": [{"digest": digest, **({"mediaType": medientyp} if medientyp else {})}]}).encode()
        info = tarfile.TarInfo("index.json")
        info.size = len(wurzel)
        tar.addfile(info, io.BytesIO(wurzel))
    return pfad


OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


@pytest.mark.parametrize("dokument,medientyp", [
    ({"layers": [{"digest": "<L>"}], "manifests": [{"digest": "<M1>"}]}, None),
    ({"layers": [{"digest": "<L>"}], "manifests": [{"digest": "<M1>"}]}, OCI_MANIFEST),
    ({"manifests": [{"digest": "<M1>"}]}, OCI_MANIFEST),
    ({"layers": [{"digest": "<L>"}]}, OCI_INDEX),
    ({"layers": [{"digest": "<L>"}], "mediaType": "application/x-unbekannt"}, None),
    ({"manifests": [{"digest": "<M1>"}]}, "application/x-unbekannt"),
    ({"layers": [{"digest": "<L>"}], "mediaType": OCI_INDEX}, OCI_MANIFEST),
], ids=["beide-schluessel", "beide-mit-manifest-typ", "index-mit-manifest-typ", "manifest-mit-index-typ", "unbekannter-dokumenttyp",
        "unbekannter-verweistyp", "dokumenttyp-weicht-ab"])
def test_ein_dokument_dessen_art_und_medientyp_nicht_zusammenpassen_wird_abgelehnt(tmp_path, dokument, medientyp):
    with pytest.raises(SperreFehlt, match="Medientyp|Schluessel"):
        pruefe_sperre(_archiv_mit_dokument(tmp_path, dokument, medientyp))


@pytest.mark.parametrize("dokument,medientyp", [
    ({"manifests": [{"digest": "<M1>", "mediaType": OCI_MANIFEST}], "mediaType": OCI_INDEX}, OCI_INDEX),
    ({"manifests": [{"digest": "<M1>"}]}, "application/vnd.docker.distribution.manifest.list.v2+json"),
], ids=["oci", "docker"])
def test_ein_index_mit_passendem_medientyp_wird_angenommen(tmp_path, dokument, medientyp):
    pruefe_sperre(_archiv_mit_dokument(tmp_path, dokument, medientyp))


@pytest.mark.parametrize("name,inhalt", [
    ("app/src/smartheat_gateway/betriebsart/__init__.py", b"def __getattr__(n):\n    return False\n"),
    ("app/src/smartheat_gateway/betriebsart/unter.txt", b"x"),
])
def test_ein_paket_betriebsart_das_die_datei_verdecken_wuerde_wird_abgelehnt(tmp_path, name, inhalt):
    with pytest.raises(SperreFehlt, match="Paket"):
        pruefe_sperre(_mit_zusatz(tmp_path, {name: inhalt}))


def test_ein_ordner_betriebsart_neben_der_datei_wird_abgelehnt(tmp_path):
    oben = _schicht_mit([("ordner", "app/src/smartheat_gateway/betriebsart", b"")])
    with pytest.raises(SperreFehlt, match="Paket"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


# --- Unerwartete Ausnahmen werden zur Ablehnung ------------------------------------------------------------------------------
@pytest.mark.parametrize("fehler", [RuntimeError("boom"), RecursionError(), MemoryError(), ZeroDivisionError()])
def test_eine_unerwartete_ausnahme_wird_zur_ablehnung(tmp_path, monkeypatch, fehler):
    def kaputt(*_args, **_kwargs):
        raise fehler
    monkeypatch.setattr(image_sperre, "_baum_im_image", kaputt)
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, gesperrt=True))


# --- verify ---------------------------------------------------------------------------------------------------------------
def test_verify_nimmt_ein_bundle_mit_gesperrtem_image_an(tmp_path):
    verify(_bundle(tmp_path, _archiv(tmp_path, gesperrt=True)), "0.2.0")


def test_verify_lehnt_ein_bundle_mit_image_ohne_sperre_ab_auch_wenn_manifest_und_neubau_stimmen(tmp_path):
    with pytest.raises(BundleRejected, match="Sperre"):
        verify(_bundle(tmp_path, _archiv(tmp_path, gesperrt=False)), "0.2.0")


# --- Bau-Argument im Dockerfile -------------------------------------------------------------------------------------------
def _bau_schritt() -> str:
    """Der RUN-Schritt, der das Bau-Argument auswertet, als eine Shell-Zeile."""
    text = DOCKERFILE.read_text().replace("\\\n", " ")
    treffer = [zeile[len("RUN "):] for zeile in text.splitlines() if zeile.startswith("RUN ") and "SCHREIBEN_GESPERRT" in zeile]
    assert len(treffer) == 1
    return treffer[0]


def test_dockerfile_hat_ein_bau_argument_mit_standard_gesperrt_und_keine_umgebungsvariable():
    zeilen = DOCKERFILE.read_text().splitlines()
    assert "ARG SCHREIBEN_GESPERRT=true" in zeilen
    assert not [z for z in zeilen if z.startswith("ENV") and "GESPERRT" in z]
    kopien = [i for i, z in enumerate(zeilen) if z.startswith("COPY gateway/src/smartheat_gateway")]
    schritt = [i for i, z in enumerate(zeilen) if z.startswith("RUN ") and "SCHREIBEN_GESPERRT" in z]
    assert kopien and schritt and schritt[0] > kopien[-1]
    assert zeilen.index("ARG SCHREIBEN_GESPERRT=true") > kopien[-1]


def _bau_ausfuehren(tmp_path, wert: str | None) -> tuple[int, str]:
    """Fuehrt den RUN-Schritt wie der Bau aus (Arbeitsordner = /app, Quelle unter src/) und gibt Exit-Code und Quelle zurueck."""
    ziel = tmp_path / "app" / "src" / "smartheat_gateway"
    ziel.mkdir(parents=True)
    shutil.copy(QUELLE, ziel / "betriebsart.py")
    umgebung = {k: v for k, v in os.environ.items() if k != "SCHREIBEN_GESPERRT"}
    if wert is not None:
        umgebung["SCHREIBEN_GESPERRT"] = wert
    ergebnis = subprocess.run(["sh", "-c", _bau_schritt()], cwd=tmp_path / "app", env=umgebung, capture_output=True)
    return ergebnis.returncode, (ziel / "betriebsart.py").read_text()


def _gesperrt_wert(quelle: str) -> bool:
    (zuweisung,) = [k for k in ast.parse(quelle).body if isinstance(k, ast.Assign)
                    and any(isinstance(z, ast.Name) and z.id == "GESPERRT" for z in k.targets)]
    return zuweisung.value.value


def test_bau_argument_true_laesst_die_sperre_stehen(tmp_path):
    code, quelle = _bau_ausfuehren(tmp_path, "true")
    assert code == 0 and _gesperrt_wert(quelle) is True
    pruefe_sperre(_archiv(tmp_path, schichten=[schicht({BETRIEBSART: quelle.encode()})]))


def test_bau_argument_false_baut_das_test_image_das_das_gate_ablehnt(tmp_path):
    code, quelle = _bau_ausfuehren(tmp_path, "false")
    assert code == 0 and _gesperrt_wert(quelle) is False
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, schichten=[schicht({BETRIEBSART: quelle.encode()})]))


@pytest.mark.parametrize("wert", ["", "True", "0", "nein", "true;false"])
def test_unbekannter_wert_bricht_den_bau_ab_und_laesst_die_quelle_unberuehrt(tmp_path, wert):
    code, quelle = _bau_ausfuehren(tmp_path, wert)
    assert code != 0 and quelle == QUELLE.read_text()


# --- Compose --------------------------------------------------------------------------------------------------------------
def test_keine_compose_datei_und_kein_bauskript_schaltet_die_sperre():
    dateien = sorted((GW / "compose").glob("*.y*ml"))
    assert len(dateien) >= 2
    for datei in dateien:
        text = datei.read_text()
        assert not re.search(r"(?m)^\s*args\s*:", text), f"{datei.name}: build.args"
        assert "gesperrt" not in text.lower() and "sperre" not in text.lower(), f"{datei.name}: nennt die Sperre"
    skript = (GW / "release" / "release_lokal.sh").read_text()
    assert "SCHREIBEN_GESPERRT" not in skript, "das Release-Skript baut nie ein Image ohne Sperre"


# --- Opaque und Links derselben Schicht, Kopffelder wie Go, fehlerhafte PAX-Koepfe -------------------------------------------
@pytest.mark.parametrize("ziel", ["/app", "../app"])
def test_opaque_laesst_einen_link_derselben_schicht_stehen(tmp_path, ziel):
    """containerd und moby behalten bei Opaque, was die Schicht selbst anlegt: der Link `d/l` gilt, die Datei darunter ist `app/`."""
    oben = _schicht_mit([("ordner", "d", b""), ("symlink", "d/l", ziel), ("datei", "d/.wh..wh..opq", b""),
                         ("datei", f"d/l/{BETRIEBSART[len('app/'):]}", FALSCH)])
    with pytest.raises(SperreFehlt, match="Symlink"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_opaque_einer_spaeteren_schicht_loescht_die_links_der_frueheren(tmp_path):
    mitte = _schicht_mit([("ordner", "d", b""), ("symlink", "d/l", "/app")])
    oben = _schicht_mit([("datei", "d/.wh..wh..opq", b""), ("datei", "d/l/q", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), mitte, oben]))


def test_ein_einzelner_whiteout_loescht_auch_einen_link_derselben_schicht(tmp_path):
    oben = _schicht_mit([("symlink", "d", "/app"), ("datei", ".wh.d", b""), ("datei", "d/q", b"x")])
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def _kopf_neu_summiert(kopf: bytes) -> bytes:
    kopf = bytearray(kopf)
    kopf[148:156] = b" " * 8
    kopf[148:156] = b"%06o\0 " % sum(kopf)
    return bytes(kopf)


def _versteckter_eintrag(aeusserer_kopf) -> bytes:
    """Ein Eintrag `usr/blob`, dessen Inhalt ein gueltiger Kopf samt Inhalt fuer die Betriebsart (GESPERRT = False) ist: wer das
    Groessenfeld des aeusseren Kopfes anders liest als Python, sieht den inneren Eintrag nicht."""
    innen = tarfile.TarInfo(BETRIEBSART)
    innen.size = len(FALSCH)
    inhalt = innen.tobuf(tarfile.GNU_FORMAT) + FALSCH + b"\0" * (-len(FALSCH) % 512)
    aussen = tarfile.TarInfo("usr/blob")
    aussen.size = len(inhalt)
    return aeusserer_kopf(aussen.tobuf(tarfile.GNU_FORMAT)) + inhalt + b"\0" * 1024


def test_ein_groessenfeld_mit_fuehrendem_nul_wird_abgelehnt(tmp_path):
    """Python liest `\\0000000002000\\0` als 0 und sieht den inneren Eintrag, Go als 1024 und sieht nur Inhalt."""
    roh = _versteckter_eintrag(lambda kopf: _kopf_neu_summiert(kopf[:124] + b"\x000000002000\0" + kopf[136:]))
    with pytest.raises(SperreFehlt, match="Groessenfeld"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), roh]))


@pytest.mark.parametrize("feld", [b" 00000002000", b"00000002000 ", b"00000002000\0"],
                         ids=["leerzeichen-vorn", "leerzeichen-hinten", "zwei-nul"])
def test_ein_groessenfeld_in_den_ueblichen_schreibweisen_stoert_nicht(tmp_path, feld):
    roh = _versteckter_eintrag(lambda kopf: _kopf_neu_summiert(kopf[:124] + feld + kopf[136:]))
    with pytest.raises(SperreFehlt, match="nicht nachweisbar"):  # der innere Eintrag bleibt Inhalt
        pruefe_sperre(_archiv(tmp_path, schichten=[roh]))


def _kopf_mit(praefix: bytes, magic: bytes | None = None, trailer: bytes = b"") -> bytes:
    info = tarfile.TarInfo(BETRIEBSART)
    info.size = len(FALSCH)
    kopf = bytearray(info.tobuf(tarfile.GNU_FORMAT))
    kopf[345:345 + len(praefix)] = praefix
    if magic is not None:
        kopf[257:265] = magic.ljust(8, b"\0")
    if trailer:
        kopf[508:512] = trailer
    return _kopf_neu_summiert(bytes(kopf)) + FALSCH + b"\0" * (-len(FALSCH) % 512) + b"\0" * 1024


@pytest.mark.parametrize("magic,trailer", [(None, b""), (b"", b""), (b"ustar\x0000", b"tar\0")],
                         ids=["gnu-mit-praefix", "v7-mit-praefix", "star-trailer"])
def test_ein_praefixfeld_ausserhalb_von_ustar_wird_abgelehnt(tmp_path, magic, trailer):
    """Python stellt `buf[345:500]` immer vor den Namen, Go nur bei Magic `ustar\\0` (und bei STAR nur 131 Byte)."""
    with pytest.raises(SperreFehlt, match="Praefix|STAR"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), _kopf_mit(b"usr", magic, trailer)]))


def test_ein_ustar_praefix_stoert_nicht(tmp_path):
    lang = "usr/" + "x" * 120 + "/" + "y" * 80
    puffer = io.BytesIO()
    with tarfile.open(fileobj=puffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(lang)
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    assert puffer.getvalue()[345:348] == b"usr"
    pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), puffer.getvalue()]))


@pytest.mark.parametrize("pax", [
    b"0 path=usr/x\n",
    b"xx path=usr/x\n",
    b"-5 path=usr/x\n",
    b"14 path usr/x\n",
    b"13 path=usr/x",
    b"99 path=usr/x\n",
], ids=["laenge-null", "keine-ziffer", "negativ", "ohne-gleich", "ohne-zeilenende", "laenge-zu-gross"])
def test_ein_fehlerhafter_pax_kopf_wird_abgelehnt(tmp_path, pax):
    oben = _rohschicht([(tarfile.REGTYPE, b"usr/a", b"x"), (tarfile.XHDTYPE, b"PaxHeader/x", pax), (tarfile.REGTYPE, b"kurz", b"x")])
    with pytest.raises(SperreFehlt):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


@pytest.mark.parametrize("pax", [b"0 path=usr/x\n", b"xx path=usr/x\n", b"-5 path=usr/x\n", b"14 path usr/x\n", b"13 path=usr/x",
                                 b"99 path=usr/x\n", b"0 \n"])
def test_pax_kopf_pruefung_lehnt_fehlerhafte_saetze_selbst_ab(pax):
    with pytest.raises(SperreFehlt, match="PAX-Kopf"):
        image_sperre._pax_schluessel(pax)


def test_ein_index_dessen_innerer_verweis_einen_unpassenden_medientyp_traegt_wird_abgelehnt(tmp_path):
    dokument = {"manifests": [{"digest": "<M1>", "mediaType": "application/x-unbekannt"}]}
    with pytest.raises(SperreFehlt, match="Medientyp"):
        pruefe_sperre(_archiv_mit_dokument(tmp_path, dokument, OCI_INDEX))
