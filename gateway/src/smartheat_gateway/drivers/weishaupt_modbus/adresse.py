"""Adresse der Waermepumpe (Parameter `adresse`): nur ein IPv4-Literal aus dem privaten Netz des Kunden.

Das Geraet prueft die Adresse selbst, auch wenn der Server sie schon geprueft hat: ein kompromittierter Server darf das
Gateway nicht auf Ziele ausserhalb des Kunden-LANs lenken (Scan-Hilfe). Der Port ist fest und nicht angebbar, Hostnamen
und IPv6 gibt es nicht. Dieselben Regeln gelten am Server (`heizungsserver.regelung.hersteller.adresse`); beide Seiten
laufen gegen dieselbe Grenzfall-Tabelle (`tests/daten/adresse_grenzfaelle.json`)."""
import ipaddress
import re

CODE_UNGUELTIG = "adresse_ungueltig"
CODE_NICHT_ZULAESSIG = "adresse_nicht_zulaessig"
CODE_GATEWAY_NETZ = "adresse_gateway_netz"
CODES = (CODE_UNGUELTIG, CODE_NICHT_ZULAESSIG, CODE_GATEWAY_NETZ)

HINWEIS_GATEWAY_NETZ = ("Das Netz 172.30.0.0/16 gehoert dem Gateway selbst (interne Container). Eine Waermepumpe in "
                        "diesem Bereich ist nicht erreichbar: bitte im Router eine andere Adresse vergeben.")
HINWEISE = {
    CODE_UNGUELTIG: "Bitte die Adresse als vier Zahlen mit Punkten eingeben, zum Beispiel 192.168.1.20 (ohne Port).",
    CODE_NICHT_ZULAESSIG: "Die Adresse muss im Heimnetz liegen (10.x.x.x, 172.16-31.x.x oder 192.168.x.x).",
    CODE_GATEWAY_NETZ: HINWEIS_GATEWAY_NETZ,
}

_OKTETT = r"(?:0|[1-9][0-9]{0,2})"
_FORM = re.compile(rf"{_OKTETT}(?:\.{_OKTETT}){{3}}", re.ASCII)
_MAX_LAENGE = 15
_PRIVAT = tuple(ipaddress.IPv4Network(netz) for netz in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_GATEWAY_NETZ = ipaddress.IPv4Network("172.30.0.0/16")


class AdresseFehler(ValueError):
    """Abgelehnte Adresse: `code` ist einer aus `CODES`, `hinweis` der Text fuer die Anzeige. Die Meldung nennt den
    Wert nie (er ist ein LAN-Datum und steht nicht im Log)."""

    def __init__(self, code: str) -> None:
        if code not in CODES:
            raise ValueError("unbekannter Adresscode")
        super().__init__(code)
        self.code = code
        self.hinweis = HINWEISE[code]


def adresse_pruefen(wert) -> str:
    """Die Adresse unveraendert zurueck, wenn sie zulaessig ist; sonst AdresseFehler. Erst die strenge Form (Text, vier
    Dezimalteile ohne fuehrende Nullen, nichts davor oder dahinter), dann erst `ipaddress`; Broadcast und Netzadresse
    eines Teilnetzes kennt das Geraet nicht und lehnt sie nicht ab (die Maske des Kunden ist unbekannt)."""
    if not isinstance(wert, str) or len(wert) > _MAX_LAENGE or not _FORM.fullmatch(wert):
        raise AdresseFehler(CODE_UNGUELTIG)
    try:
        adresse = ipaddress.IPv4Address(wert)
    except ValueError:
        raise AdresseFehler(CODE_UNGUELTIG) from None
    if adresse in _GATEWAY_NETZ:
        raise AdresseFehler(CODE_GATEWAY_NETZ)
    if not any(adresse in netz for netz in _PRIVAT):
        raise AdresseFehler(CODE_NICHT_ZULAESSIG)
    return str(adresse)
