"""Registertabelle der Weishaupt-Waermepumpe (Modbus TCP), nur als Daten.

Vorlaeufig, Gegenpruefung am Geraet (C2-Inventur): Die Belegung (Register, Funktionscode, Datentyp, Faktor, Sonderwerte,
Unit-ID) stammt nicht vom Hersteller, sondern aus der HA-Integration `weishaupt_modbus` (Repo OStrama/weishaupt_modbus,
Lizenz MIT; nur Fakten uebernommen, kein Code): Stand main 891bea397ae7c4dd5e4701594948914f7446600b und Release 1.0.19,
Dateien `custom_components/weishaupt_modbus/hpconst.py` (Registerlisten), `modbusobject.py` und
`weishaupt_modbus_api/modbus_api.py` (Dekodierung, Sonderwerte). Die Tabellenadresse geht unveraendert auf den Draht;
3xxxx sind Input-Register (Funktionscode 4), 4xxxx Holding-Register (Funktionscode 3), je Wert ein Register von 16 Bit.
Ein Eintrag mit Datentyp `UNBEKANNT` wird nie gelesen und liefert kein Signal; `generator_state` bleibt unbelegt, weil
die Aufzaehlung des Registers 33101 („Betrieb“: 8 Abtauen, 16 Standby, 19 Heizen, 20 Warmwasser u. a.) noch nicht auf
die Statustexte des Servers abgebildet ist. Sonderwerte: Rohwerte in `ungueltig` (Temperatur 0x8000 = kein Fuehler,
0x8001 = Fuehler defekt) ergeben kein Signal, unabhaengig von den Plausibilitaetsgrenzen. Die Plausibilitaetsgrenzen sind
physikalische Gutgrenzen fuer die Anzeige, keine Sicherheitsgrenzen der Regelung.

Nur Lesen: ein Eintrag kennt nur die Funktionscodes des Lesers (3 und 4); jeden anderen Code lehnt er beim Anlegen ab."""
import math
from dataclasses import dataclass

from smartheat_gateway.drivers.weishaupt_modbus.leser import ERLAUBTE_FUNKTIONEN, FC_INPUT

__all__ = ["BELEGUNG_VORLAEUFIG", "DATENTYPEN", "Eintrag", "KENNUNG_ROLLE", "PORT", "REGISTER", "UNBEKANNT", "UNIT_ID"]

BELEGUNG_VORLAEUFIG = True
# Kennungsregister der Erreichbarkeitspruefung: die Aussentemperatur (30001). Die Quelle kennt kein Register fuer
# Seriennummer oder Geraetetyp; 30001 liest jede Anlage mit Aussenfuehler, ohne Zusatzmodul, und hat Sonderwerte und
# Grenzen, an denen ein fremdes Geraet auffaellt. Fehlt die Rolle in der Tabelle, nimmt der Treiber den ersten Eintrag.
KENNUNG_ROLLE = "outdoor_temp"

PORT = 502
UNIT_ID = 1  # Wert der HA-Integration (device_id=1), am Geraet noch nicht geprueft
UNBEKANNT = "unbekannt"
DATENTYPEN = ("u16", "s16")  # ein Register; 32-Bit-Werte kommen mit der Registerliste samt Wortreihenfolge


@dataclass(frozen=True)
class Eintrag:
    """Ein Messwert: Rolle (Signalname), Ort, Datentyp, Faktor und Plausibilitaetsgrenzen (inklusive). Wert =
    Rohwert x faktor. `ungueltig`: Rohwerte (unsigniert, 0 bis 65535), die der Hersteller als Sonderwert meldet und die
    kein Signal ergeben. `optional`: das Register gibt es nicht bei jedem Modell (Modul nicht aktiv); meldet das Geraet dort
    die Modbus-Ausnahme 2 oder 3, fehlt nur dieses Signal. Datentyp UNBEKANNT: noch nicht belegt, die uebrigen Felder duerfen dann fehlen."""

    rolle: str
    funktion: int | None
    register: int | None
    datentyp: str
    faktor: float | None
    einheit: str
    untergrenze: float | None
    obergrenze: float | None
    ungueltig: frozenset[int] = frozenset()
    optional: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.optional, bool):
            raise ValueError(f"Eintrag {self.rolle}: optional muss ein Wahrheitswert sein")
        if self.funktion is not None and self.funktion not in ERLAUBTE_FUNKTIONEN:
            raise ValueError("Funktionscode ist kein Lesecode")
        if (not isinstance(self.ungueltig, frozenset)
                or any(isinstance(r, bool) or not isinstance(r, int) or not 0 <= r <= 65535 for r in self.ungueltig)):
            raise ValueError(f"Eintrag {self.rolle}: ungueltig muss eine Menge von Rohwerten (16 Bit) sein")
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


_KEIN_FUEHLER = frozenset({0x8000, 0x8001})  # kein Fuehler, Fuehler defekt

REGISTER: tuple[Eintrag, ...] = (
    Eintrag("outdoor_temp", FC_INPUT, 30001, "s16", 0.1, "degC", -40.0, 60.0, _KEIN_FUEHLER),
    Eintrag("flow_temperature", FC_INPUT, 33104, "s16", 0.1, "degC", 0.0, 90.0, _KEIN_FUEHLER),  # WP-Vorlauf
    Eintrag("return_temperature", FC_INPUT, 33105, "s16", 0.1, "degC", 0.0, 90.0, _KEIN_FUEHLER),
    Eintrag("energy_thermal_heating", FC_INPUT, 36201, "u16", 1.0, "kWh", 0.0, 1e5,
            optional=True),  # Tageszaehler
    Eintrag("energy_thermal_dhw", FC_INPUT, 36301, "u16", 1.0, "kWh", 0.0, 1e5,
            optional=True),  # Tageszaehler
    Eintrag("energy_electrical_total", FC_INPUT, 36701, "u16", 1.0, "kWh", 0.0, 1e5,
            optional=True),  # Tageszaehler; nicht jedes Modell (Ausnahme 2: Modul nicht aktiv)
    _offen("generator_state", "", None, None, register=33101),  # Betrieb: Aufzaehlung, Zuordnung zu Statustexten offen
)
