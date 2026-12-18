"""Hoststatus: schreibt alle 60 s SHG_ROOT/host/status.json mit Netz (Default-
Route), DNS (Host der Geraete-API aufloesbar, dazu `dns_fehler`: None, frist, aufloesung, fehler oder kein_host),
Zeitsynchronisation und Zeitstempel - die Felder, die die Diagnoseseite im Container runtime liest (HOST_FIELDS: netz,
dns, zeit_synchron; weitere Felder ignoriert sie). Dazu SHG_ROOT/host/diag-geraet.json mit `led` (Muster, das die LED
zeigen soll), `stick` und `netzweg`."""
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

from smartheat_core import dateien

from smartheat_host import diag, led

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


def diag_geraet(root: Path, *, route_file: Path = Path("/proc/net/route"), stick_pfad: Path = Path("/dev/zigbee"),
                wlan_datei: Path = led.WLAN_DATEI) -> dict:
    """Inhalt von host/diag-geraet.json: Muster der LED (`led.soll`), Zigbee-Stick (ok/fehlt/unbekannt) und Netzweg
    (kabel/wlan/unbekannt); nur feste Codes."""
    try:
        led_muster = led.soll(root, wlan_datei=wlan_datei)
    except (OSError, ValueError):
        led_muster = diag.UNBEKANNT
    return {"led": led_muster, "stick": _stick(stick_pfad), "netzweg": diag.netzweg(route_file)}


def write(path: Path, data: dict) -> None:
    """Atomar und 0644: der Dienst laeuft als root, die Laufzeit (uid 1000) liest die Datei. Ein Schreibfehler beendet den
    Dienst nicht (der naechste Takt versucht es wieder); geloggt wird nur der Typname, nie Pfad oder Meldung."""
    try:
        dateien.schreiben_json(path, data, modus=dateien.LESBAR)
    except OSError as fehler:
        log.warning("%s nicht geschrieben: %s", path.name, type(fehler).__name__)


def takt(root: Path, api_host: str | None) -> None:
    """Ein Durchlauf: erst status.json, dann die Diagnose. Die Diagnose ist nachrangig: jede Ausnahme in ihr (geloggt wird nur
    der Typname) laesst den Dienst und den naechsten status.json-Takt unberuehrt."""
    write(root / "host" / "status.json", collect(api_host=api_host))
    try:
        write(root / "host" / "diag-geraet.json", diag_geraet(root))
    except Exception as fehler:
        log.warning("diag-geraet.json nicht geschrieben: %s", type(fehler).__name__)


def main() -> None:  # pragma: no cover - systemd-Einstieg
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    api_host = urllib.parse.urlsplit(os.environ.get("SHG_DEVICE_API_URL", "")).hostname
    while True:
        takt(root, api_host)
        time.sleep(PERIOD_SECONDS)


if __name__ == "__main__":
    main()
