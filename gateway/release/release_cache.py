#!/usr/bin/env python3
"""Cache fuer teure, wiederholbare Bau-Schritte von release_lokal.sh (OCI-Archiv, CycloneDX-SBOM).

Aufruf:
  release_cache.py key [--repo ORDNER] [--extra TEXT]... [--datei DATEI]...   gibt den Schluessel (SHA-256, hex) aus
  release_cache.py hole CACHE SCHRITT SCHLUESSEL ZIEL     Exit 0 und "aus Cache: ..." auf stderr bei Treffer, sonst Exit 1
  release_cache.py ablegen CACHE SCHRITT SCHLUESSEL QUELLE

Der Schluessel deckt Commit, Diff gegen den Commit, Inhalt der unversionierten (nicht ignorierten) Dateien des Repos, die
Texte (`--extra`: Werkzeug-Versionen, Pins, Konfiguration) und den Inhalt der Dateien (`--datei`) ab; jedes Feld traegt Namen und
Laenge, damit sich keine Felder verschieben lassen. Ein Treffer verlangt denselben Schluessel und eine passende Pruefsumme:
die Datei wird in ein Temporaeres kopiert und die Kopie geprueft, erst dann umbenannt. Jede Abweichung loescht den Eintrag
und gilt als Fehlschlag, nie als Treffer. Signaturen, Manifeste und alles mit Schluesseln gehoeren nie in den Cache; dieses
Modul kennt sie nicht. Der Cache hat je Schritt hoechstens BEHALTEN Eintraege (die zuletzt benutzten bleiben)."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BEHALTEN = 5
_SCHRITT = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SCHLUESSEL = re.compile(r"^[0-9a-f]{64}$")
_BLOCK = 1 << 20


def _feld(hasher, name: str, daten: bytes) -> None:
    hasher.update(f"{name}:{len(daten)}:".encode())
    hasher.update(daten)


def _datei_hash(pfad: Path) -> str:
    hasher = hashlib.sha256()
    with pfad.open("rb") as quelle:
        while block := quelle.read(_BLOCK):
            hasher.update(block)
    return hasher.hexdigest()


def _git(repo: Path, *args: str) -> bytes:
    lauf = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if lauf.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {repo}: {lauf.stderr.decode(errors='replace').strip()}")
    return lauf.stdout


def schluessel(repo: Path | None, extras: list[str], dateien: list[Path]) -> str:
    """SHA-256 ueber Repo-Stand (falls `repo`), Texte und Dateiinhalte."""
    hasher = hashlib.sha256()
    if repo is not None:
        repo = Path(repo)
        _feld(hasher, "commit", _git(repo, "rev-parse", "HEAD").strip())
        _feld(hasher, "diff", _git(repo, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD"))
        for roh in sorted(p for p in _git(repo, "ls-files", "-z", "--others", "--exclude-standard").split(b"\0") if p):
            pfad = repo / os.fsdecode(roh)
            _feld(hasher, "unversioniert", roh)
            inhalt = os.readlink(pfad).encode() if pfad.is_symlink() else _datei_hash(pfad).encode()
            _feld(hasher, "inhalt", inhalt)
    for text in extras:
        _feld(hasher, "text", text.encode())
    for datei in dateien:
        _feld(hasher, "datei", _datei_hash(Path(datei)).encode())
    return hasher.hexdigest()


def _eintrag(cache: Path, schritt: str, schluessel_hex: str) -> Path:
    if not _SCHRITT.fullmatch(schritt):
        raise ValueError(f"ungueltiger Schritt: {schritt!r}")
    if not _SCHLUESSEL.fullmatch(schluessel_hex):
        raise ValueError(f"ungueltiger Schluessel: {schluessel_hex!r}")
    return Path(cache) / schritt / schluessel_hex


def _verwerfen(eintrag: Path, grund: str) -> None:
    print(f"Cache-Eintrag {eintrag.parent.name} {eintrag.name[:12]} verworfen: {grund}", file=sys.stderr)
    shutil.rmtree(eintrag, ignore_errors=True)


def hole(cache: Path, schritt: str, schluessel_hex: str, ziel: Path) -> bool:
    """Kopiert den Eintrag nach `ziel`, wenn Schluessel, Groesse und Pruefsumme stimmen; sonst False (Eintrag geloescht)."""
    eintrag = _eintrag(cache, schritt, schluessel_hex)
    if not eintrag.is_dir():
        return False
    try:
        meta = json.loads((eintrag / "meta.json").read_text())
        if not isinstance(meta, dict) or meta.get("schluessel") != schluessel_hex:
            return _abbruch(eintrag, "Schluessel passt nicht")
        sha, groesse = meta.get("sha256"), meta.get("bytes")
        if not isinstance(sha, str) or not isinstance(groesse, int):
            return _abbruch(eintrag, "Angaben fehlen")
        ziel = Path(ziel)
        ziel.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=ziel.parent, prefix=f".{ziel.name}.cache-")
        os.close(fd)
        try:
            shutil.copyfile(eintrag / "datei", temp)
            if os.path.getsize(temp) != groesse or _datei_hash(Path(temp)) != sha:
                return _abbruch(eintrag, "Pruefsumme oder Groesse stimmt nicht")
            os.replace(temp, ziel)
            temp = ""
        finally:
            if temp:
                Path(temp).unlink(missing_ok=True)
    except (OSError, ValueError):
        return _abbruch(eintrag, "Eintrag unlesbar")
    os.utime(eintrag)
    print(f"aus Cache: {schritt} ({schluessel_hex[:12]})", file=sys.stderr)
    return True


def _abbruch(eintrag: Path, grund: str) -> bool:
    _verwerfen(eintrag, grund)
    return False


def ablegen(cache: Path, schritt: str, schluessel_hex: str, quelle: Path) -> None:
    """Legt `quelle` unter dem Schluessel ab (atomar: Temp-Ordner, dann umbenennen) und raeumt alte Eintraege weg."""
    eintrag = _eintrag(cache, schritt, schluessel_hex)
    ordner = eintrag.parent
    ordner.mkdir(parents=True, exist_ok=True, mode=0o700)
    Path(cache).chmod(0o700)
    temp = Path(tempfile.mkdtemp(dir=ordner, prefix=".neu-"))
    try:
        shutil.copyfile(quelle, temp / "datei")
        meta = dict(schluessel=schluessel_hex, sha256=_datei_hash(temp / "datei"), bytes=(temp / "datei").stat().st_size)
        (temp / "meta.json").write_text(json.dumps(meta))
        if eintrag.exists():
            shutil.rmtree(eintrag)
        os.replace(temp, eintrag)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    alt = sorted((p for p in ordner.iterdir() if p.is_dir() and not p.name.startswith(".") and p != eintrag),
                 key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for p in alt[BEHALTEN - 1:]:
        shutil.rmtree(p, ignore_errors=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    teil = parser.add_subparsers(dest="befehl", required=True)
    k = teil.add_parser("key")
    k.add_argument("--repo", type=Path)
    k.add_argument("--extra", action="append", default=[])
    k.add_argument("--datei", action="append", default=[], type=Path)
    for name, letztes in (("hole", "ziel"), ("ablegen", "quelle")):
        p = teil.add_parser(name)
        p.add_argument("cache", type=Path)
        p.add_argument("schritt")
        p.add_argument("schluessel")
        p.add_argument(letztes, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.befehl == "key":
            print(schluessel(args.repo, args.extra, args.datei))
        elif args.befehl == "hole":
            return 0 if hole(args.cache, args.schritt, args.schluessel, args.ziel) else 1
        else:
            ablegen(args.cache, args.schritt, args.schluessel, args.quelle)
    except (RuntimeError, ValueError, OSError) as fehler:
        print(f"FEHLER: {fehler}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
