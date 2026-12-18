"""Eigener Modbus-TCP-Leser: ausschliesslich Funktionscode 3 (Halteregister) und 4 (Eingaberegister).

Es gibt keine Schreib-API und keine Schreib-Funktionscodes in diesem Modul; jeder andere Code als 3 oder 4 scheitert,
bevor ein Byte das Geraet verlaesst. Antworten werden streng geprueft (Transaktions-ID, Protokoll, Laenge, Unit-ID,
Funktionscode, Byteanzahl) und nur als typisierte Registerwerte (16 Bit ohne Vorzeichen) weitergegeben, nie als
Rohbytes. Fehler tragen einen festen Grund und einen festen Text: nie Adresse, Port oder Registerwerte (S-12).

Die Zieladresse prueft dieses Modul nicht: ob sie privat ist und der Port 502 gilt, entscheidet die Adressuebergabe
vor dem Aufruf. Eine Verbindung je Aufruf, die Frist gilt fuer Aufbau und alle Antworten zusammen."""
import contextlib
import itertools
import math
import socket
import struct
import time
from collections.abc import Callable
from typing import Protocol

__all__ = ["ERLAUBTE_FUNKTIONEN", "FC_HOLDING", "FC_INPUT", "ModbusAusnahme", "ModbusFehler", "lesen"]

FC_HOLDING = 3
FC_INPUT = 4
ERLAUBTE_FUNKTIONEN = frozenset({FC_HOLDING, FC_INPUT})

MAX_REGISTER = 125
_KOPF = struct.Struct(">HHHB")  # Transaktions-ID, Protokoll-ID, Laenge, Unit-ID
_ANFRAGE = struct.Struct(">HHHBBHH")
_AUSNAHME_BIT = 0x80

#: Fester Text je Grund (Log, Meldung); nie mit Adresse oder Werten.
FEHLER_TEXTE = {
    "anfrage_ungueltig": "Die Modbus-Anfrage ist ungueltig.",
    "nicht_erreichbar": "Das Geraet ist per Modbus nicht erreichbar.",
    "zeitueberschreitung": "Das Geraet hat per Modbus nicht rechtzeitig geantwortet.",
    "verbindung_abgebrochen": "Die Modbus-Verbindung wurde vom Geraet abgebrochen.",
    "antwort_ungueltig": "Die Modbus-Antwort des Geraets ist ungueltig.",
    "ausnahme": "Das Geraet hat die Modbus-Anfrage mit einer Ausnahme abgelehnt.",
}

_transaktionen = itertools.count(1)


class ModbusFehler(RuntimeError):
    """Lesefehler mit festem Grund (Schluessel von FEHLER_TEXTE); der Text enthaelt weder Adresse noch Werte."""

    def __init__(self, grund: str) -> None:
        super().__init__(FEHLER_TEXTE[grund])
        self.grund = grund


class ModbusAusnahme(ModbusFehler):
    """Ausnahmeantwort des Geraets (Funktionscode mit gesetztem Bit 7); code ist der Ausnahmecode des Geraets."""

    def __init__(self, code: int) -> None:
        super().__init__("ausnahme")
        self.code = code


class Verbindung(Protocol):
    def settimeout(self, frist: float | None, /) -> None: ...
    def sendall(self, daten: bytes, /) -> None: ...
    def recv(self, n: int, /) -> bytes: ...
    def close(self) -> None: ...


def _verbinden(host: str, port: int, frist: float) -> Verbindung:
    return socket.create_connection((host, port), timeout=frist)


def _ganz(wert: object, kleinste: int, groesste: int) -> bool:
    return isinstance(wert, int) and not isinstance(wert, bool) and kleinste <= wert <= groesste


def _anfrage_pruefen(host: str, port: int, unit_id: int, funktion: int, start: int, anzahl: int,
                     frist_s: float) -> None:
    if not (isinstance(host, str) and host
            and _ganz(port, 1, 65535) and _ganz(unit_id, 0, 255)
            and _ganz(funktion, 0, 255) and funktion in ERLAUBTE_FUNKTIONEN
            and _ganz(start, 0, 65535) and _ganz(anzahl, 1, MAX_REGISTER) and start + anzahl <= 65536
            and isinstance(frist_s, int | float) and not isinstance(frist_s, bool)
            and math.isfinite(frist_s) and frist_s > 0):
        raise ModbusFehler("anfrage_ungueltig")


def _lesen_genau(verbindung: Verbindung, n: int, ende: float) -> bytes:
    """Genau n Bytes, in Schleife bis zur erwarteten Laenge; die Frist gilt fuer alle Antworten zusammen."""
    puffer = b""
    while len(puffer) < n:
        rest = ende - time.monotonic()
        if rest <= 0:
            raise ModbusFehler("zeitueberschreitung")
        verbindung.settimeout(rest)
        teil = verbindung.recv(n - len(puffer))
        if not teil:
            raise ModbusFehler("verbindung_abgebrochen")
        puffer += teil
    return puffer


def _antwort_lesen(verbindung: Verbindung, tid: int, unit_id: int, funktion: int, anzahl: int,
                   ende: float) -> tuple[int, ...]:
    kopf = _lesen_genau(verbindung, _KOPF.size, ende)
    antwort_tid, protokoll, laenge, unit = _KOPF.unpack(kopf)
    # Die Laenge zaehlt Unit-ID und PDU: Ausnahme = 3, Normalfall = 3 + 2 * anzahl. Alles andere ist ungueltig und wird
    # nicht weitergelesen; damit bleibt die Antwort bei hoechstens 7 + 2 + 250 = 259 Byte (Modbus-Grenze: 260).
    erwartet = 3 + 2 * anzahl
    if antwort_tid != tid or protokoll != 0 or unit != unit_id or laenge not in (3, erwartet):
        raise ModbusFehler("antwort_ungueltig")
    pdu = _lesen_genau(verbindung, laenge - 1, ende)
    if pdu[0] == funktion | _AUSNAHME_BIT and laenge == 3:
        raise ModbusAusnahme(pdu[1])
    if pdu[0] != funktion or laenge != erwartet or pdu[1] != 2 * anzahl:
        raise ModbusFehler("antwort_ungueltig")
    return struct.unpack(f">{anzahl}H", pdu[2:])


def lesen(host: str, port: int, unit_id: int, funktion: int, start: int, anzahl: int, *, frist_s: float,
          verbindung: Callable[[str, int, float], Verbindung] | None = None) -> tuple[int, ...]:
    """Liest anzahl Register ab start (Funktionscode 3 oder 4) und gibt die Werte als 16-Bit-Zahlen zurueck.
    verbindung(host, port, frist) liefert die Verbindung (Standard: TCP); sie wird immer geschlossen.
    Die Frist gilt fuer den Verbindungsaufbau (connect) und danach als Restzeit fuer sendall und jedes recv. Nicht
    in der Frist: die Namensaufloesung eines Host-Namens (getaddrinfo ist nicht unterbrechbar); als host gehoeren
    IPv4-Literale hierher, die Adresspruefung davor stellt das sicher.
    Fehler: ModbusFehler bzw. ModbusAusnahme, Gruende in FEHLER_TEXTE."""
    _anfrage_pruefen(host, port, unit_id, funktion, start, anzahl, frist_s)
    ende = time.monotonic() + frist_s
    tid = next(_transaktionen) & 0xFFFF
    anfrage = _ANFRAGE.pack(tid, 0, 6, unit_id, funktion, start, anzahl)
    try:
        conn = (verbindung or _verbinden)(host, port, frist_s)
    except TimeoutError:
        raise ModbusFehler("zeitueberschreitung") from None
    except (ValueError, OverflowError):  # auch UnicodeError: unzulaessiger Host-Name
        raise ModbusFehler("anfrage_ungueltig") from None
    except OSError:
        raise ModbusFehler("nicht_erreichbar") from None
    try:
        rest = ende - time.monotonic()
        if rest <= 0:
            raise ModbusFehler("zeitueberschreitung")
        conn.settimeout(rest)
        conn.sendall(anfrage)
        return _antwort_lesen(conn, tid, unit_id, funktion, anzahl, ende)
    except TimeoutError:
        raise ModbusFehler("zeitueberschreitung") from None
    except OSError:
        raise ModbusFehler("verbindung_abgebrochen") from None
    finally:
        with contextlib.suppress(OSError):
            conn.close()
