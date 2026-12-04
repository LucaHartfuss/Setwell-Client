"""release_cache.py: Schluessel, Ablage und Abruf des Release-Caches. Ein Eintrag zaehlt nur bei gleichem Schluessel und
passender Pruefsumme; alles andere wird verworfen, nie benutzt."""
import hashlib
import json
import os
import subprocess
import sys
import time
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


DOCKERIGNORE = "*\n!src/a\n**/__pycache__\n**/*.pyc\n"


@pytest.fixture
def kontext(repo):
    """Repo mit Dockerfile (COPY src/a), Dockerfile.dockerignore und einer git-ignorierten Endung *.log."""
    (repo / ".gitignore").write_text("*.log\n*.pyc\n__pycache__/\n")
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY src/a ./a\n")
    (repo / "Dockerfile.dockerignore").write_text(DOCKERIGNORE)
    (repo / "src" / "a").mkdir(parents=True)
    (repo / "src" / "a" / "m.py").write_text("x = 1\n")
    (repo / "src" / "b").mkdir()
    (repo / "src" / "b" / "n.py").write_text("y = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Kontext")
    return repo


def _kontext_schluessel(repo: Path) -> str:
    return release_cache.schluessel(repo, [], [], dockerfile=repo / "Dockerfile")


def test_ignorierte_datei_unter_einer_copy_quelle_aendert_den_schluessel(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "a" / "lokal.log").write_text("1")
    mit = _kontext_schluessel(kontext)
    assert mit != grund  # git ignoriert sie, der Bau liest sie trotzdem
    (kontext / "src" / "a" / "lokal.log").write_text("2")
    assert _kontext_schluessel(kontext) != mit


def test_ignorierte_datei_ausserhalb_der_copy_quellen_zaehlt_nicht(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "b" / "lokal.log").write_text("1")
    (kontext / "lokal.log").write_text("1")
    assert _kontext_schluessel(kontext) == grund


def test_vom_dockerignore_ausgeschlossene_datei_zaehlt_nicht(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "a" / "__pycache__").mkdir()
    (kontext / "src" / "a" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"x")
    (kontext / "src" / "a" / "x.pyc").write_bytes(b"x")
    assert _kontext_schluessel(kontext) == grund


def test_dateimodus_unter_einer_copy_quelle_aendert_den_schluessel(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "a" / "m.py").chmod(0o755)
    assert _kontext_schluessel(kontext) != grund


def test_dateimodus_einer_git_ignorierten_datei_unter_einer_copy_quelle_aendert_den_schluessel(kontext):
    """Bei versionierten Dateien faengt schon der Diff den Modus ab; bei ignorierten und bei Rechten ohne Ausfuehrbit nur der Kontext."""
    datei = kontext / "src" / "a" / "lokal.log"
    datei.write_text("1")
    datei.chmod(0o644)
    grund = _kontext_schluessel(kontext)
    datei.chmod(0o600)
    assert _kontext_schluessel(kontext) != grund


def test_ignorierte_dateien_im_kontext_werden_gemeldet(kontext):
    assert release_cache.ignorierte_im_kontext(kontext, kontext / "Dockerfile") == []
    (kontext / "src" / "a" / "__pycache__").mkdir()
    (kontext / "src" / "a" / "__pycache__" / "m.pyc").write_bytes(b"x")
    (kontext / "src" / "b" / "lokal.log").write_text("1")
    assert release_cache.ignorierte_im_kontext(kontext, kontext / "Dockerfile") == []  # ausgeschlossen bzw. ausserhalb
    (kontext / "src" / "a" / "lokal.log").write_text("1")
    assert release_cache.ignorierte_im_kontext(kontext, kontext / "Dockerfile") == ["src/a/lokal.log"]


def test_pruefen_auf_der_kommandozeile_nennt_den_aufraeumbefehl(kontext):
    befehl = [sys.executable, str(SKRIPT), "pruefen", "--repo", str(kontext), "--dockerfile", str(kontext / "Dockerfile")]
    assert subprocess.run(befehl, capture_output=True, text=True).returncode == 0
    (kontext / "src" / "a" / "lokal.log").write_text("1")
    lauf = subprocess.run(befehl, capture_output=True, text=True)
    assert lauf.returncode == 1
    assert "src/a/lokal.log" in lauf.stderr and f"git -C {kontext} clean -fdX -- src/a" in lauf.stderr


def test_schluessel_nennt_die_dockerfile_option_auf_der_kommandozeile(kontext):
    lauf = subprocess.run([sys.executable, str(SKRIPT), "key", "--repo", str(kontext), "--dockerfile", str(kontext / "Dockerfile")],
                          capture_output=True, text=True)
    assert lauf.returncode == 0, lauf.stderr
    assert lauf.stdout.strip() == _kontext_schluessel(kontext)


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_geholte_datei_hat_den_modus_eines_frischen_baus(tmp_path, umask):
    cache, quelle, ziel = tmp_path / "cache", tmp_path / "q.tar", tmp_path / "z.tar"
    quelle.write_bytes(b"archiv")
    release_cache.ablegen(cache, "oci-archiv", "a" * 64, quelle)
    alt = os.umask(umask)
    try:
        assert release_cache.hole(cache, "oci-archiv", "a" * 64, ziel) is True
        frisch = tmp_path / "frisch"
        frisch.write_bytes(b"x")
    finally:
        os.umask(alt)
    assert ziel.stat().st_mode & 0o777 == frisch.stat().st_mode & 0o777 == 0o666 & ~umask


def test_copy_zeile_mit_fortsetzung_wird_zusammengefuegt():
    text = "FROM scratch\nCOPY a/x \\\n  b/y ./ziel/\nRUN echo \\\n  COPY nicht/das\n"
    assert release_cache.copy_quellen(text) == ["a/x", "b/y"]


@pytest.mark.parametrize("zeile", [
    "COPY src/*.py ./", "COPY src/a?.py ./", "COPY src/[ab] ./", "COPY --chown=1:1 src/* ./",
    "COPY --from=bau /x ./", "COPY --from bau /x ./", "ADD src/a ./", "add https://example.org/x ./",
    "COPY <<EOF ./x\nhallo\nEOF", 'COPY ["a b", "./"]',
])
def test_nicht_auswertbare_copy_und_add_zeilen_scheitern_laut(zeile):
    with pytest.raises(ValueError, match="nicht auswertbar"):
        release_cache.copy_quellen(f"FROM scratch\n{zeile}\n")


def test_leeres_verzeichnis_unter_einer_copy_quelle_aendert_den_schluessel(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "a" / "leer").mkdir()
    mit = _kontext_schluessel(kontext)
    assert mit != grund  # der Bau legt das leere Verzeichnis im Image an
    (kontext / "src" / "a" / "leer").chmod(0o700)
    assert _kontext_schluessel(kontext) != mit
    (kontext / "src" / "a" / "leer").chmod(0o755)
    assert _kontext_schluessel(kontext) == mit


def test_vom_dockerignore_ausgeschlossenes_leeres_verzeichnis_zaehlt_nicht(kontext):
    grund = _kontext_schluessel(kontext)
    (kontext / "src" / "a" / "__pycache__").mkdir()
    assert _kontext_schluessel(kontext) == grund


GATEWAY = SKRIPT.parents[1]


def test_dockerignore_des_gateways_deckt_jede_copy_quelle_und_schliesst_aus_was_nicht_hinein_gehoert():
    dockerfile = GATEWAY / "Dockerfile"
    ignore = (GATEWAY / "Dockerfile.dockerignore").read_text().splitlines()
    assert ignore[0] == "*"
    quellen = release_cache.copy_quellen(dockerfile.read_text())
    assert "heizungsbruecke/src/smartheat_device" in quellen and "gateway/requirements.txt" in quellen
    assert len(quellen) == 5
    ausschluss = release_cache.Ausschluss.aus_text("\n".join(ignore))
    ordner = [q for q in quellen if "." not in q.rsplit("/", 1)[-1]]
    for quelle in quellen:
        assert not ausschluss.schliesst_aus(f"{quelle}/modul.py" if quelle in ordner else quelle), quelle
    for quelle in ordner:
        for stoer in ("__pycache__/m.pyc", "x.pyc", ".env", ".env.lokal", "t/daten.db", "a.key", "a.pem", "unter/ordner/__pycache__/x"):
            assert ausschluss.schliesst_aus(f"{quelle}/{stoer}"), (quelle, stoer)
    # Das Anker-Zertifikat gehoert ins Image und darf trotz *.pem nicht ausgeschlossen sein.
    assert not ausschluss.schliesst_aus("heizungsbruecke/src/smartheat_device/anker.pem")
    # Alles andere (Tests, Doku, Host, Git) liegt nicht im Kontext.
    for fremd in ("gateway/tests/test_x.py", "heizungsbruecke/tests/t.py", "gateway/host/release-roots.pem", ".git/config", "README.md"):
        assert ausschluss.schliesst_aus(fremd), fremd
    # Die Ausschluesse stehen nach den Freigaben (der letzte passende Eintrag gilt).
    erster_ausschluss = min(i for i, zeile in enumerate(ignore) if zeile.startswith("**/"))
    assert all(zeile.startswith("!") for zeile in ignore[1:erster_ausschluss] if zeile)
    assert {"**/__pycache__", "**/*.pyc", "**/.env*", "**/*.db", "**/*.pem", "**/*.key"} <= set(ignore)


def test_ausschluss_folgt_der_dockerignore_semantik():
    ausschluss = release_cache.Ausschluss.aus_text("# Kommentar\n*\n!a/b\n!/c/\n**/tmp\na/b/*.x\n!a/b/keep.x\n")
    assert ausschluss.schliesst_aus("z") and ausschluss.schliesst_aus("z/y")
    assert not ausschluss.schliesst_aus("a/b/f.py") and not ausschluss.schliesst_aus("c/d")
    assert ausschluss.schliesst_aus("a/b/tmp/f") and ausschluss.schliesst_aus("a/b/sub/tmp")
    assert ausschluss.schliesst_aus("a/b/f.x") and not ausschluss.schliesst_aus("a/b/keep.x")
    assert ausschluss.schliesst_aus("a/f.py")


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


def _abgelegt(tmp_path, inhalt=b"archiv"):
    cache, quelle = tmp_path / "cache", tmp_path / "q.tar"
    quelle.write_bytes(inhalt)
    release_cache.ablegen(cache, "oci-archiv", "a" * 64, quelle)
    return cache, cache / "oci-archiv" / ("a" * 64)


def test_cache_ordner_mit_gruppenschreibrecht_gilt_als_aus(tmp_path, capsys):
    cache, eintrag = _abgelegt(tmp_path)
    cache.chmod(0o770)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is False
    assert not (tmp_path / "z").exists() and eintrag.is_dir()
    assert "WARNUNG" in capsys.readouterr().err
    cache.chmod(0o700)
    (cache / "oci-archiv").chmod(0o757)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is False
    with pytest.raises(OSError):
        release_cache.ablegen(cache, "oci-archiv", "b" * 64, tmp_path / "q.tar")
    (cache / "oci-archiv").chmod(0o700)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is True


def test_cache_ordner_eines_anderen_besitzers_gilt_als_aus(tmp_path, capsys, monkeypatch):
    cache, eintrag = _abgelegt(tmp_path)
    monkeypatch.setattr(release_cache.os, "geteuid", lambda: 4242)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is False
    assert "WARNUNG" in capsys.readouterr().err and eintrag.is_dir()
    with pytest.raises(OSError):
        release_cache.ablegen(cache, "oci-archiv", "b" * 64, tmp_path / "q.tar")


def test_cache_ordner_als_symlink_gilt_als_aus(tmp_path, capsys):
    cache, _ = _abgelegt(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(cache)
    assert release_cache.hole(link, "oci-archiv", "a" * 64, tmp_path / "z") is False
    assert "WARNUNG" in capsys.readouterr().err


def test_eintrag_als_symlink_wird_abgelehnt_und_das_ziel_bleibt(tmp_path):
    cache, eintrag = _abgelegt(tmp_path)
    echt = tmp_path / "echt"
    eintrag.rename(echt)
    eintrag.symlink_to(echt)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is False
    assert not (tmp_path / "z").exists()
    assert not eintrag.is_symlink() and (echt / "datei").is_file()  # nur der Link ist weg


@pytest.mark.parametrize("name", ["datei", "meta.json"])
def test_datei_oder_meta_als_symlink_wird_abgelehnt(tmp_path, name):
    cache, eintrag = _abgelegt(tmp_path)
    kopie = tmp_path / "kopie"
    kopie.write_bytes((eintrag / name).read_bytes())
    (eintrag / name).unlink()
    (eintrag / name).symlink_to(kopie)
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is False
    assert not (tmp_path / "z").exists() and not eintrag.exists()


def test_fehler_beim_ziel_loescht_den_eintrag_nicht(tmp_path, capsys):
    cache, eintrag = _abgelegt(tmp_path)
    (tmp_path / "datei-statt-ordner").write_bytes(b"")
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "datei-statt-ordner" / "z") is False
    schreibschutz = tmp_path / "ro"
    schreibschutz.mkdir()
    schreibschutz.chmod(0o500)
    try:
        assert release_cache.hole(cache, "oci-archiv", "a" * 64, schreibschutz / "z") is False
    finally:
        schreibschutz.chmod(0o700)
    assert "Ziel" in capsys.readouterr().err
    assert (eintrag / "datei").read_bytes() == b"archiv"
    assert release_cache.hole(cache, "oci-archiv", "a" * 64, tmp_path / "z") is True


def test_alte_neu_reste_werden_beim_ablegen_geraeumt(tmp_path):
    cache, _ = _abgelegt(tmp_path)
    alt, frisch = cache / "oci-archiv" / ".neu-alt", cache / "oci-archiv" / ".neu-frisch"
    for ordner in (alt, frisch):
        ordner.mkdir()
        (ordner / "datei").write_bytes(b"x")
    zwei_stunden = time.time() - 7200
    os.utime(alt, (zwei_stunden, zwei_stunden))
    release_cache.ablegen(cache, "oci-archiv", "b" * 64, tmp_path / "q.tar")
    assert not alt.exists() and frisch.is_dir()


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
