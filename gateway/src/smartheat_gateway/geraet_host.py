"""Das Gateway als Host des Geraetekerns: liefert dem Paket Faehigkeiten, Uhrzeit,
Treiberpruefung, Befehle und Anzeige und nimmt Konfiguration, Bedienung und Soll-Software entgegen. Alle Rueckrufe des
Geraetekerns laufen im Geraete-Thread.

Status und Raum der Laufzeit liegen im Prozess (GeraetZustand). Meldungen der Laufzeit gehen als up/notifications an den Server (MeldungSink:
show = offene kritische Meldung, withdraw = geschlossen, push = Ereignis). Die LED-Datei data/agent_state.json
schreibt die ZustandsDatei bei jedem Wechsel und mindestens jede Minute. Eine laufzeitrelevante neue
Konfiguration fordert einen Neustart an (geraet_host_basis.EV_RELOAD im Regel-Worker), ebenso eine neue, nicht leere
Konfiguration derselben Anlage, die die Abmelde-Markierung aufhebt; eine neue Bedienung geht als Soll-Eingang
an den Worker; kommt beides, bevor main() den Worker bindet (der Geraete-Thread laeuft schon), stellt
worker_binden den Neustart bzw. die letzte Bedienung nach. Der Wechsel von eingerichtet auf leer markiert das
Aufraeumen, das der naechste Start ausfuehrt (vergessen). Die Software-Bruecke sendet die Meldungen des
Updaters (software_meldungen.json, fortlaufende seq) als up/result mit dokument software und quittiert die zuletzt
gesendete seq in software_quittung.json.

Am Gateway entsteht und erscheint nie ein Uebernahme-Code: der Hash des Etikett-Codes steht im Werk (host/werk.json) und geht
mit der Seriennummer in register (register_felder). Die LED-Datei meldet nur zustand, seit, ts und uebernommen.

Einen Werksreset am Geraet gibt es nicht; die Ursprungswerte setzt nur die Abmeldung (sign_off) zurueck. Das hello traegt die
Seriennummer aus host/werk.json."""
import logging
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from smartheat_core import dateien, meldungen, zustandspfade
from smartheat_core.logtext import lesbar
from smartheat_core.zeitquelle import echte_epoche, fachliche_epoche
from smartheat_device import bootstrap, fehler, nachrichten, programm, wire
from smartheat_device.commands import CommandRegister
from smartheat_device.geraet_host_basis import GeraetHostBasis
from smartheat_device.host import Anzeige
from smartheat_gateway import anmeldung, befehle, betriebsart, ferndiagnose
from smartheat_gateway import config as gateway_config
from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.base import KIND_CLOUD
from smartheat_gateway.ferndiagnose import Ferndiagnose
from smartheat_gateway.laufzeitstart import LaufzeitStart
from smartheat_gateway.paths import Paths
from smartheat_gateway.texts import SHG_TEXTS
from smartheat_gateway.version import GATEWAY_VERSION
from smartheat_gateway.wlan_uebergabe import WlanUebergabe
from smartheat_gateway.zigbee import ZigbeeMirror
from smartheat_runtime import dokument_config
from smartheat_runtime.status import ohne_kreise

logger = logging.getLogger(__name__)

#: Weg-ID des Server-Katalogs je Treiber-ID des Gateways; ein neuer Treiber ohne Eintrag faellt im Test auf.
WEG_JE_TREIBER = {"simulation": "simulation", "vicare_cloud": "viessmann_vicare", "weishaupt_modbus": "weishaupt_modbus"}

UHR_MAX_ALTER_SECONDS = 300
WECHSEL_DATEI = "wlan/wlan_wechsel.json"  # im Host-Ordner, vom WLAN-Dienst des Hosts geschrieben (Vertragstest im Host-Paket)
SOFTWARE_SECONDS = 10
FRISCHE_KEY = "updates_veraltet"
FRISCHE_GRUENDE = ("ablauf", "kein_angebot")
HOST_FIELDS = ("netz", "dns", "zeit_synchron")
FUNK_ARTEN = ("fuehler", "thermostat")  # Geraete, deren Funkstrecke die Diagnose zeigt (kein Zwischenstecker)
FUNK_MAX = 32


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat()


def thermostat_unzulaessig(mirror: ZigbeeMirror, ieee) -> bool:
    """True, wenn der Spiegel `ieee` als definiertes Geraet kennt und es kein Thermostat ist."""
    geraet = mirror.device(ieee) if isinstance(ieee, str) else None
    return geraet is not None and geraet.definiert and geraet.art != "thermostat"


class GeraetZustand:
    """Status (Status-Modell Schema 2, die Zusammenfassung der Anlage) und je Kreis der Raum (ist, soll, soll_quelle, ts)
    der Laufzeit; None = keiner."""

    def __init__(self) -> None:
        self.status: dict | None = None
        self.raeume: dict[int, dict | None] = {}


class StatusSink:
    def __init__(self, zustand: GeraetZustand, beobachter: Callable[[dict], None] | None = None) -> None:
        self._zustand = zustand
        self._beobachter = beobachter

    def publish(self, event: dict) -> None:
        self._zustand.status = ohne_kreise(event)
        if self._beobachter is not None:
            self._beobachter(event)


class ZustandsDatei:
    """LED-Datei: {zustand, seit, ts, uebernommen}; bei einem Wechsel eines Felds sofort, sonst mindestens alle `every` s
    (der LED-Dienst zeigt eine Datei aelter als 5 min als stoerung). Wird hier nie gelesen, nur ueberschrieben."""

    def __init__(self, path: Path, now_iso: Callable[[], str], clock: Callable[[], float],
                 every: float = 60.0) -> None:
        self._path, self._now_iso, self._clock, self._every = path, now_iso, clock, every
        self._last: tuple[str, bool] | None = None
        self._last_at = 0.0
        self._since: str | None = None

    def update(self, zustand: str, *, uebernommen: bool = True) -> None:
        now = self._clock()
        stand = (zustand, uebernommen)
        if self._last == stand and now - self._last_at < self._every:
            return
        if self._last is None or self._last[0] != zustand:
            self._since = self._now_iso()
        dateien.schreiben_json(self._path, {"zustand": zustand, "seit": self._since, "ts": self._now_iso(),
                                            "uebernommen": uebernommen}, modus=dateien.LESBAR)
        self._last, self._last_at = stand, now


def vergessen(paths: Paths) -> bool:
    """Leere Konfiguration nach einer Einrichtung: Laufzeit-Ordner (Ursprungswerte, Notbetrieb, Abo-Frist,
    Soll-Speicher, Abmelde-Markierung), Inventur-Proben und die Anmeldedaten aller Cloud-Treiber weg; Geraetekern
    (device/, auch die Rastung) und Simulation bleiben. Beim Start eines frischen Prozesses, bevor die Laufzeit liest.
    Wirft nie; True nur, wenn alles weg ist. runtime/kreis-<n>/backup.json (Bindung an Einrichtung und Anlage) zuletzt und nur,
    wenn alles andere weg ist: bleibt etwas liegen, verwirft bind_to_tenant es bei der Einrichtung einer anderen Anlage.
    Scheitert ein Loeschen (EACCES, EIO), bleibt die Aufraeum-Markierung fuer den naechsten Start (wie im Add-on);
    exists() steht mit im try (wirft bei EIO/EACCES im stat)."""
    gescheitert = False

    def entfernen(path: Path, wie: Callable[[Path], object]) -> None:
        nonlocal gescheitert
        try:
            if path.exists():
                wie(path)
        except OSError as error:
            gescheitert = True
            logger.warning("%s nicht geloescht (%s), neuer Versuch beim naechsten Start", path.name,
                           type(error).__name__)

    def datei_weg(path: Path) -> None:
        path.unlink(missing_ok=True)  # zwischen exists und unlink verschwunden: weg

    def eintrag_weg(path: Path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    eintraege: list[Path] = []
    try:
        eintraege = zustandspfade.ohne_wiederherstellungspunkt(paths.runtime_dir)
    except OSError as error:
        gescheitert = True
        logger.warning("%s nicht geloescht (%s), neuer Versuch beim naechsten Start", paths.runtime_dir.name,
                       type(error).__name__)
    # Die Sicherungen `*.pre-<Release>` der Migrationen in device/ gehoeren zur alten Anlage, die der Rastung bleiben
    # mit ihr stehen; die im Laufzeit-Ordner sind oben schon erfasst.
    try:
        eintraege.extend(zustandspfade.migrationssicherungen(paths.device_dir))
    except OSError as error:
        gescheitert = True
        logger.warning("%s nicht geloescht (%s), neuer Versuch beim naechsten Start", paths.device_dir.name,
                       type(error).__name__)
    for path in eintraege:
        entfernen(path, eintrag_weg)
    entfernen(paths.schutz_offen, datei_weg)  # gehoert zur alten Anlage: keine Meldung an die naechste
    if not befehle.forget_inventory(paths):  # loggt selbst, eine Zeile je Datei
        gescheitert = True
    for driver_id, driver_type in registry.DRIVERS.items():
        if driver_type.kind != KIND_CLOUD:
            continue
        try:
            registry.create(driver_id, {}, paths, writer=False).forget_credentials()
        except Exception as error:
            gescheitert = True
            logger.error("Anmeldedaten von %s nicht geloescht (%s)", lesbar(str(driver_id)), type(error).__name__)
    # Erst die backup.json der Kreise, dann der (bis auf Neues) leere Ordner; jeder Schritt nur nach vollem Erfolg der
    # vorigen.
    if gescheitert:
        return False
    for path in zustandspfade.wiederherstellungspunkte(paths.runtime_dir):
        if gescheitert:
            return False
        entfernen(path, datei_weg)
    if gescheitert:
        return False
    entfernen(paths.runtime_dir, shutil.rmtree)
    if gescheitert:
        return False
    logger.info("Anlagengebundener Zustand geloescht (Gateway nicht mehr eingerichtet)")
    return True


class GatewayDeviceHost(GeraetHostBasis):
    host = "gateway"
    version = GATEWAY_VERSION
    code_am_geraet = False  # der Hash des Uebernahme-Codes steht im Werk, am Geraet entsteht kein Code
    wunsch_herkunft = "thermostat"
    texts = SHG_TEXTS

    def __init__(self, paths: Paths, mirror: ZigbeeMirror, *, host_dir: Path,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = fachliche_epoche,
                 echt: Callable[[], float] = echte_epoche,
                 neustart: Callable[[], None] | None = None,
                 boot_id: Callable[[], str | None] = ferndiagnose.boot_id_lesen,
                 laufzeit_start: LaufzeitStart | None = None) -> None:
        super().__init__()
        self.paths, self.mirror, self._host_dir = paths, mirror, host_dir
        self._ferndiagnose = Ferndiagnose(host_dir, boot_id=boot_id, merker=paths.startbericht_boot,
                                          laufzeit_start=laufzeit_start, jetzt=echt)
        #: Neustart der Laufzeit nach dem Markieren (sign_off); Standard: EV_RELOAD an den Worker
        self._neustart_weg = neustart if neustart is not None else self.neustart_anfordern
        #: `wall` ist die fachliche Zeit (Zeitstempel der Nachrichten und des Zustands, kann im Test versetzt sein);
        #: `echt` die Systemzeit, in der der Host-Dienst seine Dateien schreibt (host/status.json)
        self._clock, self._wall, self._echt = clock, wall, echt
        self.zustand = GeraetZustand()
        self.status_sink = StatusSink(self.zustand, self._schutz_beobachten)
        self._schutz_gemeldet: set[int] = set()  # Kreise, deren laufender Schutz schon als "ohne Eingriff" gemeldet ist
        # Kreise mit Ausloesung, deren Meldung der Geraetekern noch nicht an den Server gesendet hat; in
        # schutz_offen.json gespeichert und erst nach dem Versand gestrichen, damit ein Neustart vor dem Versand die
        # Meldung nicht verliert. Rueckruf des Geraetekerns (Geraete-Thread) und Beobachter (Worker) teilen sie.
        self._schutz_offen: set[int] = self._schutz_offen_laden()
        self._schutz_gepusht: set[int] = set()  # in diesem Prozess an den Geraetekern gegeben, Versand noch offen
        self._schutz_sperre = threading.Lock()
        self._datei = ZustandsDatei(paths.agent_state, lambda: _iso(self._wall()), clock)
        self._software_at: float | None = None
        self._led_fehler: str | None = None  # Fehlerart des letzten gescheiterten Schreibens der LED-Datei
        self._frische_grund: str | None = None  # Grund der offenen Frische-Meldung, None = keine offen
        # Datei zuletzt ungueltig (kaputt oder fremd): die eigene Warnung des Hosts kommt einmal je Lage, nicht je Takt
        # (die Warnung von `dateien.lesen_json` bei kaputtem JSON kommt dagegen je Lesen und ist nicht abstellbar)
        self._frische_ungueltig = False
        self._frische_fehler: str | None = None  # Typ der letzten unerwarteten Ausnahme beim Lesen, einmal geloggt
        self._funk_fehler: str | None = None  # Typ der letzten Ausnahme beim Lesen der Funkqualitaet, einmal geloggt
        #: Client zur WLAN-Einrichtung am Host (Betrieb: `runtime_main`); die Geraeteseite erreicht ihn ueber den Geraete-Host
        self.wlan: WlanUebergabe | None = None
        self._wlan_gesehen: int | None = None  # gemeldeter Zaehler von host/wlan_wechsel.json; None = noch nicht gelesen
        self._nur_lesen_gemeldet = False  # die Info "nur lesen" ging in diesem Prozess schon an den Geraetekern

    def aufraeumen_pfad(self) -> Path:
        return self.paths.aufraeumen

    def abgemeldet_pfad(self) -> Path:
        return self.paths.abgemeldet

    def entitlement_pfad(self, kreis: int) -> Path:
        return self.paths.entitlement(kreis)

    # --- Sicht der Laufzeit (host.GatewayHost) ---

    def snapshot(self) -> dict:
        """Auszug fuer Diagnoseseite und Befehl diagnostics, ohne Uebernahme-Code (den fuegt nur die Seite an)."""
        anzeige = self.letzte_anzeige
        host = dateien.lesen_json(self._host_dir / "status.json")
        return {
            "geraet": self.device.identity.device_id if self.device is not None else None,
            "zustand": anzeige.zustand if anzeige is not None else "startet",
            "eingerichtet": anzeige.eingerichtet if anzeige is not None else False,
            "nur_lesen": betriebsart.schreiben_gesperrt(),
            "versionen": {"gateway": GATEWAY_VERSION},
            "server_ok": anzeige.server_ok if anzeige is not None else False,
            "laufzeit": (self.zustand.status or {}).get("status"),
            "zigbee_stick": self.mirror.online is True,
            "funk": self._funk(),
            "host": {key: host[key] for key in HOST_FIELDS if key in host} if isinstance(host, dict) else {},
            "hinweise": list(anzeige.hinweise) if anzeige is not None else [],
            "meldungen": list(anzeige.meldungen) if anzeige is not None else [],
            "konfiguration_abgelehnt": anzeige.konfiguration_abgelehnt if anzeige is not None else None,
        }

    def _funk(self) -> list[dict]:
        """Funkqualitaet je Fuehler und Thermostat aus dem Spiegel (nur lesend), fuer die Einbau-Beurteilung der Funkstrecke:
        `linkquality` nur als ganze Zahl 0 bis 255 (sonst None), `alter_s` in ganzen Sekunden seit der letzten Meldung. Bei
        offenem Spiegel leer; ein Lesefehler kostet nur diesen Abschnitt, im Log steht der Typ einmal, nie ein Wert."""
        if self.mirror.online is not True:
            return []
        try:
            jetzt = self._clock()
            funk = []
            for geraet in self.mirror.devices():
                if geraet.art not in FUNK_ARTEN:
                    continue
                qualitaet = self.mirror.payload(geraet.ieee).get("linkquality")
                gesehen = self.mirror.last_seen(geraet.ieee)
                if gesehen is None:  # zurueckgespielte Meldung ohne frisches last_seen: der Wert kann Tage alt sein
                    qualitaet = None
                funk.append({
                    "ieee": geraet.ieee, "art": geraet.art,
                    "linkquality": qualitaet if type(qualitaet) is int and 0 <= qualitaet <= 255 else None,
                    "alter_s": None if gesehen is None else max(0, int(jetzt - gesehen)),
                })
                if len(funk) >= FUNK_MAX:
                    break
            self._funk_fehler = None
            return funk
        except Exception as error:
            art = type(error).__name__
            if art != self._funk_fehler:
                logger.warning("Funkqualitaet nicht lesbar (%s)", art)
            self._funk_fehler = art
            return []

    # --- DeviceHost ---

    def faehigkeiten(self) -> dict:
        """Bei jedem hello und jeder Registrierung neu gerechnet, auch je Takt verglichen; eine Aenderung loest ein
        neues hello aus (hoechstens 1 je 60 s). `programm` nur mit Zonendaten, Uhr-Port und je Kreis einem
        Thermostat als Soll-Ziel (_ZigbeeQuelle schreibt das Soll dorthin)."""
        wert = {"drivers": list(registry.driver_ids()), "zigbee": True, "updater": True, "testphase": True}
        if betriebsart.schreiben_gesperrt():
            wert["nur_lesen"] = True  # ohne Schreiben weder Kaelteschutz noch Programm
        else:
            wert["kaelteschutz"] = True
            if programm.angeboten(uhr_port=callable(getattr(self, "uhr_synchron", None)),
                                  soll_quellen=self._soll_quellen_schreibbar()):
                wert["programm"] = True
        return nachrichten.pruefen("faehigkeiten", wert, wire.CAPABILITY_FIELDS, wire.CAPABILITY_OPTIONAL)

    def _soll_quellen_schreibbar(self) -> list[bool]:
        """Je Kreis der Konfiguration: ein Thermostat ist als Soll-Ziel gebunden (leer ohne Konfiguration)."""
        konfiguration = self.konfiguration()
        schreibbar = []
        for nummer in self.kreis_nummern():
            try:
                thermostat = gateway_config.bindung(konfiguration, nummer).thermostat
            except dokument_config.ConfigError:
                thermostat = None
            schreibbar.append(thermostat is not None)
        return schreibbar

    def wege(self) -> list[str]:
        """Wege des Katalogs, die dieses Gateway ueber seine Treiber bedient (Treiber-ID -> Weg-ID)."""
        return sorted({WEG_JE_TREIBER[treiber] for treiber in registry.driver_ids()})

    def hello_felder(self) -> dict:
        """Das Gateway sendet im hello die Seriennummer aus dem Werk (host/werk.json), weder auto_update noch
        integration_version (nur der Host ha). Ohne gueltiges Werk fehlt sie: das Geraet baut dann kein hello."""
        werk = anmeldung.werk_lesen(self._host_dir / anmeldung.WERK_DATEI)
        return {"seriennummer": werk["seriennummer"]} if werk is not None else {}

    def rechner(self) -> dict | None:
        """Ferndiagnose status.rechner (Platz, Temperatur und Unterspannung aus host/diag-geraet.json, `neustarts` aus host/diag-start.json); Einzelheiten: ferndiagnose."""
        return self._ferndiagnose.rechner()

    def diagnose(self) -> dict | None:
        """Ferndiagnose status.diagnose aus host/wlan/diag-wlan.json und host/diag-geraet.json."""
        return self._ferndiagnose.diagnose()

    def startbericht(self) -> dict | None:
        """Ferndiagnose hello.startbericht, nur wenn host/diag-start.json von diesem Boot ist."""
        return self._ferndiagnose.startbericht()

    def startbericht_gesendet(self) -> None:
        """Merkt die boot_id im Datenordner der Laufzeit (neustartfest); Einzelheiten: ferndiagnose."""
        self._ferndiagnose.startbericht_gesendet()

    def register_felder(self) -> dict:
        """Das Gateway meldet im register die Seriennummer und den Hash des Uebernahme-Codes aus dem Werk
        (host/werk.json). Ohne gueltiges Werk {}: das Geraet verschiebt dann die Registrierung."""
        werk = anmeldung.werk_lesen(self._host_dir / anmeldung.WERK_DATEI)
        if werk is None:
            return {}
        return {"seriennummer": werk["seriennummer"], "claim_code_hash": werk["uebernahme_hash"]}

    def uhr_synchron(self) -> bool | None:
        """Zeitdienst des Hosts (host/status.json, Dienst hoststatus); aelter als 5 min oder unlesbar = unbekannt."""
        status = dateien.lesen_json(self._host_dir / "status.json")
        if not isinstance(status, dict):
            return None
        raw_ts = status.get("ts")
        if not isinstance(raw_ts, str):
            return None
        try:
            ts = datetime.fromisoformat(raw_ts)
        except ValueError:
            return None
        if ts.tzinfo is None or abs(self._echt() - ts.timestamp()) > UHR_MAX_ALTER_SECONDS:
            return None
        value = status.get("zeit_synchron")
        return value if isinstance(value, bool) else None

    def treiber_pruefen(self, bindung: dict) -> dict | None:
        """Jede unerwartete Ausnahme des Treibers (z. B. OverflowError) wird eine Ablehnung: sonst bekaeme die
        Konfiguration keine Antwort und software_soll liefe nie. Nur der Typname, Regel 6.

        Davor das Thermostat: kennt der Spiegel das gebundene Geraet als definiertes, das kein Thermostat ist,
        gingen Soll-Schreibvorgaenge an einen Fuehler oder Schalter. Ein unbekanntes oder noch nicht definiertes Geraet
        (Interview laeuft) lehnt nichts ab: der Server stellt eine abgelehnte Version nie erneut zu; der Start prueft
        es noch einmal (host.load)."""
        if thermostat_unzulaessig(self.mirror, bindung.get("thermostat") if isinstance(bindung, dict) else None):
            return fehler.details("thermostat", "nicht_erlaubt")
        try:
            return gateway_config.treiber_pruefen(self.paths, bindung)
        except Exception as error:
            art = type(error).__name__
            logger.error("Treiberpruefung gescheitert (%s), Konfiguration abgelehnt", art)
            return fehler.details("parameter", "ungueltig")

    def befehle_eintragen(self, register: CommandRegister) -> None:
        befehle.eintragen(register, befehle.Kontext(
            self.paths, self.mirror, konfiguration=self.konfiguration, runtime_status=lambda: self.zustand.status,
            neustart=self._neustart_weg, diagnostics=self.snapshot, stick=self._ferndiagnose.stick,
            clock=self._clock, wall=self._wall, hintergrund=self.hintergrund))

    def software_soll(self, software: dict | None) -> None:
        if dateien.lesen_json(self.paths.software_soll) != software or not self.paths.software_soll.exists():
            # 0644: der Updater (root) liest
            dateien.schreiben_json(self.paths.software_soll, software, modus=dateien.LESBAR)

    def updates_soll(self, updates: dict | None) -> None:
        if dateien.lesen_json(self.paths.updates_soll) != updates or not self.paths.updates_soll.exists():
            # 0644: der Updater (root) liest
            dateien.schreiben_json(self.paths.updates_soll, updates, modus=dateien.LESBAR)

    def runtime_status(self) -> dict | None:
        return self.zustand.status

    def raum_merken(self, kreis: int, raum: dict | None) -> None:
        """Worker-Thread des Kreises (raum.RaumPublisher): {ist, soll, soll_quelle, ts} fuer up/status."""
        self.zustand.raeume[kreis] = raum

    def raum(self, kreis: int = 1) -> dict | None:
        return self.zustand.raeume.get(kreis)

    def anzeigen(self, anzeige: Anzeige) -> None:
        self.letzte_anzeige = anzeige
        self.update_noetig_melden(anzeige)
        self._nur_lesen_melden()
        self._wlan_wechsel_melden(anzeige)
        try:
            self._datei.update(anzeige.zustand, uebernommen=self._uebernommen(anzeige))
        except Exception as error:  # die Software-Bruecke haengt nicht an der LED-Datei
            # Die Anzeige kommt jeden Takt: nur beim Wechsel der Fehlerart loggen, nicht jeden Takt.
            art = type(error).__name__
            if art != self._led_fehler:
                logger.error("LED-Datei nicht geschrieben (%s)", art)
                self._led_fehler = art
        else:
            if self._led_fehler is not None:
                logger.info("LED-Datei wieder geschrieben")
                self._led_fehler = None
        self._software_ergebnisse()

    def _uebernommen(self, anzeige: Anzeige) -> bool:
        """Das Feld `uebernommen` der LED-Datei, das der Host-Dienst fuer das Erststart-Fenster des Hotspots liest: nur ein sicher
        bekanntes `nicht_uebernommen` ergibt False. Gesperrt (nur im Speicher; auf der Platte bleibt `nicht_uebernommen`) und
        ein eingerichtetes Geraet zaehlen als uebernommen. Ohne bekannten Stand (`device_state` None): fehlt die Stand-Datei,
        ist es ein Neugeraet vor dem ersten Serverkontakt und braucht das Fenster (nicht uebernommen); ist sie da, aber
        unlesbar oder mit unbekanntem Wert, ist der Stand unbekannt, und unbekannt zaehlt als uebernommen (kein Zykeln)."""
        if anzeige.zustand == "gesperrt" or anzeige.eingerichtet:
            return True
        if anzeige.device_state is None:
            return (self.paths.device_dir / bootstrap.STATE_FILE).exists()
        return anzeige.device_state != "nicht_uebernommen"

    def soll_quelle_aus(self, aus: bool, wirksam: float | None) -> None:
        """Im Nur-Lese-Betrieb regelt das Geraet nichts weiter; "Thermostat ist aus, regelt weiter" waere falsch,
        also geht die Meldung gar nicht erst an den Geraetekern."""
        if betriebsart.schreiben_gesperrt():
            return
        super().soll_quelle_aus(aus, wirksam)

    def _nur_lesen_melden(self) -> None:
        """Bei Sperre geht die Info "nur lesen" einmal je Prozessstart als Ereignis an den Geraetekern (Server:
        Push und Mail); erst wenn der Geraetekern verbunden ist, damit sie nicht verloren geht."""
        if self._nur_lesen_gemeldet or self.device is None or not betriebsart.schreiben_gesperrt():
            return
        self._nur_lesen_gemeldet = True
        self.notify_sink.push("nur_lesen", meldungen.neu("meldung.nur_lesen"))

    @staticmethod
    def _zaehler(inhalt: object) -> int | None:
        """`zaehler` einer Datei (ganze Zahl >= 0), sonst None."""
        wert = inhalt.get("zaehler") if isinstance(inhalt, dict) else None
        return wert if isinstance(wert, int) and not isinstance(wert, bool) and wert >= 0 else None

    def _wlan_wechsel_melden(self, anzeige: Anzeige) -> None:
        """Hat der Host ein anderes WLAN des uebernommenen Geraets eingetragen (host/wlan_wechsel.json, Zaehler anders als
        der gemeldete; fehlt dieser Stand, gilt der aktuelle als gesehen), geht die Meldung "WLAN geaendert" einmal als Ereignis an den Geraetekern, egal wie viele Wechsel
        seit dem letzten Takt kamen. Erst wenn das Geraet uebernommen und der Geraetekern verbunden ist (sonst wird es
        spaeter nachgeholt); der gemeldete Stand bleibt im Datenordner, damit ein Neustart nichts doppelt meldet."""
        if self.device is None or anzeige.device_state != "uebernommen":
            return
        stand = self._zaehler(dateien.lesen_json(self._host_dir / WECHSEL_DATEI))
        if self._wlan_gesehen is None:
            gesehen = self._zaehler(dateien.lesen_json(self.paths.wlan_gesehen))
            if gesehen is None:
                # Kein (lesbarer) gemeldeter Stand: ein Wechsel vor der Uebernahme oder dem Besitzerwechsel ist keine
                # Meldung wert; der aktuelle Stand (ohne Wechseldatei 0) gilt als gesehen.
                self._wlan_gesehen = stand or 0
                self._wlan_gesehen_speichern()
                return
            self._wlan_gesehen = gesehen
        if stand is None or stand == self._wlan_gesehen:  # != statt >: der Host-Zaehler beginnt nach Verlust der Datei bei 0
            return
        self._wlan_gesehen = stand
        self.notify_sink.push("wlan_geaendert", meldungen.neu("meldung.wlan_geaendert"))
        self._wlan_gesehen_speichern()

    def _wlan_gesehen_speichern(self) -> None:
        try:
            dateien.schreiben_json(self.paths.wlan_gesehen, {"zaehler": self._wlan_gesehen}, modus=dateien.PRIVAT)
        except OSError as error:
            logger.warning("Stand der WLAN-Meldung nicht gespeichert (%s)", type(error).__name__)

    def _schutz_offen_laden(self) -> set[int]:
        """Gespeicherte offene Kreise; fehlende, kaputte oder unpassende Datei gilt als nichts offen."""
        raw = dateien.lesen_json(self.paths.schutz_offen)
        kreise = raw.get("kreise") if isinstance(raw, dict) else None
        if not isinstance(kreise, list):
            return set()
        return {k for k in kreise if isinstance(k, int) and not isinstance(k, bool) and 1 <= k <= 9999}

    def _schutz_offen_speichern(self) -> None:
        """Ohne offene Kreise gibt es keine Datei; ein Schreibfehler geht nur ins Log (die Meldung bleibt im Speicher)."""
        try:
            if self._schutz_offen:
                dateien.schreiben_json(self.paths.schutz_offen, {"kreise": sorted(self._schutz_offen)},
                                       modus=dateien.PRIVAT)
            else:
                self.paths.schutz_offen.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("Offene Kaelteschutz-Meldung nicht gespeichert (%s)", type(error).__name__)

    def _schutz_beobachten(self, event: dict) -> None:
        """Bei Sperre loest der Kaelteschutz (beide Ausloeser) und der Notfall-Boost weiter aus, schreiben aber nichts. Je
        Ausloesung eines Kreises geht einmal die Meldung "ohne Eingriff" an den Geraetekern (nie je Takt). Ist er noch
        nicht verbunden, bleibt die Ausloesung offen und geht beim naechsten Ereignis mit Verbindung nach, auch wenn der
        Schutz dann schon vorbei ist. Endet der Schutz, ist der Kreis fuer die naechste Ausloesung wieder frei."""
        if not betriebsart.schreiben_gesperrt():
            return
        for eintrag in event.get("kreise") or []:
            kreis = eintrag["kreis"]
            aktiv = eintrag.get("kaelteschutz", "aus") != "aus" or eintrag.get("boost") == "notfall"
            neu = aktiv and kreis not in self._schutz_gemeldet
            with self._schutz_sperre:
                if neu and kreis not in self._schutz_offen:
                    self._schutz_offen.add(kreis)
                    self._schutz_offen_speichern()
                elif not aktiv:
                    self._schutz_gemeldet.discard(kreis)
                # eine neue Ausloesung geht immer an den Geraetekern (gleicher Key: ersetzt eine noch ungesendete);
                # eine aus der Datei geladene oder vor dem Neustart ausgeloeste nur einmal je Prozess
                faellig = kreis in self._schutz_offen and (neu or kreis not in self._schutz_gepusht)
                if faellig and self.device is not None:
                    self._schutz_gepusht.add(kreis)
                    if aktiv:
                        self._schutz_gemeldet.add(kreis)
                else:
                    faellig = False
            if faellig:
                self.notify_sink.push(f"kreis-{kreis}:kaelteschutz_ohne_eingriff",
                                      meldungen.neu("meldung.kaelteschutz_ohne_eingriff"))

    def verbinden(self, device) -> None:
        super().verbinden(device)
        device.meldungen_gesendet = self._meldungen_gesendet

    def _meldungen_gesendet(self, items: list[dict]) -> None:
        """Rueckruf des Geraetekerns nach dem Versand von up/notifications: erst jetzt gilt die Meldung "ohne Eingriff"
        eines Kreises als zugestellt und verlaesst die Datei."""
        gesendet = {item.get("kreis") for item in items if item.get("code") == "meldung.kaelteschutz_ohne_eingriff"}
        with self._schutz_sperre:
            erledigt = self._schutz_offen & gesendet
            if not erledigt:
                return
            self._schutz_offen -= erledigt
            self._schutz_gepusht -= erledigt
            self._schutz_offen_speichern()

    # --- Software-Bruecke ---

    def _frische_melden(self) -> None:
        """Die Frische-Warnung des Updaters (updates_veraltet.json) als Meldung des Geraets: gueltig = offen (bei
        Aenderung des Grundes neu), null, fehlend oder ungueltig = geschlossen, wenn offen. Der Updater darf `meldungen`
        nicht importieren und legt nur Code, Grund und Stufe ab; hier zaehlt allein der Katalog: Code genau der des
        Katalogs, Grund aus FRISCHE_GRUENDE, Stufe und Text nie aus der Datei. Eine Ausnahme stoert den Takt nie: der
        Typ wird einmal geloggt, die Meldung bleibt, wie sie ist."""
        try:
            self._frische_abgleichen()
            self._frische_fehler = None
        except Exception as error:  # der Takt der Software-Bruecke darf daran nie scheitern
            art = type(error).__name__
            if art != self._frische_fehler:
                logger.warning("Frische-Meldung nicht abgeglichen (%s)", art)
            self._frische_fehler = art

    def _frische_abgleichen(self) -> None:
        pfad = self.paths.updates_veraltet
        raw = dateien.lesen_json(pfad)
        if raw is None and pfad.exists():
            # `lesen_json` liefert auch fuer kaputtes JSON None: eine vorhandene Datei ohne Inhalt ist ungueltig wie eine
            # fremde, nur eine fehlende Datei gilt als "keine Warnung"
            grund, gueltig = None, False
        else:
            grund, gueltig = self._frische_lesen(raw)
        if not gueltig and not self._frische_ungueltig:
            logger.warning("Frische-Datei %s ungueltig (%s), keine Meldung", pfad.name, type(raw).__name__)
        self._frische_ungueltig = not gueltig
        if grund == self._frische_grund:
            return
        if grund is None:
            self.notify_sink.withdraw(FRISCHE_KEY)
        else:
            self.notify_sink.show(FRISCHE_KEY, meldungen.neu("meldung.updates_veraltet", grund=grund))
        self._frische_grund = grund

    @staticmethod
    def _frische_lesen(raw: object) -> tuple[str | None, bool]:
        """(Grund, Datei gueltig): fehlende Datei und `meldung: null` sind gueltig ohne Grund."""
        if raw is None:
            return None, True
        eintrag = raw.get("meldung", False) if isinstance(raw, dict) else False
        if eintrag is None:
            return None, True
        if not isinstance(eintrag, dict) or eintrag.get("code") != "meldung.updates_veraltet":
            return None, False
        params = eintrag.get("params")
        grund = params.get("grund") if isinstance(params, dict) else None
        if not isinstance(grund, str) or grund not in FRISCHE_GRUENDE:
            return None, False
        return grund, True

    def _software_ergebnisse(self) -> None:
        now = self._clock()
        if self.device is None or (self._software_at is not None and now - self._software_at < SOFTWARE_SECONDS):
            return
        self._software_at = now
        self._frische_melden()
        raw = dateien.lesen_json(self.paths.software_meldungen)
        eintraege = raw.get("meldungen") if isinstance(raw, dict) else None
        if not isinstance(eintraege, list):
            return
        quittung = dateien.lesen_json(self.paths.software_quittung)
        gesendet = quittung.get("seq") if isinstance(quittung, dict) and isinstance(quittung.get("seq"), int) else 0
        offen = [e for e in eintraege if isinstance(e, dict) and isinstance(e.get("seq"), int) and e["seq"] > gesendet
                 and isinstance(e.get("version"), str) and e.get("result") in ("ok", "rollback")]
        for eintrag in sorted(offen, key=lambda e: e["seq"]):
            ok = eintrag["result"] == "ok"
            grund: str | None = None
            if not ok:
                reason = eintrag.get("reason")
                grund = reason if isinstance(reason, str) and reason in wire.SOFTWARE_ERRORS else "ungesund"
            if not self.device.ergebnis_software(eintrag["version"], ok, grund):
                return
            dateien.schreiben_json(self.paths.software_quittung, {"seq": eintrag["seq"]}, modus=dateien.LESBAR)
