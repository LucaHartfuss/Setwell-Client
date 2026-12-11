"""Betriebsart des Gateways: darf es an Therme und Thermostate schreiben?

`GESPERRT` ist ein fester Wert im Quelltext dieses Standes: keine Umgebungsvariable, keine Datei, kein Feld im
Konfigurationsdokument, nichts vom Server. Aufheben geht nur mit einem neuen, signierten Release (nur das Test-Image
wird beim Bau mit anderem Wert gebaut; im fertigen Image gibt es keinen Schalter). Ein Server kann das Gateway also
weder entsperren noch dazu bringen, ein gesperrtes Schreiben doch auszufuehren.

Gesperrt ist jedes Schreiben des Gateways an die Anlage (Cloud-API, Simulation) und an Zigbee-Thermostate. Ein
gesperrter Schreibaufruf tut nichts und wirft nicht: Schreibzaehler und Overlay der Treiber bleiben unveraendert, damit
die Telemetrie nie einen nicht geschriebenen Wert als geschrieben zeigt. Gelesen wird wie sonst. Das Koppeln neuer
Zigbee-Geraete bleibt erlaubt. Die letzten Schranken (`pruefen`) werfen, falls trotzdem ein Schreibaufruf bis zur API
oder zum Bus durchkommt; das darf bei richtig gehuellten Treibern und Aufrufern mit eigener Pruefung nie geschehen."""
from collections.abc import Mapping
from typing import cast

from smartheat_core import kreisansicht

GESPERRT = True


class SchreibenGesperrt(RuntimeError):
    """Ein Schreibaufruf erreichte API oder Bus trotz Sperre (Fehler im Aufrufer, nie ein Normalfall)."""


def schreiben_gesperrt() -> bool:
    return GESPERRT


def pruefen() -> None:
    """Letzte Schranke vor API und Bus: wirft bei Sperre."""
    if GESPERRT:
        raise SchreibenGesperrt("Schreiben ist gesperrt (nur lesen)")


#: Positivliste: alles, was die Laufzeit am gehuellten Treiber liest oder steuert, ohne an Anlage oder Bus zu schreiben
#: (Abfrage-Thread, Cache, Beschreibung, Signale). Nur diese Namen reicht die Huelle durch; ein neues Mitglied der
#: Treiber-Basis muss hier bewusst eingetragen werden (der Test der Basis ist sonst rot).
LESEND = frozenset({
    # Kennwerte des Treibers
    "driver_id", "kind", "login_kind", "LEVER_SETS", "IDENTITY_PARAMETERS", "poll_seconds", "lever_set_id",
    "description", "physical_writes",
    # Lesen aus dem Cache der Anlage
    "has", "ref", "read", "read_or", "read_aux", "limits", "aux_zulaessig", "needs_preparation", "is_prepared",
    "signals", "read_signal", "kontingent_erschoepft",
    # Abfrage-Thread (liest die Anlage, schreibt nichts)
    "poll_once", "start", "stop",
})


class GesperrterTreiber:
    """Huelle um einen Treiber der Registry: Schreibaufrufe kommen nie beim Treiber an (kein Aufruf, kein Zaehler,
    kein Overlay, keine Ausnahme). Durch geht nur, was `LESEND` nennt; jeder andere Name wirft `SchreibenGesperrt`
    (laut, nicht als fehlendes Attribut: `getattr(..., None)` und `hasattr` lassen einen vergessenen oder neuen
    Schreibweg sonst still weiterlaufen). Python-eigene Namen (`__x__`) bleiben `AttributeError`, damit Kopieren,
    Pruefen und Mocks nicht an der Sperre scheitern."""

    def __init__(self, treiber) -> None:
        self.treiber = treiber

    def __getattr__(self, name: str):
        if name in LESEND:
            return getattr(self.treiber, name)
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise SchreibenGesperrt(f"'{name}' steht nicht in der Positivliste des gesperrten Treibers (nur lesen)")

    def write(self, lever: str, value: float) -> None:
        return None

    def write_group(self, values: Mapping[str, float]) -> None:
        return None

    def prepare(self) -> bool:
        return False  # nichts umgestellt

    def restore_aux(self, values: Mapping[str, str | float], levers: Mapping[str, float] | None = None) -> None:
        return None


def zustand_klemmen(zustand: str) -> str:
    """Der Kreiszustand, wie ihn die Laufzeit liest. Bei Sperre steht ein Kreis in Betrieb (auch einer ohne Feld, den
    `kreisansicht.zustand` so liest) in der Testphase ohne Setwell: die Regelung ruht, nichts wird an die Anlage
    geschrieben, Telemetrie und Kaelteschutz laufen. Ein Kreis ausser Betrieb bleibt es; ohne Sperre bleibt jeder
    Zustand, wie das Dokument ihn nennt."""
    if GESPERRT and zustand == kreisansicht.IN_BETRIEB:
        return kreisansicht.TESTPHASE_OHNE
    return zustand


def ist_gehuellt(treiber: object) -> bool:
    """Der Treiber steckt in der Huelle: nur dann endet jedes Schreiben des Gateways im Nichts."""
    return isinstance(treiber, GesperrterTreiber)


def lesebetrieb_moeglich(treiber: object) -> bool:
    """Darf der Kreis nach dem Ende des Abos weiter lesen und melden (Lesebetrieb ohne Abo)? Nur bei Sperre und nur
    mit gehuelltem Treiber, beides aus dieser Datei und nie aus Dokument, Umgebung oder Server; sonst endet das Abo
    wie ohne Sperre im Ruhezustand."""
    return GESPERRT and ist_gehuellt(treiber)


def huelle[T](treiber: T) -> T:
    """Der Treiber, wie ihn das Gateway verwendet: bei Sperre in der Huelle (sie gibt sich als der Treiber aus, alles
    Lesende reicht sie durch), sonst unveraendert."""
    return cast(T, GesperrterTreiber(treiber)) if GESPERRT else treiber
