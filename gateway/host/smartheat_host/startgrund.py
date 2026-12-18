"""Start des Geraets: dauerhafter Zaehler `neustarts`, Merker des geordneten Herunterfahrens und `start_grund`.

Ablage unter SHG_ROOT/host (alles 0644, nur Beobachtung: ein Fehler hier darf den Start nie aufhalten):
- `diag-start.json` `{"start_grund", "neustarts", "boot"}`, geschrieben von der Ablage (`firstboot ablage`) einmal je Boot;
  `boot` ist die boot_id des erfassenden Boots, damit ein Leser die Datei eines fremden Boots verwirft;
- `neustarts` mit `"<n> <boot_id>\\n"` und `neustarts.vorher` mit der letzten guten Fassung davor;
- `herunterfahren` mit `"<boot_id>\\n"`, geschrieben von der Unit `smartheat-herunterfahren` beim geordneten Herunterfahren.

Der Zaehler zaehlt jeden Boot einmal (die Ablage wiederholt sich nach einem Fehlschlag; derselbe Boot ist kein neuer Start)
und saettigt bei GRENZE_NEUSTARTS (das Maximum des Servers). Ist die Hauptdatei defekt, gilt die letzte gute Fassung plus
zwei (der verlorene Start und dieser); sind beide unbrauchbar, die Obergrenze; fehlen beide, beginnt er bei null.
Zaehler und Merker werden nur ueber `lesen` gelesen (Symlink, FIFO, Nicht-Datei oder mehr als 256 Byte gelten als defekt).

Der Grund wird in dieser Reihenfolge bestimmt: `update`, wenn der Updater beim Start eine Phase hinterliess, die seinen
Neustart belegt (`installiert`: gespeichert unmittelbar vor dem Neustart mit tryboot; `zurueck`: unmittelbar vor mark-bad
und Neustart). `probestart` und `bestaetigt` sind Phasen eines laufenden Updaters: ein Start, der sie noch vorfindet, ist
nicht seiner (Stromschnitt) und bleibt `ungeordnet`. Sonst der Merker: `geordnet` nur, wenn seine boot_id die des zuletzt
gezaehlten Boots ist (zweites Feld von `neustarts`); fehlt der Merker oder ist er leer, defekt, aelter oder fremd, oder ist
`neustarts` fehlend oder defekt, ist der Start `ungeordnet`. Ein liegengebliebener Merker ist damit harmlos.

Ablauf: Merker lesen, Grund bestimmen, Zaehler und Diagnose schreiben, erst danach den Merker best effort loeschen (ein
Loeschfehler aendert den Grund nicht). Scheitert das Schreiben der Zaehler oder fehlt die boot_id, bleibt nur
`{"start_grund": "unbekannt"}` ohne Zaehler. Eine alte `diag-start.json` wird vor der Auswertung entfernt, damit keine
Diagnose eines Vorgaengers stehen bleibt; scheiterte nur die Diagnose, holt der Wiederholungslauf desselben Boots sie nach,
ohne neu zu zaehlen. Die uebrigen Codes (`strom`, `waechter_hw`, `absturz`, `laufzeit`) gehoeren dem Server bzw. spaeteren
Quellen und sind hier nur zugelassen.

Bekannte Grenzen: Bei schreibgeschuetztem Datentraeger bleiben Zaehler und Merker stehen, der uebernaechste Start kann dann
`geordnet` melden. Endet ein Start nach einem geordneten Herunterfahren schon vor der Ablage (Stromschnitt in den ersten
Sekunden), wird er nicht gezaehlt, und der Folgestart meldet `geordnet`. Ein Stopp des @ROOT@-Mounts zur Laufzeit stoppt
die Unit mit und schreibt einen Merker mitten im Boot."""
import contextlib
import logging
import os
import re
import sys
from pathlib import Path

from smartheat_core import dateien

from smartheat_host import lesen

logger = logging.getLogger(__name__)

START_GRUENDE = frozenset({"strom", "ungeordnet", "geordnet", "update", "waechter_hw", "absturz", "laufzeit", "unbekannt"})
GRENZE_NEUSTARTS = 1_000_000  # Server-Maximum (Bereich des Feldes `neustarts`)
#: Updater-Phasen, die einen Neustart des Updaters belegen, der diesem Start vorausging
_UPDATE_PHASEN = ("installiert", "zurueck")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ZAEHLER = re.compile(rf"([0-9]{{1,7}}) ({_UUID})\n?")
_MERKER = re.compile(rf"({_UUID})\n?")
_MAX_BYTES = 256  # Zaehler, Merker und Diagnose sind winzig
_BOOT_ID_DATEI = Path("/proc/sys/kernel/random/boot_id")


def _boot_id() -> str:
    return _BOOT_ID_DATEI.read_text().strip()


def _zaehler_lesen(pfad: Path):
    """(n, boot_id) einer guten Fassung, "fehlt" oder "defekt"; Unsicheres (Symlink, FIFO, zu gross) ist defekt."""
    try:
        text = lesen.read_bytes(pfad, _MAX_BYTES).decode("ascii")
    except FileNotFoundError:
        return "fehlt"
    except (OSError, ValueError):
        return "defekt"
    treffer = _ZAEHLER.fullmatch(text)
    if treffer is None or int(treffer.group(1)) > GRENZE_NEUSTARTS:
        return "defekt"
    return int(treffer.group(1)), treffer.group(2)


def _zaehlen(host: Path, boot: str):
    """(Stand, letzte gute Fassung zum Ablegen oder None, Boot davor oder None, schon gezaehlt). Der Boot davor ist der
    zuletzt gezaehlte Boot, gegen den der Merker gilt; unbekannt, wenn `neustarts` fehlt oder defekt ist."""
    haupt, vorher = _zaehler_lesen(host / "neustarts"), _zaehler_lesen(host / "neustarts.vorher")
    if isinstance(haupt, tuple):
        if haupt[1] == boot:  # schon gezaehlt: der Boot davor steht in der Fassung, die dieser Boot ablegte
            davor = vorher[1] if isinstance(vorher, tuple) and vorher[0] + 1 == haupt[0] else None
            return haupt[0], None, davor, True
        return min(haupt[0] + 1, GRENZE_NEUSTARTS), haupt, haupt[1], False
    if haupt == "fehlt" and vorher == "fehlt":
        return 1, None, None, False
    if isinstance(vorher, tuple):
        return min(vorher[0] + 2, GRENZE_NEUSTARTS), None, None, False
    return GRENZE_NEUSTARTS, None, None, False


def _update_phase(root: Path) -> bool:
    from smartheat_host import updater  # erst hier: die Unit beim Herunterfahren braucht ihn nicht
    try:
        system = updater.State.load(root / "updater" / "state.json").system  # nur lesen
    except Exception:
        return False
    return isinstance(system, dict) and system.get("phase") in _UPDATE_PHASEN


def _merker_grund(pfad: Path, davor: str | None) -> str:
    """`geordnet`, wenn der Merker die boot_id des zuletzt gezaehlten Boots traegt, sonst `ungeordnet`. Liest nur."""
    if davor is None:
        return "ungeordnet"
    try:
        treffer = _MERKER.fullmatch(lesen.read_bytes(pfad, _MAX_BYTES).decode("ascii"))
    except (OSError, ValueError):
        return "ungeordnet"
    return "geordnet" if treffer is not None and treffer.group(1) == davor else "ungeordnet"


def _diag_boot(pfad: Path) -> str | None:
    """Die boot_id der vorhandenen Diagnose, None bei fehlender oder unbrauchbarer Datei."""
    try:
        diag = lesen.parse_json(lesen.read_bytes(pfad, _MAX_BYTES))
    except (OSError, ValueError):
        return None
    return diag.get("boot") if isinstance(diag, dict) else None


def erfassen(root: Path, *, boot: str | None = None) -> dict | None:
    """Zaehlt diesen Boot, wertet den Merker aus und schreibt `host/diag-start.json`. Gibt die Diagnose zurueck, bei einem
    Boot mit fertiger Diagnose None (nichts geaendert). Wirft nicht."""
    host = root / "host"
    try:
        boot = boot or _boot_id()
        diag, merker = host / "diag-start.json", host / "herunterfahren"
        if _diag_boot(diag) == boot:
            return None
        with contextlib.suppress(OSError):
            diag.unlink()  # keine Diagnose eines Vorgaengers stehen lassen, falls das Schreiben scheitert
        neustarts, gute, davor, gezaehlt = _zaehlen(host, boot)
        grund = _merker_grund(merker, davor)
        if _update_phase(root):
            grund = "update"
        if not gezaehlt:
            if gute is not None:
                dateien.schreiben_text(host / "neustarts.vorher", f"{gute[0]} {gute[1]}\n", modus=dateien.LESBAR)
            dateien.schreiben_text(host / "neustarts", f"{neustarts} {boot}\n", modus=dateien.LESBAR)
        ergebnis = {"start_grund": grund if grund in START_GRUENDE else "unbekannt", "neustarts": neustarts, "boot": boot}
        dateien.schreiben_json(diag, ergebnis, modus=dateien.LESBAR)
        with contextlib.suppress(OSError):
            merker.unlink()  # erst nach den Zaehlern; ein Rest ist harmlos (er gilt nur fuer den zuletzt gezaehlten Boot)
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
