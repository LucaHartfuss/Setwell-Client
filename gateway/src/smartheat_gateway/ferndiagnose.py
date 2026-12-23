"""Ferndiagnose des Gateways: macht aus den Dateien des Host-Dienstes die Felder `rechner`, `diagnose` und `startbericht`
der Geraetenachrichten. Quellen (alle unter dem Host-Ordner, vom Host-Dienst geschrieben, vom Container nur gelesen):
`wlan/diag-wlan.json` (WLAN-Zaehler und -Gruende), `diag-geraet.json` (LED-Muster, Zigbee-Stick, Netzweg und das Objekt `rechner` mit Platz, Temperatur, Unterspannung und der
boot_id des messenden Boots) und
`diag-start.json` (Startgrund, Neustart-Zaehler, boot_id des Boots, der sie schrieb) und `startphasen` (Phasen des
Starts mit Sekunden seit Boot). Dazu kommt der Stand, den `laufzeitstart` beim Start der Laufzeit erfasst hat.

Die Ferndiagnose ist nachrangig und darf nie etwas stoeren: jeder Fehler (Datei fehlt, kaputt, zu gross, kein
gewoehnliches File, unlesbar, fremder Wert) laesst nur das betroffene Feld weg bzw. macht einen Code zu `unbekannt`.
Zaehler saettigen an den Obergrenzen des Vertrags. Geloggt wird je Datei und Fehlerart einmal, nie ein Wert.

Der Startbericht des Geraetestarts gilt nur fuer den eigenen Boot: `diag-start.json` traegt die boot_id seines Boots,
stimmt sie nicht mit der des laufenden Kernels ueberein (oder ist eine der beiden unbekannt), gibt es ihn nicht. Er
traegt die Phasen aus `startphasen` (nur Namen des Vertrags, dazu die eigene Phase `laufzeit`; `heilung` und `register`
liefert der Host nicht). Startete nur die Laufzeit neu, sendet sie einen Bericht mit `start_grund` `laufzeit` ohne Phasen
(die des Geraetestarts waeren veraltet). `rechner` traegt `neustarts` (aus `diag-start.json`) sowie Platz, Temperatur und
Unterspannung aus dem Objekt `rechner` von `diag-geraet.json` (nur vom eigenen Boot); `leiter_stufe` liefert der Host nicht."""
import json
import logging
import math
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from smartheat_core import dateien
from smartheat_device import wire

if TYPE_CHECKING:
    from smartheat_gateway.laufzeitstart import LaufzeitStart

logger = logging.getLogger(__name__)

WLAN_DATEI = "wlan/diag-wlan.json"
GERAET_DATEI = "diag-geraet.json"
START_DATEI = "diag-start.json"
PHASEN_DATEI = "startphasen"
MAX_BYTES = 8192  # die Dateien sind wenige hundert Byte gross; mehr ist nicht von uns
BOOT_ID_DATEI = Path("/proc/sys/kernel/random/boot_id")
UNBEKANNT = "unbekannt"
ZAEHLER_WLAN = ("wlan_versuche", "wlan_fehlschlaege", "wlan_anstoesse", "hotspot_oeffnungen")
CODES_WLAN = ("wlan_grund", "hotspot_grund")
CODES_GERAET = ("led", "stick", "netzweg")
STICK_MAX_ALTER_S = 180  # der Host-Dienst schreibt `diag-geraet.json` jede Minute; aelter als drei Takte gilt nicht mehr


def boot_id_lesen(datei: Path = BOOT_ID_DATEI) -> str | None:
    """boot_id des laufenden Kernels (im Container dieselbe wie am Host); None, wenn sie nicht lesbar ist."""
    try:
        text = datei.read_text().strip()
    except (OSError, ValueError):
        return None
    return text or None


def _ganzzahl(wert: object) -> TypeGuard[int]:
    return isinstance(wert, int) and not isinstance(wert, bool) and wert >= 0


class LeseFehler(Exception):
    """Eine Datei ist nicht verwertbar; `art` benennt die Fehlerart (nie einen Wert) fuers Log."""

    def __init__(self, art: str) -> None:
        super().__init__(art)
        self.art = art


def roh_lesen(pfad: Path) -> bytes:
    """Inhalt einer gewoehnlichen Datei, ohne einem Symlink zu folgen und ohne an einem FIFO zu haengen, hoechstens
    MAX_BYTES. Eine fehlende Datei ist FileNotFoundError, jede andere Unbrauchbarkeit ein LeseFehler."""
    try:
        fd = os.open(pfad, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as fehler:
        raise LeseFehler(type(fehler).__name__) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LeseFehler("kein_file")
        roh = os.read(fd, MAX_BYTES + 1)
    except OSError as fehler:
        raise LeseFehler(type(fehler).__name__) from None
    finally:
        os.close(fd)
    if len(roh) > MAX_BYTES:
        raise LeseFehler("zu_gross")
    return roh


class Ferndiagnose:
    def __init__(self, host_dir: Path, *, boot_id: Callable[[], str | None] = boot_id_lesen,
                 merker: Path | None = None, laufzeit_start: "LaufzeitStart | None" = None,
                 jetzt: Callable[[], float] = time.time) -> None:
        self._host_dir = host_dir
        self._jetzt = jetzt  # Systemzeit, in der der Host-Dienst seine Dateien schreibt (Alter der Datei)
        self._boot_id = boot_id
        self._merker = merker  # im beschreibbaren, neustartfesten Datenordner der Laufzeit (nicht im Host-Ordner)
        self._laufzeit_start = laufzeit_start  # beim Start der Laufzeit erfasst; None = unbekannt
        self._gewarnt: set[tuple[str, str]] = set()  # (Datei, Fehlerart): je Paar einmal loggen (der Takt ruft jede Sekunde)

    def _warnen(self, datei: str, art: str) -> None:
        if (datei, art) not in self._gewarnt:
            self._gewarnt.add((datei, art))
            logger.warning("Ferndiagnose: %s nicht verwertbar (%s)", datei, art)

    def _lesen(self, datei: str) -> dict | None:
        """Inhalt als Objekt oder None: fehlende Datei still, alles andere (Fehlerart geloggt) ebenso None."""
        try:
            roh = roh_lesen(self._host_dir / datei)
        except FileNotFoundError:
            return None
        except LeseFehler as fehler:
            self._warnen(datei, fehler.art)
            return None
        try:
            inhalt = json.loads(roh)
        except (ValueError, RecursionError) as fehler:  # (Unicode-/JSON-)DecodeError sind ValueError
            self._warnen(datei, type(fehler).__name__)
            return None
        if not isinstance(inhalt, dict):
            self._warnen(datei, "kein_objekt")
            return None
        return inhalt

    def _code(self, inhalt: dict, feld: str) -> str:
        wert = inhalt[feld]
        return wert if isinstance(wert, str) and wert in wire.DIAGNOSE_CODES[feld] else UNBEKANNT

    def stick(self) -> str | None:
        """Der Zigbee-Stick laut Host (`ok`, `fehlt`, `unbekannt`), nur wenn `diag-geraet.json` frisch ist (hoechstens
        STICK_MAX_ALTER_S alt, nicht aus der Zukunft); sonst None. Die Datei traegt keinen Zeitstempel, es gilt ihre
        Aenderungszeit. Unlesbar, kaputt oder ohne Feld ebenfalls None, ein fremder Wert `unbekannt`."""
        try:
            alter = self._jetzt() - os.lstat(self._host_dir / GERAET_DATEI).st_mtime
        except OSError:
            return None
        if not 0 <= alter <= STICK_MAX_ALTER_S:
            return None
        geraet = self._lesen(GERAET_DATEI)
        if geraet is None or "stick" not in geraet:
            return None
        return self._code(geraet, "stick")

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
        starts = self._laufzeit_start.starts if self._laufzeit_start is not None else None
        if starts is not None:
            werte["laufzeit_starts"] = min(starts, wire.DIAGNOSE_ZAEHLER_MAX["laufzeit_starts"])
        # in der Reihenfolge des Vertrags
        return {feld: werte[feld] for feld in wire.DIAGNOSE_FIELDS if feld in werte} or None

    def _eigener_boot(self, boot: object) -> bool:
        """Stammt die Kennung aus dem laufenden Kernel-Boot? Unbekannt (auf einer Seite) gilt als nein."""
        try:
            eigene = self._boot_id()
        except Exception as fehler:  # noqa: BLE001 - nachrangig: nur der Typ wird geloggt
            self._warnen("boot_id", type(fehler).__name__)
            return False
        return bool(eigene) and isinstance(boot, str) and boot == eigene

    def rechner(self) -> dict | None:
        """status.rechner: `platz_frei_mib`, `temperatur_c` und `unterspannung` aus dem Objekt `rechner` der Geraetedatei,
        `neustarts` (Zaehler seit dem Bespielen) aus `diag-start.json`; `leiter_stufe` liefert der Host nicht. Jedes Feld
        wird einzeln geprueft: ein fehlendes oder ungueltiges faellt allein weg (zu grosser Platz saettigt, eine Temperatur
        ausserhalb des Bereichs wird nie gesendet), die uebrigen gehen hinaus; nichts Gueltiges ergibt None. Die Zaehlung gilt
        auch, wenn die Datei von einem frueheren Boot stammt. Die Messwerte gelten nur, wenn die boot_id im Objekt `rechner`
        die des laufenden Kernels ist (die Datei ueberlebt den Neustart); fehlt eine der beiden oder weichen sie ab, gibt es
        nur `neustarts`. Die boot_id selbst geht nie hinaus. Faellt der Host-Dienst im Betrieb aus, bleiben die Werte
        unerkannt alt: die Datei traegt keinen Zeitstempel."""
        werte: dict = {}
        geraet = self._lesen(GERAET_DATEI)
        messwerte = geraet.get("rechner") if geraet is not None else None
        if isinstance(messwerte, dict) and self._eigener_boot(messwerte.get("boot")):
            platz = messwerte.get("platz_frei_mib")
            if _ganzzahl(platz):
                werte["platz_frei_mib"] = min(platz, wire.RECHNER_PLATZ_MIB_MAX)
            temperatur = messwerte.get("temperatur_c")
            if isinstance(temperatur, int) and not isinstance(temperatur, bool) \
                    and wire.RECHNER_TEMPERATUR_C[0] <= temperatur <= wire.RECHNER_TEMPERATUR_C[1]:
                werte["temperatur_c"] = temperatur
            if isinstance(messwerte.get("unterspannung"), bool):
                werte["unterspannung"] = messwerte["unterspannung"]
        start = self._lesen(START_DATEI)
        if start is not None and _ganzzahl(start.get("neustarts")):
            werte["neustarts"] = min(start["neustarts"], wire.RECHNER_NEUSTARTS_MAX)
        return werte or None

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
        Neustart nur der Laufzeit den Bericht des Geraetestarts nicht erneut sendet (er sendet dann den Bericht
        `laufzeit`). Scheitert das, bleibt es beim Neusenden (einmal geloggt)."""
        if self._merker is None:
            return
        try:
            eigene = self._boot_id()
            if eigene:
                dateien.schreiben_json(self._merker, {"boot": eigene}, modus=dateien.PRIVAT)
        except Exception as fehler:  # noqa: BLE001 - nachrangig: nur der Typ wird geloggt
            self._warnen("startbericht_merker", type(fehler).__name__)

    def _phasen(self, eigene: str) -> list[dict]:
        """Die Startphasen dieses Boots (Datei `startphasen`: Kopf `boot <boot_id>`, dann `<Phase> <Sekunden seit Boot>`) als
        Liste des Vertrags: nur Namen aus wire.STARTPHASEN, je Name einmal, dazu die eigene Phase `laufzeit` (Kernel-Uhr
        beim Erfassen), nach Zeit sortiert, `dauer_s` = ganze Sekunden zur vorigen Phase (die erste ab Boot). Eine Phase
        mit unbrauchbarer Zeit oder Dauer faellt allein weg; eine fehlende, fremde oder defekte Datei ergibt [].
        Sendet erst eine spaetere Laufzeit den Geraetestart (die erste endete vor dem hello), misst `laufzeit` deren
        Start; die Dauer nach `gestartet` enthaelt dann Absturz und Pause."""
        try:
            text = roh_lesen(self._host_dir / PHASEN_DATEI).decode()
        except FileNotFoundError:
            return []
        except LeseFehler as fehler:
            self._warnen(PHASEN_DATEI, fehler.art)
            return []
        except ValueError as fehler:  # UnicodeDecodeError
            self._warnen(PHASEN_DATEI, type(fehler).__name__)
            return []
        zeilen = text.splitlines()
        if not zeilen or zeilen[0].split() != ["boot", eigene]:
            return []  # anderer Boot oder kein Kopf: die Zeiten gehoerten zu einem anderen Start
        zeiten: dict[str, float] = {}
        for zeile in zeilen[1:]:
            teile = zeile.split()
            if len(teile) != 2 or teile[0] not in wire.STARTPHASEN or teile[0] in zeiten:
                continue
            try:
                zeit = float(teile[1])
            except ValueError:
                continue
            if math.isfinite(zeit):
                zeiten[teile[0]] = zeit
        if "laufzeit" not in zeiten and self._laufzeit_start is not None and math.isfinite(self._laufzeit_start.monotonic_s):
            zeiten["laufzeit"] = self._laufzeit_start.monotonic_s
        phasen: list[dict] = []
        vorige = 0.0
        for name, zeit in sorted(zeiten.items(), key=lambda paar: (paar[1], paar[0])):
            abstand = zeit - vorige
            if not wire.PHASE_DAUER_S[0] <= abstand <= wire.PHASE_DAUER_S[1]:
                continue
            phasen.append({"phase": name, "dauer_s": int(abstand)})
            vorige = zeit
            if len(phasen) >= wire.STARTPHASEN_MAX:
                break
        return phasen

    def startbericht(self) -> dict | None:
        """hello.startbericht des laufenden Starts: der des Geraetestarts (Startgrund aus `diag-start.json` und Phasen),
        wenn er von diesem Boot ist und in ihm noch nicht gesendet wurde; sonst, wenn nur die Laufzeit neu startete,
        der Bericht `laufzeit` ohne Phasen; sonst None."""
        bericht = self._geraetestart()
        if bericht is not None:
            return bericht
        if self._laufzeit_start is not None and self._laufzeit_start.neustart is True:
            return {"phasen": [], "start_grund": "laufzeit"}
        return None

    def _geraetestart(self) -> dict | None:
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
        return {"phasen": self._phasen(eigene),
                "start_grund": grund if isinstance(grund, str) and grund in wire.START_GRUENDE else UNBEKANNT}
