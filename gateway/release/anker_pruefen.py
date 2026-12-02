#!/usr/bin/env python3
"""Prueft vor einem Labor-Bau die Anker-Datei, die an die Stelle von `anker.pem` des Geraete-Pakets treten soll (S-10): das
Geraet prueft jede Bootstrap-Antwort des Servers gegen die oeffentlichen Schluessel dieser Datei; der Labor-Server
signiert mit einer eigenen Testkette.

Die Datei muss die strenge Form haben: hoechstens 16384 Bytes (wie smartheat_device.anker), ASCII, nur Bloecke
"-----BEGIN PUBLIC KEY-----" bis "-----END PUBLIC KEY-----" mit Base64-Zeilen und Leerzeilen, kein privater Teil und kein
anderer Text. Jeder Block ist ein ECDSA-P-256-Schluessel, es gibt mindestens zwei verschiedene (aktiv und Reserve), und kein
Schluessel steht in der Anker-Datei des Pakets: ein Labor-Image nimmt nie einen Schluessel des Produktivservers an.

Aufruf: anker_pruefen.py labor DATEI --paket PAKET_ANKER_PEM
Exit 0 = gueltig (auf stderr die anker_ids, die ersten 16 Hex-Zeichen von SHA-256 ueber DER SubjectPublicKeyInfo; nie
Schluesselinhalt), 1 = abgelehnt (je Grund eine Zeile FEHLER: auf stderr), 2 = falscher Aufruf."""
import argparse
import hashlib
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

DATEI_MAX_BYTES = 16384
ID_ZEICHEN = 16
BLOCK_ANFANG = "-----BEGIN PUBLIC KEY-----"
BLOCK_ENDE = "-----END PUBLIC KEY-----"
BASE64_ZEILE = re.compile(r"^[A-Za-z0-9+/]+=*$")
PAKET_BLOCK = re.compile(r"-----BEGIN PUBLIC KEY-----[A-Za-z0-9+/=\s]+?-----END PUBLIC KEY-----")  # wie anker.py


class AnkerFehler(Exception):
    pass


def _der(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def anker_id(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()[:ID_ZEICHEN]


def _lies(roh: bytes, was: str) -> str:
    if len(roh) > DATEI_MAX_BYTES:
        raise AnkerFehler(f"{was}: groesser als {DATEI_MAX_BYTES} Bytes")
    try:
        return roh.decode("ascii")
    except UnicodeDecodeError:
        raise AnkerFehler(f"{was}: kein ASCII-Text") from None


def _schluessel(block: str, was: str) -> ec.EllipticCurvePublicKey:
    try:
        key = serialization.load_pem_public_key(block.encode())
    except ValueError:
        raise AnkerFehler(f"{was}: kein lesbarer oeffentlicher Schluessel") from None
    if not (isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1)):
        raise AnkerFehler(f"{was}: kein ECDSA-P-256-Schluessel")
    return key


def lies_labor(text: str) -> list[bytes]:
    """DER-Formen der Schluessel der Labor-Datei (strenge Form); ein Verstoss ist ein AnkerFehler."""
    if "PRIVATE" in text:
        raise AnkerFehler("Anker-Datei enthaelt einen privaten Schluessel (PRIVATE)")
    ders: list[bytes] = []
    im_block, zeilen = False, []
    for nummer, zeile in enumerate(text.split("\n"), start=1):
        if not im_block:
            if not zeile:
                continue
            if zeile != BLOCK_ANFANG:
                raise AnkerFehler(f"Anker-Datei, Zeile {nummer}: nur Bloecke {BLOCK_ANFANG} und Leerzeilen erlaubt")
            im_block, zeilen = True, [zeile]
        elif zeile == BLOCK_ENDE:
            zeilen.append(zeile)
            ders.append(_der(_schluessel("\n".join(zeilen) + "\n", f"Anker-Datei, Block {len(ders) + 1}")))
            im_block = False
        elif BASE64_ZEILE.match(zeile):
            zeilen.append(zeile)
        else:
            raise AnkerFehler(f"Anker-Datei, Zeile {nummer}: im Block nur Base64-Zeilen erlaubt")
    if im_block:
        raise AnkerFehler("Anker-Datei: Block ohne Ende")
    return ders


def lies_paket(text: str) -> set[bytes]:
    """DER-Formen der gueltigen P-256-Schluessel der Paketdatei, gelesen wie smartheat_device.anker (Platzhalter: leer)."""
    ders: set[bytes] = set()
    for block in PAKET_BLOCK.findall(text):
        try:
            ders.add(_der(_schluessel(block, "Paketdatei")))
        except AnkerFehler:
            continue
    return ders


def pruefe(labor_roh: bytes, paket_roh: bytes) -> list[str]:
    """Anker-ids der Labor-Datei; ein Verstoss ist ein AnkerFehler."""
    ders = lies_labor(_lies(labor_roh, "Anker-Datei"))
    if len(set(ders)) != len(ders):
        raise AnkerFehler("Anker-Datei: derselbe Schluessel mehrfach")
    if len(ders) < 2:
        raise AnkerFehler("Anker-Datei: mindestens zwei Schluessel (aktiv und Reserve) noetig")
    paket = lies_paket(_lies(paket_roh, "Paketdatei"))
    gleiche = [anker_id(der) for der in ders if der in paket]
    if gleiche:
        raise AnkerFehler("Anker-Datei: Schluessel der Paketdatei (kein Labor-Anker): " + ", ".join(gleiche))
    return [anker_id(der) for der in ders]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("modus", choices=["labor"])
    parser.add_argument("datei", type=Path, metavar="DATEI")
    parser.add_argument("--paket", type=Path, required=True, metavar="PAKET_ANKER_PEM")
    args = parser.parse_args(argv)
    try:
        with args.datei.open("rb") as datei:
            labor = datei.read(DATEI_MAX_BYTES + 1)
        with args.paket.open("rb") as datei:
            paket = datei.read(DATEI_MAX_BYTES + 1)
        ids = pruefe(labor, paket)
    except (OSError, AnkerFehler) as fehler:
        print(f"FEHLER: {fehler}", file=sys.stderr)
        return 1
    print("Labor-Anker, anker_ids: " + " ".join(ids), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
