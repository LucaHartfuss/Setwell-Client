"""Zaehlt die Starts der Laufzeit seit dem Start des Geraets (Ferndiagnose `laufzeit_starts`, `start_grund` `laufzeit`).

Die Laufzeit vergleicht beim Start die boot_id des Kernels mit der in `/data/laufzeit_start.json` zuletzt gesehenen:
gleich heisst, dass nur die Laufzeit neu startete (das Geraet lief weiter), und der Zaehler waechst um eins. Eine
andere boot_id oder eine fehlende Datei ist der erste Start dieses Geraetestarts (Zaehler 0, kein Neustart der Laufzeit).

Der Schreibweg ist dauerhaft, aber nur Diagnose und darf den Start nie beeintraechtigen: je Start der Laufzeit genau
ein Schreibversuch, nie wiederholt; kein Fehler (Datei kaputt, unlesbar, fremder Typ, Schreibfehler, boot_id nicht
lesbar) geht als Ausnahme nach aussen, jeder wird einmal ohne Wert geloggt und macht den betroffenen Wert unbekannt (None).
Eine kaputte Datei wird ueberschrieben (Zaehler 0), sonst bliebe der Wert fuer immer unbekannt; die Starts dieses Boots vor
der Reparatur gehen dabei verloren (Unterzaehlung, hinzunehmen)."""
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from smartheat_core import dateien
from smartheat_device import wire
from smartheat_gateway import ferndiagnose

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LaufzeitStart:
    """Stand beim Start der Laufzeit. `neustart` True = nur die Laufzeit startete neu (derselbe Kernel-Boot), False = erster
    Start seit dem Start des Geraets, None = unbekannt. `starts` = Starts der Laufzeit seit dem Start des Geraets
    (0 = keiner ausser dem ersten), None = unbekannt. `monotonic_s` = Kernel-Uhr beim Erfassen (Sekunden seit Boot)."""

    neustart: bool | None
    starts: int | None
    monotonic_s: float


def _gespeichert(datei: Path) -> tuple[str, int] | None:
    """(boot, Zaehler) aus der Ablage; None, wenn die Datei fehlt. Ungueltiges ist ein ValueError (Art im Log)."""
    try:
        roh = ferndiagnose.roh_lesen(datei)
    except FileNotFoundError:
        return None
    except ferndiagnose.LeseFehler as fehler:
        logger.warning("Laufzeitstart: Ablage nicht lesbar (%s), Zaehler beginnt neu", fehler.art)
        raise ValueError from None
    try:
        inhalt = json.loads(roh)
    except (ValueError, RecursionError) as fehler:
        logger.warning("Laufzeitstart: Ablage kaputt (%s), Zaehler beginnt neu", type(fehler).__name__)
        raise ValueError from None
    boot = inhalt.get("boot") if isinstance(inhalt, dict) else None
    anzahl = inhalt.get("laufzeit_starts") if isinstance(inhalt, dict) else None
    if not isinstance(boot, str) or not boot or not isinstance(anzahl, int) or isinstance(anzahl, bool) or anzahl < 0:
        logger.warning("Laufzeitstart: Ablage nicht im erwarteten Format, Zaehler beginnt neu")
        raise ValueError
    return boot, anzahl


def erfassen(datei: Path, boot_id: Callable[[], str | None] = ferndiagnose.boot_id_lesen) -> LaufzeitStart:
    """Einmal beim Start der Laufzeit aufrufen: liest die Ablage, bestimmt Neustart und Zaehler, schreibt genau einmal."""
    jetzt = time.monotonic()
    try:
        eigene = boot_id()
        if not eigene:
            return LaufzeitStart(None, None, jetzt)  # ohne Kennung keine Zaehlung und nichts zu schreiben
        neustart: bool | None
        try:
            alt = _gespeichert(datei)
        except ValueError:
            neustart, starts = None, None  # unbekannt; die Ablage wird mit Zaehler 0 neu gelegt
            schreiben = 0
        else:
            if alt is not None and alt[0] == eigene:
                neustart = True
                starts = min(alt[1] + 1, wire.DIAGNOSE_ZAEHLER_MAX["laufzeit_starts"])
            else:
                neustart, starts = False, 0
            schreiben = starts
        try:
            dateien.schreiben_json(datei, {"boot": eigene, "laufzeit_starts": schreiben}, modus=dateien.PRIVAT)
        except Exception as fehler:  # noqa: BLE001 - nachrangig: nur der Typ wird geloggt
            logger.warning("Laufzeitstart: Ablage nicht beschreibbar (%s), Zaehler unbekannt", type(fehler).__name__)
            starts = None
        return LaufzeitStart(neustart, starts, jetzt)
    except Exception as fehler:  # noqa: BLE001 - nachrangig: nie eine Ausnahme nach aussen
        logger.warning("Laufzeitstart: nicht erfasst (%s)", type(fehler).__name__)
        return LaufzeitStart(None, None, jetzt)
