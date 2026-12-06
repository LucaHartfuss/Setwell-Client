"""Strenge JSON-Form fuer den Draht zum Server: `NaN`, `Infinity` und `-Infinity` sind kein gueltiges JSON.

`json.loads` liest diese Woerter trotzdem als Gleitkommazahl, `json.dumps` schreibt sie. Das Geraet liest jede Nachricht
des Servers mit `loads_strikt` und verwirft sie ganz, wenn eines der Woerter an irgendeiner Stelle steht; es schreibt mit
`dumps_strikt`. Name und Fehlertyp (`ValueError`) entsprechen der Server-Seite (`gemeinsam/json_strikt.py`). Eine riesige
Ganzzahl ist weiter eine gueltige Ganzzahl und bleibt unveraendert; die Pruefung der Werte ist Sache der Leser."""
import json
from typing import Any, NoReturn


def _ablehnen(konstante: str) -> NoReturn:
    # Nur eines der drei festen Woerter, nie ein Wert aus der Nachricht (S-12)
    raise ValueError(f"nicht endliche Zahl im JSON: {konstante}")


def loads_strikt(roh: str | bytes | bytearray) -> Any:
    """Wie `json.loads`, aber `ValueError` bei `NaN`, `Infinity` und `-Infinity` an jeder Stelle des Dokuments."""
    return json.loads(roh, parse_constant=_ablehnen)


def dumps_strikt(wert: object, **optionen: Any) -> str:
    """Wie `json.dumps`, aber `ValueError`, wenn eine nicht endliche Zahl im Wert steht."""
    return json.dumps(wert, allow_nan=False, **optionen)
