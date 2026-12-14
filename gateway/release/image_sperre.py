"""Liest die Betriebsart des Gateways aus dem fertigen Image-Archiv eines Bundles: Das Release-Gate lehnt ein Bundle ab,
dessen Image nicht gesperrt ist, egal was der Quellbaum sagt (das Test-Image ohne Sperre entsteht per Bau-Argument im
Dockerfile und darf nie signiert werden).

Bedrohungsmodell: Das Gate faengt das Test-Image aus dem Bau-Argument und Unfaelle im Bau. Gegen einen boesartigen
Bau-Rechner ist es kein Beweis (Code ausserhalb `app/`, sitecustomize, `.pth`, Image-Config Env/Cmd/Entrypoint); dafuer
gilt der reproduzierbare Neubau (Repro-Arbeitspaket).

Gelesen wird die Datei `betriebsart.py` aus den Schichten jedes Images im Archiv (Index, Manifeste, Schichten als tar oder
tar+gzip, in Reihenfolge; Loesch-Markierungen beachtet; Herkunftsnachweise von buildx und Manifeste ohne Schichten uebersprungen).
Jeder Blob wird gegen seinen SHA-256-Digest geprueft, doppelte Eintraege gleichen Namens im Archiv lehnen es ab.
Das Literal wird nicht ausgefuehrt, sondern per `ast` gelesen: genau eine Zuweisung `GESPERRT = True` auf Modulebene,
sonst kein Schreibweg auf den Namen (dieselben Regeln wie fuer fremde Module, ausser dieser einen Zuweisung). Alles andere
ist abgelehnt.

Ueber die Betriebsart hinaus gilt fuer den ganzen Baum `app/` des fertigen Images (nach den Schichten und ihren
Loesch-Markierungen): kein anderes Python-Modul schreibt den Namen (Zuweisung, `global`, Attributzuweisung, Schluesselwort,
Zeichenkette `"GESPERRT"` etwa fuer `setattr`, Import unter diesem Namen, `import *`) und jedes Modul ist lesbar; mitgelieferte
`.pyc`/`.pyo` und Erweiterungsmodule (`.so`, `.pyd`) sind abgelehnt, weil sie das gelesene Literal umgehen koennten. Der Wert
wird nie durch Import oder Ausfuehren des Images geprueft: das Gate fuehrte sonst fremden Code aus. Dynamische Umgehungen, die
nur zur Laufzeit entstehen, erkennt eine statische Pruefung nicht; dafuer gelten Review und die Bau-Argument-Regel im Dockerfile.

Namensregel: Jeder Eintragsname (auch Loesch-Markierungen) muss nach Entfernen von `./` und `/` vorn seiner Normalform
entsprechen und ohne `..` auskommen, sonst ist das Image abgelehnt (ein Buildkit-Image hat solche Namen nie; das Entpacken
im Container legte sie auf denselben Pfad wie die Normalform). Der Wurzeleintrag ist als Ordner erlaubt, sonst abgelehnt;
eine Opaque-Markierung an der Wurzel ist immer abgelehnt. Globale PAX-Kopfzeilen und ein GNU-Langname zusammen mit PAX-`path`
am selben Eintrag sind abgelehnt (Laufzeiten lesen den Namen uneinheitlich). Im Hauptkopf muss das Groessenfeld aus Oktalziffern
mit Leerzeichen vorn und Leerzeichen oder NUL hinten bestehen; das Praefixfeld ist nur bei Magic `ustar\\0` und ohne STAR-Trailer
zugelassen (Python und Go lesen beides sonst verschieden). Eine Opaque-Markierung laesst die in derselben Schicht angelegten
Symlinks stehen, ein einzelnes `.wh.` entfernt sie.

Symlinks des ganzen Images werden ueber alle Schichten gefuehrt (Loesch-Markierungen entfernen sie). Ein Eintrag (auch eine
Loesch-Markierung), dessen Elternpfad einen Symlink enthaelt oder nicht bestimmbar ist (Schleife, Ausbruch aus der Wurzel),
ist abgelehnt, gleich wohin der Link zeigt: Schichten von Buildkit und Docker tragen nur kanonische Pfade (`usr/bin/x`, nie
`bin/x` bei `/bin` -> `usr/bin`); so sind alle gefuehrten Links kanonisch. Ein Hardlink braucht ein kanonisches Ziel ohne
Symlink im Elternpfad und darf nicht auf einen Symlink zeigen (die Laufzeit legte ihn sonst selbst als Symlink an).
Jede unerwartete Ausnahme beim Lesen gilt als Ablehnung."""
import ast
import gzip
import hashlib
import io
import json
import posixpath
import re
import tarfile
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

BETRIEBSART = "app/src/smartheat_gateway/betriebsart.py"
NAME = "GESPERRT"
BAUM = "app/"
BYTECODE = (".pyc", ".pyo")
ERWEITERUNGEN = (".so", ".pyd")
MAX_LINK_SCHRITTE = 40
PAKET = "app/src/smartheat_gateway/betriebsart"
INDEX_MEDIENTYPEN = {"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"}
MANIFEST_MEDIENTYPEN = {"application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"}
# PAX-Schluessel, die Python und Go gleich lesen; alles andere (GNU.sparse.*, Kommentare, Zeichensatz) ist abgelehnt.
PAX_SCHLUESSEL = {"path", "linkpath", "size", "uid", "gid", "uname", "gname", "mtime", "atime", "ctime"}
PAX_PRAEFIXE = ("SCHILY.xattr.",)


class SperreFehlt(Exception):
    pass


def _bereinigt(name: str) -> str:
    return name.removeprefix("./").lstrip("/")


def _blob(archiv: tarfile.TarFile, digest: str) -> bytes:
    algorithmus, _, hexwert = digest.partition(":")
    if algorithmus != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", hexwert):
        raise SperreFehlt(f"Digest {digest!r} ist kein sha256-Digest")
    try:
        datei = archiv.extractfile(f"blobs/{algorithmus}/{hexwert}")
    except KeyError:
        datei = None
    if datei is None:
        raise SperreFehlt(f"Blob {digest} fehlt im Image-Archiv")
    daten = datei.read()
    if hashlib.sha256(daten).hexdigest() != hexwert:
        raise SperreFehlt(f"Blob {digest}: Inhalt passt nicht zum SHA-256-Digest")
    return daten


def _ist_herkunftsnachweis(eintrag: dict) -> bool:
    """buildx-Herkunftsnachweis: Annotation `attestation-manifest` UND Plattform `unknown/unknown` zusammen."""
    plattform = eintrag.get("platform")
    return (eintrag.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"
            and isinstance(plattform, dict) and plattform.get("os") == "unknown" and plattform.get("architecture") == "unknown")


def _schichten(archiv: tarfile.TarFile, verweis: dict, gesehen: tuple[str, ...] = ()) -> list[list[str]]:
    """Je Image im Archiv die Digests seiner Schichten (Index: rekursiv; Manifest ohne Schichten: kein Image). `verweis` ist
    der Deskriptor (Digest, optional Medientyp). Die Art (Index oder Manifest) folgt dem Schluessel im Dokument; Medientyp
    von Verweis und Dokument muessen dazu passen, sonst startet die Laufzeit das Dokument womoeglich als das andere."""
    digest = verweis["digest"]
    if digest in gesehen:
        raise SperreFehlt("Image-Index verweist auf sich selbst")
    try:
        dokument = json.loads(_blob(archiv, digest))
    except ValueError:
        raise SperreFehlt(f"Blob {digest} ist kein JSON-Dokument") from None
    if not isinstance(dokument, dict):
        raise SperreFehlt(f"Blob {digest} ist kein Manifest")
    if "manifests" in dokument and "layers" in dokument:
        raise SperreFehlt(f"Dokument {digest} hat Schluessel `manifests` und `layers` zugleich: die Laufzeit kann es als das andere lesen")
    ist_index = "manifests" in dokument
    erlaubt = INDEX_MEDIENTYPEN if ist_index else MANIFEST_MEDIENTYPEN
    for medientyp in (verweis.get("mediaType"), dokument.get("mediaType")):
        if medientyp is not None and medientyp not in erlaubt:
            raise SperreFehlt(f"Dokument {digest}: Medientyp {medientyp!r} passt nicht zu einem {'Index' if ist_index else 'Manifest'}")
    if ist_index:
        bilder: list[list[str]] = []
        for eintrag in dokument["manifests"]:
            if _ist_herkunftsnachweis(eintrag):
                continue  # Herkunftsnachweise (SBOM, Provenienz) sind keine Image-Schichten
            bilder += _schichten(archiv, eintrag, (*gesehen, digest))
        return bilder
    return [[schicht["digest"] for schicht in dokument["layers"]]] if dokument.get("layers") else []


def _entpackt(daten: bytes) -> bytes:
    return gzip.decompress(daten) if daten[:2] == b"\x1f\x8b" else daten


def _kopfkette(daten: bytes, anfang: int) -> list[tuple[bytes, bytes]]:
    """Die Vorspann-Kopfbloecke (GNU `L`/`K`, PAX `x`/`g`) vor dem eigentlichen Eintrag, der bei `anfang` beginnt."""
    kette: list[tuple[bytes, bytes]] = []
    stelle = anfang
    while stelle + 512 <= len(daten):
        kopf = daten[stelle:stelle + 512]
        typ = kopf[156:157]
        if typ not in (b"L", b"K", b"x", b"g"):
            break
        groesse = int(kopf[124:136].rstrip(b"\0 ") or b"0", 8)
        kette.append((typ, daten[stelle + 512:stelle + 512 + groesse]))
        stelle += 512 + (groesse + 511) // 512 * 512
    return kette


def _pax_schluessel(inhalt: bytes) -> list[str]:
    """Die Schluessel eines PAX-Kopfes; jede Abweichung vom Format `<Laenge> <Schluessel>=<Wert>\\n` ist abgelehnt."""
    schluessel: list[str] = []
    stelle = 0
    while stelle < len(inhalt):
        laenge_text, leer, _ = inhalt[stelle:].partition(b" ")
        if not leer or not laenge_text.isdigit() or not 0 < int(laenge_text) <= len(inhalt) - stelle:
            raise SperreFehlt("PAX-Kopf ist nicht wohlgeformt: die Laufzeiten lesen ihn uneinheitlich")
        satz = inhalt[stelle:stelle + int(laenge_text)]
        name, gleich, _ = satz[len(laenge_text) + 1:].partition(b"=")
        if not gleich or not name or not satz.endswith(b"\n"):
            raise SperreFehlt("PAX-Kopf ist nicht wohlgeformt: die Laufzeiten lesen ihn uneinheitlich")
        schluessel.append(name.decode("utf-8"))
        stelle += int(laenge_text)
    return schluessel


def _pruefe_kopffelder(daten: bytes, eintrag: tarfile.TarInfo) -> None:
    """Felder des Hauptkopfes, die Python und Go verschieden lesen: Das Groessenfeld nur als Oktalziffern mit Leerzeichen vorn
    und Leerzeichen oder NUL hinten (Python schneidet am ersten NUL ab, Go trimmt fuehrende NUL); das Praefixfeld nur bei Magic
    `ustar\\0` und ohne STAR-Trailer (Python stellt es immer vor den Namen, Go nur bei USTAR, bei STAR nur 131 Byte)."""
    kopf = daten[eintrag.offset_data - 512:eintrag.offset_data]
    if len(kopf) != 512:
        raise SperreFehlt(f"Eintrag {eintrag.name!r}: Hauptkopf nicht lesbar")
    if not re.fullmatch(rb" *[0-7]*[ \0]*", kopf[124:136]):
        raise SperreFehlt(f"Eintrag {eintrag.name!r}: Groessenfeld nicht eindeutig lesbar: Python und Go lesen die Groesse verschieden")
    if kopf[508:512] == b"tar\0":
        raise SperreFehlt(f"Eintrag {eintrag.name!r}: STAR-Kopf: Python und Go lesen das Praefix verschieden")
    if kopf[257:263] != b"ustar\0" and kopf[345:500].strip(b"\0"):
        raise SperreFehlt(f"Eintrag {eintrag.name!r}: Praefixfeld ausserhalb von USTAR: Python liest es als Teil des Namens, Go nicht")


def _pruefe_namensquellen(daten: bytes, eintrag: tarfile.TarInfo) -> None:
    """Je Eintrag hoechstens ein Kopf je Art (GNU `L`, `K`, PAX `x`), nur PAX-Schluessel der Positivliste, kein Sparse und
    kein GNU-Langname zusammen mit PAX-path: Python und Go lesen sonst verschiedene Namen oder Inhalte."""
    if eintrag.type == tarfile.GNUTYPE_SPARSE or eintrag.sparse is not None:
        raise SperreFehlt(f"Eintrag {eintrag.name!r} ist ein Sparse-Eintrag: die Laufzeiten lesen Name und Inhalt uneinheitlich")
    kette = _kopfkette(daten, eintrag.offset)
    arten = Counter(typ for typ, _ in kette)
    if any(typ == b"g" for typ in arten):
        raise SperreFehlt("Schicht mit globalen PAX-Kopfzeilen: der Name oder Inhalt von Eintraegen waere nicht der des Images")
    if any(anzahl > 1 for anzahl in arten.values()):
        raise SperreFehlt(f"Eintrag {eintrag.name!r} hat mehrere Kopfbloecke gleicher Art: Python liest den ersten, Go den letzten")
    pax_namen = False
    for typ, inhalt in kette:
        if typ != b"x":
            continue
        for schluessel in _pax_schluessel(inhalt):
            if schluessel not in PAX_SCHLUESSEL and not schluessel.startswith(PAX_PRAEFIXE):
                raise SperreFehlt(f"Eintrag {eintrag.name!r}: PAX-Schluessel {schluessel!r} ist nicht zugelassen")
            pax_namen = pax_namen or schluessel in ("path", "linkpath")
    if (b"L" in arten or b"K" in arten) and pax_namen:
        raise SperreFehlt(f"Eintrag {eintrag.name!r} hat GNU-Langname und PAX-path zugleich: der Name waere nicht eindeutig")


def _relevant(name: str) -> bool:
    return name.startswith(BAUM) and (name.endswith((".py", *BYTECODE)) or name.lower().endswith(ERWEITERUNGEN))


def _unter_app(pfad: str) -> bool:
    return pfad == BAUM.rstrip("/") or pfad.startswith(BAUM)


def _aufloesen(pfad: str, links: Mapping[str, str]) -> str | None:
    """Pfad ohne Symlinks (alle Bestandteile aufgeloest); None bei Schleife oder Ausbruch aus der Wurzel."""
    ergebnis: list[str] = []
    rest = pfad.split("/")
    schritte = 0
    while rest:
        teil = rest.pop(0)
        if teil in ("", "."):
            continue
        if teil == "..":
            if not ergebnis:
                return None
            ergebnis.pop()
            continue
        ergebnis.append(teil)
        if "/".join(ergebnis) in links:
            schritte += 1
            if schritte > MAX_LINK_SCHRITTE:
                return None
            ziel = links["/".join(ergebnis)]
            ergebnis.pop()
            if ziel.startswith("/"):
                ergebnis = []
            rest = ziel.split("/") + rest
    return "/".join(ergebnis)


def _pruefe_symlinks(name: str, links: Mapping[str, str], ersetzt_link: bool) -> None:
    """Ein Eintrag (auch Whiteout und Opaque), dessen Elternpfad einen Symlink enthaelt oder nicht bestimmbar ist, lehnt das
    Image ab, gleich wohin der Link zeigt: Schichten von Buildkit und Docker sind Diffs des echten Dateisystems und tragen nur
    kanonische Pfade (`usr/bin/x`, nie `bin/x` bei `bin -> usr/bin`). So sind alle Schluessel in `links` kanonisch und die
    Aufloesung folgt keinem verlinkten Elternordner an der Sperre vorbei. Ein Eintrag, der einen Symlink ersetzt, darf keinen
    ersetzen, der nach `app/` oder ins Unbestimmte zeigt."""
    ordner = name.rpartition("/")[0]
    if ordner:
        eltern = _aufloesen(ordner, links)
        if eltern is None or eltern != ordner:
            raise SperreFehlt(f"Eintrag {name!r} liegt unter einem Symlink im Elternpfad: er waere im Container nicht der gelesene Pfad")
    if ersetzt_link and name in links:
        ziel = _aufloesen(name, links)
        if ziel is None or _unter_app(ziel):
            raise SperreFehlt(f"Eintrag {name!r} ersetzt einen Symlink, der nach {BAUM} oder ins Unbestimmte zeigt")


def _pruefe_hardlink_ziel(linkname: str, links: Mapping[str, str]) -> None:
    """containerd und moby legen einen Hardlink ohne Aufloesen des letzten Bestandteils an: zeigt er auf einen Symlink, wird
    der Eintrag selbst ein Symlink, den die Sperre nicht fuehrt. Das Ziel muss daher kanonisch sein, einen aufgeloesten
    Elternpfad haben und darf kein Symlink sein, gleich wohin dieser zeigt."""
    ziel = _bereinigt(linkname)
    if ziel in ("", ".") or posixpath.normpath(ziel) != ziel or ".." in ziel.split("/"):
        raise SperreFehlt(f"Hardlink-Ziel im Image nicht kanonisch: {linkname!r}: es koennte im Container auf einen anderen Pfad fallen")
    ordner = ziel.rpartition("/")[0]
    if ordner:
        eltern = _aufloesen(ordner, links)
        if eltern is None or eltern != ordner:
            raise SperreFehlt(f"Hardlink-Ziel {ziel!r} liegt unter einem Symlink im Elternpfad: es waere im Container nicht der gelesene Pfad")
    if ziel in links:
        raise SperreFehlt(f"Hardlink auf einen Symlink: {ziel!r}: der Eintrag wuerde im Container selbst ein Symlink")


def _baum_im_image(archiv: tarfile.TarFile, schichten: list[str]) -> dict[str, bytes]:
    """Python-Dateien, Bytecode und Erweiterungen unter `app/` des fertigen Images (Pfad -> Inhalt; ohne Inhalt bei
    Bytecode und Erweiterungen); fuehrt nebenbei die Symlinks des ganzen Images."""
    stand: dict[str, bytes] = {}
    links: dict[str, str] = {}
    for digest in schichten:
        daten = _entpackt(_blob(archiv, digest))
        with tarfile.open(fileobj=io.BytesIO(daten), mode="r:") as schicht:
            eigene: dict[str, bytes] = {}
            ersetzt: list[str] = []
            eigene_links: set[str] = set()  # in dieser Schicht angelegte Symlinks
            for eintrag in schicht:
                _pruefe_kopffelder(daten, eintrag)
                name = _bereinigt(eintrag.name)
                if name in ("", "."):
                    if not eintrag.isdir():
                        raise SperreFehlt(f"Wurzeleintrag der Schicht ist kein Ordner: {eintrag.name!r}: der gelesene Stand waere nicht der des Images")
                    continue
                if posixpath.normpath(name) != name or ".." in name.split("/"):
                    raise SperreFehlt(f"Name im Image nicht kanonisch: {eintrag.name!r}: er koennte im Container auf einen anderen Pfad fallen")
                _pruefe_namensquellen(daten, eintrag)
                ordner, _, datei = name.rpartition("/")
                if datei == ".wh..wh..opq" or datei.startswith(".wh."):
                    _pruefe_symlinks(name, links, False)
                    opaque = datei == ".wh..wh..opq"
                    if opaque:
                        ziel = ordner
                        if not ziel:  # Buildkit erzeugt das nie; Laufzeiten werten es uneinheitlich aus: geschlossen scheitern
                            raise SperreFehlt("Opaque-Markierung an der Wurzel des Images: der gelesene Stand waere nicht belastbar")
                    else:
                        ziel = f"{ordner}/{datei[4:]}" if ordner else datei[4:]
                    # Opaque laesst die in dieser Schicht angelegten Links stehen (containerd und moby behalten, was die Schicht
                    # selbst anlegt); ein einzelnes `.wh.` entfernt sie alle
                    for pfad in [p for p in links if (p.startswith(ziel + "/") and not (opaque and p in eigene_links))
                                 or (p == ziel and not opaque)]:
                        del links[pfad]
                    for pfad in [p for p in stand if p == ziel or p.startswith(ziel + "/")]:
                        del stand[pfad]
                    continue
                _pruefe_symlinks(name, links, not eintrag.issym())
                if eintrag.islnk():
                    _pruefe_hardlink_ziel(eintrag.linkname, links)
                # Links sofort nachfuehren, wie die Laufzeit die Eintraege der Reihe nach anlegt: ein veralteter Link darf
                # keinen echten, spaeter im selben Lauf angelegten verdecken
                if not eintrag.isdir():
                    for pfad in [p for p in links if p.startswith(name + "/")]:
                        del links[pfad]
                if eintrag.issym():
                    links[name] = eintrag.linkname
                    eigene_links.add(name)
                else:
                    links.pop(name, None)
                    eigene_links.discard(name)
                if name == PAKET or name.startswith(PAKET + "/"):
                    raise SperreFehlt(f"Paket {PAKET}/ im Image: es ginge beim Import der Datei {BETRIEBSART} vor: {name}")
                if name == BAUM.rstrip("/") or name.startswith(BAUM):
                    if eintrag.issym() or eintrag.islnk() or not (eintrag.isfile() or eintrag.isdir()):
                        raise SperreFehlt(f"Link oder Sondereintrag unter {BAUM}: {name}: der gelesene Stand waere nicht der des Images")
                    if eintrag.isdir():
                        stand.pop(name, None)  # ein Ordner ersetzt eine Datei gleichen Namens, Inhalt darunter bleibt
                    else:
                        ersetzt.append(name)  # eine Datei ersetzt Ordner und Datei gleichen Namens samt Inhalt
                        if _relevant(name):
                            gelesen = schicht.extractfile(eintrag)
                            eigene[name] = b"" if name.endswith(BYTECODE) or name.lower().endswith(ERWEITERUNGEN) else (gelesen.read() if gelesen else b"")
            if schicht.pax_headers:
                raise SperreFehlt("Schicht mit globalen PAX-Kopfzeilen: der Name oder Inhalt von Eintraegen waere nicht der des Images")
            for name in ersetzt:
                for pfad in [p for p in stand if p.startswith(name + "/")]:
                    del stand[pfad]
            if any(daten[schicht.offset:].strip(b"\0")):
                raise SperreFehlt("Schicht mit Rest nach dem letzten gelesenen Eintrag: Python liest den Rest nicht, Go womoeglich doch")
            stand.update(eigene)
    return stand


def _beschreibt(baum: ast.AST, erlaubt: ast.AST | None) -> bool:
    """Irgendein Schreibweg auf den Namen, ausser dem `erlaubt` genannten Knoten (der einen Zuweisung)."""
    for k in ast.walk(baum):
        if k is erlaubt:
            continue
        if isinstance(k, ast.Name | ast.Attribute) and not isinstance(k.ctx, ast.Load) and NAME in (getattr(k, "id", None), getattr(k, "attr", None)):
            return True
        if isinstance(k, ast.Constant) and k.value == NAME:
            return True
        if isinstance(k, ast.alias) and (k.asname == NAME or k.name == "*"):
            return True
        if isinstance(k, ast.Global | ast.Nonlocal) and NAME in k.names:
            return True
        if isinstance(k, ast.keyword) and k.arg == NAME:
            return True
        if isinstance(k, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler | ast.MatchAs | ast.MatchStar) \
                and getattr(k, "name", None) == NAME:
            return True
        if isinstance(k, ast.MatchMapping) and k.rest == NAME:
            return True
    return False


def _schreibt_sperre(quelle: bytes) -> bool:
    """Ein fremdes Modul beschreibt den Namen oder ist nicht lesbar (nicht lesbar zaehlt als Verstoss)."""
    try:
        baum = ast.parse(quelle)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return True
    return _beschreibt(baum, None)


def _ist_gesperrt(quelle: bytes) -> bool:
    try:
        baum = ast.parse(quelle)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    aliase = [a for k in ast.walk(baum) if isinstance(k, ast.Import | ast.ImportFrom) for a in k.names
              if NAME in (a.name, a.asname)]
    zuweisungen = [k for k in baum.body if isinstance(k, ast.Assign) and len(k.targets) == 1
                   and isinstance(k.targets[0], ast.Name) and k.targets[0].id == NAME]
    return (len(zuweisungen) == 1 and not aliase
            and isinstance(zuweisungen[0].value, ast.Constant) and zuweisungen[0].value.value is True
            and not _beschreibt(baum, zuweisungen[0].targets[0]))


def pruefe_sperre(archiv: Path) -> None:
    """Wirft `SperreFehlt`, wenn eines der Images im OCI-Archiv nicht mit `GESPERRT = True` gebaut wurde."""
    try:
        with tarfile.open(archiv, "r:") as tar:
            namen = Counter(posixpath.normpath(_bereinigt(m.name)) for m in tar.getmembers())
            doppelt = sorted(n for n, anzahl in namen.items() if anzahl > 1)
            if doppelt:
                raise SperreFehlt(f"Image-Archiv enthaelt den Eintrag doppelt: {doppelt[0]}")
            index = json.loads(_blob_der_wurzel(tar))
            bilder: list[list[str]] = []
            for eintrag in index["manifests"]:
                bilder += _schichten(tar, eintrag)
            if not bilder:
                raise SperreFehlt("das Image-Archiv enthaelt kein Image")
            for schichten in bilder:
                baum = _baum_im_image(tar, schichten)
                bytecode = sorted(p for p in baum if p.endswith(BYTECODE))
                if bytecode:
                    raise SperreFehlt(f"das Image liefert Bytecode unter {BAUM} mit (pyc/pyo): {bytecode[0]}")
                erweiterungen = sorted(p for p in baum if p.lower().endswith(ERWEITERUNGEN))
                if erweiterungen:
                    raise SperreFehlt(f"das Image liefert ein Erweiterungsmodul unter {BAUM} mit (so/pyd): {erweiterungen[0]}")
                fremde = sorted(p for p, q in baum.items() if p != BETRIEBSART and _schreibt_sperre(q))
                if fremde:
                    raise SperreFehlt(f"{fremde[0]} schreibt `{NAME}` oder ist nicht lesbar: die Sperre ist nicht belastbar")
                quelle = baum.get(BETRIEBSART)
                if quelle is None:
                    raise SperreFehlt(f"das Image enthaelt {BETRIEBSART} nicht: die Sperre ist nicht nachweisbar")
                if not _ist_gesperrt(quelle):
                    raise SperreFehlt(f"das Image ist nicht gesperrt: {BETRIEBSART} traegt nicht genau `{NAME} = True`")
    except SperreFehlt:
        raise
    except (tarfile.TarError, OSError, KeyError, ValueError, TypeError) as fehler:
        raise SperreFehlt(f"Image-Archiv nicht lesbar: {fehler}") from None
    except Exception as fehler:  # geschlossen scheitern: was das Gate nicht versteht, ist keine Freigabe
        raise SperreFehlt(f"unerwarteter Fehler beim Lesen des Image-Archivs: {type(fehler).__name__}") from None


def _blob_der_wurzel(tar: tarfile.TarFile) -> bytes:
    datei = tar.extractfile("index.json")
    if datei is None:
        raise SperreFehlt("index.json fehlt im Image-Archiv")
    return datei.read()
