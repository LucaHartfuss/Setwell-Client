"""Registertabelle der Weishaupt-Waermepumpe (Modbus TCP), nur als Daten.

Vorlaeufig, unbelegt: Die Belegung (Register, Funktionscode, Datentyp, Skalierung) steht erst fest, wenn Weishaupt die
Registerliste geliefert hat (Anfrage laeuft). Bis dahin stammen die Eintraege nur aus den Kommentaren des Servers in
`HeizungssteuerungServer/src/heizungsserver/regelung/delivery.py` (Zeile 60) und
`HeizungssteuerungServer/src/heizungsserver/regelung/hersteller/catalog.py` (Zeilen 190 bis 232), die die
HA-Integration `weishaupt_modbus` einer Pilotanlage beschreiben. Ein Eintrag mit Datentyp `UNBEKANNT` wird nie gelesen und
liefert kein Signal; Datentyp, Skalierung und Funktionscode eines Eintrags sind erst dann belegt, wenn sie aus der
Registerliste stammen. Die Plausibilitaetsgrenzen sind physikalische Gutgrenzen fuer die Anzeige, keine
Sicherheitsgrenzen der Regelung.

Nur Lesen: ein Eintrag kennt nur die Funktionscodes des Lesers (3 und 4); jeden anderen Code lehnt er beim Anlegen ab."""
import math
from dataclasses import dataclass

from smartheat_gateway.drivers.weishaupt_modbus.leser import ERLAUBTE_FUNKTIONEN

__all__ = ["BELEGUNG_VORLAEUFIG", "DATENTYPEN", "Eintrag", "PORT", "REGISTER", "UNBEKANNT", "UNIT_ID"]

BELEGUNG_VORLAEUFIG = True

PORT = 502
UNIT_ID = 1  # unbekannt, bis die Registerliste vorliegt; Modbus-TCP-Geraete antworten meist auf 1
UNBEKANNT = "unbekannt"
DATENTYPEN = ("u16", "s16")  # ein Register; 32-Bit-Werte kommen mit der Registerliste samt Wortreihenfolge


@dataclass(frozen=True)
class Eintrag:
    """Ein Messwert: Rolle (Signalname), Ort, Datentyp, Faktor und Plausibilitaetsgrenzen (inklusive). Wert =
    Rohwert x faktor. Datentyp UNBEKANNT: noch nicht belegt, die uebrigen Felder duerfen dann fehlen."""

    rolle: str
    funktion: int | None
    register: int | None
    datentyp: str
    faktor: float | None
    einheit: str
    untergrenze: float | None
    obergrenze: float | None

    def __post_init__(self) -> None:
        if self.funktion is not None and self.funktion not in ERLAUBTE_FUNKTIONEN:
            raise ValueError("Funktionscode ist kein Lesecode")
        if self.datentyp == UNBEKANNT:
            return
        zahlen = (self.faktor, self.untergrenze, self.obergrenze)
        if (self.datentyp not in DATENTYPEN or self.funktion is None or not isinstance(self.register, int)
                or isinstance(self.register, bool) or not 0 <= self.register <= 65535
                or any(isinstance(z, bool) or not isinstance(z, int | float) or not math.isfinite(z) for z in zahlen)
                or self.faktor == 0 or self.untergrenze >= self.obergrenze):  # type: ignore[operator]
            raise ValueError(f"Eintrag {self.rolle}: Belegung unvollstaendig oder ungueltig")

    @property
    def belegt(self) -> bool:
        return self.datentyp != UNBEKANNT


def _offen(rolle: str, einheit: str, untergrenze: float | None, obergrenze: float | None,
           register: int | None = None) -> Eintrag:
    return Eintrag(rolle, None, register, UNBEKANNT, None, einheit, untergrenze, obergrenze)


REGISTER: tuple[Eintrag, ...] = (
    _offen("outdoor_temp", "degC", -40.0, 60.0),
    _offen("flow_temperature", "degC", 0.0, 90.0),
    _offen("return_temperature", "degC", 0.0, 90.0),
    _offen("energy_thermal_heating", "kWh", 0.0, 1e5),  # Tageszaehler
    _offen("energy_thermal_dhw", "kWh", 0.0, 1e5),  # Tageszaehler
    _offen("energy_electrical_total", "kWh", 0.0, 1e5),  # Tageszaehler
    _offen("generator_state", "", None, None, register=33101),  # Betrieb: Aufzaehlung, Zuordnung unbekannt
)
