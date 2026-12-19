"""Strenge JSON-Form fuer den Draht zum Server: nicht endliche Zahlen sind kein gueltiges JSON.

Gemeint sind die Woerter `NaN`, `Infinity` und `-Infinity` und Zahlenliterale, die als unendlich gelesen wuerden
(`1e400`, `-1e999`). `json.loads` liest beides als Gleitkommazahl, `json.dumps` schreibt die Woerter. Das Geraet liest jede
Nachricht des Servers auf den `down/*`-Topics (MQTT) mit `loads_strikt` und verwirft sie ganz, wenn eine solche Zahl an
irgendeiner Stelle steht; es schreibt mit `dumps_strikt`. Auch die HTTP-Antwort des Bootstraps liest `bootstrap.py`
mit `loads_strikt`; eine solche Zahl macht sie zur ungueltigen Antwort. Name und Fehlertyp (`ValueError`) entsprechen der Server-Seite
(`gemeinsam/json_strikt.py`). Eine riesige Ganzzahl ist weiter eine gueltige Ganzzahl und bleibt unveraendert; die
Pruefung der Werte ist Sache der Leser."""
import json
import math
from typing import Any, NoReturn


def _ablehnen(konstante: str) -> NoReturn:
    # Nur eines der drei festen Woerter, nie ein Wert aus der Nachricht (S-12)
    raise ValueError(f"nicht endliche Zahl im JSON: {konstante}")


def _gleitkomma(text: str) -> float:
    zahl = float(text)
    if not math.isfinite(zahl):
        # Fester Text: das Literal gehoert nicht in die Meldung (S-12)
        raise ValueError("nicht endliche Zahl im JSON: Zahl ausserhalb des Gleitkommabereichs")
    return zahl


def loads_strikt(roh: str | bytes | bytearray) -> Any:
    """Wie `json.loads`, aber `ValueError` bei `NaN`, `Infinity`, `-Infinity` und Zahlen wie `1e400` an jeder Stelle
    des Dokuments."""
    return json.loads(roh, parse_constant=_ablehnen, parse_float=_gleitkomma)


def dumps_strikt(wert: object, **optionen: Any) -> str:
    """Wie `json.dumps`, aber `ValueError`, wenn eine nicht endliche Zahl im Wert steht."""
    return json.dumps(wert, allow_nan=False, **optionen)
