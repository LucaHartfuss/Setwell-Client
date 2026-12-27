"""WLAN-Einrichtung am Gateway, Schicht Zeitsteuerung: wann der Hotspot offen ist, wann das Geraet nach dem gespeicherten
WLAN sucht und wann der Funk ruht. Reine Logik ueber einen Zustand und die Eingaben eines Takts; die Uhr liefert der
Aufrufer als `sekunden` (monotone Sekunden seit dem Start des Dienstes), hier wird keine Uhr gelesen. Die Funk-Anbindung,
der Socket zum Container und die LED sind nicht Teil dieser Datei.

Regeln:
- "Kein Netz" heisst: weder Kabel mit Adresse noch WLAN-Verbindung mit Adresse. Internet-, DNS- und Serverausfall zaehlen
  nicht, die Logik kennt nur die beiden Adressen. Die eigene Adresse des Hotspots ist keine WLAN-Verbindung und darf nicht
  als `wlan_adresse` gemeldet werden.
- Das Kabel hat Vorrang: mit Adresse am Kabel oeffnet der Hotspot nie, ein offener schliesst.
- Ohne gespeichertes WLAN (erster Start): nach 2 min Hotspot, dauerhaft offen, ohne Suche (sie braucht ein Profil). Mit
  gespeichertem WLAN: nach 10 min Hotspot fuer 10 min, dazwischen 5 min Suche, im Wechsel. Die Wartezeit zaehlt ab dem Moment, ab dem das
  Netz fehlt (beim Start ab Sekunde 0); ein Netz dazwischen setzt sie zurueck.
- Nach der Uebernahme oeffnet der Hotspot nur in den ersten 30 min nach einem Start, in dem das Netz seit dem Start nie da
  war; ein Verbindungsverlust im Betrieb oeffnet nie.
- Kein Fenster, solange ein Probestart (samt laufender Netzprobe) laeuft; die Wartezeit zaehlt dann ab dem letzten Takt
  mit Probestart. Ereignisse, die ein Fenster oeffnen wuerden, verfallen in dieser Zeit.
- Uebernahme-Fehler (einmal je Lauf des Dienstes, nur solange nicht uebernommen): Hotspot fuer 10 min, auch bei WLAN-Netz.
- Verbindungsversuch: er laeuft synchron im Takt des Dienstes (Hotspot zu, Funk sucht); scheitert er (Passwort falsch,
  Netz nicht gefunden), ist der Hotspot sofort wieder offen und der Grund lesbar, ausser das Heim-WLAN ist inzwischen
  verbunden. Hoechstens 5 Fehlschlaege verlaengern das Fenster (je 10 min ab dem Fehlschlag); danach laeuft es zum Ende
  aus. Ein neues Profil ersetzt das alte erst nach Erfolg (`Entscheidung.profil_ersetzen`); sonst bleibt das alte.
- Fenster mit angemeldetem Geraet: endet ein offenes Fenster nach der Uhr (Ende des Zyklus, eines Fehlschlag-Fensters oder
  der ersten 30 Minuten nach der Uebernahme), bleibt es offen, solange `hotspot_client` gilt, hoechstens 30 Minuten ab dem
  ersten regulaeren Ende (kein Netz im Spiel, vorher offen; ein geschlossener Hotspot oeffnet deswegen nie). Kabel,
  Probestart, Netzkollision und eine WLAN-Verbindung schliessen wie sonst. Ohne Abfrage oder bei Fehler gilt `False`.
- Liegt eine Adresse des Geraets (Kabel oder WLAN) im Netz des Hotspots, oeffnet kein Fenster und ein offenes schliesst
  (`netz_kollision`, im Zweifel wahr); Ereignisse verfallen wie beim Probestart.

- Ohne lebende Laufzeit (`laufzeit_lebt`: frische, lesbare agent_state.json) oeffnet nie ein Hotspot, auch nicht nach einem
  Fehlschlag; die Wartezeit zaehlt ab dem ersten Takt mit lebender Laufzeit. Die Laufzeit schreibt den Stand je Takt auch ohne
  Netz und ohne Registrierung, ein frisches Geraet ohne Netz oeffnet den Hotspot also weiter.

Dazu `uebernommen_lesen`: das Feld `uebernommen` aus data/agent_state.json (im Zweifel uebernommen),
`uebernommen_ausdruecklich` (nur ein echtes `true` in frischer Datei, fuer das Zaehlen eines WLAN-Wechsels) und
`laufzeit_lebt` (frische Datei mit JSON-Objekt, im Zweifel nicht)."""
import ipaddress
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from smartheat_host import lesen

# Zeitwerte (Sekunden)
ERSTSTART_WARTEN_S = 2 * 60  # erster Start ohne gespeichertes WLAN: Wartezeit bis zum Hotspot
PROFIL_WARTEN_S = 10 * 60  # mit gespeichertem WLAN: Wartezeit bis zum Hotspot
ANSTOSS_NACH_START_S = 45  # mit gespeichertem WLAN und ohne Verbindung: so lange nach dem Dienststart wartet der Dienst auf iwd
ANSTOSS_ABSTAND_S = 2 * 60  # ... und stoesst dann hoechstens in diesem Abstand die Verbindung an
PROFIL_FENSTER_S = 10 * 60  # ... und Dauer des Hotspots
SUCHE_S = 5 * 60  # Suche nach dem WLAN zwischen zwei Fenstern (nur mit gespeichertem WLAN)
NACH_UEBERNAHME_S = 30 * 60  # nach der Uebernahme: Fenster nur so lange nach dem Start
VERBINDUNG_MAX_S = 90  # ein Verbindungsversuch dauert hoechstens so lange (HS-32; die Funk-Anbindung haelt ihn als harte Gesamtfrist ein)
FEHLSCHLAG_FENSTER_S = 10 * 60  # Hotspot nach einem gescheiterten Verbindungsversuch (die Spec nennt keine Dauer)
FEHLSCHLAEGE_MAX = 5  # so viele Fehlschlaege in Folge verlaengern das Fenster, weitere nicht
HOTSPOT_NACHLAUF_S = 30 * 60  # ein angemeldetes Geraet haelt das Fenster hoechstens so lange ueber sein regulaeres Ende offen
STAND_ALTER_MAX_S = 300 # agent_state.json: aelter gilt als uebernommen

#: Adresse des Geraets im Hotspot (dnsmasq: DHCP .10 bis .50, Router und DNS = diese Adresse, alle Namen zeigen
#: hierher; die Captive-Portal-Erkennung laeuft ueber diesen DNS und die Umleitung der Geraeteseite).
HOTSPOT_ADRESSE = "10.213.47.1/24"
DHCP_VON = 10  # erste und letzte vergebene Adresse des Hotspots, gezaehlt ab der Netzadresse; die Geraeteseite im Container
DHCP_BIS = 50  # nennt den Bereich (diagnose.HOTSPOT_DHCP_VON/BIS), ein Vertragstest haelt beide gleich

FUNK_HOTSPOT = "hotspot"  # Zugangspunkt offen
FUNK_CLIENT = "client"  # Suche nach dem gespeicherten WLAN bzw. Verbindung
FUNK_NICHTS = "nichts"  # Funk ruht

VERSUCH_ERFOLG = "erfolg"
VERSUCH_PASSWORT_FALSCH = "passwort_falsch"
VERSUCH_NETZ_FEHLT = "netz_fehlt"
_FEHLSCHLAEGE = {VERSUCH_PASSWORT_FALSCH: "Passwort falsch", VERSUCH_NETZ_FEHLT: "Netz nicht gefunden"}


@dataclass(frozen=True)
class Eingabe:
    """Ein Takt. `versuch` (erfolg/Fehlschlag) ist ein Ereignis: einmal uebergeben."""
    sekunden: float
    kabel_adresse: bool
    wlan_adresse: bool
    profil_gespeichert: bool
    uebernommen: bool
    probestart: bool  # Systemwechsel in Phase probestart oder Netzprobe nach `bestaetigt` laeuft
    laufzeit_lebt: bool  # agent_state.json ist frisch und lesbar (`laufzeit_lebt`); ohne Laufzeit kein Hotspot
    versuch: str | None = None  # None oder eines der VERSUCH_*
    netz_kollision: bool = False  # eine Adresse an eth0/wlan0 liegt im Netz des Hotspots (`netz_kollision`)
    hotspot_client: bool = False  # ein Geraet ist am offenen Hotspot angemeldet (False im Zweifel und bei Abfragefehler)


@dataclass(frozen=True)
class Zustand:
    ohne_netz_seit: float | None = 0.0  # None = Netz da; beim Start fehlt es ab Sekunde 0
    netz_gesehen: bool = False  # seit dem Start war irgendwann ein Netz da
    fehlschlag_bis: float | None = None
    fehlschlaege: int = 0  # Fehlschlaege in Folge im laufenden Fenster (`fehlschlag_bis`)
    fehler: str | None = None  # letzter Fehlschlag, bis zum naechsten Versuch
    laufzeit_seit: float | None = None  # Sekunde des ersten Takts mit lebender Laufzeit; None = sie lebt gerade nicht
    hotspot_offen: bool = False  # der letzte Takt hat den Hotspot offen verlangt
    nachlauf_seit: float | None = None  # erstes regulaeres Ende des Fensters, das ein Geraet offen hielt; bis zum Schliessen


@dataclass(frozen=True)
class Entscheidung:
    funk: str
    grund: str  # lesbar, ohne SSID, MAC und Passwort
    profil_ersetzen: bool = False  # nur beim Erfolg eines Versuchs
    verbindungsfehler: str | None = None  # VERSUCH_PASSWORT_FALSCH oder VERSUCH_NETZ_FEHLT, solange er gilt
    #: Code der Diagnose, nur bei `funk == FUNK_HOTSPOT`: passwort_falsch, netz_fehlt (Fehlschlag oder Fenster mit
    #: gespeichertem WLAN), kein_profil (Fenster ohne Profil nach der Uebernahme), einrichtung (ohne Profil, nicht uebernommen)
    hotspot_grund: str | None = None


def _phase(zustand: Zustand, eingabe: Eingabe) -> str:
    """Der Zyklus bei fehlendem Netz: `warten`, `fenster` oder `suche`. Ohne gespeichertes WLAN bleibt das Fenster nach der
    Wartezeit offen (die Suche brachte nichts und kostete den Kunden Minuten)."""
    warten = PROFIL_WARTEN_S if eingabe.profil_gespeichert else ERSTSTART_WARTEN_S
    ab = max(zustand.ohne_netz_seit or 0.0, zustand.laufzeit_seit or 0.0)  # die Wartezeit zaehlt erst mit lebender Laufzeit
    vergangen = eingabe.sekunden - ab - warten
    if vergangen < 0:
        return "warten"
    if not eingabe.profil_gespeichert:
        return "fenster"
    return "fenster" if vergangen % (PROFIL_FENSTER_S + SUCHE_S) < PROFIL_FENSTER_S else "suche"


def _ereignisse(zustand: Zustand, eingabe: Eingabe) -> Zustand:
    t = eingabe.sekunden
    if eingabe.versuch in _FEHLSCHLAEGE:
        if eingabe.probestart or eingabe.netz_kollision:
            zustand = replace(zustand, fehler=eingabe.versuch, fehlschlag_bis=None, fehlschlaege=0)
        else:
            laufend = zustand.fehlschlag_bis is not None and t < zustand.fehlschlag_bis
            anzahl = zustand.fehlschlaege + 1 if laufend else 1
            bis = t + FEHLSCHLAG_FENSTER_S if anzahl <= FEHLSCHLAEGE_MAX else zustand.fehlschlag_bis
            zustand = replace(zustand, fehler=eingabe.versuch, fehlschlag_bis=bis, fehlschlaege=anzahl)
    elif eingabe.versuch == VERSUCH_ERFOLG:
        zustand = replace(zustand, fehler=None, fehlschlag_bis=None, fehlschlaege=0)
    return zustand


def schritt(zustand: Zustand, eingabe: Eingabe) -> tuple[Zustand, Entscheidung]:
    """Ein Takt: (neuer Zustand, Soll-Zustand des Funks mit lesbarem Grund)."""
    zustand, entscheidung = _entscheiden(zustand, eingabe)
    if entscheidung.funk == FUNK_HOTSPOT:
        return replace(zustand, hotspot_offen=True), entscheidung
    return replace(zustand, hotspot_offen=False, nachlauf_seit=None), entscheidung


def _entscheiden(zustand: Zustand, eingabe: Eingabe) -> tuple[Zustand, Entscheidung]:
    t = eingabe.sekunden
    netz = eingabe.kabel_adresse or eingabe.wlan_adresse
    if netz:
        zustand = replace(zustand, ohne_netz_seit=None, netz_gesehen=True)
    elif eingabe.probestart or zustand.ohne_netz_seit is None:
        zustand = replace(zustand, ohne_netz_seit=t)
    if not eingabe.laufzeit_lebt:
        zustand = replace(zustand, laufzeit_seit=None)
    elif zustand.laufzeit_seit is None:
        zustand = replace(zustand, laufzeit_seit=t)
    zustand = _ereignisse(zustand, eingabe)
    phase = _phase(zustand, eingabe)
    fehler = zustand.fehler

    def ohne_hotspot(grund: str, suche: bool = False) -> tuple[Zustand, Entscheidung]:
        client = eingabe.profil_gespeichert or suche or eingabe.versuch == VERSUCH_ERFOLG
        return zustand, Entscheidung(FUNK_CLIENT if client else FUNK_NICHTS, grund,
                                     profil_ersetzen=eingabe.versuch == VERSUCH_ERFOLG, verbindungsfehler=fehler)

    def hotspot(grund: str, code: str) -> tuple[Zustand, Entscheidung]:
        return zustand, Entscheidung(FUNK_HOTSPOT, grund, verbindungsfehler=fehler, hotspot_grund=code)

    def zeit_zu(grund: str, suche: bool = False) -> tuple[Zustand, Entscheidung]:
        """Das Fenster endet nach der Uhr. Ein angemeldetes Geraet haelt ein offenes Fenster weiter offen, hoechstens
        `HOTSPOT_NACHLAUF_S` ab dem ersten regulaeren Ende (ein Angreifer mit dem Etikett-Passwort darf es nicht beliebig
        lange offen halten); ein geschlossener Hotspot oeffnet deswegen nie, ohne lebende Laufzeit haelt nichts ihn offen."""
        nonlocal zustand
        if not netz and zustand.hotspot_offen and eingabe.hotspot_client and eingabe.laufzeit_lebt:
            seit = t if zustand.nachlauf_seit is None else zustand.nachlauf_seit
            if t - seit < HOTSPOT_NACHLAUF_S:
                zustand = replace(zustand, nachlauf_seit=seit)
                return hotspot("Fenster zu Ende, aber ein Geraet ist angemeldet: Hotspot offen (hoechstens 30 Minuten laenger)",
                               fenster_code())
        return ohne_hotspot(grund, suche)

    def fenster_code() -> str:
        if eingabe.profil_gespeichert:
            return VERSUCH_NETZ_FEHLT
        return "kein_profil" if eingabe.uebernommen else "einrichtung"

    if eingabe.kabel_adresse:
        return ohne_hotspot("Kabel hat Vorrang, der Hotspot bleibt zu")
    if eingabe.probestart:
        return ohne_hotspot("Probestart nach einem System-Update laeuft, kein Hotspot")
    if eingabe.netz_kollision:
        return ohne_hotspot("Netz des Geraets liegt im Adressbereich des Hotspots, kein Hotspot")
    if eingabe.versuch == VERSUCH_ERFOLG:
        return ohne_hotspot("Verbindung zum WLAN hergestellt")
    if eingabe.uebernommen and (t >= NACH_UEBERNAHME_S or zustand.netz_gesehen):
        grund = "Gateway uebernommen: Hotspot nur in den ersten 30 Minuten nach einem Start ohne Netz"
        if zustand.netz_gesehen:
            return ohne_hotspot(grund)
        return zeit_zu(grund)
    if not eingabe.laufzeit_lebt:
        return ohne_hotspot("Laufzeit fehlt: kein Hotspot")
    if zustand.fehlschlag_bis is not None and t < zustand.fehlschlag_bis and not netz:  # mit Netz: nichts mehr zu oeffnen
        return hotspot(f"Verbindung fehlgeschlagen: {_FEHLSCHLAEGE[fehler]}; Hotspot offen" if fehler in _FEHLSCHLAEGE
                       else "Verbindung fehlgeschlagen; Hotspot offen", fehler if fehler in _FEHLSCHLAEGE else "unbekannt")
    if netz:
        return ohne_hotspot("Netz vorhanden")
    if phase == "fenster":
        return hotspot("Kein Netz: Hotspot offen", fenster_code())
    if phase == "suche":
        return zeit_zu("Kein Netz: Suche nach dem WLAN, Hotspot zu", suche=True)
    return zeit_zu("Kein Netz: wartet auf das Fenster des Hotspots")


def netz_kollision(adressen: list[str]) -> bool:
    """Ueberlappt eine IPv4-Adresse des Geraets (Schreibweise `a.b.c.d/laenge`, von eth0 oder wlan0 im Client-Betrieb, nie
    die eigene des Hotspots) das Netz des Hotspots? Nicht lesbare Angaben gelten als Kollision (kein Fenster im Zweifel)."""
    hotspot = ipaddress.ip_interface(HOTSPOT_ADRESSE).network
    for adresse in adressen:
        try:
            netz = ipaddress.ip_interface(adresse).network
        except ValueError:
            return True
        if netz.version == 4 and netz.overlaps(hotspot):
            return True
    return False


def uebernommen_lesen(pfad: Path, jetzt: Callable[[], float] = time.time) -> bool:
    """`uebernommen` aus agent_state.json. Nur ein echtes `false` heisst nicht uebernommen; fehlendes Feld, fehlende, kaputte,
    zu grosse oder aelter als 5 min alte Datei (Wanduhr `jetzt`) gelten als uebernommen: im Zweifel kein Fenster nach den ersten
    30 Minuten."""
    inhalt = lesen.frisch_json(pfad, jetzt(), STAND_ALTER_MAX_S)  # auch ein Stempel in der Zukunft ist Zweifel
    return not isinstance(inhalt, dict) or inhalt.get("uebernommen") is not False


def uebernommen_ausdruecklich(pfad: Path, jetzt: Callable[[], float] = time.time) -> bool:
    """Nur ein echtes `true` in `uebernommen` einer frischen, lesbaren agent_state.json gilt als uebernommen; jeder Zweifel
    (fehlendes Feld, kaputte, grosse oder alte Datei) ist `False`. Gegenstueck zu `uebernommen_lesen`: das Zaehlen eines
    WLAN-Wechsels (Meldung an den Server) darf nie aus einem Zweifel entstehen."""
    inhalt = lesen.frisch_json(pfad, jetzt(), STAND_ALTER_MAX_S)  # auch ein Stempel in der Zukunft ist Zweifel
    return isinstance(inhalt, dict) and inhalt.get("uebernommen") is True


def laufzeit_lebt(pfad: Path, jetzt: Callable[[], float] = time.time) -> bool:
    """Lebt die Laufzeit? Nur eine frische (hoechstens 5 min nach `st_mtime`, Wanduhr `jetzt`), lesbare agent_state.json mit
    einem JSON-Objekt gilt als lebend; jeder Zweifel (fehlende, kaputte, grosse, alte Datei, kein Objekt) ist `False`: ohne
    Laufzeit bleibt der Hotspot zu."""
    return isinstance(lesen.frisch_json(pfad, jetzt(), STAND_ALTER_MAX_S), dict)  # Stempel in der Zukunft ist Zweifel
