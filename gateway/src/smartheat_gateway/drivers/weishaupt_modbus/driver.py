"""Treiber `weishaupt_modbus`: Weishaupt-Waermepumpe lokal ueber Modbus TCP, nur Lesen (Funktionscodes 3 und 4).

Kein Schreibweg: write, prepare und restore_aux scheitern mit RuntimeError, der Treiber ruft den Leser nur mit den
Lesecodes. Keine Anmeldung, kein Kontingent. Die Werte sind Messwerte fuer Anzeige und Diagnose; ein Wert ausserhalb der
Plausibilitaetsgrenzen seines Eintrags ergibt kein Signal. Gelesen wird erst nach einer Erreichbarkeitspruefung (Verbindung
und Kennungsregister, `_pruefen`: erreichbar, nicht erreichbar, kein Weishaupt-Muster); sie wiederholt sich nach jedem Ausfall
und bei anderer Adresse. Nach einem Ausfall wartet der Treiber mit verdoppelter Wartezeit (Takt bis 300 s), bevor er wieder
eine Verbindung aufbaut; die Erkennung prueft sofort. Jeder Lesefehler (ein Register oder die Verbindung) laesst den
ganzen Stand fallen: der Cache altert, bis die Abfrage wieder gelingt. Einzige Ausnahme: meldet das Geraet bei einem
optionalen Register (nicht jedes Modell hat es) die Modbus-Ausnahme 2 oder 3, fehlt nur dieses Signal; der Rest des
Standes gilt, es gibt weder neue Pruefung noch Drosselung, das Log nennt es einmal je Sitzung und Register. Je Abfrage liest der Treiber seriell, eine
Verbindung nach der anderen (der Leser baut sie je Aufruf auf und schliesst sie). Die Adresse steht nie in Log, Fehler
oder Erkennung (S-12). Der Treiber prueft die Adresse selbst (nur private IPv4, nicht das Netz des Gateways): beim Bau
und erneut unmittelbar vor jeder Abfrage, auch wenn der Server sie schon geprueft hat. Eine unzulaessige Adresse
fuehrt zu keinem Verbindungsversuch."""
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence

from smartheat_core.ausfallmelder import Ausfallmelder
from smartheat_core.binding import BindingDescription
from smartheat_core.zahlen import ist_endliche_zahl
from smartheat_gateway.drivers.base import CACHE_MAX_POLLS, KIND_LOCAL, DriverError, erkennung_daten
from smartheat_gateway.drivers.weishaupt_modbus import registers
from smartheat_gateway.drivers.weishaupt_modbus.adresse import AdresseFehler, adresse_pruefen
from smartheat_gateway.drivers.weishaupt_modbus.leser import ModbusAusnahme, ModbusFehler, lesen
from smartheat_gateway.paths import Paths

logger = logging.getLogger(__name__)

MIN_POLL_SECONDS = 30.0  # Last auf die Waermepumpe (Massenwirkung): nie schneller
MAX_POLL_SECONDS = 86400.0
FRIST_S = 5.0  # je Leseaufruf (Aufbau und Antwort zusammen)
LEVER_SET = "weishaupt_wwp_basis"
NUR_LESEN = "Der Treiber kann nur lesen"
# Eine Abfrage zugleich ueber alle Instanzen: eine Verbindung je Register, seriell, nie zwei Verbindungen zur Waermepumpe
# (auch nicht aus erkennung oder inventory_sample einer zweiten Instanz).
_ABFRAGE = threading.Lock()

# Ergebnis der Erreichbarkeitspruefung (pruefen); der Grund nach aussen bleibt in beiden Fehlerfaellen
# anlage_nicht_erreichbar, der Unterschied steht im Log.
ERREICHBAR = "erreichbar"
NICHT_ERREICHBAR = "nicht_erreichbar"
KEIN_WEISHAUPT = "kein_weishaupt"
_NETZ_GRUENDE = frozenset({"nicht_erreichbar", "zeitueberschreitung", "verbindung_abgebrochen"})
_FEHLT_AUSNAHMEN = frozenset({2, 3})  # illegal data address / value: das Register gibt es an diesem Modell nicht
MINDESTPAUSE_S = 30.0  # je Treiber-Instanz zwischen zwei Verbindungsaufbauten, auch fuer die Erkennung
BACKOFF_MAX_S = 300.0  # laengste Wartezeit zwischen zwei Verbindungsversuchen nach einem Ausfall


def _check_parameter(parameter: dict) -> None:
    """Prueft nur vorhandene Schluessel; ohne Adresse liest der Treiber nichts (Erkennung scheitert dann)."""
    poll = parameter.get("poll_seconds")
    if poll is not None and (not ist_endliche_zahl(poll) or not MIN_POLL_SECONDS <= poll <= MAX_POLL_SECONDS):
        raise ValueError(f"poll_seconds muss zwischen {MIN_POLL_SECONDS:g} und {MAX_POLL_SECONDS:g} s liegen")
    if "adresse" in parameter:
        try:
            adresse_pruefen(parameter["adresse"])
        except AdresseFehler:
            raise ValueError("adresse muss eine IPv4-Adresse im Heimnetz sein") from None  # nie mit dem Wert
    kreis = parameter.get("heizkreis")
    if kreis is not None and (isinstance(kreis, bool) or not isinstance(kreis, int) or kreis < 0):
        raise ValueError("heizkreis muss eine nicht negative ganze Zahl sein")


def _roh_zu_wert(eintrag: registers.Eintrag, roh: int) -> float | None:
    """None bei einem Sonderwert des Eintrags (kein Fuehler, Fuehler defekt): dann gibt es keinen Wert."""
    if roh in eintrag.ungueltig:
        return None
    if eintrag.datentyp == "s16" and roh >= 0x8000:
        roh -= 0x10000
    return round(roh * eintrag.faktor, 6)  # type: ignore[operator]  # belegt: faktor ist eine Zahl


class WeishauptModbusDriver:
    driver_id = "weishaupt_modbus"
    kind = KIND_LOCAL
    login_kind = None
    LEVER_SETS = (LEVER_SET,)
    # Parameter, die die Anlage bestimmen (registry.plant_id).
    # Achtung: Eine Aenderung aendert die plant_id jeder Installation; beim Update gilt das als andere Anlage und setzt den anlagenbezogenen Zustand zurueck.
    IDENTITY_PARAMETERS = ("adresse", "heizkreis")

    def __init__(self, parameter: dict, paths: Paths, *, clock=time.monotonic, writer: bool = False,
                 wall=time.time, description: BindingDescription | None = None,
                 leser: Callable = lesen, tabelle: Sequence[registers.Eintrag] = registers.REGISTER) -> None:
        self._p = dict(parameter or {})
        _check_parameter(self._p)
        self._clock, self._wall = clock, wall
        self._leser = leser
        self._tabelle = tuple(tabelle)
        self.poll_seconds = float(self._p.get("poll_seconds", MIN_POLL_SECONDS))
        self._description = description
        self._heizkreis: int = self._p.get("heizkreis", 0)
        self.lever_set_id = LEVER_SET
        self.physical_writes = 0
        self._lock = threading.RLock()  # Cache
        self._cache: dict[str, float | str] = {}
        self._cache_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._geprueft_adresse: str | None = None  # Adresse der gelungenen Pruefung; None: Pruefung steht aus
        self._fehlend = Ausfallmelder()  # Rollen, deren Register ohne brauchbaren Wert antwortet
        self._optional_gemeldet: set[str] = set()  # Rollen optionaler Register, die diese Sitzung schon gemeldet sind
        self._ausfaelle = 0  # Fehlschlaege in Folge
        self._naechster_versuch: float | None = None  # frueheste Uhrzeit der naechsten Verbindung nach einem Ausfall
        self._letzter_aufbau: float | None = None  # Uhrzeit des letzten Verbindungsaufbaus (Mindestpause)
        self._letzter_stand: dict[str, float | str] | None = None  # Ergebnis dieser Abfrage; None: sie ist gescheitert

    @property
    def description(self) -> BindingDescription:
        if self._description is None:
            raise RuntimeError("Treiber ohne Konfiguration")
        return self._description

    # --- Abfrage ---

    def _zieladresse(self) -> str:
        """Die Adresse, an die gleich eine Verbindung geht; unmittelbar vor jeder Verbindung geprueft, auch wenn der
        Bau sie schon geprueft hat. DriverError anlage_nicht_erreichbar ohne Verbindung, wenn sie fehlt oder nicht
        zulaessig ist."""
        adresse = self._p.get("adresse")
        if adresse is None:
            logger.warning("weishaupt_modbus: keine Adresse konfiguriert, keine Abfrage")
            raise DriverError("anlage_nicht_erreichbar")
        try:
            adresse_pruefen(adresse)
        except AdresseFehler as fehler:
            logger.warning("weishaupt_modbus: Adresse nicht zulaessig (%s), keine Abfrage", fehler.code)
            raise DriverError("anlage_nicht_erreichbar") from None
        return adresse

    def _ausfall(self) -> None:
        """Nach jedem Fehlschlag: neue Pruefung verlangen und die naechste Verbindung drosseln (Wartezeit je Fehlschlag in
        Folge verdoppelt, vom Takt bis BACKOFF_MAX_S, nie unter dem Takt)."""
        self._geprueft_adresse = None
        self._letzter_stand = None
        self._ausfaelle += 1
        wartezeit = min(max(BACKOFF_MAX_S, self.poll_seconds), self.poll_seconds * 2 ** (self._ausfaelle - 1))
        self._naechster_versuch = self._clock() + wartezeit

    def _kennung_pruefen(self, adresse: str) -> str:
        """Liest das Kennungsregister (ein Lesecode, eine Verbindung): ERREICHBAR, NICHT_ERREICHBAR oder
        KEIN_WEISHAUPT. Ein Sonderwert „kein Fuehler“ ist noch das Muster der Waermepumpe; ein Wert ausserhalb der
        Plausibilitaet, eine Modbus-Ausnahme oder eine unstimmige Antwort (z. B. falsche Unit-ID) ist es nicht."""
        belegt = [eintrag for eintrag in self._tabelle if eintrag.belegt]
        eintrag = next((e for e in belegt if e.rolle == registers.KENNUNG_ROLLE), belegt[0])
        try:
            roh = self._leser(adresse, registers.PORT, registers.UNIT_ID, eintrag.funktion, eintrag.register, 1,
                              frist_s=FRIST_S)[0]
        except ModbusFehler as fehler:
            if fehler.grund in _NETZ_GRUENDE:
                logger.warning("weishaupt_modbus: Pruefung fehlgeschlagen, nicht erreichbar (%s)", fehler.grund)
                return NICHT_ERREICHBAR
            logger.warning("weishaupt_modbus: Antwort ohne Weishaupt-Muster (%s)", fehler.grund)
            return KEIN_WEISHAUPT
        wert = _roh_zu_wert(eintrag, roh)
        if wert is not None and not eintrag.untergrenze <= wert <= eintrag.obergrenze:  # type: ignore[operator]
            logger.warning("weishaupt_modbus: Antwort ohne Weishaupt-Muster (Kennungswert ausserhalb der Plausibilitaet)")
            return KEIN_WEISHAUPT
        return ERREICHBAR

    def _pruefen(self) -> str:
        """Erreichbarkeit und Geraetekennung: ERREICHBAR, NICHT_ERREICHBAR (Adresse
        fehlt oder unzulaessig, Verbindung abgelehnt, abgebrochen oder ohne Antwort) oder KEIN_WEISHAUPT (antwortet, aber
        nicht wie die Waermepumpe). Liest nur das Kennungsregister; aendert weder Cache noch Drosselung."""
        try:
            adresse = self._zieladresse()
        except DriverError:
            return NICHT_ERREICHBAR
        if not any(eintrag.belegt for eintrag in self._tabelle):
            logger.warning("weishaupt_modbus: kein belegter Registereintrag, keine Abfrage")
            return NICHT_ERREICHBAR
        with _ABFRAGE:
            return self._kennung_pruefen(adresse)

    def _lese_alles(self, erzwingen: bool = False) -> dict[str, float | str]:
        """Prueft (einmal je Sitzung: nach Start, Ausfall und Adresswechsel) und liest dann alle belegten Eintraege;
        DriverError anlage_nicht_erreichbar bei jedem Fehler, auch wenn die Pruefung scheitert oder die Wiederholung noch
        gedrosselt ist (dann ohne Verbindung). erzwingen (Erkennung): sofort und mit frischer Pruefung, aber nie vor
        Ablauf der Mindestpause seit dem letzten Verbindungsaufbau (dann das letzte Ergebnis bzw. der bisherige Grund)."""
        adresse = self._zieladresse()
        belegt = [eintrag for eintrag in self._tabelle if eintrag.belegt]
        if not belegt:
            logger.warning("weishaupt_modbus: kein belegter Registereintrag, keine Abfrage")
            raise DriverError("anlage_nicht_erreichbar")
        stand: dict[str, float | str] = {}
        with _ABFRAGE:
            if not erzwingen and self._naechster_versuch is not None and self._clock() < self._naechster_versuch:
                raise DriverError("anlage_nicht_erreichbar")  # gedrosselt: keine Verbindung
            jetzt = self._clock()
            if self._letzter_aufbau is not None and jetzt - self._letzter_aufbau < MINDESTPAUSE_S:
                # Mindestpause (gilt auch fuer erzwingen): letztes Ergebnis bzw. bisheriger Grund, keine Verbindung
                if self._letzter_stand is None:
                    raise DriverError("anlage_nicht_erreichbar")
                return dict(self._letzter_stand)
            self._letzter_aufbau = jetzt
            if erzwingen or adresse != self._geprueft_adresse:
                if self._kennung_pruefen(adresse) != ERREICHBAR:
                    self._ausfall()
                    raise DriverError("anlage_nicht_erreichbar")
                self._geprueft_adresse = adresse
                self._optional_gemeldet.clear()  # neue Sitzung: jedes fehlende optionale Register wieder einmal melden
            for eintrag in belegt:
                try:
                    roh = self._leser(adresse, registers.PORT, registers.UNIT_ID, eintrag.funktion, eintrag.register,
                                      1, frist_s=FRIST_S)[0]
                except ModbusFehler as fehler:
                    if eintrag.optional and isinstance(fehler, ModbusAusnahme) and fehler.code in _FEHLT_AUSNAHMEN:
                        if eintrag.rolle not in self._optional_gemeldet:  # einmal je Sitzung und Register
                            self._optional_gemeldet.add(eintrag.rolle)
                            logger.warning("weishaupt_modbus: optionales Register fuer %s nicht verfuegbar (Ausnahme %d),"
                                           " kein Signal", eintrag.rolle, fehler.code)
                        continue
                    logger.warning("weishaupt_modbus: Abfrage fehlgeschlagen (%s)", fehler.grund)
                    self._ausfall()
                    raise DriverError("anlage_nicht_erreichbar") from None
                wert = _roh_zu_wert(eintrag, roh)
                if wert is None:
                    self._ohne_wert(eintrag.rolle, "Sonderwert (kein Fuehler)")
                elif eintrag.untergrenze <= wert <= eintrag.obergrenze:  # type: ignore[operator]
                    stand[eintrag.rolle] = wert
                    if self._fehlend.da(eintrag.rolle, self._clock()):
                        logger.info("weishaupt_modbus: %s liefert wieder einen Wert", eintrag.rolle)
                else:
                    self._ohne_wert(eintrag.rolle, "Wert ausserhalb der Plausibilitaet")
            self._ausfaelle, self._naechster_versuch = 0, None  # gelungen: die Drosselung beginnt beim naechsten Ausfall neu
            self._letzter_stand = dict(stand)
        return stand

    def _ohne_wert(self, rolle: str, grund: str) -> None:
        """Die Waermepumpe antwortet, aber ohne brauchbaren Wert: WARNING beim Ausfall und einmal am Tag, sonst DEBUG."""
        stufe = logging.WARNING if self._fehlend.fehlt(rolle, self._clock()) else logging.DEBUG
        logger.log(stufe, "weishaupt_modbus: %s fuer %s, kein Signal", grund, rolle)

    def poll_once(self) -> None:
        started = self._clock()
        try:
            stand = self._lese_alles()
        except DriverError:
            return  # der Grund steht im Log; der Cache altert
        with self._lock:
            self._cache, self._cache_at = stand, started

    def _stale(self) -> bool:
        return self._cache_at is None or self._clock() - self._cache_at > CACHE_MAX_POLLS * self.poll_seconds

    def _fresh(self) -> dict[str, float | str]:
        with self._lock:
            if not self._stale():
                return dict(self._cache)
        raise ValueError("Treiber-Cache veraltet")

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="weishaupt-poll", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()  # am Geraet ist nichts gesetzt, nichts zurueckzustellen

    def _run(self) -> None:  # die Erstabfrage macht der Host vor start()
        while not self._stop.wait(self.poll_seconds):
            try:
                self.poll_once()
            except Exception as error:
                logger.warning("weishaupt_modbus: Abfrage abgebrochen (%s)", type(error).__name__)

    # --- PlantBinding: nur Lesen, keine Hebel ---

    def has(self, lever: str) -> bool:
        return False

    def ref(self, lever: str) -> str:
        """Nur Text fuer Fehlermeldungen der Laufzeit (sie fragt das Ziel eines gescheiterten Schreibversuchs); der
        Treiber hat keine Hebel, `has` ist immer falsch."""
        return f"treiber:{lever}"

    def read(self, lever: str) -> float | None:
        raise ValueError("Der Treiber hat keine Hebel")

    def read_or(self, lever: str, fallback: float | None) -> float | None:
        return fallback

    def write(self, lever: str, value: float) -> None:
        raise RuntimeError(NUR_LESEN)

    def write_group(self, values: Mapping[str, float]) -> None:
        raise RuntimeError(NUR_LESEN)

    def needs_preparation(self) -> bool:
        return False

    def is_prepared(self) -> bool:
        return False

    def prepare(self) -> bool:
        raise RuntimeError(NUR_LESEN)

    def read_aux(self) -> dict[str, str | float]:
        return {}

    def aux_zulaessig(self, name: str, wert: str) -> bool:
        return False

    def restore_aux(self, values: Mapping[str, str | float], levers: Mapping[str, float] | None = None) -> None:
        raise RuntimeError(NUR_LESEN)

    def limits(self, lever: str) -> tuple[float, float] | None:
        return None

    # --- Treiber ---

    def signals(self) -> Mapping[str, str]:
        """Rollen des letzten Stands, dazu jedes feste Register auch ohne Wert: der Host fragt nur einmal beim Start, ein
        gerade fehlender Vorlauf oder Ruecklauf kaeme sonst erst nach einem Neustart wieder. Die Aussentemperatur
        (Pflichtrolle) zaehlt nur mit Wert, ohne sie startet der Kreis nicht; ein optionales Register hat nicht jedes Modell."""
        with self._lock:
            rollen = set(self._cache)
        if rollen:
            rollen |= {eintrag.rolle for eintrag in self._tabelle
                       if eintrag.belegt and not eintrag.optional and eintrag.rolle != registers.KENNUNG_ROLLE}
        return {rolle: f"treiber:{rolle}" for rolle in sorted(rollen)}

    def read_signal(self, role: str) -> float | str:
        cache = self._fresh()
        if role not in cache:
            raise ValueError(f"Feature fehlt: {role}")
        return cache[role]

    def kontingent_erschoepft(self) -> bool:
        return False

    def login_begin(self, params: dict) -> dict:
        raise DriverError("login_nicht_noetig")

    def login_finish(self, params: dict) -> None:
        raise DriverError("login_nicht_noetig")

    def erkennung(self) -> dict:
        """Inventur stunden 0: ein Heizkreis, nie schreibbar, mit den gerade lesbaren Signalen. Liest nur; die Adresse
        steht nicht in der Kennung (sie steht im Soll-Dokument der Anlage)."""
        stand = self._lese_alles(erzwingen=True)
        feature = {"anlage": 0, "feature": f"weishaupt_modbus.heizkreis.{self._heizkreis}",
                   "properties": {"schreibbar": {"value": False}, "erzeuger_typ": {"value": "waermepumpe"},
                                  "signale": {"value": sorted(stand)}},
                   "commands": {}}
        return erkennung_daten(self.driver_id, [{"kennung": {"poll_seconds": self.poll_seconds},
                                                 "sicherheitswarnungen": {}}], [feature])

    def inventory_sample(self) -> dict:
        return {"ts": self._wall(), "werte": {rolle: wert for rolle, wert in self._lese_alles().items()
                                               if isinstance(wert, float)}}

    def inventory(self, hours: int, samples: list[dict]) -> dict:
        return {"driver_id": self.driver_id, "stunden": hours, "proben": samples, "anlage": {}}

    def forget_credentials(self) -> None:
        """Der Treiber hat keine Zugangsdaten."""
