"""Das Gate liest die Betriebsart aus den Schichten des fertigen Images (nicht aus dem Quellbaum), das Test-Image ohne
Sperre entsteht nur per Bau-Argument im Dockerfile, und keine Compose-Datei kann die Sperre schalten."""
import ast
import os
import re
import shutil
import subprocess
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
