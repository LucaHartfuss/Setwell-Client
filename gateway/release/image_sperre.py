"""Liest die Betriebsart des Gateways aus dem fertigen Image-Archiv eines Bundles: Das Release-Gate lehnt ein Bundle ab,
dessen Image nicht gesperrt ist, egal was der Quellbaum sagt (das Test-Image ohne Sperre entsteht per Bau-Argument im
Dockerfile und darf nie signiert werden).

Gelesen wird die Datei `betriebsart.py` aus den Schichten jedes Images im Archiv (Index, Manifeste, Schichten als tar oder
tar+gzip, in Reihenfolge; Loesch-Markierungen beachtet; Herkunftsnachweise von buildx und Manifeste ohne Schichten uebersprungen).
Das Literal wird nicht ausgefuehrt, sondern per `ast` gelesen: genau eine Zuweisung `GESPERRT = True` auf Modulebene,
kein weiterer Schreibzugriff auf den Namen, kein Import unter diesem Namen. Alles andere ist abgelehnt."""
import ast
import gzip
import io
import json
import tarfile
from pathlib import Path

BETRIEBSART = "app/src/smartheat_gateway/betriebsart.py"
NAME = "GESPERRT"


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


def _betriebsart_im_image(archiv: tarfile.TarFile, schichten: list[str]) -> bytes | None:
    inhalt: bytes | None = None
    for digest in schichten:
        with _schicht_tar(_blob(archiv, digest)) as schicht:
            eigene: dict[str, bytes] = {}
            for eintrag in schicht:
                name = _bereinigt(eintrag.name)
                ordner, _, datei = name.rpartition("/")
                if datei == ".wh..wh..opq":
                    ziel = ordner
                elif datei.startswith(".wh."):
                    ziel = f"{ordner}/{datei[4:]}" if ordner else datei[4:]
                else:
                    if name == BETRIEBSART and eintrag.isfile():
                        gelesen = schicht.extractfile(eintrag)
                        eigene[name] = gelesen.read() if gelesen else b""
                    continue
                if BETRIEBSART.startswith(ziel + "/") or ziel == BETRIEBSART:
                    inhalt = None
            inhalt = eigene.get(BETRIEBSART, inhalt)
    return inhalt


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
                quelle = _betriebsart_im_image(tar, schichten)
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
