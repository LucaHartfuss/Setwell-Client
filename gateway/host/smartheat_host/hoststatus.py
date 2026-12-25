"""Hoststatus: schreibt alle 60 s SHG_ROOT/host/status.json mit Netz (Default-
Route), DNS (Host der Geraete-API aufloesbar, dazu `dns_fehler`: None, frist, aufloesung, fehler oder kein_host),
Zeitsynchronisation und Zeitstempel - die Felder, die die Diagnoseseite im Container runtime liest (HOST_FIELDS: netz,
dns, zeit_synchron; weitere Felder ignoriert sie). Dazu SHG_ROOT/host/diag-geraet.json mit `led` (Muster, das die LED
zeigen soll), `stick`, `netzweg` und `rechner` (freier Platz, Temperatur, Unterspannung)."""
import logging
import os
import socket
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from smartheat_core import dateien

from smartheat_host import diag, led, startgrund

PERIOD_SECONDS = 60
log = logging.getLogger(__name__)


def _default_route(route_file: Path) -> bool:
    try:
        lines = route_file.read_text().splitlines()[1:]
    except OSError:
        return False
    return any(len(parts) > 2 and parts[1] == "00000000" for parts in (line.split() for line in lines))


def _timedatectl() -> bool | None:
    try:
        result = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() == "yes" if result.returncode == 0 else None


def _firewall() -> bool | None:
    """Zustand von smartheat-firewall.service: active -> True, failed -> False, alles andere (und ein Fehler beim Fragen) unbekannt."""
    try:
        result = subprocess.run(["systemctl", "show", "smartheat-firewall.service", "-p", "ActiveState", "--value"],
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    zustand = result.stdout.strip() if result.returncode == 0 else ""
    return {"active": True, "failed": False}.get(zustand)


class Aufloeser:
    """Ruft `resolve` in einem Daemon-Thread und wartet hoechstens `frist` Sekunden: ein haengender Resolver haelt den
    60-s-Takt nicht an (sonst blieb status.json stehen). Ueberschreitung -> TimeoutError (ein OSError); solange der
    Thread des vorigen Aufrufs noch haengt, startet kein weiterer."""

    def __init__(self, resolve: Callable, frist: float = 5.0) -> None:
        self._resolve = resolve
        self._frist = frist
        self._thread: threading.Thread | None = None

    def __call__(self, host: str, port: int):
        if self._thread is not None and self._thread.is_alive():
            raise TimeoutError("Aufloesung haengt noch")
        ergebnis: dict = {}

        def lauf() -> None:
            try:
                ergebnis["wert"] = self._resolve(host, port)
            except BaseException as fehler:  # noqa: BLE001 - wird im Aufrufer erneut geworfen
                ergebnis["fehler"] = fehler

        self._thread = threading.Thread(target=lauf, daemon=True, name="dns-aufloesung")
        self._thread.start()
        self._thread.join(self._frist)
        if self._thread.is_alive():
            raise TimeoutError("Aufloesung ueberschreitet die Frist")
        if "fehler" in ergebnis:
            raise ergebnis["fehler"]
        return ergebnis["wert"]


_AUFLOESER = Aufloeser(socket.getaddrinfo)


def collect(*, route_file: Path = Path("/proc/net/route"), resolve: Callable = _AUFLOESER,
            api_host: str | None, sync_flag: Path = Path("/run/systemd/timesync/synchronized"),
            timedatectl: Callable[[], bool | None] = _timedatectl,
            firewall: Callable[[], bool | None] = _firewall,
            now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> dict:
    dns = False
    dns_fehler: str | None = "kein_host"
    if api_host:
        dns_fehler = None
        try:
            dns = bool(resolve(api_host, 443))
        except TimeoutError:
            dns_fehler = "frist"
        except socket.gaierror:
            dns_fehler = "aufloesung"
        except OSError:
            dns_fehler = "fehler"
    synced = sync_flag.exists() or timedatectl() is True
    return {"netz": _default_route(route_file), "dns": dns, "dns_fehler": dns_fehler, "zeit_synchron": synced,
            "firewall": firewall(), "ts": now().isoformat()}


def _stick(pfad: Path) -> str:
    """Der Zigbee-Stick: `ok` (Geraetedatei da), `fehlt` (nicht da, auch ein Link ohne Ziel) oder `unbekannt` (Fragen scheitert)."""
    try:
        os.stat(pfad)
    except FileNotFoundError:
        return "fehlt"
    except OSError:
        return "unbekannt"
    return "ok"


THERMOZONE = Path("/sys/class/thermal/thermal_zone0/temp")
HWMON = Path("/sys/class/hwmon")


class Unterspannung:
    """Merker einer Unterspannung seit dem Start des Dienstes: einmal gesehen bleibt sie gesehen. Der Dienst haelt genau
    einen und reicht ihn jedem Takt; ohne Merker gilt nur der Wert des Takts."""

    def __init__(self) -> None:
        self.gesehen = False


def _lesen(pfad: Path) -> str | None:
    try:
        return pfad.read_text().strip()
    except (OSError, ValueError):
        return None


def _platz_frei_mib(root: Path, statvfs: Callable[[Path], Any]) -> int | None:
    try:
        werte = statvfs(root)
        return int(werte.f_bavail * werte.f_frsize // (1024 * 1024))
    except (OSError, ValueError, OverflowError, AttributeError):
        return None


def _temperatur_c(datei: Path) -> int | None:
    text = _lesen(datei)
    if text is None:
        return None
    try:
        return round(int(text) / 1000)  # die Zone liefert Milligrad
    except (ValueError, OverflowError):
        return None


def _unterspannung(hwmon: Path, merker: Unterspannung | None) -> bool | None:
    """Der Ordner mit `name` = `rpi_volt` wird ueber den Namen gesucht (die Nummer wechselt); `in0_lcrit_alarm` ist dort `1`
    bei Unterspannung. Eine Unterspannung bleibt im Merker; ohne lesbaren Alarm und ohne Merker fehlt das Feld."""
    aktuell: bool | None = None
    try:
        ordner = sorted(hwmon.iterdir())
    except OSError:
        ordner = []
    for kandidat in ordner:
        if _lesen(kandidat / "name") == "rpi_volt":
            aktuell = {"0": False, "1": True}.get(_lesen(kandidat / "in0_lcrit_alarm") or "")
            break
    if merker is None:
        return aktuell
    merker.gesehen = merker.gesehen or aktuell is True
    return True if merker.gesehen else aktuell


def _boot(boot_id: Callable[[], str]) -> str | None:
    try:
        return boot_id() or None
    except (OSError, ValueError):
        return None


def rechner(root: Path, *, temperatur_datei: Path = THERMOZONE, hwmon_ordner: Path = HWMON,
            merker: Unterspannung | None = None, statvfs: Callable[[Path], Any] = os.statvfs,
            boot_id: Callable[[], str] = startgrund._boot_id) -> dict:
    """Messwerte des Rechners; was sich nicht messen laesst, fehlt (jedes Feld einzeln). `platz_frei_mib`: freier Platz von
    SHG_ROOT fuer normale Nutzer, abgerundet. `temperatur_c`: Kernel-Thermozone, gerundet. `unterspannung`: Alarm des
    Spannungssensors `rpi_volt` seit dem Start des Dienstes (Merker); ein Einbruch zwischen zwei Takten kann fehlen.
    `boot`: boot_id des Boots, der gemessen hat (wie in `diag-start.json`); die Laufzeit verwirft die Messwerte eines
    anderen Boots, denn die Datei ueberlebt den Neustart. Faellt der Dienst im Betrieb aus, bleiben die Werte unerkannt
    alt: die Datei traegt keinen Zeitstempel."""
    werte = {"boot": _boot(boot_id), "platz_frei_mib": _platz_frei_mib(root, statvfs),
             "temperatur_c": _temperatur_c(temperatur_datei), "unterspannung": _unterspannung(hwmon_ordner, merker)}
    return {feld: wert for feld, wert in werte.items() if wert is not None}


def diag_geraet(root: Path, *, route_file: Path = Path("/proc/net/route"), stick_pfad: Path = Path("/dev/zigbee"),
                wlan_datei: Path = led.WLAN_DATEI, temperatur_datei: Path = THERMOZONE, hwmon_ordner: Path = HWMON,
                merker: Unterspannung | None = None, statvfs: Callable[[Path], Any] = os.statvfs,
                boot_id: Callable[[], str] = startgrund._boot_id) -> dict:
    """Inhalt von host/diag-geraet.json: Muster der LED (`led.soll`), Zigbee-Stick (ok/fehlt/unbekannt), Netzweg
    (kabel/wlan/unbekannt) und das Objekt `rechner` (nur die messbaren Felder, siehe `rechner`); sonst nur feste Codes."""
    try:
        led_muster = led.soll(root, wlan_datei=wlan_datei)
    except (OSError, ValueError):
        led_muster = diag.UNBEKANNT
    return {"led": led_muster, "stick": _stick(stick_pfad), "netzweg": diag.netzweg(route_file),
            "rechner": rechner(root, temperatur_datei=temperatur_datei, hwmon_ordner=hwmon_ordner, merker=merker,
                               statvfs=statvfs, boot_id=boot_id)}


def write(path: Path, data: dict) -> None:
    """Atomar und 0644: der Dienst laeuft als root, die Laufzeit (uid 1000) liest die Datei. Ein Schreibfehler beendet den
    Dienst nicht (der naechste Takt versucht es wieder); geloggt wird nur der Typname, nie Pfad oder Meldung."""
    try:
        dateien.schreiben_json(path, data, modus=dateien.LESBAR)
    except OSError as fehler:
        log.warning("%s nicht geschrieben: %s", path.name, type(fehler).__name__)


def takt(root: Path, api_host: str | None, merker: Unterspannung | None = None) -> None:
    """Ein Durchlauf: erst status.json, dann die Diagnose. Die Diagnose ist nachrangig: jede Ausnahme in ihr (geloggt wird nur
    der Typname) laesst den Dienst und den naechsten status.json-Takt unberuehrt. `merker` haelt die Unterspannung ueber
    die Takte."""
    write(root / "host" / "status.json", collect(api_host=api_host))
    try:
        write(root / "host" / "diag-geraet.json", diag_geraet(root, merker=merker))
    except Exception as fehler:
        log.warning("diag-geraet.json nicht geschrieben: %s", type(fehler).__name__)


def main() -> None:  # pragma: no cover - systemd-Einstieg
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    api_host = urllib.parse.urlsplit(os.environ.get("SHG_DEVICE_API_URL", "")).hostname
    merker = Unterspannung()
    while True:
        takt(root, api_host, merker)
        time.sleep(PERIOD_SECONDS)


if __name__ == "__main__":
    main()
