"""Ferndiagnose des Gateways: macht aus den Dateien des Host-Dienstes die Felder `rechner`, `diagnose` und `startbericht`
der Geraetenachrichten. Quellen (alle unter dem Host-Ordner, vom Host-Dienst geschrieben, vom Container nur gelesen):
`wlan/diag-wlan.json` (WLAN-Zaehler und -Gruende), `diag-geraet.json` (LED-Muster, Zigbee-Stick, Netzweg) und
`diag-start.json` (Startgrund, Neustart-Zaehler, boot_id des Boots, der sie schrieb).

Die Ferndiagnose ist nachrangig und darf nie etwas stoeren: jeder Fehler (Datei fehlt, kaputt, zu gross, kein
gewoehnliches File, unlesbar, fremder Wert) laesst nur das betroffene Feld weg bzw. macht einen Code zu `unbekannt`.
Zaehler saettigen an den Obergrenzen des Vertrags. Geloggt wird je Datei und Fehlerart einmal, nie ein Wert.

Der Startbericht gilt nur fuer den eigenen Boot: `diag-start.json` traegt die boot_id seines Boots, stimmt sie nicht mit
der des laufenden Kernels ueberein (oder ist eine der beiden unbekannt), gibt es keinen Startbericht. Die Phasen des
Starts liefert der Host noch nicht: die Liste ist leer (der Server verlangt das Feld). `rechner` traegt nur `neustarts`."""
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

from smartheat_core import dateien
from smartheat_device import wire

logger = logging.getLogger(__name__)

WLAN_DATEI = "wlan/diag-wlan.json"
GERAET_DATEI = "diag-geraet.json"
START_DATEI = "diag-start.json"
MAX_BYTES = 8192  # die Dateien sind wenige hundert Byte gross; mehr ist nicht von uns
BOOT_ID_DATEI = Path("/proc/sys/kernel/random/boot_id")
UNBEKANNT = "unbekannt"
ZAEHLER_WLAN = ("wlan_versuche", "wlan_fehlschlaege", "wlan_anstoesse", "hotspot_oeffnungen")
CODES_WLAN = ("wlan_grund", "hotspot_grund")
CODES_GERAET = ("led", "stick", "netzweg")


def boot_id_lesen(datei: Path = BOOT_ID_DATEI) -> str | None:
    """boot_id des laufenden Kernels (im Container dieselbe wie am Host); None, wenn sie nicht lesbar ist."""
    try:
        text = datei.read_text().strip()
    except (OSError, ValueError):
        return None
    return text or None


def _ganzzahl(wert: object) -> bool:
    return isinstance(wert, int) and not isinstance(wert, bool) and wert >= 0


class Ferndiagnose:
    def __init__(self, host_dir: Path, *, boot_id: Callable[[], str | None] = boot_id_lesen,
                 merker: Path | None = None) -> None:
        self._host_dir = host_dir
        self._boot_id = boot_id
        self._merker = merker  # im beschreibbaren, neustartfesten Datenordner der Laufzeit (nicht im Host-Ordner)
        self._gewarnt: set[tuple[str, str]] = set()  # (Datei, Fehlerart): je Paar einmal loggen (der Takt ruft jede Sekunde)

    def _warnen(self, datei: str, art: str) -> None:
        if (datei, art) not in self._gewarnt:
            self._gewarnt.add((datei, art))
            logger.warning("Ferndiagnose: %s nicht verwertbar (%s)", datei, art)

    def _lesen(self, datei: str) -> dict | None:
        """Inhalt als Objekt oder None: fehlende Datei still, alles andere (Fehlerart geloggt) ebenso None."""
        pfad = self._host_dir / datei
        try:
            fd = os.open(pfad, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as fehler:
            self._warnen(datei, type(fehler).__name__)
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                self._warnen(datei, "kein_file")
                return None
            roh = os.read(fd, MAX_BYTES + 1)
            if len(roh) > MAX_BYTES:
                self._warnen(datei, "zu_gross")
                return None
            inhalt = json.loads(roh)
        except (OSError, ValueError, RecursionError) as fehler:  # (Unicode-/JSON-)DecodeError sind ValueError
            self._warnen(datei, type(fehler).__name__)
            return None
        finally:
            os.close(fd)
        if not isinstance(inhalt, dict):
            self._warnen(datei, "kein_objekt")
            return None
        return inhalt

    def _code(self, inhalt: dict, feld: str) -> str:
        wert = inhalt[feld]
        return wert if isinstance(wert, str) and wert in wire.DIAGNOSE_CODES[feld] else UNBEKANNT

    def diagnose(self) -> dict | None:
        """status.diagnose aus den WLAN- und Geraetedateien; None, wenn keine Angabe gelesen werden konnte."""
        werte: dict = {}
        wlan = self._lesen(WLAN_DATEI)
        if wlan is not None:
            for feld in ZAEHLER_WLAN:
                if feld in wlan and _ganzzahl(wlan[feld]):
                    werte[feld] = min(wlan[feld], wire.DIAGNOSE_ZAEHLER_MAX[feld])
            for feld in CODES_WLAN:
                if feld in wlan:
                    werte[feld] = self._code(wlan, feld)  # der Host-Code uebernahme_fehler steht nicht im Vertrag
        geraet = self._lesen(GERAET_DATEI)
        if geraet is not None:
            for feld in CODES_GERAET:
                if feld in geraet:
                    werte[feld] = self._code(geraet, feld)
        # in der Reihenfolge des Vertrags
        return {feld: werte[feld] for feld in wire.DIAGNOSE_FIELDS if feld in werte} or None

    def rechner(self) -> dict | None:
        """status.rechner: nur `neustarts` (Zaehler seit dem Bespielen); Platz, Temperatur, Unterspannung und Leiter
        liefert der Host noch nicht. Die Zaehlung gilt auch, wenn die Datei von einem frueheren Boot stammt."""
        start = self._lesen(START_DATEI)
        if start is None or not _ganzzahl(start.get("neustarts")):
            return None
        return {"neustarts": min(start["neustarts"], wire.RECHNER_NEUSTARTS_MAX)}

    def _gemerkt(self) -> str | None:
        """boot_id aus dem Merker; fehlend, kaputt oder unlesbar gilt als nicht gesendet (lieber doppelt als nie)."""
        if self._merker is None:
            return None
        try:
            inhalt = json.loads(self._merker.read_text())
        except (OSError, ValueError, RecursionError):
            return None
        boot = inhalt.get("boot") if isinstance(inhalt, dict) else None
        return boot if isinstance(boot, str) else None

    def startbericht_gesendet(self) -> None:
        """Ein hello mit startbericht ging hinaus: die boot_id des Kernels im Merker festhalten (atomar), damit ein
        Neustart nur der Laufzeit den Bericht nicht erneut sendet. Scheitert das, bleibt es bei Neusenden (einmal geloggt)."""
        if self._merker is None:
            return
        try:
            eigene = self._boot_id()
            if eigene:
                dateien.schreiben_json(self._merker, {"boot": eigene}, modus=dateien.PRIVAT)
        except Exception as fehler:  # noqa: BLE001 - nachrangig: nur der Typ wird geloggt
            self._warnen("startbericht_merker", type(fehler).__name__)

    def startbericht(self) -> dict | None:
        """hello.startbericht des laufenden Starts: Startgrund aus `diag-start.json`, wenn sie von diesem Boot ist."""
        start = self._lesen(START_DATEI)
        if start is None:
            return None
        try:
            eigene = self._boot_id()
        except Exception as fehler:  # noqa: BLE001 - nachrangig: nur der Typ wird geloggt
            self._warnen("boot_id", type(fehler).__name__)
            return None
        boot = start.get("boot")
        if not eigene or not isinstance(boot, str) or boot != eigene:
            return None
        if self._gemerkt() == eigene:  # in diesem Kernel-Boot schon gesendet (auch von einer frueheren Laufzeit)
            return None
        grund = start.get("start_grund")
        return {"phasen": [], "start_grund": grund if isinstance(grund, str) and grund in wire.START_GRUENDE else UNBEKANNT}
