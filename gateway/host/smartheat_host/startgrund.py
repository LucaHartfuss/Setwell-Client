"""Start des Geraets: dauerhafter Zaehler `neustarts`, Merker des geordneten Herunterfahrens und `start_grund`.

Ablage unter SHG_ROOT/host (alles 0644, nur Beobachtung: ein Fehler hier darf den Start nie aufhalten):
- `diag-start.json` `{"start_grund", "neustarts"}`, geschrieben von der Ablage (`firstboot ablage`) einmal je Boot;
- `neustarts` mit `"<n> <boot_id>\\n"` und `neustarts.vorher` mit der letzten guten Fassung davor;
- `herunterfahren` mit `"<boot_id>\\n"`, geschrieben von der Unit `smartheat-herunterfahren` beim geordneten Herunterfahren.

Der Zaehler zaehlt jeden Boot einmal (die Ablage wiederholt sich nach einem Fehlschlag; derselbe Boot ist kein neuer Start)
und saettigt bei GRENZE_NEUSTARTS (das Maximum des Servers). Ist die Hauptdatei defekt, gilt die letzte gute Fassung plus
zwei (der verlorene Start und dieser); sind beide unbrauchbar, die Obergrenze; fehlen beide, beginnt er bei null.
Symlinks werden nicht gelesen.

Der Grund wird in dieser Reihenfolge bestimmt: `update`, wenn der Updater beim Start eine Phase hinterliess, die seinen
Neustart belegt (`installiert`: gespeichert unmittelbar vor dem Neustart mit tryboot; `zurueck`: unmittelbar vor mark-bad
und Neustart). `probestart` und `bestaetigt` sind Phasen eines laufenden Updaters: ein Start, der sie noch vorfindet, ist
nicht seiner (Stromschnitt) und bleibt `ungeordnet`. Sonst der Merker: lesen, loeschen, dann auswerten; ein gueltiger Merker
eines anderen Boots ist `geordnet`, ein leerer, defekter oder vom selben Boot stammender oder fehlender `ungeordnet`; scheitert
Lesen oder Loeschen, ist der Grund `unbekannt`. Ohne Merker wird nie `geordnet` geraten. Scheitert das Schreiben, bleibt nur
`{"start_grund": "unbekannt"}` ohne Zaehler. Die uebrigen Codes (`strom`, `waechter_hw`, `absturz`, `laufzeit`) gehoeren dem
Server bzw. spaeteren Quellen und sind hier nur zugelassen."""
import contextlib
import logging
import os
import re
import sys
from pathlib import Path

from smartheat_core import dateien

logger = logging.getLogger(__name__)

START_GRUENDE = frozenset({"strom", "ungeordnet", "geordnet", "update", "waechter_hw", "absturz", "laufzeit", "unbekannt"})
GRENZE_NEUSTARTS = 1_000_000  # Server-Maximum (Bereich des Feldes `neustarts`)
#: Updater-Phasen, die einen Neustart des Updaters belegen, der diesem Start vorausging
_UPDATE_PHASEN = ("installiert", "zurueck")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ZAEHLER = re.compile(rf"([0-9]{{1,7}}) ({_UUID})\n?")
_MERKER = re.compile(rf"({_UUID})\n?")
_BOOT_ID_DATEI = Path("/proc/sys/kernel/random/boot_id")


def _boot_id() -> str:
    return _BOOT_ID_DATEI.read_text().strip()


def _zaehler_lesen(pfad: Path):
    """(n, boot_id) einer guten Fassung, "fehlt" oder "defekt"; ein Symlink oder Unlesbares ist defekt."""
    try:
        fd = os.open(pfad, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "fehlt"
    except OSError:
        return "defekt"
    try:
        with os.fdopen(fd, "rb") as datei:
            text = datei.read(256).decode("ascii")
    except (OSError, ValueError):
        return "defekt"
    treffer = _ZAEHLER.fullmatch(text)
    if treffer is None or int(treffer.group(1)) > GRENZE_NEUSTARTS:
        return "defekt"
    return int(treffer.group(1)), treffer.group(2)


def _zaehlen(host: Path, boot: str):
    """(neuer Stand, letzte gute Fassung zum Ablegen oder None); None, wenn dieser Boot schon gezaehlt ist."""
    haupt, vorher = _zaehler_lesen(host / "neustarts"), _zaehler_lesen(host / "neustarts.vorher")
    if isinstance(haupt, tuple):
        if haupt[1] == boot:
            return None
        return min(haupt[0] + 1, GRENZE_NEUSTARTS), haupt
    if haupt == "fehlt" and vorher == "fehlt":
        return 1, None
    if isinstance(vorher, tuple):
        return min(vorher[0] + 2, GRENZE_NEUSTARTS), None
    return GRENZE_NEUSTARTS, None


def _update_phase(root: Path) -> bool:
    from smartheat_host import updater  # erst hier: die Unit beim Herunterfahren braucht ihn nicht
    try:
        system = updater.State.load(root / "updater" / "state.json").system  # nur lesen
    except Exception:
        return False
    return isinstance(system, dict) and system.get("phase") in _UPDATE_PHASEN


def _merker_auswerten(pfad: Path, boot: str) -> str:
    """Liest und loescht den Merker: `geordnet`, `ungeordnet` (fehlt, leer, defekt, selbes Boot) oder `unbekannt`."""
    try:
        inhalt = "" if pfad.is_symlink() else pfad.read_text(encoding="ascii")
    except FileNotFoundError:
        return "ungeordnet"
    except UnicodeDecodeError:
        inhalt = ""
    except OSError:
        with contextlib.suppress(OSError):
            pfad.unlink()
        return "unbekannt"
    try:
        pfad.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return "unbekannt"
    treffer = _MERKER.fullmatch(inhalt)
    return "geordnet" if treffer is not None and treffer.group(1) != boot else "ungeordnet"


def erfassen(root: Path, *, boot: str | None = None) -> dict | None:
    """Zaehlt diesen Boot, wertet den Merker aus und schreibt `host/diag-start.json`. Gibt die Diagnose zurueck, bei einem
    schon gezaehlten Boot None (nichts geaendert). Wirft nicht."""
    host = root / "host"
    try:
        boot = boot or _boot_id()
        zaehlen = _zaehlen(host, boot)
        if zaehlen is None:
            return None
        neustarts, gute = zaehlen
        grund = _merker_auswerten(host / "herunterfahren", boot)
        if _update_phase(root):
            grund = "update"
        if gute is not None:
            dateien.schreiben_text(host / "neustarts.vorher", f"{gute[0]} {gute[1]}\n", modus=dateien.LESBAR)
        dateien.schreiben_text(host / "neustarts", f"{neustarts} {boot}\n", modus=dateien.LESBAR)
        ergebnis = {"start_grund": grund if grund in START_GRUENDE else "unbekannt", "neustarts": neustarts}
        dateien.schreiben_json(host / "diag-start.json", ergebnis, modus=dateien.LESBAR)
        return ergebnis
    except Exception as fehler:  # Beobachtung: nie den Start aufhalten
        logger.warning("Start nicht erfasst (%s)", type(fehler).__name__)
        return {"start_grund": "unbekannt"}


def merker_schreiben(root: Path, *, boot: str | None = None) -> bool:
    """Legt den Merker des geordneten Herunterfahrens ab; False, wenn das nicht gelang."""
    try:
        dateien.schreiben_text(root / "host" / "herunterfahren", f"{boot or _boot_id()}\n", modus=dateien.LESBAR)
    except Exception as fehler:
        logger.warning("Merker des Herunterfahrens nicht geschrieben (%s)", type(fehler).__name__)
        return False
    return True


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    args = sys.argv[1:] if argv is None else argv
    if args != ["herunterfahren"]:
        print("Aufruf: python3 -m smartheat_host.startgrund herunterfahren", file=sys.stderr)
        sys.exit(2)
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    sys.exit(0 if merker_schreiben(root) else 1)


if __name__ == "__main__":
    main()
