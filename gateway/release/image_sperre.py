"""Liest die Betriebsart des Gateways aus dem fertigen Image-Archiv eines Bundles: Das Release-Gate lehnt ein Bundle ab,
dessen Image nicht gesperrt ist, egal was der Quellbaum sagt (das Test-Image ohne Sperre entsteht per Bau-Argument im
Dockerfile und darf nie signiert werden).

Gelesen wird die Datei `betriebsart.py` aus den Schichten jedes Images im Archiv (Index, Manifeste, Schichten als tar oder
tar+gzip, in Reihenfolge; Loesch-Markierungen beachtet; Herkunftsnachweise von buildx und Manifeste ohne Schichten uebersprungen).
Das Literal wird nicht ausgefuehrt, sondern per `ast` gelesen: genau eine Zuweisung `GESPERRT = True` auf Modulebene,
kein weiterer Schreibzugriff auf den Namen, kein Import unter diesem Namen. Alles andere ist abgelehnt.

Ueber die Betriebsart hinaus gilt fuer den ganzen Baum `app/` des fertigen Images (nach den Schichten und ihren
Loesch-Markierungen): kein anderes Python-Modul schreibt den Namen (Zuweisung, `global`, Attributzuweisung, Zeichenkette
`"GESPERRT"` etwa fuer `setattr`, Import unter diesem Namen) und jedes Modul ist lesbar; mitgelieferte `.pyc`/`.pyo` sind
abgelehnt, weil sie das gelesene Literal umgehen koennten. Der Wert wird nie durch Import oder Ausfuehren des Images geprueft:
das Gate fuehrte sonst fremden Code aus. Dynamische Umgehungen, die nur zur Laufzeit entstehen, erkennt eine statische Pruefung
nicht; dafuer gelten Review und die Bau-Argument-Regel im Dockerfile.

Namensregel: Jeder Eintragsname (auch Loesch-Markierungen) muss nach Entfernen von `./` und `/` vorn seiner Normalform
entsprechen und ohne `..` auskommen, sonst ist das Image abgelehnt (ein Buildkit-Image hat solche Namen nie; das Entpacken
im Container legte sie auf denselben Pfad wie die Normalform). Der Wurzeleintrag ist als Ordner erlaubt, sonst abgelehnt;
eine Opaque-Markierung an der Wurzel ist immer abgelehnt."""
import ast
import gzip
import io
import json
import posixpath
import tarfile
from pathlib import Path

BETRIEBSART = "app/src/smartheat_gateway/betriebsart.py"
NAME = "GESPERRT"
BAUM = "app/"
BYTECODE = (".pyc", ".pyo")


class SperreFehlt(Exception):
    pass


def _bereinigt(name: str) -> str:
    return name.removeprefix("./").lstrip("/")


def _blob(archiv: tarfile.TarFile, digest: str) -> bytes:
    algorithmus, _, hexwert = digest.partition(":")
    try:
        datei = archiv.extractfile(f"blobs/{algorithmus}/{hexwert}")
    except KeyError:
        datei = None
    if datei is None:
        raise SperreFehlt(f"Blob {digest} fehlt im Image-Archiv")
    return datei.read()


def _schichten(archiv: tarfile.TarFile, digest: str, gesehen: tuple[str, ...] = ()) -> list[list[str]]:
    """Je Image im Archiv die Digests seiner Schichten (Index: rekursiv; Manifest ohne Schichten: kein Image)."""
    if digest in gesehen:
        raise SperreFehlt("Image-Index verweist auf sich selbst")
    try:
        dokument = json.loads(_blob(archiv, digest))
    except ValueError:
        raise SperreFehlt(f"Blob {digest} ist kein JSON-Dokument") from None
    if not isinstance(dokument, dict):
        raise SperreFehlt(f"Blob {digest} ist kein Manifest")
    if "manifests" in dokument:
        bilder: list[list[str]] = []
        for eintrag in dokument["manifests"]:
            if eintrag.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest":
                continue  # Herkunftsnachweise (SBOM, Provenienz) sind keine Image-Schichten
            bilder += _schichten(archiv, eintrag["digest"], (*gesehen, digest))
        return bilder
    return [[schicht["digest"] for schicht in dokument["layers"]]] if dokument.get("layers") else []


def _schicht_tar(daten: bytes) -> tarfile.TarFile:
    if daten[:2] == b"\x1f\x8b":
        daten = gzip.decompress(daten)
    return tarfile.open(fileobj=io.BytesIO(daten), mode="r:")


def _relevant(name: str) -> bool:
    return name.startswith(BAUM) and name.endswith((".py", *BYTECODE))


def _baum_im_image(archiv: tarfile.TarFile, schichten: list[str]) -> dict[str, bytes]:
    """Python-Dateien und Bytecode unter `app/` des fertigen Images (Pfad -> Inhalt; Bytecode ohne Inhalt)."""
    stand: dict[str, bytes] = {}
    for digest in schichten:
        with _schicht_tar(_blob(archiv, digest)) as schicht:
            eigene: dict[str, bytes] = {}
            ersetzt: list[str] = []
            for eintrag in schicht:
                name = _bereinigt(eintrag.name)
                if name in ("", "."):
                    if not eintrag.isdir():
                        raise SperreFehlt(f"Wurzeleintrag der Schicht ist kein Ordner: {eintrag.name!r}: der gelesene Stand waere nicht der des Images")
                    continue
                if posixpath.normpath(name) != name or ".." in name.split("/"):
                    raise SperreFehlt(f"Name im Image nicht kanonisch: {eintrag.name!r}: er koennte im Container auf einen anderen Pfad fallen")
                ordner, _, datei = name.rpartition("/")
                if datei == ".wh..wh..opq":
                    ziel = ordner
                    if not ziel:  # Buildkit erzeugt das nie; Laufzeiten werten es uneinheitlich aus: geschlossen scheitern
                        raise SperreFehlt("Opaque-Markierung an der Wurzel des Images: der gelesene Stand waere nicht belastbar")
                elif datei.startswith(".wh."):
                    ziel = f"{ordner}/{datei[4:]}" if ordner else datei[4:]
                else:
                    if name == BAUM.rstrip("/") or name.startswith(BAUM):
                        if eintrag.issym() or eintrag.islnk() or not (eintrag.isfile() or eintrag.isdir()):
                            raise SperreFehlt(f"Link oder Sondereintrag unter {BAUM}: {name}: der gelesene Stand waere nicht der des Images")
                        if eintrag.isdir():
                            stand.pop(name, None)  # ein Ordner ersetzt eine Datei gleichen Namens, Inhalt darunter bleibt
                        else:
                            ersetzt.append(name)  # eine Datei ersetzt Ordner und Datei gleichen Namens samt Inhalt
                            if _relevant(name):
                                gelesen = schicht.extractfile(eintrag)
                                eigene[name] = b"" if name.endswith(BYTECODE) else (gelesen.read() if gelesen else b"")
                    continue
                for pfad in [p for p in stand if p == ziel or p.startswith(ziel + "/")]:
                    del stand[pfad]
            for name in ersetzt:
                for pfad in [p for p in stand if p.startswith(name + "/")]:
                    del stand[pfad]
            stand.update(eigene)
    return stand


def _schreibt_sperre(quelle: bytes) -> bool:
    """Ein fremdes Modul beschreibt den Namen oder ist nicht lesbar (nicht lesbar zaehlt als Verstoss)."""
    try:
        baum = ast.parse(quelle)
    except (SyntaxError, ValueError):
        return True
    for k in ast.walk(baum):
        if isinstance(k, ast.Name | ast.Attribute) and not isinstance(k.ctx, ast.Load) and NAME in (getattr(k, "id", None), getattr(k, "attr", None)):
            return True
        if isinstance(k, ast.Constant) and k.value == NAME:
            return True
        if isinstance(k, ast.alias) and k.asname == NAME:
            return True
        if isinstance(k, ast.Global | ast.Nonlocal) and NAME in k.names:
            return True
    return False


def _ist_gesperrt(quelle: bytes) -> bool:
    try:
        baum = ast.parse(quelle)
    except (SyntaxError, ValueError):
        return False
    schreibzugriffe = [k for k in ast.walk(baum) if isinstance(k, ast.Name) and k.id == NAME and not isinstance(k.ctx, ast.Load)]
    aliase = [a for k in ast.walk(baum) if isinstance(k, ast.Import | ast.ImportFrom) for a in k.names
              if NAME in (a.name, a.asname)]
    zuweisungen = [k for k in baum.body if isinstance(k, ast.Assign) and len(k.targets) == 1
                   and isinstance(k.targets[0], ast.Name) and k.targets[0].id == NAME]
    return (len(schreibzugriffe) == 1 and len(zuweisungen) == 1 and not aliase
            and isinstance(zuweisungen[0].value, ast.Constant) and zuweisungen[0].value.value is True)


def pruefe_sperre(archiv: Path) -> None:
    """Wirft `SperreFehlt`, wenn eines der Images im OCI-Archiv nicht mit `GESPERRT = True` gebaut wurde."""
    try:
        with tarfile.open(archiv, "r:") as tar:
            index = json.loads(_blob_der_wurzel(tar))
            bilder: list[list[str]] = []
            for eintrag in index["manifests"]:
                bilder += _schichten(tar, eintrag["digest"])
            if not bilder:
                raise SperreFehlt("das Image-Archiv enthaelt kein Image")
            for schichten in bilder:
                baum = _baum_im_image(tar, schichten)
                bytecode = sorted(p for p in baum if p.endswith(BYTECODE))
                if bytecode:
                    raise SperreFehlt(f"das Image liefert Bytecode unter {BAUM} mit (pyc/pyo): {bytecode[0]}")
                fremde = sorted(p for p, q in baum.items() if p != BETRIEBSART and _schreibt_sperre(q))
                if fremde:
                    raise SperreFehlt(f"{fremde[0]} schreibt `{NAME}` oder ist nicht lesbar: die Sperre ist nicht belastbar")
                quelle = baum.get(BETRIEBSART)
                if quelle is None:
                    raise SperreFehlt(f"das Image enthaelt {BETRIEBSART} nicht: die Sperre ist nicht nachweisbar")
                if not _ist_gesperrt(quelle):
                    raise SperreFehlt(f"das Image ist nicht gesperrt: {BETRIEBSART} traegt nicht genau `{NAME} = True`")
    except (tarfile.TarError, OSError, KeyError, ValueError, TypeError) as fehler:
        raise SperreFehlt(f"Image-Archiv nicht lesbar: {fehler}") from None


def _blob_der_wurzel(tar: tarfile.TarFile) -> bytes:
    datei = tar.extractfile("index.json")
    if datei is None:
        raise SperreFehlt("index.json fehlt im Image-Archiv")
    return datei.read()
