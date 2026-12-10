"""Diagnosezaehler des WLAN-Dienstes: wie oft das Gateway das WLAN versuchte, scheiterte, angestossen wurde und den Hotspot
oeffnete, jeweils seit dem Start des Dienstes, dazu der Code des letzten Grundes. Die Zaehler saettigen an einer festen
Grenze (kein Ueberlauf, keine unbegrenzte Zahl in der Meldung); Gruende sind feste Codes, jeder andere Wert wird
`unbekannt` (nie Freitext, nie SSID oder Passwort).

Den Stand schreibt der WLAN-Dienst nach `SHG_ROOT/host/wlan/diag-wlan.json` (der einzige Ordner, den seine Unit schreiben
darf); der Container liest ihn. Ein Schreibfehler ist nur ein Log-Eintrag."""
import logging
from pathlib import Path

from smartheat_core import dateien

log = logging.getLogger(__name__)

GRENZE_VERSUCHE = 100_000  # wlan_versuche, wlan_fehlschlaege
GRENZE_EREIGNISSE = 10_000  # wlan_anstoesse, hotspot_oeffnungen

UNBEKANNT = "unbekannt"
WLAN_GRUENDE = frozenset({"passwort_falsch", "netz_fehlt", "keine_adresse", "funk_fehler", "haengt", UNBEKANNT})
HOTSPOT_GRUENDE = frozenset({"einrichtung", "kein_profil", "passwort_falsch", "netz_fehlt", "uebernahme_fehler", UNBEKANNT})


def _code(wert: object, erlaubt: frozenset[str]) -> str:
    return wert if isinstance(wert, str) and wert in erlaubt else UNBEKANNT


class WlanZaehler:
    """Ein Satz Zaehler; die Funk-Anbindung zaehlt Versuche und Fehlschlaege, der Dienst Anstoesse und Oeffnungen. Nicht
    threadsicher (beide laufen im selben Thread)."""

    def __init__(self) -> None:
        self._versuche = 0
        self._fehlschlaege = 0
        self._anstoesse = 0
        self._oeffnungen = 0
        self._wlan_grund: str | None = None
        self._hotspot_grund: str | None = None

    def versuch(self) -> None:
        self._versuche = min(self._versuche + 1, GRENZE_VERSUCHE)

    def fehlschlag(self, grund: object) -> None:
        self._fehlschlaege = min(self._fehlschlaege + 1, GRENZE_VERSUCHE)
        self._wlan_grund = _code(grund, WLAN_GRUENDE)

    def anstoss(self) -> None:
        self._anstoesse = min(self._anstoesse + 1, GRENZE_EREIGNISSE)
        self._wlan_grund = "haengt"

    def hotspot_oeffnung(self, grund: object) -> None:
        self._oeffnungen = min(self._oeffnungen + 1, GRENZE_EREIGNISSE)
        self._hotspot_grund = _code(grund, HOTSPOT_GRUENDE)

    def stand(self) -> tuple:
        """Vergleichswert: aendert sich genau dann, wenn sich der Inhalt von `als_dict` aendert."""
        return (self._versuche, self._fehlschlaege, self._anstoesse, self._oeffnungen, self._wlan_grund, self._hotspot_grund)

    def als_dict(self) -> dict:
        """Inhalt von diag-wlan.json; die Gruende fehlen, solange es das Ereignis seit dem Start nicht gab."""
        daten: dict = {"wlan_versuche": self._versuche, "wlan_fehlschlaege": self._fehlschlaege,
                       "wlan_anstoesse": self._anstoesse, "hotspot_oeffnungen": self._oeffnungen}
        if self._wlan_grund is not None:
            daten["wlan_grund"] = self._wlan_grund
        if self._hotspot_grund is not None:
            daten["hotspot_grund"] = self._hotspot_grund
        return daten


def netzweg(route_file: Path = Path("/proc/net/route")) -> str:
    """Wie das Gateway ins Netz kommt: `kabel` (eth*/en*), `wlan` (wlan*) oder `unbekannt`. Massgeblich ist die
    Schnittstelle der Standardroute mit der kleinsten Metrik; ohne Standardroute, ohne lesbare Datei und bei jeder anderen
    Schnittstelle gilt `unbekannt`."""
    try:
        zeilen = route_file.read_text().splitlines()[1:]
    except (OSError, ValueError):
        return UNBEKANNT
    beste: tuple[int, str] | None = None
    for zeile in zeilen:
        teile = zeile.split()
        if len(teile) < 7 or teile[1] != "00000000":
            continue
        try:
            metrik = int(teile[6])
        except ValueError:
            continue
        if beste is None or metrik < beste[0]:
            beste = (metrik, teile[0])
    if beste is None:
        return UNBEKANNT
    name = beste[1]
    if name.startswith(("eth", "en")):
        return "kabel"
    return "wlan" if name.startswith("wlan") else UNBEKANNT


def schreiben(pfad: str | Path, daten: dict) -> bool:
    """Atomar und 0644 (der Container liest als anderer Benutzer). Ein Fehler wird nur mit dem Typnamen gelogt, nie mit
    Pfad oder Meldung; Rueckgabe: ob es gelang."""
    try:
        dateien.schreiben_json(Path(pfad), daten, modus=dateien.LESBAR)
    except OSError as fehler:
        log.warning("Diagnosedatei nicht geschrieben: %s", type(fehler).__name__)
        return False
    return True
