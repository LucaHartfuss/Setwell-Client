"""Das Geraet: verbindet Identitaet, Bootstrap, Link, Dokumente, Befehle, Bedienwunsch und Inventur und
laeuft in einem eigenen Thread (run). paho, Host und Laufzeit stellen nur Ereignisse in die Warteschlange; nur dieser
Thread aendert Zustand und ruft den Host.

Ablauf: Identitaet laden; ohne Zugang registrieren (Backoff); Link starten. Nach jedem Verbinden zuerst hello (schemata,
Versionen, Faehigkeiten, boot_id, uhr_synchron, bekannter Uebernahmestand; claim_state und new_claim_code setzen ihn), dann Status, gepufferter Wunsch und offene Meldungen. Host-Rueckrufe des Takts laufen ueber _host_wert
(ein werfender Rueckruf verschiebt Registrierung bzw. hello, laesst up/status dieses Takts aus (runtime_status,
raum), gilt bei uhr_synchron als None und bei ursprungswerte als {}, die Anzeige entfaellt; je Rueckruf und Fehlerart
eine Logzeile). Dokumente gehen an den Dokumentspeicher, das Ergebnis als up/result, das Uebernommene an den Host;
das Software-Angebot jeder Konfiguration mit bekanntem Schema (documents.angebot_aus) geht an den Host, auch wenn die
Konfiguration abgelehnt wurde. Befehle gehen an das Register, down/setpoints an die Laufzeit.
Drei Anmeldefehler in Folge am Broker -> Rettungsweg (bootstrap.Bootstrap); gesperrt -> Link aus, neuer Versuch nach
6 h. up/status nur bei inhaltlicher Aenderung (ohne Zeitstempel), hoechstens alle STATUS_MIN_SECONDS;
up/notifications gebuendelt hoechstens alle MELDUNGEN_MIN_SECONDS (Drossel des Dienstes: 20 Nachrichten/min, Plan
S2)."""
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from smartheat_core import config_check, dateien, kreisansicht, meldungen, safety
from smartheat_core.logtext import lesbar
from smartheat_core.zahlen import ist_endliche_zahl
from smartheat_core.zeitquelle import echte_epoche, fachliche_epoche
from smartheat_device import bootstrap, commands, fehler, identity, inventory, nachrichten, wire, wish
from smartheat_device.documents import ANZEIGE, BEDIENUNG, KONFIGURATION, DocumentStore, angebot_aus
from smartheat_device.host import Anzeige, DeviceHost
from smartheat_device.laufzeit import RuntimeChannel
from smartheat_device.link import ANMELDUNG_SCHEITERT, GESENDET, GETRENNT, NACHRICHT, VERBUNDEN, Link
from smartheat_runtime import dokument_config
from smartheat_runtime.soll_speicher import KREIS
from smartheat_runtime.worker import RegulationWorker

logger = logging.getLogger(__name__)

DEVICE_DIR = "device"
TICK_SECONDS = 1.0
STATUS_MIN_SECONDS = 10
MELDUNGEN_MIN_SECONDS = 10
HELLO_NACHSENDEN_MIN_SECONDS = 60
MELDUNGEN_JE_NACHRICHT = 50
SERVER_DOWN_SECONDS = 300
PRUEFUNG_WIEDERHOLEN_SECONDS = 30
#: Ohne PUBACK geht up/entfernt in diesem Abstand erneut hinaus (der Server nimmt Wiederholungen still hin).
ENTFERNT_WIEDERHOLUNG_SECONDS = 60
#: Die Ruecksetzmeldung (up/zurueckgesetzt) ist ein letzter Versuch vor dem Loeschen: sie geht ohne PUBACK in diesem
#: Abstand erneut hinaus (dieselbe signierte Zeichenfolge) und wird nach RESET_FRIST_SECONDS aufgegeben.
RESET_WIEDERHOLUNG_SECONDS = 2
RESET_FRIST_SECONDS = 10
#: Die Kreise mit lokal beendetem Leerstand (Datei im Geraeteordner).
LEERSTAND_BEENDET_DATEI = "leerstand-beendet.json"
#: Gruende des lokalen Hinweises `abwesend_abgelehnt` im Statusereignis an HA (kein Draht-Key, nie eine Meldung an den
#: Server), wenn Away aus HA nicht uebernommen wurde. Feste Gruende, nie ein Wert: Kreis ohne Bedienung, Rueckkehrzeit, Temperatur, Urheber, Leerstand, Ende ohne Away.
ABGELEHNT_KREIS = "kreis"
ABGELEHNT_BIS = "bis"
ABGELEHNT_TEMP = "temp"
ABGELEHNT_DURCH = "durch"
ABGELEHNT_LEERSTAND = "leerstand"
ABGELEHNT_KEIN_ABWESEND = "kein_abwesend"
_ZEIT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
#: Down-Topic eines Dokuments -> Dokumentart (wire.DOKUMENT_TOPICS umgekehrt)
_DOKUMENT_ART = {topic: art for art, topic in wire.DOKUMENT_TOPICS.items()}
_RUNNING = ("regelt", "abo_inaktiv")
_FAULT = ("notbetrieb", "datenfehler", "konfigurationsfehler", "zugang_abgelehnt", "abo_beendet")
#: Laufzeitstatus, solange der Rueckruf runtime_status scheitert (nur fuer Zustand und Anzeige, nie im up/status):
#: wie eine startende Laufzeit, kein erfundener Betriebszustand.
_LAUFZEIT_UNBEKANNT = {"status": "startet"}
_T = TypeVar("_T")
#: So lange darf die Anmeldung mit dem neuen Zertifikat dauern (Takt-Uhr); danach faellt das Geraet auf das alte Paar zurueck.
WECHSEL_SEKUNDEN = 90
#: So lange darf ein erzeugter Uebernahme-Code auf seine Meldung beim Server warten (Takt-Uhr); danach ist er verworfen.
ANHAENGIG_SEKUNDEN = 3600


@dataclass(frozen=True)
class _Wechsel:
    """Ein laufender Zertifikatswechsel: das neue Paar steckt im Link, die alten Dateien gelten bis zur Bestaetigung."""
    identitaet: identity.Identity
    link: Link
    abdruck: str
    frist: float


def derive_zustand(*, gesperrt: bool, update_noetig: bool, server_seen: bool, server_down_seconds: float | None,
                   eingerichtet: bool, device_state: str | None, runtime_status: dict | None) -> str:
    """Zustand fuer LED, Seite und up/status (wire.ZUSTAENDE); die Reihenfolge ist der Vorrang."""
    if gesperrt:
        return "gesperrt"
    if update_noetig:
        return "update_noetig"
    if server_down_seconds is not None and server_down_seconds > SERVER_DOWN_SECONDS:
        return "keine_verbindung"
    if not server_seen:
        return "startet"
    if not eingerichtet:
        return "nicht_uebernommen" if device_state == "nicht_uebernommen" else "wartet_auf_einrichtung"
    status = (runtime_status or {}).get("status")
    if status in (None, "abgemeldet"):
        return "wartet_auf_einrichtung"
    if status in _RUNNING:
        return "regelt"
    if status in _FAULT:
        return "stoerung"
    return "startet"


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat(timespec="seconds")


def _ursprungswert_ok(wert) -> bool:
    """Wert in den Grenzen von V1 (strenger als der Server: kein bool, keine NaN/Unendlich)."""
    if isinstance(wert, bool):
        return False
    if isinstance(wert, int | float):
        return ist_endliche_zahl(wert) and abs(wert) <= wire.URSPRUNG_WERT_MAX
    return isinstance(wert, str) and 0 < len(wert) <= wire.URSPRUNG_HEBEL_MAX_CHARS


def _ursprungsname_ok(name) -> bool:
    return isinstance(name, str) and 0 < len(name) <= wire.URSPRUNG_HEBEL_MAX_CHARS


def _vergleichbar(body: dict) -> dict:
    """Status ohne Zeitstempel (der Raum jedes Kreises traegt bei jeder Veroeffentlichung einen frischen ts)."""
    def ohne_ts(raum):
        return {k: v for k, v in raum.items() if k != "ts"} if isinstance(raum, dict) else raum
    return {**body, "kreise": [{**eintrag, "raum": ohne_ts(eintrag["raum"])} for eintrag in body["kreise"]]}


class Device:
    def __init__(self, host: DeviceHost, data_dir: Path, bootstrap_url: str, *,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = fachliche_epoche,
                 echt: Callable[[], float] = echte_epoche,
                 bootstrap_client: Callable[[identity.Identity], bootstrap.BootstrapClient] | None = None,
                 link_factory: Callable[..., Link] = Link,
                 befehl_fehler: Callable[[Exception], commands.Failed | None] = lambda error: None) -> None:
        self.host = host
        self._dir = data_dir / DEVICE_DIR
        self._clock, self._wall, self._echt = clock, wall, echt
        # wall ist die fachliche Zeit der Nachrichten; die Signaturzeit des Bootstraps prueft der Server gegen die echte
        self._client_for = bootstrap_client or (
            lambda ident: bootstrap.BootstrapClient(bootstrap_url, ident, now=echt))
        self._link_factory = link_factory
        self._inbox: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        # Ein beim Neustart liegengebliebener Wechsel zaehlt nicht: es gilt das alte Paar, der Befehl endet als intern.
        bootstrap.erneuerung_verwerfen(self._dir)
        identity.fortsetzen(self._dir)  # ein vor dem Absturz begonnenes Verwerfen der Identitaet zu Ende fuehren
        self._wechsel: _Wechsel | None = None
        self._identitaet_erneuern = False  # das Verwerfen ist geschehen, der Takt wechselt Link und Identitaet
        self.identity = identity.load_or_create(self._dir)
        self.boot_id = identity.new_boot_id()
        self.documents = self._dokumente_laden()
        self.hinweise = commands.Hinweise(self._dir)
        self.befehle = commands.CommandRegister(self._dir, self._ergebnis_senden, send_inventory=self._inventur_senden,
                                                clock=clock, uebersetzen=befehl_fehler)
        self.befehle.register("hinweis", self.hinweise.handler)
        self.befehle.register("new_claim_code", self._new_claim_code)
        self.befehle.register("claim_state", self._claim_state)
        self.befehle.register("zertifikat_erneuern", self._zertifikat_erneuern)
        self.befehle.register("neue_identitaet", self._neue_identitaet)  # das Gateway ersetzt ihn (nicht_unterstuetzt)
        # Die Wegpruefung liest an der Anbindung der Anlage; bis ein Host sie kann, lehnt das Geraet sie ab.
        self.befehle.register("weg_pruefen", lambda _nutzlast: commands.Failed("nicht_unterstuetzt"))
        host.befehle_eintragen(self.befehle)
        self.wunsch_puffer = wish.WunschPuffer(self._dir, clock)
        #: Away aus HA je Kreis, bis eine neue Bedienung des Servers kommt: {bis, temp, aufheizen_ab} oder None (beendet).
        #: Nur im Speicher: nach einem Neustart ohne Server gilt wieder der Plan (die sichere Richtung).
        self._abwesend_lokal: dict[int, dict | None] = {}
        self._abwesend_temp: dict[int, float] = {}  # zuletzt gewaehlte Abwesenheitstemperatur je Kreis
        self._abwesend_sperre = threading.Lock()  # Host-Thread (Rueckrufe) und Geraete-Thread
        #: Kreise, deren Leerstand der Kunde am Thermostat beendet hat und der Server noch nicht bestaetigt hat; in einer Datei,
        #: damit ein Neustart ohne Server nicht in den Leerstand zurueckfaellt (die dritte Aenderung hat ihn beendet).
        self._leerstand_beendet: set[int] = self._leerstand_beendet_laden()
        self._bootstrap = bootstrap.Bootstrap(
            self._dir, lambda: self._client_for(self.identity), register_args=self._register_args,
            uhr_synchron=self._uhr_synchron, identity=lambda: self.identity, clock=clock)
        self.link: Link | None = None
        self._bereit = False  # verbunden und hello gesendet
        self._client_stand: int | None = None  # client_nr des Links im letzten Takt
        self._hello_offen = False  # verbunden, hello noch nicht gesendet (Takt versucht es erneut)
        self._rettung = False
        self._code_frei_ab = 0.0  # fruehestens dann meldet _code_erneuern wieder (Takt-Uhr)
        self._code_fehler = 0
        self._code_angenommen = False  # der Server kennt den Hash des Codes im Speicher (nach register bzw. Annahme)
        # Anhaengiger Code: eine Seite (fremder Thread) erzeugt ihn, der Geraete-Thread meldet ihn; nur im Speicher.
        self._code_sperre = threading.Lock()  # schuetzt alles Folgende sowie identity und _code_angenommen beim Schreiben
        self._anhaengig: str | None = None
        self._anhaengig_ab = 0.0  # Takt-Uhr bei der Erzeugung
        self._anhaengig_in_identitaet = False  # die erste Anmeldung traegt ihn schon als claim_code der Identitaet
        self._anhaengig_frei_ab = 0.0  # fruehestens dann meldet der Takt den Code wieder (Takt-Uhr)
        self._anhaengig_fehler = 0
        self._code_fehler_grund: str | None = None  # "abgelehnt" | "frist_abgelaufen"
        self._kanaele: dict[int, RuntimeChannel] = {}  # je Kreis ein Kanal ueber denselben Link
        self._eigene: dict[str, meldungen.Meldung] = {}  # eigene Meldungen des Geraets: key -> Meldung
        self._abwesend_hinweis: meldungen.Meldung | None = None  # lokal, nie an den Server (nur im Statusereignis an HA)
        self._meldungen: dict[str, dict] = {}  # offene Meldungen (Geraet und Laufzeit)
        self._meldungen_neu: dict[str, dict] = {}  # geaendert, noch nicht gesendet
        self._meldungen_at: float | None = None
        self._status: dict | None = None
        self._status_at: float | None = None
        self._entfernt_mid: int | None = None  # mid des gesendeten up/entfernt, solange das PUBACK aussteht
        self._entfernt_frei_ab = 0.0  # frueheste Uhrzeit (Takt-Uhr) fuer die naechste Sendung von up/entfernt
        self._reset: dict | None = None  # die gebaute Ruecksetzmeldung; einmal je Lauf, nie neu signiert
        self._reset_offen = False  # solange sie noch hinausgehen soll (bis PUBACK oder Fristende)
        self._reset_zugestellt = False  # der Server hat sie quittiert (PUBACK)
        self._reset_ende = 0.0  # Fristende (Takt-Uhr)
        self._reset_mid: int | None = None  # mid der gesendeten Ruecksetzmeldung, solange das PUBACK aussteht
        self._reset_frei_ab = 0.0  # frueheste Uhrzeit (Takt-Uhr) fuer die naechste Sendung
        #: Nach hello muss ein Status hinaus; gescheitert der Rueckruf dabei, bleibt der Merker, bis
        #: einer gesendet ist (sonst unterdrueckten Gleichheit und Mindestabstand ihn im naechsten Takt).
        self._status_erzwingen = False
        self._hello_stand: dict | None = None  # Host-Felder des zuletzt gesendeten hello (ha), sonst None
        self._hello_nachgesendet_at: float | None = None  # Takt-Uhr des zuletzt nachgesendeten hello (_hello_nachsenden)
        self._hello_fehler: str | None = None  # letzte Fehlerart beim Bauen von hello (je Art einmal loggen)
        self._status_fehler: str | None = None  # letzter Vertragsverstoss beim Bauen (je Text einmal loggen)
        self._wunsch_fehler: str | None = None  # dito beim Bauen von up/wish
        self._wunsch_abgelehnt: set[str] = set()  # Gruende abgelehnter Bedienwuensche, schon geloggt (Host-Thread)
        self._publish_fehler: dict[str, str] = {}  # Topic -> letzter Text, mit dem der Link das Senden verweigerte
        self._ursprung_gewarnt: set[str] = set()  # nicht meldbare Ursprungswerte: je Name einmal loggen (Takt: 1 s)
        self._host_fehler: set[tuple[str, str]] = set()  # (Rueckruf, Fehlerart) gescheiterter Host-Werte, schon geloggt
        self._zurueckgehalten: dict[str, dict] = {}  # Dokument, dessen Pruefung vorlaeufig nicht moeglich war
        self._pruefung_at = 0.0
        self._speicher_gemeldet: set[str] = set()  # Arten, deren Zurueckhalten wegen OSError schon geloggt ist
        self._started_at = clock()
        self._last_ok: float | None = None

    # --- oeffentlich (threadsicher, soweit nicht anders gesagt) ---

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="geraet", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        link = self.link
        if link is not None:
            link.stop()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._inbox.get(timeout=TICK_SECONDS)
            except queue.Empty:
                item = None
            if self._stop.is_set():  # Nach stop() kein Takt mehr (er koennte einen neuen Link oeffnen)
                break
            self._sicher(item)

    def schritt(self) -> None:
        """Ein Durchlauf ohne Warten: alle anstehenden Ereignisse, dann der Takt (Tests, Szenarien)."""
        while True:
            try:
                item = self._inbox.get_nowait()
            except queue.Empty:
                break
            self._sicher(item, takt=False)
        self._sicher(None)

    def wunsch(self, wert, *, herkunft: str | None, durch: str | None = None, kreis: int = KREIS) -> float:
        """Lokaler Sollwert vom Host: sofort begrenzt zurueck (der Host wendet ihn an), Versand im Geraete-Thread.
        ValueError, wenn der Wert keine endliche Zahl ist, herkunft bzw. durch kein Vertragswert oder kreis keine
        Kreisnummer ist (dann kommt nichts in die Inbox). Heute regelt jeder Host einen Kreis (Standard). Geloggt wird je Grund einmal, ohne den Wert (der Host kann wiederholen)."""
        try:
            wish.pruefen_herkunft(herkunft, durch)
            wish.pruefen_kreis(kreis)
            begrenzt, roh = wish.begrenzen(wert)
        except ValueError as error:
            grund = str(error)  # feste Texte aus wish ohne Wert
            if grund not in self._wunsch_abgelehnt:
                self._wunsch_abgelehnt.add(grund)
                logger.error("Bedienwunsch verworfen (%s)", grund)
            raise
        self._inbox.put(("wunsch", begrenzt, roh, herkunft, durch, kreis))
        return begrenzt

    def soll_quelle_aus(self, aus: bool, wirksam: float | None = None) -> None:
        """Soll-Quelle aus (Thermostat aus/Frostschutz): kein Wunsch, nur die Meldung soll_quelle_aus. Ohne
        wirksames Soll bleibt sie offen, nur ohne Wert im Text; schliessen kann sie nur aus=False."""
        meldung = wish.soll_quelle_aus_meldung(wirksam) if aus else None
        self._inbox.put(("eigene", wish.SOLL_QUELLE_AUS_KEY, meldung))

    def meldung(self, key: str, meldung: meldungen.Meldung | None, *, offen: bool) -> None:
        """Meldung der Laufzeit (NotifySink des Hosts): Upsert je key ueber up/notifications. Auf den Draht gehen
        Code, Parameter des Katalogs und Stufe der Meldung (meldungen.draht), nie ein Text oder Name; der Key wird zu
        einem Draht-Key ohne Namen, ein Kreispraefix zum Feld kreis (nachrichten.draht_key). Ohne Meldung (None) kann
        nur geschlossen werden. Eine Erzeugermeldung traegt zusaetzlich `quelle` und `roh` (meldungen.erzeuger_angaben)."""
        draht_key, kreis = nachrichten.draht_key(key)
        draht = meldungen.draht(meldung) if meldung is not None else {"code": None, "params": {}, "stufe": None}
        angaben = meldungen.erzeuger_angaben(meldung) if meldung is not None else {}
        self._inbox.put(("meldung", nachrichten.meldung(key=draht_key, offen=offen, ts=_iso(self._wall()),
                                                        kreis=kreis, quelle=angaben.get("quelle"),
                                                        roh=angaben.get("roh"), **draht)))

    def im_geraete_thread(self, aufgabe: Callable[[], None]) -> None:
        """Eine Aufgabe des Hosts (z. B. lokales Abmelden ueber stdin) im Geraete-Thread ausfuehren lassen: aus
        jedem Thread aufrufbar, die Aufgabe laeuft in der Reihe der Ereignisse und nie nebenlaeufig zum Register. Eine
        Ausnahme faengt _sicher (Fehlerart und Ort im Log)."""
        self._inbox.put(("aufgabe", aufgabe))

    def ergebnis_software(self, version: str, ok: bool, grund: str | None = None) -> bool:
        """Ergebnis eines Updates (up/result mit dokument software, version = Software-Version). Nur nach
        hello; False = nicht gesendet (der Host versucht es spaeter erneut). Der Grund muss in SOFTWARE_ERRORS stehen;
        den Text bildet der Server."""
        if not ok and grund not in wire.SOFTWARE_ERRORS:
            raise ValueError(f"Grund {grund!r} steht nicht in SOFTWARE_ERRORS")
        error = None
        if not ok:
            assert grund is not None
            error = fehler.body(grund, None)
        body = nachrichten.ergebnis_dokument(wire.DOKUMENT_SOFTWARE, version, ok, error)
        return self._publish_nach_hello("up/result", body) is not None

    def laufzeit_kanal(self, worker: RegulationWorker, kreis: int) -> RuntimeChannel:
        """mqtt_factory fuer app.start: Tick und Telemetrie des Kreises `kreis` ueber den Link. Jeder Kreis hat seinen
        Kanal und seinen Worker; down/setpoints geht nach seinem Feld `kreis` an genau einen von ihnen."""
        channel = RuntimeChannel(self._publish_nach_hello,
                                 lambda: self._bereit and (link := self.link) is not None and link.connected,
                                 lambda: link.connect_failures if (link := self.link) is not None else 0)
        self._kanaele[kreis] = channel
        channel.binden(worker)
        return channel

    def konfiguration(self) -> dict | None:
        return self.documents.inhalt(KONFIGURATION)

    def bedienung(self) -> dict | None:
        """Die Bedienung, wie sie jetzt gilt: das Dokument des Servers, darueber das Away, das HA lokal gesetzt oder
        beendet hat, und das Ende des Leerstands am Thermostat, solange der Server sie noch nicht bestaetigt hat. Das
        gespeicherte Dokument bleibt unveraendert."""
        inhalt = self.documents.inhalt(BEDIENUNG)
        with self._abwesend_sperre:
            lokal = dict(self._abwesend_lokal)
            leerstand_beendet = set(self._leerstand_beendet)
        if (not lokal and not leerstand_beendet) or not isinstance(inhalt, dict) \
                or not isinstance(kreise := inhalt.get("kreise"), list):
            return inhalt
        return {**inhalt, "kreise": [self._mit_abwesend(self._ohne_leerstand(eintrag, leerstand_beendet), lokal)
                                     for eintrag in kreise]}

    @staticmethod
    def _ohne_leerstand(eintrag, beendet: set[int]):
        nummer = eintrag.get("kreis") if isinstance(eintrag, dict) else None
        if type(nummer) is not int or nummer not in beendet or eintrag.get("modus") != "leerstand":
            return eintrag
        return {**eintrag, "modus": "manuell", "leerstand": None}

    @staticmethod
    def _mit_abwesend(eintrag, lokal: dict[int, dict | None]):
        nummer = eintrag.get("kreis") if isinstance(eintrag, dict) else None
        if type(nummer) is not int or nummer not in lokal:
            return eintrag
        abwesend = lokal[nummer]
        if abwesend is None:
            return {**eintrag, "modus": "manuell", "abwesend": None}
        return {**eintrag, "modus": "abwesend", "abwesend": dict(abwesend)}

    def _leerstand_beendet_laden(self) -> set[int]:
        roh = dateien.lesen_json(self._dir / LEERSTAND_BEENDET_DATEI)
        if not isinstance(roh, list):
            return set()
        return {kreis for kreis in roh if type(kreis) is int and wire.KREIS_MIN <= kreis <= wire.KREIS_MAX}

    def _leerstand_beendet_speichern(self) -> None:
        """Unter der Sperre aufrufen. Der Stand im Speicher gilt zuerst und immer: ein Speicherfehler (Datentraeger voll
        oder nur lesbar) darf weder den Wunsch an den Server noch die Verarbeitung eines neuen Dokuments verhindern. Nach
        einem Neustart gilt dann der Stand der Datei: ein neues Ende fehlt (der Leerstand des Servers gilt wieder), ein
        Zuruecksetzen fehlt (das alte Ende gilt bis zum naechsten Dokument des Servers weiter)."""
        try:
            dateien.schreiben_json(self._dir / LEERSTAND_BEENDET_DATEI, sorted(self._leerstand_beendet),
                                   modus=dateien.LESBAR)
        except OSError as exc:
            logger.warning("Ende des Leerstands nicht gespeichert (%s)", type(exc).__name__)

    def _kreis_eintrag(self, kreis: int) -> dict | None:
        inhalt = self.documents.inhalt(BEDIENUNG)
        kreise = inhalt.get("kreise") if isinstance(inhalt, dict) else None
        for eintrag in kreise if isinstance(kreise, list) else ():
            if isinstance(eintrag, dict) and type(eintrag.get("kreis")) is int and eintrag["kreis"] == kreis:
                return eintrag
        return None

    def abwesend_setzen(self, kreis: int, bis: datetime, temp: float | None, durch: str | None) -> str | None:
        """Away aus HA (Host-Thread): wirkt sofort und ohne Server in der Planrechnung und geht als Bedienwunsch mit
        Herkunft `ha` zum Server. `temp` None: der zuletzt gewaehlte Wert des Kreises. Rueckgabe: None (angenommen) oder
        der feste Grund der Ablehnung (ABGELEHNT_*), nie ein Wert."""
        try:
            wish.pruefen_herkunft("ha", durch)
            wish.pruefen_kreis(kreis)
        except ValueError:
            return ABGELEHNT_DURCH if durch is not None and durch not in wire.DURCH else ABGELEHNT_KREIS
        eintrag = self._kreis_eintrag(kreis)
        if eintrag is None:
            return ABGELEHNT_KREIS
        if eintrag.get("modus") == "leerstand":
            return ABGELEHNT_LEERSTAND
        if not isinstance(bis, datetime) or not safety.abwesend_bis_gueltig(bis, datetime.fromtimestamp(self._wall(), UTC)):
            return ABGELEHNT_BIS
        with self._abwesend_sperre:
            wert = temp if temp is not None else self._abwesend_temp.get(kreis, eintrag.get("abwesend_temp_standard"))
            if isinstance(wert, bool) or not isinstance(wert, int | float) or not safety.abwesend_temperatur_gueltig(wert):
                return ABGELEHNT_TEMP
            abwesend = {"bis": bis.astimezone(UTC).strftime(_ZEIT_FORMAT), "temp": float(wert), "aufheizen_ab": None}
            self._abwesend_lokal[kreis] = abwesend
            self._abwesend_temp[kreis] = float(wert)
        self._inbox.put(("abwesend", kreis, dict(abwesend), durch))
        return None

    def abwesend_beenden(self, kreis: int, durch: str | None) -> str | None:
        """Ende von Away aus HA (Host-Thread): Rueckgabe wie bei abwesend_setzen; ohne laufendes Away ABGELEHNT_KEIN_ABWESEND."""
        try:
            wish.pruefen_herkunft("ha", durch)
            wish.pruefen_kreis(kreis)
        except ValueError:
            return ABGELEHNT_DURCH if durch is not None and durch not in wire.DURCH else ABGELEHNT_KREIS
        eintrag = self._kreis_eintrag(kreis)
        if eintrag is None:
            return ABGELEHNT_KREIS
        with self._abwesend_sperre:
            if kreis in self._abwesend_lokal:
                laeuft = self._abwesend_lokal[kreis] is not None
            else:
                laeuft = eintrag.get("modus") == "abwesend" and isinstance(eintrag.get("abwesend"), dict)
            if not laeuft:
                return ABGELEHNT_KEIN_ABWESEND
            self._abwesend_lokal[kreis] = None
        self._inbox.put(("abwesend", kreis, None, durch))
        return None

    def programm_faehig(self) -> bool:
        """Der Host bietet die Faehigkeit `programm` an (Uebersteuerung und Away als Wunsch); ohne sie bleibt jede
        Eingabe am Thermostat ein Wunsch."""
        faehigkeiten, _ = self._host_wert("faehigkeiten", self.host.faehigkeiten)
        return isinstance(faehigkeiten, dict) and faehigkeiten.get("programm") is True

    def uebersteuerung_senden(self, kreis: int, temp: float, bis: str, herkunft: str | None,
                              durch: str | None) -> None:
        """Eine Uebersteuerung der kuehlen Phase (Worker-Thread des Kreises) geht als Bedienwunsch mit programm zum
        Server; sie gilt lokal schon im Soll-Speicher des Kreises. ValueError (nie mit Wert oder Zeit), wenn die
        Faehigkeit fehlt oder ein Wert nicht zum Vertrag passt."""
        if not self.programm_faehig():
            raise ValueError("Faehigkeit programm nicht angeboten")
        wish.pruefen_herkunft(herkunft, durch)
        wish.pruefen_kreis(kreis)
        if not safety.uebersteuerung_temperatur_gueltig(temp):
            raise ValueError("Uebersteuerung ausserhalb der Grenzen")
        try:
            datetime.strptime(bis, _ZEIT_FORMAT)
        except (TypeError, ValueError):
            raise ValueError("Uebersteuerung ohne gueltiges Ende") from None
        self._inbox.put(("uebersteuerung", kreis, {"temp": float(temp), "bis": bis}, herkunft, durch))

    def betriebsart_beenden(self, kreis: int, art: str, raum_soll: float | None, uebersteuerung: dict | None,
                            herkunft: str | None, durch: str | None) -> float | None:
        """Eine Eingabe des Kunden am Thermostat beendet Leerstand oder Away (Worker-Thread des Kreises): ein Bedienwunsch
        mit der Betriebsart null und dem Wert der Phase danach, `raum_soll` (Rueckgabe: sofort begrenzt) oder eine
        Uebersteuerung (kuehle Phase danach), in einem Wunsch, denn je Kreis haelt der Puffer nur einen. ValueError
        (nie mit Wert oder Zeit), wenn die Faehigkeit fehlt oder etwas nicht zum Vertrag passt; dann kommt nichts in die
        Inbox. Das Ende von Away und das von Leerstand gelten lokal sofort (Away wie bei abwesend_beenden); beide bleiben,
        bis der Server ein neues Dokument schickt, das Ende des Leerstands auch ueber einen Neustart."""
        if not self.programm_faehig():
            raise ValueError("Faehigkeit programm nicht angeboten")
        if art not in ("leerstand", "abwesend"):
            raise ValueError("Betriebsart unbekannt")
        if (raum_soll is None) == (uebersteuerung is None):
            raise ValueError("Ende einer Betriebsart braucht genau einen Wert")
        wish.pruefen_herkunft(herkunft, durch)
        wish.pruefen_kreis(kreis)
        begrenzt, roh = wish.begrenzen(raum_soll) if raum_soll is not None else (None, None)
        if uebersteuerung is not None:
            if not safety.uebersteuerung_temperatur_gueltig(uebersteuerung.get("temp")):
                raise ValueError("Uebersteuerung ausserhalb der Grenzen")
            try:
                datetime.strptime(uebersteuerung.get("bis"), _ZEIT_FORMAT)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise ValueError("Uebersteuerung ohne gueltiges Ende") from None
            uebersteuerung = {"temp": float(uebersteuerung["temp"]), "bis": uebersteuerung["bis"]}
        with self._abwesend_sperre:
            if art == "abwesend":
                self._abwesend_lokal[kreis] = None
            else:  # der Leerstand endet lokal, bis der Server ein neues Dokument schickt
                self._leerstand_beendet.add(kreis)
                self._leerstand_beendet_speichern()  # scheitert die Datei, gilt das Ende bis zum Neustart
        self._inbox.put(("beenden", kreis, art, begrenzt, roh, uebersteuerung, herkunft, durch))
        return begrenzt

    def abwesend_abgelehnt(self, grund: str) -> None:
        """Hinweis `abwesend_abgelehnt` mit dem festen Grund; er schliesst beim naechsten angenommenen Away."""
        self._inbox.put(("abwesend_hinweis", meldungen.neu("meldung.abwesend_abgelehnt", grund=grund)))

    def abo_status(self, kreis: int | None = None) -> str:
        """abo_source der Laufzeit (dokument_config.runtime_config): das Abo des Kreises, ohne Angabe des ersten."""
        return dokument_config.abo_status(self.konfiguration(), kreis)

    def update_noetig_kritisch(self) -> bool:
        """update_noetig_source der Laufzeit: ob eine kritische Mindestversion mit Datum gilt (das Datum allein, so
        gespeichert wie `documents.update_noetig_ab`); sie loest den Notbetrieb mit der 30-Tage-Frist aus."""
        return self.documents.update_noetig_ab is not None

    def zustand(self) -> str:
        """Scheitert der Rueckruf runtime_status, gilt die Laufzeit als startend (_LAUFZEIT_UNBEKANNT)."""
        status, gescheitert = self._host_wert("runtime_status", self.host.runtime_status)
        return self._zustand(_LAUFZEIT_UNBEKANNT if gescheitert else status)

    def _zustand(self, runtime_status: dict | None) -> str:
        connected = (link := self.link) is not None and link.connected
        since = self._last_ok if self._last_ok is not None else self._started_at
        return derive_zustand(
            gesperrt=self._bootstrap.gesperrt, update_noetig=self.documents.update_noetig,
            server_seen=self._last_ok is not None,
            server_down_seconds=None if connected else self._clock() - since,
            eingerichtet=self.documents.eingerichtet(), device_state=bootstrap.device_state(self._dir),
            runtime_status=runtime_status)

    def anzeige(self) -> Anzeige:
        ablehnung = self.documents.ablehnung(KONFIGURATION)
        return Anzeige(
            zustand=self.zustand(), server_ok=(link := self.link) is not None and link.connected,
            device_state=bootstrap.device_state(self._dir), eingerichtet=self.documents.eingerichtet(),
            hinweise=self.hinweise.alle(),
            meldungen=tuple({"key": key, "text": meldungen.text(meldung), **meldungen.zu_dict(meldung)}
                            for key, meldung in sorted(self._eigene.items())),
            konfiguration_abgelehnt=(
                meldungen.zu_dict(meldungen.neu("meldung.konfiguration_abgelehnt", grund=ablehnung[1]))
                if ablehnung is not None else None),
            abwesend_abgelehnt=(meldungen.zu_dict(self._abwesend_hinweis)
                                if self._abwesend_hinweis is not None else None),
            konto_hinweis=bootstrap.konto_hinweis(self._dir))

    # --- Geraete-Thread ---

    def _ereignis(self, art: str, *daten) -> None:
        """Rueckruf des Links (paho-Thread): nur einstellen."""
        self._inbox.put(("link", art, daten))

    def _sicher(self, item, *, takt: bool = True) -> None:
        try:
            if item is not None:
                self._verarbeiten(item)
            if takt:
                self._takt()
        except Exception as error:
            # nur Fehlerart und innerster Frame: Meldungen von Host-Rueckrufen koennen Treiberparameter tragen (Regel 6)
            logger.error("Fehler im Geraete-Thread (%s)%s, weiter im naechsten Takt", type(error).__name__,
                         commands.fehlerort(error))

    def _verarbeiten(self, item: tuple) -> None:
        quelle = item[0]
        if quelle == "link":
            _, art, daten = item
            if art == VERBUNDEN:
                self._verbunden()
            elif art == GETRENNT:
                self._bereit = False
                self._entfernt_mid = None  # ein neuer Client zaehlt mids wieder ab 1
                self._reset_mid, self._reset_frei_ab = None, 0.0
                self.wunsch_puffer.verbindung_verloren()
            elif art == ANMELDUNG_SCHEITERT:
                self._rettung = True
            elif art == NACHRICHT:
                self._nachricht(*daten)
            elif art == GESENDET:
                mid, client_nr, ok = daten
                if self.link is not None and client_nr == self.link.client_nr:  # nie das PUBACK eines alten Clients
                    if ok and mid == self._entfernt_mid:
                        self._entfernt_mid = None
                        self._host_wert("entfernen_erledigt", self.host.entfernen_erledigt)
                    if ok and mid == self._reset_mid:
                        self._reset_offen, self._reset_mid = False, None
                        self._reset_zugestellt = True
                    if ok:
                        self.wunsch_puffer.bestaetigt(mid)
                        self.befehle.inventur_bestaetigt(mid)
                    else:  # Fehler-PUBACK: keine Bestaetigung; der Wunsch geht neu, Inventurteile nach der Frist
                        self.wunsch_puffer.abgelehnt(mid)
        elif quelle == "wunsch":
            self._wunsch(*item[1:])
        elif quelle == "abwesend":
            self._abwesend_wunsch(*item[1:])
        elif quelle == "uebersteuerung":
            self._uebersteuerung_wunsch(*item[1:])
        elif quelle == "beenden":
            self._beenden_wunsch(*item[1:])
        elif quelle == "eigene":
            self._eigene_meldung(item[1], item[2])
        elif quelle == "abwesend_hinweis":
            self._abwesend_hinweis = item[1]
        elif quelle == "meldung":
            self._meldung_merken(item[1])
        elif quelle == "aufgabe":
            item[1]()
        elif quelle == "reset_melden":
            self._reset_vormerken()

    def _neue_identitaet(self, payload: dict) -> commands.Outcome:
        """Befehl neue_identitaet (Server, nach der Freigabe): Schluessel, Zertifikat, Endpunkt und Status werden
        verworfen (Rastung und Sicherung bleiben). Das Ergebnis geht noch ueber den alten Link hinaus; im naechsten Takt
        folgt die Registrierung als neues Geraet mit neuem Schluessel."""
        if self._wechsel is not None:
            return commands.Failed("intern")
        identity.verwerfen(self._dir)
        self._identitaet_erneuern = True
        return commands.Done({})

    def _dokumente_laden(self) -> DocumentStore:
        return DocumentStore(self._dir, host=self.host.host, software_version=self.host.version,
                             treiber_pruefen=self.host.treiber_pruefen, vor_speichern=self.host.konfiguration_vorbereiten)

    def _identitaet_wechseln(self) -> None:
        self._identitaet_erneuern = False
        # Dokumente und Wunsch-Puffer des alten Geraets sind verworfen (identity.verwerfen): auch im Speicher gilt das
        # neue Geraet als nicht eingerichtet, bis der Server sein Dokument schickt.
        self.documents = self._dokumente_laden()
        self.wunsch_puffer = wish.WunschPuffer(self._dir, self._clock)
        link, self.link, self._bereit = self.link, None, False
        if link is not None:
            link.stop()
        with self._code_sperre:
            self.identity = identity.load_or_create(self._dir)
            self._code_angenommen, self._code_fehler, self._code_frei_ab = False, 0, 0.0
            # Ein anhaengiger Code gehoert zum alten Geraet (der Hash enthaelt die Geraete-ID).
            self._anhaengig, self._anhaengig_in_identitaet, self._code_fehler_grund = None, False, None
        self._rettung = False
        self._hello_offen = False
        self._bootstrap.gesperrt = False
        self._bootstrap.erfolg()

    def _takt(self) -> None:
        now = self._clock()
        if self._identitaet_erneuern:
            self._identitaet_wechseln()
        self._anhaengigen_code_melden()  # vor jedem anderen Verkehr
        if self._rettung:
            if self._bootstrap.faellig():
                self._retten()
        elif self.link is None:
            self._link_aufbauen()
        link = self.link
        if link is not None:
            self._code_erneuern()
            link.port_wechseln_falls_noetig()
            self._client_pruefen(link)
            if link.connected:
                self._last_ok = now
                if self._hello_offen and not self._bereit:
                    self._hello_senden()
        if self._bereit:
            self._zurueckgehaltene_pruefen(now)
            if link is not None and link.connected:
                self._hello_nachsenden(now)
        self.befehle.pruefen()
        self._wunsch_senden()
        self._status_senden(now, force=self._status_erzwingen)
        self._entfernt_senden(now)
        self._reset_senden(now)
        self._meldungen_senden(now)
        self._host_wert("anzeigen", self.host.anzeigen, self.anzeige())  # gescheitert: diese Anzeige entfaellt

    def _client_pruefen(self, link: Link) -> None:
        """Ein neuer paho-Client (Portwechsel, neuer Link) kennt die Nachrichten des alten nicht und zaehlt mids wieder
        ab 1: offene Inventurteile gehen neu hinaus. Dass kein PUBACK des alten Clients eine neue mid
        bestaetigt, sichert die Client-Nummer im Ereignis GESENDET (_verarbeiten), nicht die Reihenfolge der Inbox."""
        if self._client_stand is not None and self._client_stand != link.client_nr:
            self.befehle.inventur_neu_senden()
        self._client_stand = link.client_nr

    def _register_args(self, faehigkeiten: dict | None = None) -> dict:
        """faehigkeiten: schon geprueft (_link_aufbauen), sonst ruft es den Host."""
        return {"version": self.host.version, "host": self.host.host,
                "capabilities": self.host.faehigkeiten() if faehigkeiten is None else faehigkeiten}

    def _link_aufbauen(self) -> None:
        zugang = bootstrap.laden(self._dir)
        if zugang is None:
            if not self._bootstrap.faellig():
                return
            faehigkeiten, gescheitert = self._host_wert("faehigkeiten", self.host.faehigkeiten)
            if gescheitert:
                return  # Registrierung verschieben, der naechste Takt versucht es erneut (ohne Backoff)
            zugang = self._bootstrap.holen(rettung=False, register_args=self._register_args(faehigkeiten))
            if zugang is None:
                return
            # Die erste Anmeldung meldet den Code im Speicher gleich mit; der Server hat ihn mit der Antwort.
            with self._code_sperre:
                self._code_angenommen = True
                if self._anhaengig_in_identitaet:  # sonst kam waehrend der Anfrage ein neuer Code: er bleibt anhaengig
                    self._anhaengig, self._anhaengig_in_identitaet = None, False
        self._link_starten(zugang)

    def anhaengigen_code_erzeugen(self) -> str:
        """Erzeugt einen Uebernahme-Code nur im Speicher und gibt ihn sofort zurueck, ohne Netzaufruf; der Geraete-Thread
        meldet seinen Hash im naechsten Takt als ersten Schritt (_anhaengigen_code_melden). Hoechstens ANHAENGIG_SEKUNDEN
        anhaengig; ein neuer Code ersetzt einen anhaengigen und loescht den Fehlergrund. Aus jedem Thread aufrufbar."""
        code = identity.new_claim_code()
        with self._code_sperre:
            self._anhaengig, self._anhaengig_ab = code, self._clock()
            self._anhaengig_in_identitaet = False
            self._anhaengig_frei_ab, self._anhaengig_fehler = 0.0, 0
            self._code_fehler_grund = None
        return code

    @property
    def code_fehler_grund(self) -> str | None:
        """Warum der zuletzt erzeugte Code nicht gilt: "abgelehnt" (der Server hat die Anmeldung des Hashes abgewiesen)
        oder "frist_abgelaufen" (die Stunde verging ohne Meldung); sonst None. Ein neuer Code loescht ihn."""
        with self._code_sperre:
            return self._code_fehler_grund

    def _anhaengigen_code_melden(self) -> None:
        """Geraete-Thread, erster Schritt des Takts: den anhaengigen Code genau einmal beim Server melden. Ohne Zugang
        traegt ihn die erste Anmeldung (_link_aufbauen) mit. Nicht erreichbar oder nicht angemeldet: spaeter erneut, mit
        eigener Pause und ohne Fehlergrund; abgelehnt oder nach der Frist: verworfen mit Grund."""
        with self._code_sperre:
            code, ab = self._anhaengig, self._anhaengig_ab
        if code is None:
            return
        jetzt = self._clock()
        if jetzt - ab >= ANHAENGIG_SEKUNDEN:
            self._anhaengigen_verwerfen(code, "frist_abgelaufen")
            return
        if bootstrap.laden(self._dir) is None:
            with self._code_sperre:
                if self._anhaengig == code and not self._anhaengig_in_identitaet:
                    self.identity = replace(self.identity, claim_code=code)
                    self._code_angenommen = False
                    self._anhaengig_in_identitaet = True
            return
        if jetzt < self._anhaengig_frei_ab:
            return
        faehigkeiten, gescheitert = self._host_wert("faehigkeiten", self.host.faehigkeiten)
        if gescheitert:
            return self._anhaengig_spaeter(code)
        kandidat = replace(self.identity, claim_code=code)
        try:
            antwort = self._client_for(kandidat).register(**self._register_args(faehigkeiten))
        except bootstrap.Rejected as error:
            logger.warning("Anhaengiger Uebernahme-Code abgelehnt (%s)", error)
            return self._anhaengigen_verwerfen(code, "abgelehnt")
        except bootstrap.BootstrapError as error:
            logger.warning("Anhaengiger Uebernahme-Code nicht gemeldet (%s)", error)
            return self._anhaengig_spaeter(code)
        except Exception as error:  # nur Art und Ort, nie der Text
            logger.error("Anhaengiger Uebernahme-Code nicht gemeldet (%s)%s", type(error).__name__,
                         commands.fehlerort(error))
            return self._anhaengig_spaeter(code)
        bootstrap.device_state_speichern(self._dir, antwort.device_state)
        if antwort.device_state != "nicht_uebernommen":  # uebernommen oder gesperrt: der Code wird nicht gebraucht
            return self._anhaengigen_verwerfen(code, None)
        with self._code_sperre:
            self.identity, self._code_angenommen = kandidat, True
            if self._anhaengig == code:
                self._anhaengig, self._anhaengig_in_identitaet = None, False
        return None

    def _anhaengig_spaeter(self, code: str) -> None:
        with self._code_sperre:
            if self._anhaengig != code:
                return
            self._anhaengig_fehler += 1
            self._anhaengig_frei_ab = self._clock() + min(
                bootstrap.RETRY_MAX_SECONDS, bootstrap.RETRY_MIN_SECONDS * 2 ** min(self._anhaengig_fehler - 1, 5))

    def _anhaengigen_verwerfen(self, code: str, grund: str | None) -> None:
        """Verwirft den anhaengigen Code (grund None: ohne Fehler). Steckt er schon in der Identitaet der ersten Anmeldung,
        ersetzt ein frischer Code ihn, damit dessen Hash nie mehr hinausgeht."""
        with self._code_sperre:
            if self._anhaengig != code:
                return
            if self._anhaengig_in_identitaet:
                self.identity = replace(self.identity, claim_code=identity.new_claim_code())
            self._anhaengig, self._anhaengig_in_identitaet = None, False
            self._code_fehler_grund = grund

    def _code_erneuern(self) -> None:
        """Nach jedem Start kennt der Server nur den Hash des Codes vom letzten Start; ein registriertes, nicht
        uebernommenes Geraet meldet den neuen Code im Speicher ueber register (neuer_uebernahme_code), bis der Server
        ihn angenommen hat. Eigene Pause, damit ein erreichbarer Server den Bootstrap-Backoff nicht beruehrt und ein
        ausfallender nicht jeden Takt gefragt wird. Ein anhaengiger Code geht vor (_anhaengigen_code_melden): sein
        Hash ist der, den der Server bekommen soll."""
        with self._code_sperre:
            anhaengig = self._anhaengig is not None
        if anhaengig or self._code_angenommen or self._clock() < self._code_frei_ab:
            return
        if bootstrap.device_state(self._dir) == "uebernommen":  # braucht den Code nicht
            self._code_frei_ab = self._clock() + bootstrap.RETRY_MAX_SECONDS
            return
        try:
            ergebnis = self.neuer_uebernahme_code()
        except Exception as error:  # z. B. Faehigkeiten ausserhalb des Vertrags: nur Art und Ort, nie der Text
            logger.error("Neuer Uebernahme-Code nicht gemeldet (%s)%s", type(error).__name__, commands.fehlerort(error))
            ergebnis = "keine_verbindung"
        if ergebnis == "keine_verbindung":
            self._code_fehler += 1
            self._code_frei_ab = self._clock() + min(
                bootstrap.RETRY_MAX_SECONDS, bootstrap.RETRY_MIN_SECONDS * 2 ** min(self._code_fehler - 1, 5))
            return
        self._code_fehler = 0
        if ergebnis != "neu":  # uebernommen oder gesperrt: kein Code beim Server, also nicht jeden Takt neu fragen
            self._code_frei_ab = self._clock() + bootstrap.RETRY_MAX_SECONDS

    def _link_starten(self, zugang: bootstrap.Zugang) -> None:
        link = self._link_factory(self.identity.device_id, zugang, identity.tls_key_pem(self.identity), self._ereignis)
        try:
            link.start()
        except ValueError as error:  # TransportConfigError: gespeicherter Zugang unbrauchbar -> Rettungsweg
            logger.error("MQTT-Zugang unbrauchbar (%s), nehme den Rettungsweg", type(error).__name__)
            self._rettung = True
            self._bootstrap.spaeter()  # Backoff wie ein gescheiterter Bootstrap, nicht jeden Takt ein Zertifikat
            return
        self.link = link

    def _retten(self) -> None:
        zugang = self._bootstrap.holen(rettung=True)
        if zugang is None:
            if self._bootstrap.gesperrt and self.link is not None:
                self.link.stop()  # gesperrt: keine sinnlosen Verbindungsversuche bis zum naechsten Versuch
                self.link = None
                self._bereit = False
            return
        self._rettung = False
        if self.link is not None:
            self.link.stop()
            self.link = None
        self._bereit = False
        self._link_starten(zugang)

    def _publish(self, name: str, payload: dict) -> int | None:
        link = self.link
        if link is None:
            return None
        try:
            mid = link.publish(name, payload)
        except ValueError as error:
            # Der Takt versucht es erneut (Status, Wunsch, hello): je Topic und Text einmal loggen, nicht jede Sekunde
            if self._publish_fehler.get(name) != str(error):
                self._publish_fehler[name] = str(error)
                logger.error("%s nicht gesendet: %s", name, error)
            return None
        self._publish_fehler.pop(name, None)
        return mid

    def _publish_nach_hello(self, name: str, payload: dict) -> int | None:
        """Laufzeit-Nachrichten (Snapshot, Telemetrie) erst nach hello (hello zuerst)."""
        return self._publish(name, payload) if self._bereit else None

    def _hello(self) -> dict | None:
        """None: der Rueckruf faehigkeiten ist gescheitert (geloggt), hello wartet auf einen spaeteren Takt."""
        faehigkeiten, gescheitert = self._host_wert("faehigkeiten", self.host.faehigkeiten)
        wege, wege_gescheitert = self._host_wert("wege", self.host.wege)
        if gescheitert or wege_gescheitert:
            return None
        # device_state: der Server gleicht ab
        return nachrichten.hello(
            konfiguration_version=self.documents.version(KONFIGURATION),
            bedienung_version=self.documents.version(BEDIENUNG), anzeige_version=self.documents.version(ANZEIGE),
            software_version=self.host.version, host=self.host.host, faehigkeiten=faehigkeiten, wege=wege,
            boot_id=self.boot_id,
            uhr_synchron=self._uhr_synchron() is True, device_state=bootstrap.device_state(self._dir),
            **self._hello_felder_jetzt())

    def _hello_felder_jetzt(self) -> dict:
        """Die hello-Felder des Hosts. Der Host ha sendet auto_update und integration_version (None heisst unbekannt:
        Rueckruf gescheitert oder Wert unbrauchbar). Das Gateway sendet nur die Seriennummer des Werks; fehlt sie oder
        ist sie unbrauchbar, scheitert der Bau des hello laut (der Server verlangt sie)."""
        werte, gescheitert = self._host_wert("hello_felder", self.host.hello_felder)
        if gescheitert or not isinstance(werte, dict):
            werte = {}
        if self.host.host != "ha":
            return {"seriennummer": werte.get("seriennummer")}
        auto_update = werte.get("auto_update")
        version = werte.get("integration_version")
        return {"auto_update": auto_update if isinstance(auto_update, bool) else None,
                "integration_version": version if nachrichten.integration_version_gueltig(version) else None}

    def _hello_nachsenden(self, now: float) -> None:
        """Aendert sich eines der Host-Felder des hello, geht ein neues hello hinaus (verbunden und bereit), zwischen
        zwei nachgesendeten hellos mindestens HELLO_NACHSENDEN_MIN_SECONDS: ein Feld, das schnell hin und her kippt,
        loest sonst jede Sekunde ein hello aus (und beim Server jedes Mal das erneute Senden aller Meldungen). Eine
        Aenderung im Abstand geht nicht verloren, der Stand bleibt verschieden und das naechste Fenster sendet sie."""
        if self._hello_stand is None or self.host.host != "ha":
            return
        if self._hello_nachgesendet_at is not None and now - self._hello_nachgesendet_at < HELLO_NACHSENDEN_MIN_SECONDS:
            return
        if self._hello_felder_jetzt() != self._hello_stand:
            self._hello_nachgesendet_at = now
            self._hello_senden()

    def _uhr_synchron(self) -> bool | None:
        """Rueckruf uhr_synchron; gescheitert gilt als None (unbekannt = nicht synchron), auch fuer Bootstrap."""
        synchron, gescheitert = self._host_wert("uhr_synchron", self.host.uhr_synchron)
        return None if gescheitert else synchron

    def _verbunden(self) -> None:
        if not self._bootstrap.gesperrt:
            # der bisherige Zugang funktioniert: ein noch offener Rettungsversuch (gescheitert, z. B. Uhr nicht
            # synchron) ist hinfaellig, sonst holte der naechste Backoff ein neues Zertifikat und braeche den Link ab
            self._rettung = False
            self._bootstrap.erfolg()
        self._bereit = False
        self._hello_offen = True
        self._hello_senden()

    def _hello_senden(self) -> None:
        try:
            hello = self._hello()
        except Exception as error:
            # Host-Rueckruf gescheitert oder Vertragsverstoss: Fehlerart und Ort, nie die Meldung (Regel 6); der
            # naechste Takt versucht es erneut. Je Fehlerart und Ort einmal loggen (der Takt ruft das jede Sekunde).
            art = f"{type(error).__name__}{commands.fehlerort(error)}"
            if art != self._hello_fehler:
                self._hello_fehler = art
                logger.error("hello nicht gebaut (%s), erneuter Versuch im naechsten Takt", art)
            return
        self._hello_fehler = None
        if hello is None:
            return
        if self._publish("up/hello", hello) is None:
            return  # schon wieder getrennt: das naechste "verbunden" schickt hello
        self._hello_stand = {feld: hello[feld] for feld in nachrichten.HELLO_NUR_HA if feld in hello}
        self._hello_offen = False
        self._bereit = True
        now = self._clock()
        self._last_ok = now
        self._status_erzwingen = True
        self._status_senden(now, force=True)
        self._wunsch_senden()
        self._meldungen_neu.update(self._meldungen)
        self._meldungen_at = None
        self._meldungen_senden(now)
        for kanal in tuple(self._kanaele.values()):
            kanal.verbunden()

    def _nachricht(self, name: str, raw: bytes) -> None:
        if name not in wire.DOWN_TOPICS:  # Unbekannte Topics ignorieren, ohne die Nachricht zu lesen
            logger.debug("Topic %s unbekannt, ignoriert (Spec 2.1)", lesbar(name))
            return
        if len(raw) > wire.MAX_MESSAGE_BYTES:
            logger.warning("%s zu gross, verworfen", name)
            return
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            logger.warning("%s ist kein JSON, verworfen", name)
            return
        if not isinstance(body, dict):
            return
        if name in _DOKUMENT_ART:
            self._dokument(_DOKUMENT_ART[name], body)
        elif name == "down/command":
            self.befehle.empfangen(body)
        elif name == "down/setpoints":
            self._setpoints(body)

    def _setpoints(self, body: dict) -> None:
        """Die Antwort geht an den Kanal ihres Kreises; ohne brauchbaren oder bekannten Kreis an keinen (die Laufzeit
        verwirft eine Antwort ohne Kreis ohnehin, und die Nummer gehoert nicht ins Log)."""
        kreis = body.get("kreis")
        if type(kreis) is not int:
            logger.debug("down/setpoints ohne brauchbaren Kreis, verworfen")
            return
        kanal = self._kanaele.get(kreis)
        if kanal is None:
            logger.debug("down/setpoints fuer einen Kreis ohne Laufzeit, verworfen")
            return
        kanal.setpoints(body)

    def _dokument(self, art: str, body: dict) -> None:
        """Erst das Ergebnis und die Uebergabe, dann software: jeder Host-Rueckruf ist einzeln abgesichert, damit ein
        gescheiterter die anderen nicht verhindert (das Dokument ist dann schon gespeichert).

        Kann der Host jetzt nicht pruefen (config_check.NichtPruefbar, HA aus) oder scheitert seine Vorbereitung vor dem
        Speichern (konfiguration_vorbereiten, Aufraeum-Markierung) oder der Datentraeger (OSError beim Speichern): weder
        Ergebnis noch Uebernahme. Der
        Server stellt ein Dokument nur einmal je Verbindung zu und eine abgelehnte Version nie erneut; das Geraet haelt
        es deshalb zurueck und prueft alle PRUEFUNG_WIEDERHOLEN_SECONDS erneut. Eine neue Zustellung ersetzt es."""
        self._zurueckgehalten.pop(art, None)
        alt = self.documents.inhalt(art)
        kritisch_vorher = self.update_noetig_kritisch()
        try:
            ergebnis = self.documents.empfangen(art, body)
        except config_check.NichtPruefbar:
            logger.warning("%s kann vorerst nicht geprueft werden, neuer Versuch in %s s", art,
                           PRUEFUNG_WIEDERHOLEN_SECONDS)
            self._zurueckgehalten[art] = body
            self._pruefung_at = self._clock() + PRUEFUNG_WIEDERHOLEN_SECONDS
            return
        except OSError as error:
            # Datentraeger beim Speichern: wie NichtPruefbar zurueckhalten; je Zurueckhalten eine ERROR-Zeile
            # (nur die Fehlerart, Regel 6), die Wiederholung alle 30 s bleibt still
            if art not in self._speicher_gemeldet:
                self._speicher_gemeldet.add(art)
                logger.error("%s zurueckgehalten: Speichern gescheitert (%s), neuer Versuch in %s s", art,
                             type(error).__name__, PRUEFUNG_WIEDERHOLEN_SECONDS)
            self._zurueckgehalten[art] = body
            self._pruefung_at = self._clock() + PRUEFUNG_WIEDERHOLEN_SECONDS
            return
        self._speicher_gemeldet.discard(art)
        if ergebnis is None:
            return
        self._publish("up/result", ergebnis.payload())
        if ergebnis.uebernommen:
            neu = self.documents.inhalt(art)
            assert neu is not None
            if art == KONFIGURATION:
                if not config_check.ist_leer(neu):
                    bootstrap.device_state_speichern(self._dir, "uebernommen")
                self._host_rufen("konfiguration_uebernommen", self.host.konfiguration_uebernommen, alt, neu)
            elif art == BEDIENUNG:
                with self._abwesend_sperre:  # der Server hat gesprochen: sein Dokument gilt wieder allein
                    self._abwesend_lokal.clear()
                    self._abwesend_temp.clear()
                    if self._leerstand_beendet:  # lehnt er das Ende ab, gilt sein Leerstand wieder
                        self._leerstand_beendet.clear()
                        self._leerstand_beendet_speichern()
                self._host_rufen("bedienung_uebernommen", self.host.bedienung_uebernommen, neu)
        if (angebot := angebot_aus(art, body)) is not None:
            # dasselbe Angebot, das der Speicher merkt, auch aus einer abgelehnten Konfiguration (ein Update kann der
            # Ausweg sein); ein ungueltiges laesst das vorherige stehen (R15, documents.angebot_aus)
            self._host_rufen("software_soll", self.host.software_soll, angebot.software)
        if art == KONFIGURATION:  # die Einstellung des Kunden zu Updates, ebenso auch aus einer abgelehnten Konfiguration
            self._host_rufen("updates_soll", self.host.updates_soll, self.documents.updates)
            if (kritisch := self.update_noetig_kritisch()) != kritisch_vorher:  # auch aus einer abgelehnten Konfiguration
                self._host_rufen("update_noetig_geaendert", self.host.update_noetig_geaendert, kritisch)

    def _zurueckgehaltene_pruefen(self, now: float) -> None:
        if not self._zurueckgehalten or now < self._pruefung_at:
            return
        for art, body in list(self._zurueckgehalten.items()):
            self._dokument(art, body)

    @staticmethod
    def _host_rufen(name: str, rueckruf: Callable[..., None], *args) -> None:
        try:
            rueckruf(*args)
        except Exception as error:
            # nur Fehlerart und innerster Frame: die Meldung kann Treiberparameter tragen (Regel 6)
            logger.error("Host-Rueckruf %s gescheitert (%s)%s", name, type(error).__name__, commands.fehlerort(error))

    def _host_wert(self, name: str, rueckruf: Callable[..., _T], *args) -> tuple[_T | None, bool]:
        """Host-Rueckruf im Takt: (Wert, gescheitert). Gescheitert loggt je Rueckruf und Fehlerart einmal
        (der Takt ruft jede Sekunde, Regel 6: nur Art und Ort); nach einem Erfolg meldet sich ein neuer Fehler wieder.
        Was ein gescheiterter Rueckruf bedeutet, entscheidet die Aufrufstelle (nie ein erfundener Wert zum Server)."""
        try:
            wert = rueckruf(*args)
        except Exception as error:
            art = f"{type(error).__name__}{commands.fehlerort(error)}"
            if (name, art) not in self._host_fehler:
                self._host_fehler.add((name, art))
                logger.error("Host-Rueckruf %s gescheitert (%s), weiter im Takt", name, art)
            return None, True
        if self._host_fehler:
            self._host_fehler = {eintrag for eintrag in self._host_fehler if eintrag[0] != name}
        return wert, False

    def _ergebnis_senden(self, body: dict) -> bool:
        return self._publish_nach_hello("up/result", body) is not None

    def _inventur_senden(self, command_id: str, daten: dict) -> list[int] | None:
        """mids der gesendeten Teile; None, wenn (noch) nicht alle hinausgingen. Das Register wartet auf ihr PUBACK."""
        teile = inventory.nachrichten(command_id, daten)  # ValueError (zu gross) wertet das Register aus
        if not self._bereit:
            return None
        mids = [self._publish("up/inventory", nachricht) for nachricht in teile]
        return None if None in mids else [mid for mid in mids if mid is not None]

    def _claim_state(self, payload: dict) -> commands.Outcome:
        """Uebernahmestand vom Server: Discovery, Seite und Zustand folgen im naechsten Takt. Gueltig ist
        nur uebernommen: frei wird das Geraet nur ueber new_claim_code mit neuem Code (der Server sendet claim_state
        nie anders); nicht_uebernommen zeigte hier den alten Code wieder, den der vorige Besitzer kennt."""
        state = payload.get("device_state")
        if state != "uebernommen":
            return commands.Failed("ungueltige_nutzlast", fehler.details("device_state", "unbekannt"))
        # Der Hinweis ist nur eine Anzeige: ein ungueltiger (falsche Form, zu lang, kein Text) wird verworfen, der
        # Uebernahmestand gilt trotzdem. Eine Ablehnung liesse das Geraet frei, waehrend der Server es als uebernommen fuehrt.
        hinweis = bootstrap.konto_hinweis_gueltig(payload.get("konto_hinweis"))
        bootstrap.device_state_speichern(self._dir, state)
        bootstrap.konto_hinweis_speichern(self._dir, hinweis)  # fehlt er, loescht das einen alten (Konto ohne Maske)
        return commands.Done({})

    def _zertifikat_erneuern(self, payload: dict) -> commands.Outcome:
        """Befehl zertifikat_erneuern: neuer TLS-Schluessel und CSR, Zertifikat vom Server (erneuerung), das neue Paar
        neben den alten Dateien, die MQTT-Anmeldung damit. Gelingt sie, ersetzt das Paar das alte und das Ergebnis traegt den
        Abdruck des neuen Zertifikats; sonst werden die neuen Dateien geloescht und das alte Paar verbindet wieder. Nie
        Schluessel oder PEM im Log."""
        if self._wechsel is not None or self.link is None or not self._bereit:
            return commands.Failed("intern")
        neu = identity.mit_neuem_tls_schluessel(self.identity)
        try:
            antwort = self._client_for(neu).certificate(erneuerung=True)
        except bootstrap.BootstrapError as error:
            logger.warning("Zertifikatswechsel: kein neues Zertifikat (%s)", type(error).__name__)
            return commands.Failed("intern")
        pem = antwort.zugang.certificate_pem
        if not identity.passt_zum_schluessel(neu, pem):
            logger.warning("Zertifikatswechsel: das Zertifikat gehoert nicht zum neuen Schluessel")
            return commands.Failed("intern")
        abdruck = identity.fingerprint(pem)
        bootstrap.erneuerung_ablegen(self._dir, neu, pem)
        self.link.stop()  # dieselbe Client-ID: zwei Verbindungen wuerden sich gegenseitig trennen
        self.link, self._bereit = None, False
        link = self._link_factory(neu.device_id, antwort.zugang, identity.tls_key_pem(neu), self._ereignis)
        try:
            link.start()
        except ValueError as error:  # TransportConfigError
            logger.warning("Zertifikatswechsel: neues Paar nicht verwendbar (%s)", type(error).__name__)
            bootstrap.erneuerung_verwerfen(self._dir)
            return commands.Failed("intern")  # der Takt baut den Link mit dem alten Paar neu auf
        self.link = link
        frist = self._clock() + WECHSEL_SEKUNDEN
        self._wechsel = _Wechsel(neu, link, abdruck, frist)
        return commands.Waiting(self._wechsel_pruefen, frist + 5)

    def _wechsel_pruefen(self) -> commands.Done | commands.Failed | None:
        wechsel = self._wechsel
        if wechsel is None:
            return commands.Failed("intern")
        link = self.link
        if link is not None and link is wechsel.link and link.connected and self._bereit:
            try:
                bootstrap.erneuerung_uebernehmen(self._dir)
            except OSError as error:
                logger.error("Zertifikatswechsel: neues Paar nicht ersetzt (%s)", type(error).__name__)
                return self._wechsel_abbrechen()
            self.identity, self._wechsel = wechsel.identitaet, None
            logger.info("Zertifikatswechsel: das neue Zertifikat gilt")
            return commands.Done({"fingerprint": wechsel.abdruck})
        if link is None or link is not wechsel.link or link.connect_failures > 0 or self._clock() > wechsel.frist:
            logger.warning("Zertifikatswechsel: Anmeldung mit dem neuen Zertifikat gescheitert, das alte gilt weiter")
            return self._wechsel_abbrechen()
        return None

    def _wechsel_abbrechen(self) -> commands.Failed:
        wechsel, self._wechsel = self._wechsel, None
        if wechsel is not None and self.link is wechsel.link:
            wechsel.link.stop()
            self.link, self._bereit = None, False  # der Takt baut den Link mit dem alten Paar neu auf
        bootstrap.erneuerung_verwerfen(self._dir)
        return commands.Failed("intern")

    def neuer_uebernahme_code(self) -> str:
        """Neuer Uebernahme-Code: erst beim Server melden (register mit neuem Code-Hash; der Server uebernimmt ihn nur
        fuer ein nicht uebernommenes Geraet), dann gilt er (nur im Speicher, nie in einer Datei). "neu" = angenommen,
        "keine_verbindung" = der Server hat den Hash nicht angenommen (der bisherige Code bleibt), "uebernommen" = das
        Geraet ist uebernommen. Nur im Geraete-Thread (Befehl new_claim_code, Rueckruf des Hosts); blockiert fuer die
        Dauer der Anfrage."""
        code = identity.new_claim_code()
        kandidat = replace(self.identity, claim_code=code)
        try:
            antwort = self._client_for(kandidat).register(**self._register_args())
        except bootstrap.BootstrapError as error:
            logger.warning("Neuer Uebernahme-Code nicht gemeldet (%s)", error)
            return "keine_verbindung"
        bootstrap.device_state_speichern(self._dir, antwort.device_state)
        if antwort.device_state != "nicht_uebernommen":
            return "uebernommen"
        with self._code_sperre:
            self.identity = kandidat
            self._code_angenommen = True
            # Der Server kennt nur den neuesten Hash: ein anhaengiger Code (und sein Fehlergrund) ist damit erledigt.
            self._anhaengig, self._anhaengig_in_identitaet, self._code_fehler_grund = None, False, None
        return "neu"

    @property
    def uebernahme_code(self) -> str | None:
        """Der Code, den ein Host zeigen darf: ein anhaengiger (die Seite zeigt ihn sofort, sein Hash geht beim ersten
        Netz an den Server), sonst der, dessen Hash der Server angenommen hat; None ohne Code oder nach einem
        Fehlergrund (code_fehler_grund). Aus jedem Thread lesbar."""
        with self._code_sperre:
            if self._code_fehler_grund is not None:
                return None
            if self._anhaengig is not None:
                return self._anhaengig
            return self.identity.claim_code if self._code_angenommen else None

    def _new_claim_code(self, payload: dict) -> commands.Outcome:
        """Befehl new_claim_code (HA und Server): dieselbe Methode wie der Knopfdruck des Gateways."""
        ergebnis = self.neuer_uebernahme_code()
        if ergebnis == "keine_verbindung":
            return commands.Failed("intern")
        if ergebnis == "uebernommen":
            return commands.Failed("bereits_uebernommen")
        return commands.Done({})

    def _wunsch_puffern(self, neu: wish.Wunsch) -> None:
        """Der Puffer haelt je Kreis einen Wunsch: ein Folgewunsch uebernimmt das noch nicht bestaetigte Ende des Leerstands
        (`leerstand: null`) des alten, statt es zu ueberschreiben."""
        alt = self.wunsch_puffer.wunsch(neu.kreis)
        if (alt is not None and alt.programm and "leerstand" in alt.programm and alt.programm["leerstand"] is None
                and "leerstand" not in (neu.programm or {})):
            neu = replace(neu, programm={**(neu.programm or {}), "leerstand": None})
        self.wunsch_puffer.setzen(neu)

    def _wunsch(self, begrenzt: float, roh: float | None, herkunft: str | None, durch: str | None, kreis: int) -> None:
        # herkunft, durch und kreis hat Device.wunsch schon geprueft (wish.pruefen_herkunft, wish.pruefen_kreis)
        neu = wish.neu(begrenzt, roh, kreis=kreis, basis_version=self.documents.version(BEDIENUNG),
                       uhr_synchron=self._uhr_synchron() is True, herkunft=herkunft, durch=durch, wall=self._wall())
        self._wunsch_puffern(neu)
        self.documents.mark_dirty()
        meldung = wish.begrenzt_meldung(roh, begrenzt, herkunft) if roh is not None else None
        self._eigene_meldung(wish.BEGRENZT_KEY, meldung)
        self._wunsch_senden()

    def _abwesend_wunsch(self, kreis: int, abwesend: dict | None, durch: str | None) -> None:
        """Away (Objekt) oder sein Ende (None) als Bedienwunsch mit Herkunft ha; ein angenommenes Away schliesst den
        Hinweis einer frueheren Ablehnung."""
        neu = wish.neu(None, None, kreis=kreis, basis_version=self.documents.version(BEDIENUNG),
                       uhr_synchron=self._uhr_synchron() is True, herkunft="ha", durch=durch, wall=self._wall(),
                       programm={"abwesend": abwesend})
        self._wunsch_puffern(neu)
        self.documents.mark_dirty()
        self._abwesend_hinweis = None
        self._wunsch_senden()

    def _uebersteuerung_wunsch(self, kreis: int, uebersteuerung: dict, herkunft: str | None, durch: str | None) -> None:
        """Die Uebersteuerung der kuehlen Phase als Bedienwunsch (werte.uebersteuerung) mit der Herkunft der Eingabe."""
        neu = wish.neu(None, None, kreis=kreis, basis_version=self.documents.version(BEDIENUNG),
                       uhr_synchron=self._uhr_synchron() is True, herkunft=herkunft, durch=durch, wall=self._wall(),
                       programm={"uebersteuerung": uebersteuerung})
        self._wunsch_puffern(neu)
        self.documents.mark_dirty()
        self._wunsch_senden()

    def _beenden_wunsch(self, kreis: int, art: str, begrenzt: float | None, roh: float | None,
                        uebersteuerung: dict | None, herkunft: str | None, durch: str | None) -> None:
        """Das Ende von Leerstand oder Away als ein Bedienwunsch: die Betriebsart null, dazu der Wunsch oder die
        Uebersteuerung der Phase danach."""
        programm: dict = {art: None}
        if uebersteuerung is not None:
            programm["uebersteuerung"] = uebersteuerung
        neu = wish.neu(begrenzt, roh, kreis=kreis, basis_version=self.documents.version(BEDIENUNG),
                       uhr_synchron=self._uhr_synchron() is True, herkunft=herkunft, durch=durch, wall=self._wall(),
                       programm=programm)
        self._wunsch_puffern(neu)
        self.documents.mark_dirty()
        if art == "abwesend":
            self._abwesend_hinweis = None
        if begrenzt is not None:
            meldung = wish.begrenzt_meldung(roh, begrenzt, herkunft) if roh is not None else None
            self._eigene_meldung(wish.BEGRENZT_KEY, meldung)
        self._wunsch_senden()

    def _wunsch_senden(self) -> None:
        for kreis in self.wunsch_puffer.kreise():
            wunsch = self.wunsch_puffer.wunsch(kreis)
            if not self._bereit or wunsch is None or not self.wunsch_puffer.offen(kreis):
                continue
            try:
                body = wunsch.payload()
            except nachrichten.Vertragsfehler as error:
                # Programmierfehler (Baustein: nur Feldnamen im Text, nie Werte); der Wunsch bleibt gepuffert, der
                # Takt ruft das jede Sekunde: je Text einmal loggen, der Rest des Takts laeuft weiter
                if str(error) != self._wunsch_fehler:
                    self._wunsch_fehler = str(error)
                    logger.error("up/wish nicht gebaut: %s", error)
                return
            self._wunsch_fehler = None
            self.wunsch_puffer.gesendet(kreis, self._publish("up/wish", body))

    def _entfernt_senden(self, now: float) -> None:
        """Hat der Nutzer beim Entfernen gewaehlt, das Geraet aus dem Konto zu loesen, geht die Wahl erst nach hello und
        nachdem der Status "abgemeldet" hinaus ist (der Server wirkt nur auf ein abgemeldetes Geraet). Der Host loescht
        die Wahl erst auf das PUBACK; ohne PUBACK geht sie nach ENTFERNT_WIEDERHOLUNG_SECONDS erneut hinaus."""
        if not self._bereit or now < self._entfernt_frei_ab:
            return
        if ((self._status or {}).get("runtime_status") or {}).get("status") != "abgemeldet":
            return
        wahl, gescheitert = self._host_wert("entfernen_wahl", self.host.entfernen_wahl)
        if gescheitert or wahl is None:
            return
        try:
            body = nachrichten.entfernt(wahl=wahl, ts=_iso(self._wall()))
        except nachrichten.Vertragsfehler as error:
            # Programmierfehler (nur Feldnamen im Text); je Text einmal loggen, der Takt ruft das jede Sekunde
            if self._publish_fehler.get("up/entfernt") != str(error):
                self._publish_fehler["up/entfernt"] = str(error)
                logger.error("up/entfernt nicht gebaut: %s", error)
            return
        self._entfernt_mid = self._publish("up/entfernt", body)
        if self._entfernt_mid is not None:
            self._entfernt_frei_ab = now + ENTFERNT_WIEDERHOLUNG_SECONDS

    def reset_melden(self) -> None:
        """Der Host loescht das Geraet gleich (Werksreset): eine letzte, mit dem Geraeteschluessel signierte Meldung
        up/zurueckgesetzt an den Server, damit er das Geraet sperrt. Hoechstens RESET_FRIST_SECONDS lang, aus jedem
        Thread; ein zweiter Aufruf aendert nichts. Kommt die Meldung nicht durch, loescht der Host trotzdem."""
        self._inbox.put(("reset_melden",))

    @property
    def reset_zugestellt(self) -> bool:
        """Der Server hat die Ruecksetzmeldung quittiert (PUBACK); aus jedem Thread lesbar. Der Host wartet vor dem
        Loeschen darauf (hoechstens seine Frist)."""
        return self._reset_zugestellt

    def _reset_vormerken(self) -> None:
        if self._reset is not None:
            return
        try:
            ts = str(int(self._echt()))  # echte Zeit wie im Bootstrap: der Server prueft die Signatur gegen seine Uhr
            signatur = identity.sign(self.identity.signing_key, *wire.ZURUECKGESETZT_SIGNATUR, int(ts),
                                     self.identity.device_id.encode())
            self._reset = nachrichten.zurueckgesetzt(ts=ts, signatur=signatur)
        except Exception as error:  # nie ein Wert im Log (Regel 6)
            logger.error("Ruecksetzmeldung nicht gebaut (%s)", type(error).__name__)
            return
        self._reset_offen = True
        self._reset_ende = self._clock() + RESET_FRIST_SECONDS

    def _reset_senden(self, now: float) -> None:
        """Nach hello hinaus, ohne PUBACK im Abstand RESET_WIEDERHOLUNG_SECONDS erneut; nach der Frist wird aufgegeben."""
        if not self._reset_offen or self._reset is None:
            return
        if now >= self._reset_ende:
            self._reset_offen = False
            logger.warning("Ruecksetzmeldung nicht zugestellt, Frist abgelaufen")
            return
        if not self._bereit or now < self._reset_frei_ab:
            return
        self._reset_mid = self._publish("up/zurueckgesetzt", self._reset)
        if self._reset_mid is not None:
            self._reset_frei_ab = now + RESET_WIEDERHOLUNG_SECONDS

    def _eigene_meldung(self, key: str, meldung: meldungen.Meldung | None) -> None:
        if key not in wire.MELDUNGEN:
            raise nachrichten.Vertragsfehler("eigene Meldung: key steht nicht in MELDUNGEN")
        if self._eigene.get(key) == meldung:
            return
        vorher = self._eigene.pop(key, None)
        if meldung is not None:
            self._eigene[key] = meldung
        # geschlossen wird mit der zuletzt offenen Meldung: so bleiben Code und Stufe des Items die der Meldung
        gesendet = meldung or vorher
        inhalt = (meldungen.draht(gesendet) if gesendet is not None
                  else {"code": None, "params": {}, "stufe": None})
        self._meldung_merken(nachrichten.meldung(key=key, offen=meldung is not None, ts=_iso(self._wall()), **inhalt))

    def _meldung_merken(self, item: dict) -> None:
        key = item["key"]
        if item["offen"]:
            self._meldungen[key] = item
        else:
            self._meldungen.pop(key, None)
        self._meldungen_neu[key] = item

    def _meldungen_senden(self, now: float) -> None:
        if not self._bereit or not self._meldungen_neu:
            return
        if self._meldungen_at is not None and now - self._meldungen_at < MELDUNGEN_MIN_SECONDS:
            return
        items = list(self._meldungen_neu.values())[:MELDUNGEN_JE_NACHRICHT]
        if self._publish("up/notifications", nachrichten.notifications(items)) is None:
            return
        self._meldungen_at = now
        for item in items:
            if self._meldungen_neu.get(item["key"]) is item:
                del self._meldungen_neu[item["key"]]

    def _kreisnummern(self) -> list[int]:
        """Die Kreise der gespeicherten Konfiguration; ohne eingerichtete Anlage nur Kreis 1 (der Ruhezustand meldet
        seinen Raum unter 1)."""
        nummern = [k for eintrag in kreisansicht.kreise(self.konfiguration() or {})
                   if isinstance(k := eintrag.get("kreis"), int) and not isinstance(k, bool)]
        return nummern or [KREIS]

    def _ursprungswerte_neu(self) -> dict:
        """Nur Namen, die in der Konfiguration (ursprungswerte, vom Server gespiegelt) fehlen, in
        den Grenzen von V1; was nicht passt, geht nicht hinaus (Log ohne Wert)."""
        konfiguration = self.konfiguration() or {}
        bekannt = kreisansicht.erste(konfiguration).get("ursprungswerte")  # bis zum Mehrkreisbetrieb: Kreis 1
        bekannt = bekannt if isinstance(bekannt, dict) else {}
        werte: dict = {}
        gemerkt, gescheitert = self._host_wert("ursprungswerte", self.host.ursprungswerte)
        if gescheitert or not isinstance(gemerkt, dict):
            return {}  # Rueckruf gescheitert: keine Ursprungswerte in diesem Status
        for name, wert in sorted(gemerkt.items(), key=lambda paar: str(paar[0])):
            if name in bekannt:
                continue
            if not _ursprungsname_ok(name) or not _ursprungswert_ok(wert):
                self._ursprung_warnen(name, "nicht meldbar")
            elif len(werte) >= wire.URSPRUNG_MAX_HEBEL:
                self._ursprung_warnen(name, f"ueber dem Limit von {wire.URSPRUNG_MAX_HEBEL} Hebeln, nicht gemeldet")
            else:
                werte[name] = wert
        return werte

    def _ursprung_warnen(self, name, grund: str) -> None:
        """Je Name einmal je Prozess, ohne Wert (der Takt ruft das jede Sekunde)."""
        anzeige = name if _ursprungsname_ok(name) else "?"
        if anzeige in self._ursprung_gewarnt:
            return
        self._ursprung_gewarnt.add(anzeige)
        logger.warning("Ursprungswert %s %s", anzeige, grund)

    def _status_senden(self, now: float, *, force: bool) -> None:
        if not self._bereit:
            return
        runtime_status, gescheitert = self._host_wert("runtime_status", self.host.runtime_status)
        kreise = []
        for kreis in self._kreisnummern():
            raum, raum_gescheitert = self._host_wert("raum", self.host.raum, kreis)
            if raum_gescheitert:
                gescheitert = True
            kreise.append({"kreis": kreis, "raum": raum})
        if gescheitert:
            return  # kein Status mit erfundenem Laufzeitstatus oder Raum; der naechste Takt versucht es erneut
        felder = {"zustand": self._zustand(runtime_status), "runtime_status": runtime_status,
                  "kreise": kreise,
                  "ursprungswerte": self._ursprungswerte_neu() or None}
        try:
            body = nachrichten.status(**felder, ts=_iso(self._wall()))
        except nachrichten.Vertragsfehler as error:
            # Vertragsverstoss der Rueckruf-Ergebnisse (Baustein: nur Feldnamen im Text, nie Werte); je Text einmal
            # loggen, der Takt ruft das jede Sekunde
            if str(error) != self._status_fehler:
                self._status_fehler = str(error)
                logger.error("up/status nicht gebaut: %s", error)
            return
        self._status_fehler = None
        vergleich = _vergleichbar({k: v for k, v in body.items() if k != "ts"})
        if not force:
            if vergleich == self._status:
                return
            if self._status_at is not None and now - self._status_at < STATUS_MIN_SECONDS:
                return
        if self._publish("up/status", body) is not None:
            self._status, self._status_at = vergleich, now
            self._status_erzwingen = False
