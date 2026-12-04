"""release_cache.py: Schluessel, Ablage und Abruf des Release-Caches. Ein Eintrag zaehlt nur bei gleichem Schluessel und
passender Pruefsumme; alles andere wird verworfen, nie benutzt."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

import release_cache

SKRIPT = Path(release_cache.__file__)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.org",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    ziel = tmp_path / "repo"
    ziel.mkdir()
    _git(ziel, "init", "-q", "-b", "main")
    (ziel / "a.txt").write_text("eins\n")
    _git(ziel, "add", "a.txt")
    _git(ziel, "commit", "-q", "-m", "Stand")
    return ziel


def test_schluessel_ist_stabil_und_haengt_von_jeder_eingabe_ab(repo, tmp_path):
    grund = release_cache.schluessel(repo, ["x"], [])
    assert len(grund) == 64
    assert release_cache.schluessel(repo, ["x"], []) == grund
    assert release_cache.schluessel(repo, ["y"], []) != grund
    assert release_cache.schluessel(repo, ["x", "z"], []) != grund
    datei = tmp_path / "d.bin"
    datei.write_bytes(b"1")
    mit_datei = release_cache.schluessel(repo, ["x"], [datei])
    assert mit_datei != grund
    datei.write_bytes(b"2")
    assert release_cache.schluessel(repo, ["x"], [datei]) != mit_datei


def test_schluessel_trennt_felder_eindeutig(repo):
    assert release_cache.schluessel(repo, ["ab", "c"], []) != release_cache.schluessel(repo, ["a", "bc"], [])


def test_schluessel_folgt_commit_diff_und_unversionierten_dateien(repo):
    grund = release_cache.schluessel(repo, [], [])
    (repo / "a.txt").write_text("zwei\n")
    geaendert = release_cache.schluessel(repo, [], [])
    assert geaendert != grund
    (repo / "neu.txt").write_text("a\n")
    unversioniert = release_cache.schluessel(repo, [], [])
    assert unversioniert != geaendert
    (repo / "neu.txt").write_text("b\n")
    assert release_cache.schluessel(repo, [], []) != unversioniert
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "mehr")
    assert release_cache.schluessel(repo, [], []) not in (grund, geaendert, unversioniert)


def test_ignorierte_dateien_zaehlen_nicht(repo):
    (repo / ".gitignore").write_text("__pycache__/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    grund = release_cache.schluessel(repo, [], [])
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_bytes(b"x")
    assert release_cache.schluessel(repo, [], []) == grund


def test_ablegen_und_holen_rundlauf(tmp_path):
    cache, quelle, ziel = tmp_path / "cache", tmp_path / "q.tar", tmp_path / "z.tar"
    quelle.write_bytes(b"archiv")
    schluessel = "a" * 64
    assert release_cache.hole(cache, "oci-archiv", schluessel, ziel) is False
    release_cache.ablegen(cache, "oci-archiv", schluessel, quelle)
    assert release_cache.hole(cache, "oci-archiv", schluessel, ziel) is True
    assert ziel.read_bytes() == b"archiv"
    assert release_cache.hole(cache, "oci-archiv", "b" * 64, tmp_path / "x.tar") is False
    assert release_cache.hole(cache, "sbom", schluessel, tmp_path / "x.tar") is False


def test_manipulierte_datei_wird_verworfen_und_geloescht(tmp_path, capsys):
    cache, quelle, ziel = tmp_path / "cache", tmp_path / "q.tar", tmp_path / "z.tar"
    quelle.write_bytes(b"archiv")
    release_cache.ablegen(cache, "oci-archiv", "a" * 64, quelle)
    (cache / "oci-archiv" / ("a" * 64) / "datei").write_bytes(b"manipuliert")
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, ziel) is False
    assert not ziel.exists()
    assert not (cache / "oci-archiv" / ("a" * 64)).exists()
    assert "verworfen" in capsys.readouterr().err


@pytest.mark.parametrize("aenderung", [
    lambda m: {**m, "sha256": hashlib.sha256(b"anders").hexdigest()},
    lambda m: {**m, "schluessel": "b" * 64},
    lambda m: {**m, "bytes": 1},
    lambda m: {"unsinn": True},
])
def test_manipulierte_pruefsumme_oder_meta_wird_verworfen(tmp_path, aenderung):
    cache, quelle, ziel = tmp_path / "cache", tmp_path / "q.tar", tmp_path / "z.tar"
    quelle.write_bytes(b"archiv")
    release_cache.ablegen(cache, "oci-archiv", "a" * 64, quelle)
    meta = cache / "oci-archiv" / ("a" * 64) / "meta.json"
    meta.write_text(json.dumps(aenderung(json.loads(meta.read_text()))))
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, ziel) is False
    assert not ziel.exists()
    assert not meta.parent.exists()


def test_fehlende_datei_oder_kaputtes_meta_ist_ein_fehlschlag(tmp_path):
    cache, quelle = tmp_path / "cache", tmp_path / "q.tar"
    quelle.write_bytes(b"archiv")
    release_cache.ablegen(cache, "sbom", "a" * 64, quelle)
    eintrag = cache / "sbom" / ("a" * 64)
    (eintrag / "meta.json").write_text("kein json")
    assert release_cache.hole(cache, "sbom", "a" * 64, tmp_path / "z") is False
    release_cache.ablegen(cache, "sbom", "a" * 64, quelle)
    (eintrag / "datei").unlink()
    assert release_cache.hole(cache, "sbom", "a" * 64, tmp_path / "z") is False


def test_ungueltige_namen_werden_abgelehnt(tmp_path):
    quelle = tmp_path / "q"
    quelle.write_bytes(b"x")
    for schritt, schluessel in (("../x", "a" * 64), ("sbom", "../" + "a" * 61), ("sbom", "kurz"), ("", "a" * 64)):
        with pytest.raises(ValueError):
            release_cache.ablegen(tmp_path / "c", schritt, schluessel, quelle)
        with pytest.raises(ValueError):
            release_cache.hole(tmp_path / "c", schritt, schluessel, tmp_path / "z")


def test_nur_die_juengsten_eintraege_bleiben(tmp_path):
    cache, quelle = tmp_path / "cache", tmp_path / "q"
    quelle.write_bytes(b"x")
    for nummer in range(release_cache.BEHALTEN + 2):
        release_cache.ablegen(cache, "sbom", f"{nummer:064x}", quelle)
    uebrig = sorted(p.name for p in (cache / "sbom").iterdir())
    assert len(uebrig) == release_cache.BEHALTEN
    assert f"{release_cache.BEHALTEN + 1:064x}" in uebrig  # der zuletzt abgelegte bleibt
    assert f"{0:064x}" not in uebrig


def test_ablegen_ueberschreibt_atomar_ohne_reste(tmp_path):
    cache, quelle = tmp_path / "cache", tmp_path / "q"
    quelle.write_bytes(b"eins")
    release_cache.ablegen(cache, "sbom", "a" * 64, quelle)
    quelle.write_bytes(b"zwei")
    release_cache.ablegen(cache, "sbom", "a" * 64, quelle)
    assert sorted(p.name for p in (cache / "sbom").iterdir()) == ["a" * 64]
    assert sorted(p.name for p in (cache / "sbom" / ("a" * 64)).iterdir()) == ["datei", "meta.json"]
    assert release_cache.hole(cache, "sbom", "a" * 64, tmp_path / "z") is True
    assert (tmp_path / "z").read_bytes() == b"zwei"


def test_cache_ordner_ist_nur_fuer_den_besitzer(tmp_path):
    quelle = tmp_path / "q"
    quelle.write_bytes(b"x")
    release_cache.ablegen(tmp_path / "cache", "sbom", "a" * 64, quelle)
    assert (tmp_path / "cache").stat().st_mode & 0o077 == 0


def test_kommandozeile(repo, tmp_path):
    cache, quelle, ziel = tmp_path / "cache", tmp_path / "q", tmp_path / "z"
    quelle.write_bytes(b"inhalt")
    lauf = subprocess.run([sys.executable, str(SKRIPT), "key", "--repo", str(repo), "--extra", "v1", "--datei", str(quelle)],
                          capture_output=True, text=True)
    assert lauf.returncode == 0, lauf.stderr
    schluessel = lauf.stdout.strip()
    assert schluessel == release_cache.schluessel(repo, ["v1"], [quelle])
    ablegen = subprocess.run([sys.executable, str(SKRIPT), "ablegen", str(cache), "sbom", schluessel, str(quelle)],
                             capture_output=True, text=True)
    assert ablegen.returncode == 0, ablegen.stderr
    treffer = subprocess.run([sys.executable, str(SKRIPT), "hole", str(cache), "sbom", schluessel, str(ziel)],
                             capture_output=True, text=True)
    assert treffer.returncode == 0 and ziel.read_bytes() == b"inhalt"
    assert "aus Cache: sbom" in treffer.stderr
    fehl = subprocess.run([sys.executable, str(SKRIPT), "hole", str(cache), "sbom", "b" * 64, str(tmp_path / "n")],
                          capture_output=True, text=True)
    assert fehl.returncode == 1
