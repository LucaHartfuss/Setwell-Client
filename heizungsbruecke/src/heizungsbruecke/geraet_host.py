"""Das HA-Add-on als Host des Geraetekerns: liefert Faehigkeiten (keine Treiber, kein Zigbee, kein
updater), Uhr aus dem Supervisor, den HA-Teil der Konfigurationspruefung, die Befehle (inventory, sign_off,
diagnostics; HA-fremde Befehle nicht_unterstuetzt) und nimmt Konfiguration und Bedienung entgegen. Alle Rueckrufe laufen
im Geraete-Thread und werfen nicht (ausser NichtPruefbar aus treiber_pruefen, siehe dokument.zuordnung_pruefen, und
einem OSError der Markierung aus konfiguration_vorbereiten, siehe geraet_host_basis). Eine laufzeitrelevante neue
Konfiguration fordert einen Neustart an (geraet_host_basis.EV_RELOAD im Regel-Worker), ebenso eine neue, nicht leere
Konfiguration derselben Anlage, die die Abmelde-Markierung aufhebt; der Wechsel von eingerichtet auf leer
markiert das Aufraeumen vor dem Speichern.
Eine neue Bedienung geht als Soll-Eingang (portal) an den Worker, der Soll-Eingang schreibt sie in den Soll-Speicher und
gleicht die Soll-Entity an; kommt sie vor dem Binden, stellt worker_binden die letzte nach. Status
(runtime_status_event) und Raum (raum_merken je Kreis, HaHost) legt der Worker-Thread hier ab, der Geraete-Thread liest
sie fuer up/status. Meldungen der Laufzeit gehen wie beim Gateway (MeldungSink) als up/notifications an den Server und
zusaetzlich an HA (notify_sink_fuer). anzeigen meldet Geraete-ID, Uebernahmestand und Code an die Supervisor-Discovery
(discovery.Discovery)."""
import logging
import time
from collections.abc import Callable
from pathlib import Path

from heizungsbruecke import config, dokument, inventur
from heizungsbruecke.discovery import Discovery
from heizungsbruecke.geraet_status import GeraetStatus
from heizungsbruecke.ha_sinks import GeraetUndHaSink, HaNotifySink
from heizungsbruecke.integration_stand import IntegrationStand
from heizungsbruecke.push_stand import PushStand
from heizungsbruecke.version import ADDON_VERSION
from smartheat_core import meldungen
from smartheat_device import fehler, nachrichten, programm, wire
from smartheat_device.commands import CommandRegister, Done, Failed, Outcome, Waiting
from smartheat_device.geraet_host_basis import SIGN_OFF_WAIT_SECONDS, GeraetHostBasis, abmeldung_abwarten
from smartheat_device.host import Anzeige
from smartheat_runtime import dokument_config
from smartheat_runtime.dokument_config import ConfigError

logger = logging.getLogger(__name__)

UHR_CACHE_SECONDS = 60
AUTO_UPDATE_CACHE_SECONDS = 60
INVENTUR_SECONDS = 120
CODE_FRIST_SECONDS = 3600  # so lange nach der Annahme des Hashs steht der Uebernahme-Code in der Discovery
_FREMD = ("zigbee_permit_join", "zigbee_devices", "driver_login")
#: Schluessel der Meldung zur veralteten Integration (Kennung der Persistent Notification in HA).
INTEGRATION_VERALTET = "integration_veraltet"


def _push_key(stufe: str, kreis: int | None) -> str:
    """Schluessel der Geraete-Meldung je Stufe und Kreis (ein Kreis geht als Praefix, nachrichten.draht_key)."""
    key = f"push_nicht_zugestellt_{stufe}"
    return key if kreis is None else f"kreis-{kreis}:{key}"


def _push_ordnung(eintrag: tuple[str, int | None]) -> tuple[int, str]:
    return (eintrag[1] or 0, eintrag[0])


def _nicht_unterstuetzt(payload: dict) -> Failed:
    return Failed("nicht_unterstuetzt")


class HaDeviceHost(GeraetHostBasis):
    host = "ha"
    version = ADDON_VERSION
    code_am_geraet = True  # Code und Hash entstehen am Geraet (Uebernahme-Code im Add-on)
    wunsch_herkunft = "soll_entity"

    def __init__(self, ha_api, supervisor, *, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__()
        self._ha, self._supervisor, self._clock = ha_api, supervisor, clock
        # aktuelle ID des Geraets fuer das Ereignis smartheat_meldung (__main__.verdrahten); die Identitaet wechselt im Prozess
        self.geraet_id: Callable[[], str | None] = lambda: None
        self.status_sink: GeraetStatus | None = None  # StatusSink der Laufzeit und Anzeige (__main__.verdrahten)
        self.discovery: Discovery | None = None  # Supervisor-Meldung (__main__.verdrahten)
        self.claim_code: Callable[[], str | None] = lambda: None  # Uebernahme-Code des Geraets (__main__.verdrahten)
        self._code_ab: float | None = None  # monotone Zeit, zu der der Server den angeforderten Code-Hash annahm
        self.runtime_status_event: dict | None = None  # letztes Status-Ereignis der Laufzeit (laufzeit_merken)
        self.integration_stand = IntegrationStand()  # Lebenszeichen der Integration (geraet_trigger.build)
        self._integration_veraltet_offen = False  # Meldung zur veralteten Integration in HA offen (_integration_pruefen)
        self.push_stand = PushStand()  # aufgegebene Push-Eintraege der Integration (geraet_trigger.build)
        self._push_offen: set[tuple[str, int | None]] = set()  # als Geraete-Meldung offen (_push_pruefen)
        self._push_start_geschlossen = False  # die Meldungen eines frueheren Prozesses sind geschlossen
        self._raeume: dict[int, dict | None] = {}  # je Kreis der Raum des letzten Takts
        self._uhr: tuple[float, bool | None] | None = None
        self._auto_update: tuple[float, bool | None] | None = None

    def aufraeumen_pfad(self) -> Path:
        return config.AUFRAEUMEN_PATH

    def abgemeldet_pfad(self) -> Path:
        return config.ABGEMELDET_PATH

    def entitlement_pfad(self, kreis: int) -> Path:
        return config.entitlement_path(kreis)

    # --- Sicht der Laufzeit (HaHost) ---

    def notify_sink_fuer(self, services: list[str]) -> GeraetUndHaSink:
        """Meldungen der Laufzeit an den Geraetekern (Portal, Betreiber-Alarm geraetemeldung; HA-Geraete wie
        Gateways) und an HA (Notify-Dienste, persistent_notification)."""
        return GeraetUndHaSink(self.notify_sink, HaNotifySink(self._ha, services), lambda: self.geraet_id())

    def raum_merken(self, kreis: int, raum: dict | None) -> None:
        """Worker-Thread des Kreises (raum.RaumPublisher): {ist, soll, soll_quelle, ts} fuer up/status."""
        self._raeume[kreis] = raum

    # --- Away aus Home Assistant (geraet_trigger): der Geraetekern fuehrt aus, ohne Geraet gibt es nichts anzunehmen ---

    def abwesend_setzen(self, kreis: int, bis, temp: float | None, durch: str | None) -> str | None:
        """Worker-Thread des Kreises: None (angenommen) oder der feste Ablehnungsgrund des Geraetekerns."""
        return self.device.abwesend_setzen(kreis, bis, temp, durch) if self.device is not None else "kreis"

    def abwesend_beenden(self, kreis: int, durch: str | None) -> str | None:
        return self.device.abwesend_beenden(kreis, durch) if self.device is not None else "kreis"

    def abwesend_abgelehnt(self, grund: str) -> None:
        if self.device is not None:
            self.device.abwesend_abgelehnt(grund)

    # --- DeviceHost ---

    def faehigkeiten(self) -> dict:
        """Bei jedem hello und jeder Registrierung neu gerechnet, auch je Takt verglichen; eine Aenderung loest ein
        neues hello aus (hoechstens 1 je 60 s). `programm` nur mit Zonendaten, Uhr-Port und je Kreis einer
        schreibbaren Soll-Entity (nur eine Climate-Entity ist schreibbar, HaSollQuelle)."""
        wert = {"drivers": [], "zigbee": False, "testphase": True, "kaelteschutz": True}
        if programm.angeboten(uhr_port=callable(getattr(self, "uhr_synchron", None)),
                              soll_quellen=self._soll_quellen_schreibbar()):
            wert["programm"] = True
        return nachrichten.pruefen("faehigkeiten", wert, wire.CAPABILITY_FIELDS, wire.CAPABILITY_OPTIONAL)

    def _soll_quellen_schreibbar(self) -> list[bool]:
        """Je Kreis der Konfiguration: die Soll-Entity ist eine Climate-Entity (leer ohne Konfiguration)."""
        konfiguration = self.konfiguration()
        schreibbar = []
        for nummer in self.kreis_nummern():
            try:
                soll = dokument.bindung(konfiguration, nummer).soll_entity
            except ConfigError:
                soll = None
            schreibbar.append(soll is not None and soll.partition("::")[0].startswith("climate."))
        return schreibbar

    def wege(self) -> list[str]:
        """Wege des Katalogs, fuer die dieser Host Schreibziele zulaesst (Wege der Tabelle SCHREIB_PLATTFORM ohne die
        gesperrten Zeilen, GESPERRTE_SCHREIBZEILEN)."""
        return sorted({weg for weg, hebelsatz in dokument.SCHREIB_PLATTFORM
                       if (weg, hebelsatz) not in dokument.GESPERRTE_SCHREIBZEILEN})

    def uhr_synchron(self) -> bool | None:
        """dt_synchronized aus GET /host/info; kein bool oder Fehler = unbekannt (gilt als nicht synchron). Der Aufruf
        blockiert den Geraete-Thread hoechstens supervisor.TIMEOUT_SECONDS (5 s) und hoechstens einmal je
        UHR_CACHE_SECONDS: vertretbar (Bootstrap und Bedienwunsch fragen selten, ein Hintergrund lohnt nicht)."""
        now = self._clock()
        if self._uhr is not None and now - self._uhr[0] < UHR_CACHE_SECONDS:
            return self._uhr[1]
        try:
            value = self._supervisor.host_info().get("dt_synchronized")
            result = value if isinstance(value, bool) else None
        except Exception as error:
            logger.warning("Uhrzeit des Hosts unbekannt (%s)", type(error).__name__)
            result = None
        self._uhr = (now, result)
        return result

    def register_felder(self) -> dict:
        """HA steuert nichts zum register bei: Hash und Code entstehen am Geraet, es gibt keine Seriennummer."""
        return {}

    def hello_felder(self) -> dict:
        """Die Felder des hello, die nur dieser Host sendet: der Schalter fuer automatische Updates des Add-ons (nur
        gelesen, hoechstens einmal je AUTO_UPDATE_CACHE_SECONDS; unlesbar = None) und die Version der Integration (None
        ohne frisches Lebenszeichen)."""
        now = self._clock()
        if self._auto_update is None or now - self._auto_update[0] >= AUTO_UPDATE_CACHE_SECONDS:
            try:
                wert = self._supervisor.addon_auto_update()
                schalter = wert if isinstance(wert, bool) else None
            except Exception as error:
                logger.warning("Schalter fuer automatische Updates unbekannt (%s)", type(error).__name__)
                schalter = None
            self._auto_update = (now, schalter)
        return {"auto_update": self._auto_update[1], "integration_version": self.integration_stand.version(now)}

    def treiber_pruefen(self, konfiguration: dict) -> dict | None:
        """HA-Teil der Pruefung (config_check gibt fuer Host ha ein Dokument mit dem einen Kreis, der geprueft wird; sein
        Referenzraum traegt die Fuehler aller Raeume): details oder None. Gegen die uebernommene Konfiguration
        (Dokumentspeicher, ohne Sperre lesbar): bleiben Bindung, Raumfuehler und Hebelsatz gleich, entfaellt der HA-Teil.
        Wirft NichtPruefbar, wenn HA gerade nicht antwortet (der Geraetekern prueft spaeter erneut)."""
        return dokument.zuordnung_pruefen(konfiguration, self._ha, self.konfiguration())

    def befehle_eintragen(self, register: CommandRegister) -> None:
        # inventory liest nur: fiel ein Neustart in die Erkennung, laeuft sie bei der erneuten Zustellung noch einmal,
        # statt mit "intern" zu enden. Grenze: hoechstens eine Abfrage je Neustart, solange der Server den
        # Befehl zustellt (bis expires_at); eine Neustart-Schleife wiederholte sie je Neustart.
        register.register("inventory", self._inventory, wiederholbar=True)
        # sign_off ist idempotent (die Markierung setzt den Neustart nur einmal): nach dem Neustart laeuft es erneut,
        # damit das Ergebnis kommt, sobald der Status "abgemeldet" zeigt (D1: wiederholbar).
        register.register("sign_off", self._sign_off, wiederholbar=True)
        register.register("diagnostics", self._diagnostics)
        for kind in _FREMD:
            register.register(kind, _nicht_unterstuetzt)

    def software_soll(self, software: dict | None) -> None:
        """HA-Add-ons aktualisiert der Supervisor; die Faehigkeit updater fehlt."""

    def updates_soll(self, updates: dict | None) -> None:
        """Ebenso: ohne Updater gibt es nichts, was die Einstellung zu Updates liest."""

    def runtime_status(self) -> dict | None:
        return self.runtime_status_event

    def raum(self, kreis: int = 1) -> dict | None:
        return self._raeume.get(kreis)

    def anzeigen(self, anzeige: Anzeige) -> None:
        self.letzte_anzeige = anzeige
        self.update_noetig_melden(anzeige)
        sink = self.status_sink
        if sink is not None and hasattr(sink, "anzeige"):
            try:
                sink.anzeige(anzeige)
            except Exception as error:
                logger.warning("Status-Ereignis nicht gesendet (%s)", type(error).__name__)
        if self.discovery is not None and self.device is not None:
            # sendet nur bei Aenderung (und drosselt Wiederholungen nach Fehlern): ein Aufruf je Takt ist billig.
            # Gesperrt steht nur im Speicher (device_state bleibt nicht_uebernommen), die Discovery meldet es trotzdem.
            zustand = "gesperrt" if anzeige.zustand == "gesperrt" else anzeige.device_state
            try:
                self.discovery.aktualisieren(self.device.identity.device_id, zustand,
                                             self.claim_code() if anzeige.code_zeigen and self._code_gilt() else None)
            except Exception as error:
                logger.warning("Discovery nicht aktualisiert (%s)", type(error).__name__)
        try:
            self._integration_pruefen()
        except Exception as error:
            logger.warning("Meldung zur Integration nicht gesetzt (%s)", type(error).__name__)
        try:
            self._push_pruefen()
        except Exception as error:
            logger.warning("Meldung zum Push nicht gesetzt (%s)", type(error).__name__)

    def _code_gilt(self) -> bool:
        """Der angeforderte Uebernahme-Code darf in die Discovery: hoechstens CODE_FRIST_SECONDS nach der Annahme."""
        return self._code_ab is not None and self._clock() - self._code_ab <= CODE_FRIST_SECONDS

    def code_anfordern(self) -> None:
        """Die Integration verlangt den Uebernahme-Code (stdin-Befehl `code`): ein neuer Code wird beim Server
        angemeldet, und erst nach dessen Annahme steht er fuer CODE_FRIST_SECONDS in der Discovery (der naechste Takt
        meldet ihn, nach Ablauf meldet der Takt wieder ohne). Nur fuer ein nicht uebernommenes Geraet; sonst und bei
        Ablehnung bleibt die Discovery ohne Code. Geraete-Thread (Device.im_geraete_thread); blockiert fuer die Dauer
        der Anfrage. Nie den Code ins Log."""
        anzeige = self.letzte_anzeige
        if self.device is None or anzeige is None or anzeige.device_state != "nicht_uebernommen":
            logger.info("Uebernahme-Code angefordert: das Geraet ist nicht im Zustand nicht_uebernommen, ignoriert")
            return
        ergebnis = self.device.neuer_uebernahme_code()
        if ergebnis != "neu":
            logger.info("Uebernahme-Code angefordert: nicht angelegt (%s)", ergebnis)
            return
        self._code_ab = self._clock()

    def _push_pruefen(self) -> None:
        """Je (Stufe, Kreis) eine Geraete-Meldung: offen, solange die Integration binnen der Frist einen Push-Eintrag
        dieser Stufe und dieses Kreises aufgegeben hat, sonst zu. Der Stand wird erst nach dem Melden uebernommen; schlaegt
        es fehl, versucht der naechste Takt es erneut."""
        if self.device is None:
            return
        offen = set(self.push_stand.offen(self._clock()))
        self._push_start_schliessen(offen)
        for stufe, kreis in sorted(offen - self._push_offen, key=_push_ordnung):
            self._melden(_push_key(stufe, kreis), meldungen.neu(meldungen.PREFIX + "push_nicht_zugestellt", stufe=stufe),
                         offen=True)
            self._push_offen.add((stufe, kreis))
        for stufe, kreis in sorted(self._push_offen - offen, key=_push_ordnung):
            self._melden(_push_key(stufe, kreis), None, offen=False)
            self._push_offen.discard((stufe, kreis))

    def _push_start_schliessen(self, offen: set[tuple[str, int | None]]) -> None:
        """Einmal je Start, sobald die Kreise bekannt sind: beide Stufen anlagenweit und je Kreis zu melden. Der Stand
        der aufgegebenen Eintraege ueberlebt keinen Neustart, der Server schliesst Geraete-Meldungen aber nicht von
        selbst: eine vor dem Neustart offene Meldung bliebe sonst fuer immer stehen. Ein Schliessen ohne offene Meldung
        ist beim Server wirkungslos. Gemeldet wird nach dem Eintragen der Kreise im ersten Takt, in dem die Konfiguration
        da ist; scheitert ein Aufruf, wiederholt der naechste Takt alles."""
        if self._push_start_geschlossen or self.konfiguration() is None:
            return
        for kreis in (None, *self.kreis_nummern()):
            for stufe in ("rot", "orange"):
                if (stufe, kreis) not in offen:
                    self._melden(_push_key(stufe, kreis), None, offen=False)
        self._push_start_geschlossen = True

    def _integration_pruefen(self) -> None:
        """Offen, solange die Integration veraltet ist, sonst zu (auch nach Ablauf der Frist des Lebenszeichens).
        Nur diese Persistent Notification: die Integration kann sie nicht selbst zeigen, der Server erfaehrt nichts.
        Schlaegt HA fehl, bleibt der Stand unveraendert und der naechste Takt versucht es erneut."""
        veraltet = self.integration_stand.veraltet(self._clock())
        if veraltet == self._integration_veraltet_offen:
            return
        sink = HaNotifySink(self._ha, [])
        if veraltet:
            sink.show(INTEGRATION_VERALTET, meldungen.neu("meldung.integration_veraltet"))
        else:
            sink.withdraw(INTEGRATION_VERALTET)
        self._integration_veraltet_offen = veraltet

    # --- Befehle ---

    def _inventory(self, payload: dict) -> Outcome:
        """Momentaufnahme nach dem Filter des Servers (stunden 0) im Hintergrund: die HA-API (Registry per
        WebSocket, Zustaende, Dienste) haelt den Geraete-Thread nie auf. Antwortet HA bis INVENTUR_SECONDS nicht, endet
        der Befehl mit ha_nicht_erreichbar. Nur die Fehlerart ins Log, nie Inhalte (Regel 6). Verletzt die Inventur
        den Vertrag (Vertragsfehler: nur Feldnamen), endet der Befehl mit intern."""
        filter_ = payload.get("filter")
        if not isinstance(filter_, dict):
            return Failed("ungueltige_nutzlast", fehler.details("filter", "fehlt" if filter_ is None else "ungueltig"))
        if (details := inventur.filter_pruefen(filter_)) is not None:
            return Failed("ungueltige_nutzlast", details)
        future = self.hintergrund.submit(lambda: inventur.inventur(self._ha, filter_))
        frist = self._clock() + INVENTUR_SECONDS

        def check() -> Done | Failed | None:
            if not future.done():
                if self._clock() >= frist:
                    future.cancel()
                    return Failed("ha_nicht_erreichbar")
                return None
            try:
                return Done({}, inventur=future.result())
            except nachrichten.Vertragsfehler:
                raise  # Programmierfehler: das Register meldet intern, Fehlerart und Ort stehen im Log (kein Wert)
            except Exception as error:
                logger.warning("Inventur gescheitert (%s)", type(error).__name__)
                return Failed("ha_nicht_erreichbar")

        return Waiting(check, frist)

    def _abmelden(self, freigeben: bool = False) -> tuple[str, bool] | None:
        """Gemeinsamer Schritt von sign_off und lokal_abmelden: Abmelde-Markierung fuer die Anlage setzen und bei einer
        neuen Markierung neu starten (dieselbe Quelle wie konfiguration_uebernommen). Mit freigeben traegt die
        Markierung die Wahl, das Geraet aus dem Konto zu loesen. Liefert (Anlage, neu) mit neu = Markierung eben
        gesetzt, None, wenn das Geraet nicht eingerichtet ist (dann geschieht nichts). OSError der Markierung geht an
        den Aufrufer."""
        konfiguration = self.konfiguration()
        if not dokument_config.eingerichtet(konfiguration):
            return None
        assert konfiguration is not None
        anlage = konfiguration["anlage"]
        neu = dokument_config.abmelden(self.abgemeldet_pfad(), anlage, freigeben)
        if neu:
            self.neustart_anfordern()
        return anlage, neu

    def lokal_freigeben(self) -> None:
        """Wie lokal_abmelden, und das Geraet verlaesst nach der Abmeldung das Konto (Wahl des Nutzers beim Entfernen
        des HA-Eintrags)."""
        self.lokal_abmelden(freigeben=True)

    def lokal_abmelden(self, freigeben: bool = False) -> None:
        """Der HA-Eintrag wurde geloescht (stdin-Befehl der Integration): wie sign_off ohne
        Befehls-Ergebnis. Geraete-Thread (Device.im_geraete_thread); nicht eingerichtet: nichts zu tun. Ein OSError der
        Markierung wird zu einer WARNING mit der Fehlerart; jeden anderen Fehler faengt Device._sicher als ERROR."""
        try:
            ergebnis = self._abmelden(freigeben)
        except OSError as error:
            logger.warning("Lokales Abmelden gescheitert (%s)", type(error).__name__)
            return
        if ergebnis is None:
            logger.info("HA-Eintrag geloescht: nicht eingerichtet, nichts abzumelden")
        elif ergebnis[1]:
            logger.info("HA-Eintrag geloescht: Geraet meldet sich ab")
        else:
            logger.info("HA-Eintrag geloescht: Geraet ist schon abgemeldet")

    def _sign_off(self, payload: dict) -> Outcome:
        """Abmelden (5b 4.5) wie beim Gateway: Markierung fuer die Anlage, dann startet die Laufzeit als
        "abgemeldet" neu und setzt die Anlage zurueck. Fertig, sobald der Status "abgemeldet" fuer diese Anlage zeigt;
        werte ist der Wiederherstellungspunkt danach."""
        ergebnis = self._abmelden()
        if ergebnis is None:
            return Failed("nicht_eingerichtet")
        anlage = ergebnis[0]

        return abmeldung_abwarten(anlage, lambda: self.runtime_status_event, config.backup_path(dokument_config.kreisnummer(self.konfiguration())),
                                  self._clock() + SIGN_OFF_WAIT_SECONDS)

    def _diagnostics(self, payload: dict) -> Done:
        anzeige = self.letzte_anzeige
        status = self.runtime_status_event or {}
        return Done({"addon_version": ADDON_VERSION, "zustand": anzeige.zustand if anzeige else "startet",
                     "eingerichtet": anzeige.eingerichtet if anzeige else False,
                     "server_ok": anzeige.server_ok if anzeige else False, "laufzeit": status.get("status"),
                     "uhr_synchron": self._uhr[1] if self._uhr else None})
