"""WLAN-Dienst am Gateway, Hauptschleife (`python3 -m smartheat_host.wlan_dienst`, systemd-Einstieg): je Takt die Eingaben des
Geraets lesen (Adressen, Profil, Uebernahme, Probestart), die Zeitsteuerung (`wlan.schritt`) fragen, der Uebergabe die
Entscheidung melden und den Funk auf den Soll-Zustand bringen. Dazwischen bedient der Dienst den Socket zum Container.

Der Funk wird in jedem Takt gegen den Soll-Zustand abgeglichen, nicht nur bei einem Wechsel: so oeffnet der Dienst den Hotspot
neu, wenn ein Verbindungsversuch am Funk scheiterte, hostapd oder dnsmasq sich beendeten oder das Oeffnen nicht gelang (dann
nach einer Pause). Schliesst der Hotspot nicht sauber, bleibt das als Aufgabe stehen und wird jeden Takt wiederholt; die
Anbindung startet iwd erst, wenn alles weg ist, es gibt also keinen Client-Betrieb neben einem halb offenen Hotspot.

Die LED liest `/run/smartheat/led_wlan.json` (`{"hotspot_offen": bool}`; bei Aenderung und spaetestens alle 20 s geschrieben,
beim Ende geloescht). Das Log nennt nur feste Texte, Entscheidungsgruende und Ausnahmetypen, nie SSID, MAC oder Passwort."""
import base64
import logging
import os
import signal
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from smartheat_core import dateien

from smartheat_host import diag, waechter, werk, wlan
from smartheat_host.diag import WlanZaehler
from smartheat_host.updater import State
from smartheat_host.wlan_funk import IWD_ORDNER, SCHNITTSTELLE, FunkAnbindung, Laeufer, SchliessenOffen, SystemLaeufer
from smartheat_host.wlan_uebergabe import STANDARD_PFAD, Uebergabe, UebergabeServer

log = logging.getLogger(__name__)

TAKT_S = 2.0  # so lange wartet der Dienst hoechstens auf eine Anfrage, bevor der naechste Takt folgt
OEFFNEN_PAUSE_S = 30.0  # nach einem gescheiterten Oeffnen
LED_ERNEUERN_S = 20.0
LED_DATEI = "/run/smartheat/led_wlan.json"
# unter SHG_ROOT/host, vom Container gelesen (im Container SHG_HOST_DIR); der Ordner `wlan` ist der einzige, den die Unit
# dort schreiben darf (ReadWritePaths), firstboot legt ihn an (ORDNER)
WECHSEL_DATEI = "wlan/wlan_wechsel.json"
DIAG_DATEI = "wlan/diag-wlan.json"  # Diagnosezaehler (`diag.py`), gleicher Ordner
KABEL = "eth0"
CONTAINER_UID = 1000  # uid der Container; nur sie darf den Socket benutzen


class Funk(Protocol):
    @property
    def hotspot_offen(self) -> bool: ...
    def hotspot_lebt(self) -> bool: ...
    def hotspot_clients(self) -> bool: ...
    def hotspot_oeffnen(self, ssid: str, pmk_hex: str) -> None: ...
    def hotspot_tabelle_da(self) -> bool: ...
    def hotspot_schliessen_still(self) -> bool: ...
    def profile_zurueckspielen(self) -> None: ...
    def profile_heilen(self) -> None: ...
    def iwd_neustarten(self) -> None: ...
    def ergebnis_abholen(self) -> str | None: ...


class Dienst:
    """Eine Hauptschleife. `adressen()` liefert (Adressen am Kabel, Adressen am WLAN im Client-Betrieb) als `a.b.c.d/laenge`;
    `werk()` die geprueften Werkdaten oder None. Nicht threadsicher; `anhalten` darf aus einem Signalhandler kommen."""

    def __init__(self, funk: Funk, uebergabe: Uebergabe, server: UebergabeServer, adressen: Callable[[], tuple[list[str], list[str]]],
                 uebernommen: Callable[[], bool], uebernommen_ausdruecklich: Callable[[], bool],
                 laufzeit_lebt: Callable[[], bool], probestart: Callable[[], bool], werk: Callable[[], dict | None],
                 profil_gespeichert: Callable[[], bool], led_datei: str | Path = LED_DATEI,
                 wechsel_datei: str | Path | None = None, uhr: Callable[[], float] = time.monotonic,
                 zaehler: WlanZaehler | None = None, diag_datei: str | Path | None = None):
        self._funk = funk
        self._uebergabe = uebergabe
        self._server = server
        self._adressen = adressen
        self._uebernommen = uebernommen
        self._uebernommen_ausdruecklich = uebernommen_ausdruecklich
        self._laufzeit_lebt = laufzeit_lebt
        self._probestart = probestart
        self._werk = werk
        self._profil_gespeichert = profil_gespeichert
        self._led_datei = Path(led_datei)
        self._wechsel_datei = Path(wechsel_datei) if wechsel_datei is not None else None
        self._uhr = uhr
        self._zaehler = zaehler if zaehler is not None else WlanZaehler()
        self._diag_datei = Path(diag_datei) if diag_datei is not None else None
        self._diag_stand: tuple | None = None  # zuletzt erfolgreich geschriebener Stand
        self._diag_zeit = 0.0
        self._start = uhr()
        self._zustand = wlan.Zustand()
        self._pause_bis: float | None = None
        self._schliessen_offen = False  # das letzte Schliessen blieb unvollstaendig
        self._schliessen_pause_bis: float | None = None  # bis dahin wiederholt der Takt ein misslungenes Schliessen nicht
        self._letzter_grund: tuple[str, str] | None = None
        self._led_stand: bool | None = None
        self._led_zeit = 0.0
        self._tabelle_ok = False  # die Absender-Sperre des Hotspots war beim letzten Takt geladen
        self._anstoss_naechster = wlan.ANSTOSS_NACH_START_S  # Sekunde (seit dem Start) des naechsten Anstosses zum WLAN
        uebergabe.hotspot_ist_quelle(self._hotspot_aktiv)
        self._halt = False

    def _hotspot_aktiv(self) -> bool:
        """Das Ist fuer die Geraeteseite: der Hotspot ist jetzt wirklich offen. Prozesse live (billig), die Tabelle vom
        letzten Takt (ein `nft`-Aufruf je Anfrage wuerde den Socket blockieren); jeder Zweifel heisst nein."""
        return self._tabelle_ok and self._funk.hotspot_offen and self._funk.hotspot_lebt()

    # --- Ablauf ---

    def starten(self) -> None:
        """Mit einem sauberen Funk beginnen und den Socket oeffnen (laut bei Fehler): ein unterbrochener Verbindungsversuch
        wird zurueckgenommen (die Profile stehen wie vor dem Versuch), Reste eines frueheren Hotspots sind weg, iwd laeuft."""
        log.info("WLAN-Dienst gestartet")
        try:
            self._funk.profile_zurueckspielen()
        except OSError as fehler:
            log.warning("Profile nicht zurueckgespielt: %s", type(fehler).__name__)
        try:
            self._funk.profile_heilen()
        except OSError as fehler:
            log.warning("Profile nicht geheilt: %s", type(fehler).__name__)
        self._schliessen()
        self._server.oeffnen()

    def lauf(self) -> None:
        """Takten und den Socket bedienen, bis `anhalten` gerufen wird; danach `beenden`."""
        try:
            while not self._halt:
                try:
                    self.takt()
                except Exception as fehler:  # Fangnetz: ein unerwarteter Fehler beendet den Dienst nicht, der naechste Takt folgt
                    # Typname und Stack (nur Datei, Zeile, Funktion), nie der Meldungstext: er koennte SSID oder Passwort tragen
                    log.error("Takt abgebrochen: %s\n%s", type(fehler).__name__,
                              "".join(traceback.format_tb(fehler.__traceback__)).rstrip())
                if self._halt:
                    break
                self._server.bedienen(TAKT_S)
        finally:
            self.beenden()

    def anhalten(self) -> None:
        self._halt = True

    def beenden(self) -> None:
        """Socket zu, Hotspot zu (iwd laeuft wieder), LED-Datei weg. Jeder Schritt laeuft, auch wenn einer scheitert."""
        try:
            self._server.schliessen()
        except OSError as fehler:
            log.error("Socket nicht sauber geschlossen: %s", type(fehler).__name__)
        self._schliessen()
        try:
            self._led_datei.unlink(missing_ok=True)
        except OSError as fehler:
            log.error("LED-Datei nicht entfernt: %s", type(fehler).__name__)
        self._led_stand = None

    def takt(self) -> None:
        self._tabelle_ok = False  # bricht der Takt ab oder scheitert etwas, gilt der Hotspot als nicht offen
        if self._uebergabe.versuch_steht_an:
            self._led_schreiben(offen=False)  # der Versuch schliesst den Hotspot und dauert bis zu 90 s: die LED nicht anlassen
        self._uebergabe.versuch_ausfuehren()  # ein angenommenes "verbinden": synchron, hier und nicht im Socket-Handler
        kabel, drahtlos = self._adressen()
        eingabe = wlan.Eingabe(
            hotspot_client=self._client_angemeldet(),
            sekunden=self._uhr() - self._start, kabel_adresse=bool(kabel), wlan_adresse=bool(drahtlos),
            profil_gespeichert=self._profil_gespeichert(), uebernommen=self._uebernommen(), probestart=self._probestart(),
            laufzeit_lebt=self._laufzeit_lebt(),
            versuch=self._funk.ergebnis_abholen(), netz_kollision=wlan.netz_kollision([*kabel, *drahtlos]))
        self._zustand, entscheidung = wlan.schritt(self._zustand, eingabe)
        if self._uebergabe.entscheidung_melden(entscheidung) and self._uebernommen_ausdruecklich():
            self._wechsel_schreiben()  # nur bei ausdruecklicher Uebernahme, nie im Zweifel: vorher geht nichts an den Server (S-1)
        if (entscheidung.funk, entscheidung.grund) != self._letzter_grund:
            self._letzter_grund = (entscheidung.funk, entscheidung.grund)
            log.info("Funk-Soll %s: %s", entscheidung.funk, entscheidung.grund)
        if entscheidung.funk == wlan.FUNK_HOTSPOT:
            if self._funk.hotspot_offen and self._funk.hotspot_lebt():
                if self._funk.hotspot_tabelle_da():
                    self._tabelle_ok = True
                else:
                    # Ohne die Tabelle fehlt die Sperre des Hotspot-Netzes: fail-safe zu, erst nach der Pause wieder oeffnen
                    log.warning("Hotspot ohne Tabelle geschlossen, naechster Versuch nach der Pause")
                    self._schliessen()
                    self._pause_bis = self._uhr() + OEFFNEN_PAUSE_S
            else:
                self._oeffnen(entscheidung.hotspot_grund)
                # `hotspot_oeffnen` laedt und prueft die Tabelle schon; das Ist prueft sie trotzdem selbst, damit es nicht an
                # einer Annahme ueber das Oeffnen und Schliessen haengt (ein nft-Aufruf je Oeffnen)
                self._tabelle_ok = (self._funk.hotspot_offen and self._funk.hotspot_lebt()
                                    and self._funk.hotspot_tabelle_da())
        elif ((self._funk.hotspot_offen or self._schliessen_offen)
              and (self._schliessen_pause_bis is None or self._uhr() >= self._schliessen_pause_bis)):
            self._schliessen()
            # ein Schliessen, das nicht gelingt, nicht alle 2 s wiederholen (nft, networkd, Adresse, iwd)
            self._schliessen_pause_bis = None if not self._schliessen_offen else self._uhr() + OEFFNEN_PAUSE_S
            if not self._schliessen_offen:
                # iwd ist eben erst wieder gestartet: nicht im selben Takt gegen es anstossen, sondern erst nach der Wartezeit
                self._anstoss_naechster = eingabe.sekunden + wlan.ANSTOSS_NACH_START_S
        if entscheidung.funk == wlan.FUNK_CLIENT:
            self._wlan_anstossen(eingabe)
        self._led_schreiben()
        self._diag_schreiben()

    # --- Funk ---

    def _client_angemeldet(self) -> bool:
        """Ist ein Geraet am offenen Hotspot angemeldet? Jeder Zweifel (Hotspot nicht offen, Abfrage scheitert) heisst nein:
        das Fenster endet dann nach der Uhr."""
        if not (self._funk.hotspot_offen and self._funk.hotspot_lebt()):
            return False
        try:
            return self._funk.hotspot_clients() is True  # die Funk-Anbindung faengt und loggt Fehler der Abfrage selbst
        except Exception as fehler:  # noqa: BLE001 - jeder unerwartete Fehler heisst "kein Geraet" (fail closed), der Takt laeuft weiter
            log.warning("Abfrage der Hotspot-Stationen gescheitert: %s", type(fehler).__name__)
            return False

    def _wlan_anstossen(self, eingabe: wlan.Eingabe) -> None:
        """Nach dem Start haengt iwd beim Autoconnect mitunter in `connecting`, ohne weiteres Ereignis (Stromschnitt, Boot
        ueber brcmfmac): ohne Verbindung wird iwd neu gestartet, ein ausdrueckliches `connect` hilft gegen die haengende
        Station nicht. Nie bei offenem Hotspot, laufendem Versuch, ohne Profil oder mit Adresse am Kabel (das Netz steht, der
        Funk wird nicht gebraucht); ein Fehler wird nur gelogt, der naechste Neustart folgt nach dem Abstand."""
        sekunden = eingabe.sekunden
        if (not eingabe.profil_gespeichert or eingabe.wlan_adresse or eingabe.kabel_adresse or self._funk.hotspot_offen
                or self._schliessen_offen or self._uebergabe.versuch_steht_an or sekunden < self._anstoss_naechster):
            return
        self._anstoss_naechster = sekunden + wlan.ANSTOSS_ABSTAND_S
        self._zaehler.anstoss()
        log.info("WLAN-Anstoss: iwd wird neu gestartet")
        try:
            self._funk.iwd_neustarten()
        except OSError as fehler:
            log.warning("Anstoss zum WLAN gescheitert: %s", type(fehler).__name__)

    def _oeffnen(self, hotspot_grund: str | None = None) -> None:
        if self._funk.hotspot_offen and self._funk.hotspot_lebt():
            return
        jetzt = self._uhr()
        if self._pause_bis is not None and jetzt < self._pause_bis:
            return
        try:
            daten = self._werk()
            if daten is None:
                raise OSError("Werkdaten fehlen")
            ssid = werk.ssid(daten["seriennummer"])
            pmk_hex = base64.b64decode(daten["pmk"], validate=True).hex()
            self._funk.hotspot_oeffnen(ssid, pmk_hex)
        except (OSError, ValueError, KeyError, TypeError) as fehler:
            self._pause_bis = jetzt + OEFFNEN_PAUSE_S
            log.warning("Hotspot nicht geoeffnet, naechster Versuch nach der Pause: %s", type(fehler).__name__)
            if isinstance(fehler, SchliessenOffen):
                self._schliessen_offen = True  # auch das Aufraeumen scheiterte: Soll Client schliesst erneut (iwd starten)
            return
        self._pause_bis = None
        self._schliessen_offen = False
        self._schliessen_pause_bis = None
        self._zaehler.hotspot_oeffnung(hotspot_grund)
        log.info("Hotspot geoeffnet: %s", hotspot_grund if hotspot_grund in diag.HOTSPOT_GRUENDE else diag.UNBEKANNT)

    def _diag_schreiben(self) -> None:
        """Die Zaehler nach `diag_datei`, wenn sich der Stand aenderte und spaetestens alle 20 s; ein Fehler gilt nicht als
        geschrieben, der naechste Takt versucht es erneut."""
        if self._diag_datei is None:
            return
        stand = self._zaehler.stand()
        jetzt = self._uhr()
        if stand == self._diag_stand and jetzt - self._diag_zeit < LED_ERNEUERN_S:
            return
        if diag.schreiben(self._diag_datei, self._zaehler.als_dict()):
            self._diag_stand, self._diag_zeit = stand, jetzt

    def _schliessen(self) -> None:
        try:
            ok = self._funk.hotspot_schliessen_still()
        except OSError as fehler:
            log.error("Hotspot schliessen: %s", type(fehler).__name__)
            ok = False
        if not ok:
            log.warning("Hotspot nicht sauber geschlossen, naechster Takt versucht es erneut")
        self._schliessen_offen = not ok

    def _wechsel_schreiben(self) -> None:
        """Ein WLAN-Wechsel des uebernommenen Geraets: `host/wlan_wechsel.json` (`zaehler`, `ts`) zaehlt hoch, der Container
        meldet es als Ereignis. Ohne Netzname und Passwort; ein Schreibfehler ist nur ein Log-Eintrag."""
        if self._wechsel_datei is None:
            return
        alt = dateien.lesen_json(self._wechsel_datei)
        zaehler = alt.get("zaehler") if isinstance(alt, dict) else None
        zaehler = zaehler if isinstance(zaehler, int) and not isinstance(zaehler, bool) and zaehler >= 0 else 0
        try:
            dateien.schreiben_json(self._wechsel_datei, {"zaehler": zaehler + 1, "ts": datetime.now(UTC).isoformat(timespec="seconds")},
                                   modus=dateien.LESBAR)
        except OSError as fehler:
            log.warning("Wechseldatei nicht geschrieben: %s", type(fehler).__name__)

    def _led_schreiben(self, offen: bool | None = None) -> None:
        if offen is None:
            offen = self._funk.hotspot_offen and self._funk.hotspot_lebt()
        jetzt = self._uhr()
        if offen == self._led_stand and jetzt - self._led_zeit < LED_ERNEUERN_S:
            return
        try:
            dateien.schreiben_json(self._led_datei, {"hotspot_offen": offen}, modus=dateien.LESBAR)
        except OSError as fehler:
            log.warning("LED-Datei nicht geschrieben: %s", type(fehler).__name__)
            return
        self._led_stand, self._led_zeit = offen, jetzt


# --- Eingaben aus dem Geraet ---

def adressen_lesen(laeufer: Laeufer, schnittstelle: str) -> list[str]:
    """Globale IPv4-Adressen einer Schnittstelle (`a.b.c.d/laenge`); jeder Fehler des Befehls heisst: keine Adresse."""
    try:
        rc, ausgabe = laeufer.ausfuehren(["ip", "-4", "-o", "addr", "show", "dev", schnittstelle, "scope", "global"], 5.0)
    except OSError:
        return []
    if rc != 0:
        return []
    adressen = []
    for zeile in ausgabe.splitlines():
        teile = zeile.split()
        if "inet" in teile and teile.index("inet") + 1 < len(teile):
            adressen.append(teile[teile.index("inet") + 1])
    return adressen


def adressen_beider(laeufer: Laeufer) -> tuple[list[str], list[str]]:
    """(Kabel, WLAN); die eigene Adresse des Hotspots am WLAN ist keine Verbindung und zaehlt nicht."""
    return (adressen_lesen(laeufer, KABEL),
            [a for a in adressen_lesen(laeufer, SCHNITTSTELLE) if a != wlan.HOTSPOT_ADRESSE])


def profil_gespeichert(iwd_ordner: str | Path = IWD_ORDNER) -> bool:
    try:
        return any(Path(iwd_ordner).glob("*.psk"))
    except OSError:
        return False


def probestart_laeuft(root: Path) -> bool:
    """Wechselt das System gerade oder laeuft nach der Bestaetigung noch die Netzprobe? (nur lesend)"""
    state = State.load(root / "updater" / "state.json")
    return waechter.systemwechsel(state) or (state.system is not None and state.system["phase"] == "bestaetigt")


def main() -> None:  # pragma: no cover - systemd-Einstieg
    logging.basicConfig(level=logging.INFO)
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    laeufer = SystemLaeufer()
    zaehler = WlanZaehler()
    funk = FunkAnbindung(laeufer, zaehler=zaehler)
    uebergabe = Uebergabe(funk)
    dienst = Dienst(
        funk=funk, uebergabe=uebergabe, server=UebergabeServer(STANDARD_PFAD, uebergabe, CONTAINER_UID),
        adressen=lambda: adressen_beider(laeufer),
        uebernommen=lambda: wlan.uebernommen_lesen(root / "data" / "agent_state.json"),
        uebernommen_ausdruecklich=lambda: wlan.uebernommen_ausdruecklich(root / "data" / "agent_state.json"),
        laufzeit_lebt=lambda: wlan.laufzeit_lebt(root / "data" / "agent_state.json"),
        probestart=lambda: probestart_laeuft(root), werk=werk.lesen, profil_gespeichert=profil_gespeichert,
        wechsel_datei=root / "host" / WECHSEL_DATEI, zaehler=zaehler, diag_datei=root / "host" / DIAG_DATEI)
    signal.signal(signal.SIGTERM, lambda *_: dienst.anhalten())
    dienst.starten()
    dienst.lauf()


if __name__ == "__main__":
    main()
