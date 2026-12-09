"""Docker-Neuanlauf: gibt docker.service nach den Startversuchen auf (OnFailure=), versucht es smartheat-dockerneuanlauf
nach der Heilung des Speichers noch hoechstens `HOECHSTENS`-mal je Boot. Ohne ihn bliebe Docker nach einem Fehlschlag, den
die Heilung nicht behebt (oder nicht anfasst), bis zum naechsten Boot aus, und mit ihm der ganze Stack.
Der Zaehler liegt in /run (RuntimeDirectory mit Preserve): ein Neustart des Geraets beginnt bei null. Er steht vor dem Start;
ein unlesbarer Zaehler gilt als ausgeschoepft (lieber kein Versuch als ein endloser Kreis). Laeuft Docker oder startet es
gerade, geschieht nichts und nichts wird gezaehlt."""
import logging
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from smartheat_core import dateien

logger = logging.getLogger(__name__)

HOECHSTENS = 3
VERZEICHNIS = Path("/run/smartheat-dockerneuanlauf")
_LAEUFT = frozenset({"active", "activating", "reloading", "deactivating"})
_GRENZE = 1000  # was darueber steht, ist kein Zaehler dieses Moduls


def _zustand(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """ActiveState von docker.service (`systemctl show`); jeder Lesefehler ist "unbekannt"."""
    try:
        ergebnis = run(["systemctl", "show", "docker.service", "-p", "ActiveState", "--value"], capture_output=True,
                       text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unbekannt"
    return (ergebnis.stdout or "").strip() or "unbekannt"


def _systemctl(*args: str) -> None:
    ergebnis = subprocess.run(["systemctl", *args], check=False)
    if ergebnis.returncode != 0:
        logger.warning("systemctl %s endete mit %d", " ".join(args), ergebnis.returncode)


def _versuche(datei: Path) -> int:
    """Bisherige Versuche; fehlt die Datei, 0; unlesbar oder ausserhalb des Bereichs, HOECHSTENS."""
    try:
        text = datei.read_text()
    except FileNotFoundError:
        return 0
    except OSError:
        return HOECHSTENS
    try:
        zahl = int(text.strip())
    except ValueError:
        return HOECHSTENS
    return zahl if 0 <= zahl < _GRENZE else HOECHSTENS


def neuanlauf(verzeichnis: Path = VERZEICHNIS, *, zustand: Callable[[], str] = _zustand,
              systemctl: Callable[..., None] = _systemctl) -> bool:
    """True, wenn ein Neustart von Docker angestossen wurde."""
    aktuell = zustand()
    if aktuell in _LAEUFT:
        logger.info("Docker-Neuanlauf: docker.service ist %s, nichts zu tun", aktuell)
        return False
    datei = verzeichnis / "versuche"
    bisher = _versuche(datei)
    if bisher >= HOECHSTENS:
        logger.warning("Docker-Neuanlauf: %d Versuche in diesem Boot, kein weiterer", HOECHSTENS)
        return False
    dateien.schreiben_text(datei, f"{bisher + 1}\n", modus=dateien.LESBAR)
    logger.warning("Docker-Neuanlauf %d von %d: docker.service ist %s", bisher + 1, HOECHSTENS, aktuell)
    systemctl("reset-failed", "docker.service")
    systemctl("--no-block", "start", "docker.service")
    return True


def main() -> None:  # pragma: no cover - systemd-Einstieg
    logging.basicConfig(level=logging.INFO)
    neuanlauf()
    sys.exit(0)


if __name__ == "__main__":
    main()
