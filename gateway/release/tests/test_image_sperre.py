"""Das Gate liest die Betriebsart aus den Schichten des fertigen Images (nicht aus dem Quellbaum), das Test-Image ohne
Sperre entsteht nur per Bau-Argument im Dockerfile, und keine Compose-Datei kann die Sperre schalten."""
import ast
import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from oci_helper import BETRIEBSART, betriebsart_quelle, make_oci_archive, schicht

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


def test_opaque_an_der_wurzel_leert_den_bisherigen_stand(tmp_path):
    oben = _schicht_mit([("datei", ".wh..wh..opq", b"")])
    with pytest.raises(SperreFehlt, match="nicht nachweisbar"):
        pruefe_sperre(_archiv(tmp_path, schichten=[_unten(), oben]))


def test_opaque_an_der_wurzel_laesst_die_eigene_schicht_bestehen(tmp_path):
    oben = _schicht_mit([("datei", ".wh..wh..opq", b""), ("datei", BETRIEBSART, betriebsart_quelle(True))])
    pruefe_sperre(_archiv(tmp_path, schichten=[_schicht_mit([("datei", BETRIEBSART, betriebsart_quelle(False))]), oben]))


def test_der_echte_quellbaum_besteht_das_gate(tmp_path):
    """Kein Modul des Quellbaums schreibt die Sperre: das Gate lehnt das echte Image nicht fälschlich ab."""
    dateien = {f"app/src/{p.relative_to(wurzel).as_posix()}": p.read_bytes()
               for wurzel in QUELLBAEUME for p in wurzel.rglob("*.py") if "__pycache__" not in p.parts}
    dateien[BETRIEBSART] = QUELLE.read_bytes()
    pruefe_sperre(_archiv(tmp_path, schichten=[schicht(dateien)]))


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
