#!/usr/bin/env python3
"""Cache fuer teure, wiederholbare Bau-Schritte von release_lokal.sh (OCI-Archiv, CycloneDX-SBOM).

Aufruf:
  release_cache.py key [--repo ORDNER [--dockerfile DATEI]] [--extra TEXT]... [--datei DATEI]...   gibt den Schluessel (SHA-256, hex) aus
  release_cache.py pruefen --repo ORDNER --dockerfile DATEI   Exit 1, wenn ignorierte Dateien im Build-Kontext liegen
  release_cache.py hole CACHE SCHRITT SCHLUESSEL ZIEL     Exit 0 und "aus Cache: ..." auf stderr bei Treffer, sonst Exit 1
  release_cache.py ablegen CACHE SCHRITT SCHLUESSEL QUELLE

Der Schluessel deckt Commit, Diff gegen den Commit, Inhalt der unversionierten (nicht ignorierten) Dateien des Repos, die
Texte (`--extra`: Werkzeug-Versionen, Pins, Konfiguration) und den Inhalt der Dateien (`--datei`) ab. Mit `--dockerfile`
kommen alle Dateien hinzu, die der Bau sieht: jede Datei auf der Platte unter den COPY-Quellen des Dockerfiles, die die
Dockerfile.dockerignore nicht ausschliesst, auch git-ignorierte, mit Pfad, Dateimodus und Inhalt. Ausgeschlossenes
(`__pycache__`) ist nicht im Kontext und aendert nichts. Jedes Feld traegt Namen und Laenge, damit sich keine Felder
verschieben lassen.

Ein Treffer verlangt denselben Schluessel und eine passende Pruefsumme: die Datei wird in ein Temporaeres kopiert und beim
Kopieren geprueft, erst dann umbenannt. Jede Abweichung im Eintrag loescht ihn und gilt als Fehlschlag, nie als Treffer; ein
Fehler beim Ziel loescht ihn nicht. Die Pruefsumme schuetzt vor Beschaedigung (Plattenfehler, abgebrochener Lauf), nicht vor
jemandem, der in den Cache schreiben darf: der kann Datei und Pruefsumme gemeinsam ersetzen. Deshalb benutzt der Cache nur
Ordner, die dem aufrufenden Benutzer gehoeren und fuer andere nicht beschreibbar sind, und keine Symlinks. Signaturen,
Manifeste und alles mit Schluesseln gehoeren nie in den Cache; dieses Modul kennt sie nicht. Der Cache hat je Schritt
hoechstens BEHALTEN Eintraege (die zuletzt benutzten bleiben)."""
import argparse
import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BEHALTEN = 5
NEU_RESTE_ALTER = 3600
_SCHRITT = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SCHLUESSEL = re.compile(r"^[0-9a-f]{64}$")
_BLOCK = 1 << 20


class CacheUnsicher(OSError):
    """Der Cache-Ordner gehoert nicht dem aufrufenden Benutzer, ist fuer andere beschreibbar oder ein Symlink."""


class _EintragFehler(Exception):
    """Der Eintrag selbst ist beschaedigt oder manipuliert."""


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


# --- Build-Kontext: COPY-Quellen und Dockerfile.dockerignore -----------------------------------------------------------

def copy_quellen(dockerfile_text: str) -> list[str]:
    """Die Quellen der COPY-Zeilen aus dem Build-Kontext, relativ und normalisiert. Fortsetzungszeilen (`\\`) werden
    zusammengefuegt; was sich nicht sicher auswerten laesst (Wildcards, `--from`, ADD, Heredoc, JSON-Form), ist ein ValueError."""
    quellen: list[str] = []
    for zeile in _logische_zeilen(dockerfile_text):
        teile = zeile.split()
        if not teile or teile[0].upper() not in ("COPY", "ADD"):
            continue
        argumente = [t for t in teile[1:] if not t.startswith("--")]
        if (teile[0].upper() == "ADD" or any(t.startswith("--from") for t in teile[1:]) or len(argumente) < 2
                or any(a.startswith("[") or a.startswith("<<") or any(w in a for w in "*?[") for a in argumente)):
            raise ValueError(f"COPY-Zeile nicht auswertbar: {zeile!r}")
        quellen.extend(posixpath.normpath(q) for q in argumente[:-1])
    return quellen


def _logische_zeilen(text: str) -> list[str]:
    """Dockerfile-Zeilen mit zusammengefuegten Fortsetzungen; Kommentarzeilen innerhalb einer Fortsetzung entfallen."""
    ergebnis, offen = [], ""
    for zeile in text.splitlines():
        if offen and zeile.lstrip().startswith("#"):
            continue
        zeile = offen + zeile
        offen = ""
        if zeile.rstrip().endswith("\\"):
            offen = zeile.rstrip()[:-1] + " "
            continue
        ergebnis.append(zeile)
    if offen:
        ergebnis.append(offen)
    return ergebnis


def _muster_regex(muster: str) -> re.Pattern:
    """Dockerignore-Muster (wie filepath.Match, dazu `**`) als Regex ueber den ganzen Pfad."""
    aus, i = "", 0
    while i < len(muster):
        zeichen = muster[i]
        if muster.startswith("**", i):
            i += 2
            if muster.startswith("/", i):
                i += 1
                aus += "(?:.*/)?"
            else:
                aus += ".*"
            continue
        if zeichen == "*":
            aus += "[^/]*"
        elif zeichen == "?":
            aus += "[^/]"
        elif zeichen == "[" and (ende := muster.find("]", i + 2)) != -1:
            inhalt = muster[i + 1:ende]
            aus += "[" + ("^" + inhalt[1:] if inhalt[:1] in "!^" else inhalt).replace("\\", "\\\\") + "]"
            i = ende
        elif zeichen == "\\" and i + 1 < len(muster):
            i += 1
            aus += re.escape(muster[i])
        else:
            aus += re.escape(zeichen)
        i += 1
    return re.compile(aus)


class Ausschluss:
    """Auswertung einer .dockerignore wie BuildKit: der letzte passende Eintrag gilt; ein Muster trifft einen Pfad, wenn es
    ihn oder einen Elternordner trifft; `!muster` nimmt wieder auf."""

    def __init__(self, regeln: list[tuple[re.Pattern, bool]]):
        self._regeln = regeln

    @classmethod
    def aus_text(cls, text: str) -> "Ausschluss":
        regeln = []
        for zeile in text.splitlines():
            zeile = zeile.strip()
            if not zeile or zeile.startswith("#"):
                continue
            negation = zeile.startswith("!")
            muster = posixpath.normpath(zeile[1:].strip() if negation else zeile).lstrip("/")
            if muster in ("", "."):
                continue
            regeln.append((_muster_regex(muster), negation))
        return cls(regeln)

    def schliesst_aus(self, pfad: str) -> bool:
        teile = pfad.split("/")
        kandidaten = ["/".join(teile[:n]) for n in range(1, len(teile) + 1)]
        ausgeschlossen = False
        for regex, negation in self._regeln:
            if any(regex.fullmatch(k) for k in kandidaten):
                ausgeschlossen = not negation
        return ausgeschlossen


def _ausschluss_laden(repo: Path, dockerfile: Path) -> Ausschluss:
    """`<Dockerfile>.dockerignore` hat Vorrang vor `.dockerignore` an der Kontextwurzel (BuildKit)."""
    for kandidat in (Path(f"{dockerfile}.dockerignore"), Path(repo) / ".dockerignore"):
        if kandidat.is_file():
            return Ausschluss.aus_text(kandidat.read_text())
    return Ausschluss([])


def _kontext_dateien(repo: Path, dockerfile: Path) -> tuple[list[str], list[str]]:
    """Alle Dateien (und Symlinks) sowie alle leeren Verzeichnisse unter den COPY-Quellen, die der Bau sieht: auf der Platte,
    nicht nur in git."""
    repo, dockerfile = Path(repo), Path(dockerfile)
    ausschluss = _ausschluss_laden(repo, dockerfile)
    gefunden: set[str] = set()
    leer: set[str] = set()
    for quelle in copy_quellen(dockerfile.read_text()):
        wurzel = repo / quelle
        if wurzel.is_symlink() or wurzel.is_file():
            gefunden.add(quelle)
        elif wurzel.is_dir():
            for ordner, unterordner, dateien in os.walk(wurzel):
                rel = Path(ordner).relative_to(repo).as_posix()
                links = [d for d in unterordner if (Path(ordner) / d).is_symlink()]
                gefunden.update(f"{rel}/{name}" for name in (*dateien, *links))
                if not unterordner and not dateien:
                    leer.add(rel)
    return (sorted(pfad for pfad in gefunden if not ausschluss.schliesst_aus(pfad)),
            sorted(pfad for pfad in leer if not ausschluss.schliesst_aus(pfad)))


def ignorierte_im_kontext(repo: Path, dockerfile: Path) -> list[str]:
    """Git-ignorierte Dateien unter den COPY-Quellen, die die Dockerfile.dockerignore nicht ausschliesst: sie landen im Image."""
    repo, dockerfile = Path(repo), Path(dockerfile)
    ausschluss = _ausschluss_laden(repo, dockerfile)
    quellen = copy_quellen(dockerfile.read_text())
    roh = _git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").split(b"\0")
    treffer = (os.fsdecode(p) for p in roh if p)
    return sorted(p for p in treffer
                  if any(p == q or p.startswith(q + "/") for q in quellen) and not ausschluss.schliesst_aus(p))


def schluessel(repo: Path | None, extras: list[str], dateien: list[Path], dockerfile: Path | None = None) -> str:
    """SHA-256 ueber Repo-Stand (falls `repo`), Build-Kontext (falls `dockerfile`), Texte und Dateiinhalte."""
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
        if dockerfile is not None:
            dateien_im_kontext, leere_ordner = _kontext_dateien(repo, dockerfile)
            for rel in leere_ordner:
                _feld(hasher, "kontext-ordner", f"{rel}:{stat.S_IMODE((repo / rel).stat().st_mode):o}".encode())
            for rel in dateien_im_kontext:
                pfad = repo / rel
                if pfad.is_symlink():
                    _feld(hasher, "kontext", f"{rel}:link".encode())
                    _feld(hasher, "inhalt", os.readlink(pfad).encode())
                else:
                    _feld(hasher, "kontext", f"{rel}:{stat.S_IMODE(pfad.stat().st_mode):o}".encode())
                    _feld(hasher, "inhalt", _datei_hash(pfad).encode())
    for text in extras:
        _feld(hasher, "text", text.encode())
    for datei in dateien:
        _feld(hasher, "datei", _datei_hash(Path(datei)).encode())
    return hasher.hexdigest()


# --- Cache: Ordnerpruefung, Abruf, Ablage ------------------------------------------------------------------------------

def _eintrag(cache: Path, schritt: str, schluessel_hex: str) -> Path:
    if not _SCHRITT.fullmatch(schritt):
        raise ValueError(f"ungueltiger Schritt: {schritt!r}")
    if not _SCHLUESSEL.fullmatch(schluessel_hex):
        raise ValueError(f"ungueltiger Schluessel: {schluessel_hex!r}")
    return Path(cache) / schritt / schluessel_hex


def _ordner_pruefen(pfad: Path) -> bool:
    """False, wenn der Ordner fehlt; CacheUnsicher, wenn er ein Symlink ist, nicht dem aufrufenden Benutzer gehoert oder fuer
    Gruppe oder Andere beschreibbar ist."""
    try:
        info = os.lstat(pfad)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise CacheUnsicher(f"{pfad} ist kein Ordner (oder ein Symlink)")
    if info.st_uid != os.geteuid():
        raise CacheUnsicher(f"{pfad} gehoert einem anderen Benutzer")
    if info.st_mode & 0o022:
        raise CacheUnsicher(f"{pfad} ist fuer Gruppe oder Andere beschreibbar (chmod go-w)")
    return True


def _verwerfen(eintrag: Path, grund: str) -> None:
    print(f"Cache-Eintrag {eintrag.parent.name} {eintrag.name[:12]} verworfen: {grund}", file=sys.stderr)
    if eintrag.is_symlink():
        eintrag.unlink(missing_ok=True)
    else:
        shutil.rmtree(eintrag, ignore_errors=True)


def _abbruch(eintrag: Path, grund: str) -> bool:
    _verwerfen(eintrag, grund)
    return False


def _regulaer_oeffnen(pfad: Path):
    """Oeffnet eine regulaere Datei zum Lesen; ein Symlink als Datei ist ein Fehler (kein Folgen)."""
    fd = os.open(pfad, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{pfad} ist keine regulaere Datei")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def _kopieren(quelle, ziel: Path, sha: str, groesse: int) -> None:
    """Kopiert `quelle` atomar nach `ziel` und prueft dabei Groesse und SHA-256. Fehler des Eintrags: `_EintragFehler`;
    Fehler am Ziel: OSError."""
    ziel.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=ziel.parent, prefix=f".{ziel.name}.cache-")
    try:
        hasher, gelesen = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as aus:
            # mkstemp legt 0600 an; ein frischer Bau schreibt 0666 abzueglich umask
            umask = os.umask(0)
            os.umask(umask)
            os.fchmod(aus.fileno(), 0o666 & ~umask)
            while True:
                try:
                    block = quelle.read(_BLOCK)
                except OSError as fehler:
                    raise _EintragFehler(f"nicht lesbar ({fehler})") from fehler
                if not block:
                    break
                aus.write(block)
                hasher.update(block)
                gelesen += len(block)
        if gelesen != groesse or hasher.hexdigest() != sha:
            raise _EintragFehler("Pruefsumme oder Groesse stimmt nicht")
        os.replace(temp, ziel)
        temp = ""
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)


def hole(cache: Path, schritt: str, schluessel_hex: str, ziel: Path) -> bool:
    """Kopiert den Eintrag nach `ziel`, wenn Schluessel, Groesse und Pruefsumme stimmen; sonst False. Ein beschaedigter Eintrag
    wird geloescht, ein unsicherer Cache-Ordner oder ein Fehler am Ziel nicht."""
    eintrag = _eintrag(cache, schritt, schluessel_hex)
    try:
        if not (_ordner_pruefen(Path(cache)) and _ordner_pruefen(Path(cache) / schritt)):
            return False
        info = os.lstat(eintrag)
    except FileNotFoundError:
        return False
    except CacheUnsicher as fehler:
        print(f"WARNUNG: Cache nicht benutzt: {fehler}", file=sys.stderr)
        return False
    if not stat.S_ISDIR(info.st_mode):
        return _abbruch(eintrag, "kein Ordner (Symlink?)")
    try:
        with _regulaer_oeffnen(eintrag / "meta.json") as meta_datei:
            meta = json.loads(meta_datei.read())
        if not isinstance(meta, dict) or meta.get("schluessel") != schluessel_hex:
            return _abbruch(eintrag, "Schluessel passt nicht")
        sha, groesse = meta.get("sha256"), meta.get("bytes")
        if not isinstance(sha, str) or not isinstance(groesse, int):
            return _abbruch(eintrag, "Angaben fehlen")
        quelle = _regulaer_oeffnen(eintrag / "datei")
    except (OSError, ValueError):
        return _abbruch(eintrag, "Eintrag unlesbar")
    try:
        with quelle:
            _kopieren(quelle, Path(ziel), sha, groesse)
    except _EintragFehler as fehler:
        return _abbruch(eintrag, str(fehler))
    except OSError as fehler:
        print(f"WARNUNG: Ziel {ziel} nicht beschreibbar ({fehler}); der Cache-Eintrag bleibt", file=sys.stderr)
        return False
    os.utime(eintrag)
    print(f"aus Cache: {schritt} ({schluessel_hex[:12]})", file=sys.stderr)
    return True


def _ordner_anlegen(pfad: Path) -> None:
    """Legt einen Cache-Ordner mit Modus 0700 an (oder prueft den vorhandenen); ein unsicherer loest CacheUnsicher aus."""
    pfad.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(pfad, 0o700)
    _ordner_pruefen(pfad)


def _neu_reste_raeumen(ordner: Path) -> None:
    """Entfernt `.neu-*` aelter als eine Stunde: Reste eines abgebrochenen Ablegens."""
    grenze = time.time() - NEU_RESTE_ALTER
    for rest in ordner.glob(".neu-*"):
        if rest.is_dir() and not rest.is_symlink() and rest.stat().st_mtime < grenze:
            shutil.rmtree(rest, ignore_errors=True)


def ablegen(cache: Path, schritt: str, schluessel_hex: str, quelle: Path) -> None:
    """Legt `quelle` unter dem Schluessel ab (atomar: Temp-Ordner, dann umbenennen) und raeumt alte Eintraege weg."""
    eintrag = _eintrag(cache, schritt, schluessel_hex)
    ordner = eintrag.parent
    _ordner_anlegen(Path(cache))
    _ordner_anlegen(ordner)
    _neu_reste_raeumen(ordner)
    temp = Path(tempfile.mkdtemp(dir=ordner, prefix=".neu-"))
    try:
        shutil.copyfile(quelle, temp / "datei")
        meta = dict(schluessel=schluessel_hex, sha256=_datei_hash(temp / "datei"), bytes=(temp / "datei").stat().st_size)
        (temp / "meta.json").write_text(json.dumps(meta))
        if eintrag.is_symlink():
            eintrag.unlink()
        elif eintrag.exists():
            shutil.rmtree(eintrag)
        os.replace(temp, eintrag)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    alt = sorted((p for p in ordner.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".") and p != eintrag),
                 key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for p in alt[BEHALTEN - 1:]:
        shutil.rmtree(p, ignore_errors=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    teil = parser.add_subparsers(dest="befehl", required=True)
    k = teil.add_parser("key")
    k.add_argument("--repo", type=Path)
    k.add_argument("--dockerfile", type=Path)
    k.add_argument("--extra", action="append", default=[])
    k.add_argument("--datei", action="append", default=[], type=Path)
    pr = teil.add_parser("pruefen")
    pr.add_argument("--repo", type=Path, required=True)
    pr.add_argument("--dockerfile", type=Path, required=True)
    for name, letztes in (("hole", "ziel"), ("ablegen", "quelle")):
        p = teil.add_parser(name)
        p.add_argument("cache", type=Path)
        p.add_argument("schritt")
        p.add_argument("schluessel")
        p.add_argument(letztes, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.befehl == "key":
            if args.dockerfile is not None and args.repo is None:
                parser.error("--dockerfile braucht --repo")
            print(schluessel(args.repo, args.extra, args.datei, args.dockerfile))
        elif args.befehl == "pruefen":
            treffer = ignorierte_im_kontext(args.repo, args.dockerfile)
            if treffer:
                quellen = sorted({q for q in copy_quellen(args.dockerfile.read_text())
                                  if any(p == q or p.startswith(q + "/") for p in treffer)})
                print("FEHLER: Git-ignorierte Dateien unter den COPY-Quellen des Images, die die Dockerfile.dockerignore nicht "
                      "ausschliesst (sie landeten im Release-Image):", file=sys.stderr)
                for p in treffer[:20]:
                    print(f"  {p}", file=sys.stderr)
                if len(treffer) > 20:
                    print(f"  ... und {len(treffer) - 20} weitere", file=sys.stderr)
                print("Aufraeumen: git -C {} clean -fdX -- {}".format(shlex.quote(str(args.repo)),
                                                                   " ".join(shlex.quote(q) for q in quellen)), file=sys.stderr)
                return 1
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
