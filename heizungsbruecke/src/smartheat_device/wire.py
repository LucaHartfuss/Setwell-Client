"""Vertrag Geraet <-> Server: HTTPS-Bootstrap und MQTT. Woertliche Kopie des Vertragsteils von
heizungsserver/geraete/device_protocol.py (alles ab `SCHEMA = 2` bis einschliesslich `command_errors`; die Importe stehen je
Seite selbst); tools/contract_check.py im Dev-Root vergleicht beide mit tools/contracts/geraet_v1.json.
Aenderungen nur an allen drei Stellen zugleich. Die Server-Regeln unter dem Vertragsteil (Aushandeln, Ablauf,
Mindestversion je Host) gibt es nur auf dem Server; unter der Marke stehen hier statt dessen die Konstanten, die nur
das Geraet braucht (Nachweis der Einrichtung).

Versionsregeln: V1 wird auf beiden Seiten strikt geprueft; ein fehlendes oder
fremdes Feld und ein falscher Typ werden abgelehnt. Ein neues Feld Server -> Geraet gibt es deshalb erst nach einem
Geraete-Update, ein neues Feld Geraet -> Server zuerst auf dem Server (als *_OPTIONAL mit der Bedeutung bei Fehlen im
Kommentar). Ausnahme ist das Tick-Drahtformat (Snapshot- und Telemetrie-Leser des Servers, Antwort down/setpoints im
Geraet): es ignoriert unbekannte Felder. Unbekannte Topics ignorieren beide Seiten. Eine neue Schema-Nummer gibt es nur
fuer einen Bruch."""
import hashlib
import re
from dataclasses import dataclass

SCHEMA = 2
SCHEMATA = (2,)

# --- HTTPS-Bootstrap (Spec 1), signiert wie der Vertrag G3 ---
SIGNATURE_SCHEME = "SHG1"
SIGNATURE_ENCODING = "base64url_unpadded"
PUBLIC_KEY_ENCODING = "base64_der_spki"
HEADER_DEVICE = "X-SHG-Device"
HEADER_TIMESTAMP = "X-SHG-Timestamp"
HEADER_SIGNATURE = "X-SHG-Signature"
MAX_CLOCK_SKEW_SECONDS = 300
MAX_BODY_BYTES = 65536
DEVICE_ID_PREFIX = "shg-"
DEVICE_ID_HASH_CHARS = 16
CLAIM_CODE_CHARS = 16
CSR_MAX_BYTES = 8192
UNAUTHENTICATED_ERROR = "nicht authentifiziert"
ROUTES: dict[str, tuple[str, str]] = {
    "register": ("POST", "/devices/register"),
    "certificate": ("POST", "/devices/{device_id}/certificate"),
}
HOSTS = ("gateway", "ha")
REGISTER_FIELDS = (
    "device_id", "public_key", "claim_code_hash", "version", "host", "capabilities", "csr",
)
REGISTER_OPTIONAL = ("werks_nachweis", "seriennummer")  # fehlt = kein Nachweis bzw. Host ha
CERTIFICATE_FIELDS = ("csr",)
CERTIFICATE_OPTIONAL = ("erneuerung",)  # true = Erneuerung auf Anforderung (Befehl zertifikat_erneuern), fehlt = false
CAPABILITY_FIELDS = ("drivers", "zigbee")
CAPABILITY_OPTIONAL = ("updater", "programm", "testphase", "kaelteschutz", "nur_lesen")  # fehlt = false
BOOTSTRAP_RESPONSE = ("device_state", "certificate", "mqtt_endpoint", "mqtt_port", "mqtt_ca", "anker_signatur",
                      "anker_id")
BOOTSTRAP_OPTIONAL = ("mqtt_alpn",)  # fehlt = kein Rueckfall auf Port 443 (AN-3)
DEVICE_STATES = ("nicht_uebernommen", "uebernommen", "gesperrt")

# --- MQTT (Spec 2) ---
TOPIC_PREFIX = "smartheat"
QOS = 1
MAX_MESSAGE_BYTES = 120 * 1024  # AN-10: 120 KB zugestellt, 130 KB abgelehnt
SESSION_EXPIRY_SECONDS = 3600  # AN-9: Hoechstwert von IoT Core
DEVICE_SUBSCRIPTION = "down/#"  # AN-6: die Policy erlaubt nur diesen Filter
UP_TOPICS = (
    "up/hello", "up/snapshot", "up/status", "up/notifications", "up/inventory", "up/result", "up/wish", "up/entfernt",
    "up/zurueckgesetzt", "telemetry",
)
DOWN_TOPICS = ("down/config", "down/operation", "down/display", "down/command", "down/setpoints")

HELLO_FIELDS = (
    "schema", "schemata", "konfiguration_version", "bedienung_version", "anzeige_version", "software_version", "host",
    "faehigkeiten", "wege", "boot_id", "uhr_synchron",
)
#: device_state: fehlt = Uebernahmestand des Geraets unbekannt, kein Abgleich. Nur Host ha: auto_update (Schalter des
#: Supervisors fuer das Add-on; fehlt oder null = unbekannt) und integration_version (Version der HA-Integration; fehlt oder
#: null nach 900 s ohne Ereignis der Integration = unbekannt). Ein Geraet sendet beide immer, der Server speichert Wert und Zeit.
#: seriennummer: Pflicht fuer Host gateway (Seriennummer aus dem Werk, Format `devices.seriennummer_gueltig`), fuer Host ha
#: verboten; der Server prueft die Regel je Host.
#: startbericht: je boot_id einmal, Dauer der Startphasen und letzte Selbstheilung (fehlt = keine Angabe). Passt es nicht zum
#: Vertrag, verwirft der Server nur dieses Feld, die Nachricht gilt.
HELLO_OPTIONAL = ("device_state", "auto_update", "integration_version", "seriennummer", "startbericht")
STATUS_FIELDS = ("schema", "zustand", "runtime_status", "kreise", "ts")
STATUS_KREIS_FIELDS = ("kreis", "raum")  # ein Eintrag je Kreis der Konfiguration, Nummern aufsteigend und einmalig
#: ursprungswerte: Hebel -> Wert vor dem ersten Schreiben; rechner: Zustand des Rechners (Datentraeger, Temperatur,
#: Unterspannung seit Start, Neustarts, Stufe der Selbstheilung). Fehlt ein Feld, gibt es keine Angabe; passt `rechner` nicht
#: zum Vertrag, verwirft der Server nur dieses Feld, die Nachricht gilt. diagnose: Zaehler und Codes zu Netz, Stick und Anzeige
#: des Geraets (mindestens ein Feld, nur diese; wlan_grund fehlt ohne Fehlschlag, hotspot_grund ohne Oeffnung); passt sie nicht
#: zum Vertrag, verwirft der Server nur dieses Feld.
STATUS_OPTIONAL = ("ursprungswerte", "rechner", "diagnose")
RECHNER_FIELDS = ("platz_frei_mib", "temperatur_c", "unterspannung", "neustarts", "leiter_stufe")  # mindestens ein Feld, nur diese; fehlt eines, gibt es dazu keine Angabe
RECHNER_PLATZ_MIB_MAX = 16_777_216
RECHNER_TEMPERATUR_C = (-40, 125)
RECHNER_NEUSTARTS_MAX = 1_000_000  # Zaehler seit dem Bespielen
LEITER_STUFEN = (0, 4)  # 0 = ruhig
#: heilung fehlt oder null = keine Heilung bekannt; start_grund fehlt = keine Angabe (ein Code ausserhalb von START_GRUENDE
#: verwirft den Startbericht); passt heilung nicht, gilt der Startbericht ohne heilung (der Server vermerkt es selbst)
STARTBERICHT_FIELDS = ("phasen", "heilung", "start_grund")
#: Grund des Geraetestarts; `laufzeit` = nur die Laufzeit (Anwendung) startete neu, der Geraetegrund bleibt dann stehen
START_GRUENDE = ("strom", "ungeordnet", "geordnet", "update", "waechter_hw", "absturz", "laufzeit", "unbekannt")
PHASE_FIELDS = ("phase", "dauer_s")
HEILUNG_FIELDS = ("stufe", "at")  # at: Epoche in Sekunden
HEILUNG_STUFEN = (1, 4)
STARTPHASEN_MAX = 12
PHASE_DAUER_S = (0, 86_400)  # Sekunden je Phase
STARTPHASEN = ("ablage", "docker", "geladen", "gestartet", "laufzeit", "register")  # je Startbericht jede hoechstens einmal
ZUSTAENDE = (
    "startet", "nicht_uebernommen", "keine_verbindung", "wartet_auf_einrichtung", "regelt", "stoerung", "gesperrt",
    "update_noetig",
)
# diagnose (up/status): Zaehler mit Obergrenze (0 bis Wert) und Codes aus festen Listen; Reihenfolge der Felder wie hier
DIAGNOSE_ZAEHLER_MAX = {
    "laufzeit_starts": 10_000, "wlan_anstoesse": 10_000, "hotspot_oeffnungen": 10_000,
    "wlan_versuche": 100_000, "wlan_fehlschlaege": 100_000,
}
DIAGNOSE_CODES = {
    "netzweg": ("kabel", "wlan", "unbekannt"),
    "stick": ("ok", "fehlt", "unbekannt"),
    "led": (*ZUSTAENDE, "hotspot_offen", "laufzeit_fehlt", "unbekannt"),
    "wlan_grund": ("passwort_falsch", "netz_fehlt", "keine_adresse", "funk_fehler", "haengt", "unbekannt"),
    "hotspot_grund": ("einrichtung", "kein_profil", "netz_weg", "passwort_falsch", "netz_fehlt", "unbekannt"),
}
DIAGNOSE_FIELDS = (*DIAGNOSE_ZAEHLER_MAX, *DIAGNOSE_CODES)
RAUM_FIELDS = ("ist", "soll", "soll_quelle", "ts")
NOTIFICATIONS_FIELDS = ("schema", "items")
NOTIFICATION_FIELDS = ("key", "code", "params", "stufe", "offen", "ts")
# kreis: Kreisnummer; quelle/roh: nur bei erzeuger.*, Hersteller und Roh-Code der Anlage (`[a-z0-9_]`, hoechstens 32)
NOTIFICATION_OPTIONAL = ("kreis", "quelle", "roh")
STUFEN = ("rot", "orange", "gelb")  # Dringlichkeit einer Meldung; rot und orange gehen als Push hinaus, gelb nie
INVENTORY_FIELDS = ("schema", "command_id", "teil", "teile", "daten")
INVENTUR_FILTER_FIELDS = ("plattformen", "domaenen", "geraeteklassen", "dienste")
INVENTUR_HA_FIELDS = ("entities", "geraete", "dienste", "einheit_temperatur", "zeitzone")
INVENTUR_ENTITY_FIELDS = (
    "entity_id", "plattform", "unique_id", "name", "config_entry", "geraet", "einheit", "device_class", "state_class",
    "zustand", "attribute", "aktualisiert",
)
INVENTUR_ATTRIBUTE = (
    "temperature", "current_temperature", "temperature_unit", "min", "max", "step", "min_temp", "max_temp",
    "target_temp_step", "options", "hvac_modes",
)
INVENTUR_GERAET_FIELDS = ("id", "name", "modell", "hersteller", "config_entries")
# Gateway-Inventur `stunden: 0` (Spec Stufe 3 S5 5.1): rohe Features je Anlage, Features auf oberster Ebene (Stueckelung)
INVENTUR_FILTER_GATEWAY_FIELDS = ("treiber", "adresse")  # treiber Pflicht, adresse optional (nur Treiber mit Adresse)
INVENTUR_GATEWAY_FIELDS = ("treiber", "anlagen", "features")
INVENTUR_ANLAGE_FIELDS = ("kennung", "sicherheitswarnungen")
INVENTUR_FEATURE_FIELDS = ("anlage", "feature", "properties", "commands")
RESULT_FIELDS = ("schema", "ok", "result", "error")
RESULT_TARGETS = ("command_id", "dokument", "version")  # entweder command_id oder dokument und version
#: Pflicht je Ziel (Testoffensive T2): ein Befehls-Ergebnis traegt alle RESULT_FIELDS (result und error null je nach
#: ok); ein Dokument- oder Software-Ergebnis traegt nie result, error nur bei ok false.
RESULT_PFLICHT_DOKUMENT = ("schema", "ok")
RESULT_OPTIONAL_DOKUMENT = ("error",)
ERROR_FIELDS = ("grund", "details")
WISH_FIELDS = ("schema", "wish_id", "kreis", "basis_version", "ts", "uhr_synchron", "werte")
WISH_OPTIONAL = ("roh", "herkunft", "durch")  # fehlt = nicht begrenzt bzw. unbekannt
WISH_WERTE = ("raum_soll",)
#: Weitere Schluessel in `werte` (Faehigkeit `programm`): Objekt oder null; `leerstand` nimmt der Server vom Geraet nur als null.
WISH_WERTE_PROGRAMM = ("uebersteuerung", "abwesend", "leerstand")
#: Das Geraet verlaesst das Konto (nach der lokalen Abmeldung): die Wahl des Nutzers beim Entfernen der Verbindung. `freigeben`
#: bittet den Server, das Geraet aus dem Konto zu loesen; `behalten` laesst es dort (der Server fuehrt es weiter als abgemeldet).
ENTFERNT_FIELDS = ("schema", "wahl", "ts")
ENTFERNT_WAHLEN = ("behalten", "freigeben")
#: Das Geraet meldet seinen lokalen Werksreset (erst, wenn die Daten geloescht werden). `signatur`: Base64 (URL-sicher, ohne
#: Auffuellung) der ECDSA-Signatur des Geraeteschluessels ueber `canonical_string(methode, pfad, ts, <Geraete-ID>)` mit
#: `ZURUECKGESETZT_SIGNATUR`; `ts` Sekunden seit der Epoche als Ziffernfolge. Sie gilt einmal und nur innerhalb der Uhrabweichung.
ZURUECKGESETZT_FIELDS = ("schema", "ts", "signatur")
ZURUECKGESETZT_SIGNATUR = ("MQTT", "up/zurueckgesetzt")
HERKUNFT = ("thermostat", "soll_entity", "ha")
DURCH = ("nutzer", "automation")

DOKUMENTE = ("konfiguration", "bedienung", "anzeige")
DOKUMENT_SOFTWARE = "software"  # nur in up/result: Ergebnis eines Updates, version = Software-Version (Text)
DOKUMENT_TOPICS = {"konfiguration": "down/config", "bedienung": "down/operation", "anzeige": "down/display"}
#: Konfiguration: anlagenweit die Felder dieser Liste, je Kreis `KONFIGURATION_KREIS_FIELDS` (Hebelsatz, Verteilsystem,
#: Bindung, Raeume, Abo), je Raum `KONFIGURATION_RAUM_FIELDS`. `profil` und die Raumfuehler-Liste gibt es nicht mehr.
KONFIGURATION_FIELDS = (
    "schema", "version", "anlage", "anlage_name", "weg", "kreise", "tagestick", "mindest_software",
    "mindest_integration", "software", "bindungsparameter", "push_regeln", "update_noetig", "updates",
)
#: update_noetig: null oder der Zeitpunkt (Epoche-Sekunden), ab dem die kritische Mindestversion fuer dieses Geraet gilt; das
#: Geraet liest es auch aus einer Konfiguration, die es wegen mindest_software ablehnt. updates (nur mit der Faehigkeit
#: `updater`, sonst null): die Einstellung des Kunden zu Updates, `UPDATES_FIELDS` mit den Werten `UPDATES_FUNKTIONEN`
#: und `UPDATES_SICHERHEIT`.
UPDATES_FIELDS = ("funktion", "sicherheit")
UPDATES_FUNKTIONEN = ("automatisch", "aufschub", "aus")
UPDATES_SICHERHEIT = ("automatisch", "aus")
KONFIGURATION_KREIS_FIELDS = ("kreis", "name", "bindung", "raeume", "hebelsatz", "verteilsystem", "abo")
#: ursprungswerte: fehlt = keine Ursprungswerte auf dem Server; zustand: fehlt = in_betrieb (der Server sendet ihn nur an ein
#: Geraet mit der Faehigkeit des Zustands, sonst lehnte dessen strenge Pruefung das Feld ab).
KONFIGURATION_KREIS_OPTIONAL = ("ursprungswerte", "zustand")
KONFIGURATION_RAUM_FIELDS = ("raum", "name", "rolle", "fuehler", "soll_quelle", "versatz_k", "ziel_fest")
RAUM_ROLLEN = ("referenz", "kontroll")
#: Hoechstens so viele Kreise je Geraet (Nachrichten und Konfiguration), Nutzer-Entscheidung.
KREISE_MAX = 4
RAEUME_MAX, RAUM_FUEHLER_MAX = 16, 3  # Raeume je Kreis, Fuehler je Raum
#: Anbindungswege, die ein Geraet heute ausfuehrt, und ihre Abbildung aus der Bindung (HA: Plattform der Integration,
#: Gateway: Treiber-ID); `simulation` ist der Testweg (nur Labor). Ein anderer Weg ist `weg_unbekannt`.
WEGE = ("vaillant_myvaillant", "vaillant_ebus", "viessmann_vicare", "weishaupt_modbus", "simulation")
WEG_DER_PLATTFORM = {"mypyllant": "vaillant_myvaillant", "mqtt": "vaillant_ebus", "vicare": "viessmann_vicare",
                     "weishaupt_modbus": "weishaupt_modbus"}
WEG_DES_TREIBERS = {"vicare_cloud": "viessmann_vicare", "simulation": "simulation", "weishaupt_modbus": "weishaupt_modbus"}
# Spec Stufe 3 S4b 4.1: Herstellerwissen der Bindung (G-7). Pflicht fuer eine eingerichtete Konfiguration, null in einer
# leeren -- bewusste Ausnahme von der Versionsregel ohne neue Schema-Nummer: Geraete bis 1.0.0 ignorieren das Feld.
BINDUNGSPARAMETER_FIELDS = (
    "schritte", "toleranzen", "wartezeit_s", "schreibgruppen", "zurueck", "zurueck_optional", "nur_lesen", "zaehler",
    "schreibschutz", "schemata", "energie",
)
SCHREIBSCHUTZ_FIELDS = ("tag", "lebensdauer_hinweis", "durchsetzen_tag")  # null = kein Tagesbudget bzw. kein Hinweis
ZAEHLER = ("total", "daily")  # Zaehlerart der Energiekanaele: durchlaufende Summe oder Tageszaehler
ENERGIE_EINHEITEN = ("Wh", "kWh", "m³")  # erwartete Einheit je Energiekanal (Einrichtung); das Geraet sendet kWh bzw. m³
BINDUNG_GATEWAY_FIELDS = ("treiber", "thermostat")
BINDUNG_HA_FIELDS = ("kreis", "rollen", "batterien", "benachrichtigung", "hinweise_aus")
BINDUNG_HA_OPTIONAL = ("abfrage_s", "einheiten")  # fehlt = Standardwert des Hebelsatzes bzw. keine Energiekanaele
KREIS_FIELDS = ("plattform", "anlage", "nummer")
# config_entry: fehlt = Kreis ohne Config-Entry (dann kein Schreibziel, ha_pruefung); geraet: Registry-Geraet des Reglers,
# Pflicht bei Plattform `mqtt` (der Bus meldet je Teilnehmer ein Geraet), bei jeder anderen Plattform verboten
KREIS_OPTIONAL = ("config_entry", "geraet")
HA_ROLLEN = (
    "room_target", "curve", "room_setpoint", "level", "heat_limit", "min_flow", "mode_select", "setpoint_comfort",
    "setpoint_setback", "outdoor_temp", "flow_temperature", "flow_setpoint", "return_temperature", "operating_mode",
    "system_water_pressure", "efficiency_ratio", "generator_hours", "generator_starts", "generator_state",
    "energy_electrical_heating", "energy_electrical_dhw", "energy_primary_heating", "energy_primary_dhw",
    "energy_thermal_heating", "energy_thermal_dhw", "energy_electrical_total", "fault_codes",
)
#: Hinweise, die die Person abschalten darf; die Hinweise des Raumfuehlers gehoeren nicht dazu.
HA_HINWEISE = ("batterie", "manueller_eingriff", "quellwechsel", "schreibbudget", "schreibzaehler")
#: push_regeln der Konfiguration: null (Standard des Geraets) oder genau diese Felder; Ruhezeit in ganzen Stunden
#: (von und bis verschieden), Pushes je Tag. Ein Wert ausserhalb liest das Geraet als Standard, es lehnt nicht ab.
PUSH_REGELN_FIELDS = ("ruhe_von", "ruhe_bis", "tageslimit")
PUSH_STUNDEN = (0, 23)
PUSH_TAGESLIMIT = (1, 5)
TREIBER_FIELDS = ("id", "parameter")
#: einmalig: der Kunde hat „jetzt aktualisieren“ gewaehlt, das Geraet installiert diese Version einmal, auch gegen seine
#: Einstellung zu Updates.
SOFTWARE_FIELDS = ("version", "manifest_url", "manifest_sha256", "signature", "einmalig")
ABO = ("aktiv", "inaktiv")
KREIS_ZUSTAENDE = ("in_betrieb", "ausser_betrieb", "testphase_ohne")
BEDIENUNG_FIELDS = ("schema", "version", "kreise", "quelle", "ts")
BEDIENUNG_KREIS_FIELDS = ("kreis", "modus", "raum_soll")  # ein Eintrag je Kreis, Nummern aufsteigend und einmalig
MODI = ("manuell",)
# Felder der Faehigkeit `programm` (Wochenplan, Away, Leerstand, Uebersteuerung): eigene Konstanten neben den Grundfeldern, weil
# ein Geraet ohne die Faehigkeit keines davon bekommt und strikt prueft; Fixture `geraet_v1.json` fuehrt dieselben Werte.
# `abwesend_temp_standard` (die zuletzt gewaehlte Abwesenheitstemperatur, Zahl oder null) steht in der Bedienung, nicht in der
# Konfiguration: die Konfiguration liest der Betreiber, und jede ihrer Versionen entstuende mit einer Abwesenheit.
BEDIENUNG_KREIS_PROGRAMM = ("wochenplan", "abwesend", "leerstand", "uebersteuerung",
                            "abwesend_temp_standard")  # zusaetzlich zu BEDIENUNG_KREIS_FIELDS
MODI_PROGRAMM = ("abwesend", "leerstand")  # zusaetzlich zu MODI
KONFIGURATION_PROGRAMM = ("zeitzone",)  # anlagenweit, zusaetzlich zu KONFIGURATION_FIELDS
KONFIGURATION_KREIS_PROGRAMM = ("aufheizen", "absenkung_k", "aufheizdauer_min")
AUFHEIZDAUER_MIN_FIELDS = ("plan", "weg")
#: Obergrenze der Aufheizdauer in Minuten, in der Reihenfolge von `AUFHEIZDAUER_MIN_FIELDS`: `plan` 12 h, `weg` 72 h. Ein
#: gelernter oder gemeldeter Wert darueber wird gekappt (Entscheidung des Nutzers; eine andere Zahl braucht eine neue).
AUFHEIZDAUER_MIN_GRENZE = (720, 4320)
AUFHEIZEN_ARTEN = ("boost", "kurve")
WOCHENPLAN_EINTRAG_FIELDS = ("tag", "warm_ab", "kuehl_ab")
WOCHENPLAN_TAGE = (1, 2, 3, 4, 5, 6, 7)  # ISO-Wochentage, jeder genau einmal im Wochenplan
ABWESEND_FIELDS = ("bis", "temp", "aufheizen_ab")
LEERSTAND_FIELDS = ("von", "bis", "temp", "aufheizen_ab")
UEBERSTEUERUNG_FIELDS = ("temp", "bis")
#: Absenkung der kuehlen Phase (Regel 4, freigegeben): 0 bis 5 K in Schritten von 0,5 K.
ABSENKUNG_K_MIN = 0.0
ABSENKUNG_K_MAX = 5.0
ABSENKUNG_K_STEP = 0.5
SOLL_ARTEN = ("wunsch", "absenkung", "aufheizen", "abwesend", "leerstand", "uebersteuert")  # soll_art je Kreis in der Telemetrie
# Anzeige: ein Eintrag je Kreis der Konfiguration, nur Host ha; der Server schreibt, das Geraet zeigt und prueft den
# vollen Feldsatz (einlernphase_tag, testphase_bis null = nicht aktiv; befunde, aufgaben, raumziele leere Listen;
# kennzahlen leeres Objekt)
ANZEIGE_FIELDS = ("schema", "version", "kreise")
ANZEIGE_KREIS_FIELDS = (
    "kreis", "einlernphase_tag", "testphase_bis", "befunde", "aufgaben", "kennzahlen", "raumziele",
)
KREIS_MIN = 1  # kleinste Kreisnummer in Nachrichten und Dokumenten
KREIS_MAX = 2**31 - 1  # groesste: die Nummer passt in eine Datenbankspalte vom Typ integer
QUELLEN = ("portal", "geraet", "auftrag")
RAUM_SOLL_MIN, RAUM_SOLL_MAX, RAUM_SOLL_STEP = 15.0, 25.0, 0.5
RAUM_VERSATZ_MAX = 3.0  # Betrag des Versatzes eines zusaetzlichen Referenzraums (K); das feste Ziel nutzt RAUM_SOLL_MIN/MAX
URSPRUNG_MAX_HEBEL, URSPRUNG_HEBEL_MAX_CHARS = 16, 64  # Ursprungswerte: hoechstens so viele Hebel, Namen so lang
URSPRUNG_WERT_MAX = 1e12  # groesster Betrag einer Zahl in ursprungswerte
DOKUMENT_ERRORS = (
    "schema_unbekannt", "ungueltig", "hebelsatz_eingerastet", "sicherheitswerte_fehlen", "rolle_unzulaessig",
    "doppelt_belegt", "treiber_parameter", "update_noetig", "ausserhalb_bereich", "weg_unbekannt", "weg_mehrfach",
)
SOFTWARE_ERRORS = (
    "manifest_ungueltig", "signatur_ungueltig", "updater_zu_alt", "version_zu_alt", "start_fehlgeschlagen",
    "ungesund", "server_unerreichbar", "manifest_abgelaufen", "einstellung_aus",
    "system_download", "system_installation", "system_fehlstart", "system_ungesund", "system_netzprobe",
)
MELDUNGEN = ("wunsch_begrenzt", "soll_quelle_aus", "geraet_doppelt", "update_noetig", "gesperrt")

COMMAND_FIELDS = ("schema", "command_id", "kind", "payload", "expires_at")
ZIGBEE_DEVICE_FIELDS = ("ieee", "model", "vendor", "art", "werte", "batterie", "faehigkeiten", "last_seen")
ZIGBEE_ARTEN = ("fuehler", "thermostat", "sonstig")
COMMON_ERRORS = ("ungueltige_nutzlast", "intern", "nicht_unterstuetzt")
_DRIVER_ERRORS = ("treiber_unbekannt", "nicht_angemeldet", "kontingent_erschoepft", "anlage_nicht_erreichbar")


@dataclass(frozen=True)
class Command:
    payload: tuple[str, ...]
    result: tuple[str, ...]
    expires_seconds: int | None  # None = Regel in expires_rule
    errors: tuple[str, ...] = ()
    expires_rule: str | None = None
    payload_optional: tuple[str, ...] = ()  # fehlt in der Nutzlast = Bedeutung je Befehl (inventory: ohne Filter)


COMMANDS: dict[str, Command] = {
    "zigbee_permit_join": Command(("seconds",), (), 60, ("zigbee_nicht_bereit", "funk_stick_fehlt")),
    "zigbee_devices": Command((), ("devices",), 60, ("zigbee_nicht_bereit", "funk_stick_fehlt")),
    "driver_login": Command(
        ("phase", "driver_id", "client_id", "redirect_uri", "scope", "code"),
        ("state_hash", "authorize_url"), 120,
        ("treiber_unbekannt", "login_nicht_noetig", "login_fehlgeschlagen", "anlage_nicht_erreichbar", "fremdes_konto"),
    ),
    "inventory": Command(("stunden",), (), None,
                         (*_DRIVER_ERRORS, "nicht_eingerichtet", "keine_bestaetigung", "ha_nicht_erreichbar"),
                         "stunden*3600+3600", ("filter",)),
    "sign_off": Command((), ("zurueckgesetzt", "werte"), 24 * 3600, ("nicht_eingerichtet", "keine_bestaetigung")),
    "new_claim_code": Command((), (), 300, ("bereits_uebernommen",)),
    "zertifikat_erneuern": Command((), ("fingerprint",), 900),
    # Nur an Geraete vom Host ha nach der Freigabe: das Geraet verwirft Schluessel und Zertifikat und registriert sich neu.
    "neue_identitaet": Command((), (), 24 * 3600),
    # konto_hinweis: Maske der Adresse des uebernehmenden Kontos (`a***@e***.com`), nur an Gateways; fehlt = kein Hinweis.
    "claim_state": Command(("device_state",), (), 24 * 3600, payload_optional=("konto_hinweis",)),
    "diagnostics": Command((), (), 300),
    # Liest an der Anbindung, ob der gewaehlte Weg dieselbe Anlage meint (Nutzlast: der Weg aus `WEGE`).
    "weg_pruefen": Command(("weg",), ("ergebnis",), 3600, ("weg_unbekannt", "weg_mehrfach")),
    "hinweis": Command(("key", "code", "params", "stufe"), (), 24 * 3600),
}
DRIVER_LOGIN_PHASES: dict[str, tuple[str, ...]] = {
    "begin": ("phase", "driver_id", "client_id", "redirect_uri", "scope"),
    "finish": ("phase", "driver_id", "code"),
}
#: Form von `state_hash` im Ergebnis von `driver_login begin` (SHA-256 des `state`, den nur das Geraet und der Browser kennen).
STATE_HASH_MUSTER = r"[0-9a-f]{64}"
#: Laengste Adresse in `authorize_url` im Ergebnis von `driver_login begin` (die Adresse des Herstellers, https, mit dem geheimen `state`).
AUTHORIZE_URL_MAX_ZEICHEN = 2048
#: Ergebnisse von `weg_pruefen`.
WEG_ERGEBNISSE = ("gleiche_anlage", "abweichung", "nicht_lesbar")
#: Laengste Zeichenkette von `claim_state.konto_hinweis` (die Maske ist kuerzer; laenger lehnt der Server ab, das Geraet liest sie nicht).
KONTO_HINWEIS_MAX_ZEICHEN = 100
#: Form der Maske in `claim_state.konto_hinweis` (`a***@e***.com`, die Endung nur mit Punkt in der Domain; keine Sterne, Punkte,
#: `@`, Leerraum oder Steuerzeichen in den sichtbaren Teilen). Der Server stellt nur eine Maske dieser Form zu (sonst keinen Hinweis),
#: das Geraet speichert nur eine Maske dieser Form.
KONTO_HINWEIS_MUSTER = r"[^\s*@.\x00-\x1f\x7f]\*\*\*@[^\s*@.\x00-\x1f\x7f]\*\*\*(\.[^\s*@.\x00-\x1f\x7f]+)?"
# Spec Stufe 3 S5 6.1 (G-6): Fehler tragen Code und details, keine Texte. details nur mit diesen Schluesseln: `feld`
# aus PRUEF_FELDER, `regel` aus PRUEF_REGELN, die uebrigen endliche Zahlen; freie Texte gibt es darin nicht.
DETAIL_FIELDS = ("feld", "regel", "min", "max", "wert", "anzahl")
PRUEF_REGELN = ("fehlt", "ungueltig", "anzahl", "bereich", "format", "doppelt", "unbekannt", "nicht_erlaubt")
#: Pruefbare Felder: die Namen aus den Feldlisten dieses Vertrags (abgeleitet: ein neues Feld ist ohne zweite Liste
#: pruefbar).
PRUEF_FELDER = tuple(dict.fromkeys((
    *KONFIGURATION_FIELDS, *KONFIGURATION_KREIS_FIELDS, *KONFIGURATION_KREIS_OPTIONAL, *KONFIGURATION_RAUM_FIELDS,
    *KONFIGURATION_PROGRAMM, *KONFIGURATION_KREIS_PROGRAMM, *AUFHEIZDAUER_MIN_FIELDS,
    *BEDIENUNG_KREIS_PROGRAMM, *WISH_WERTE_PROGRAMM, *WOCHENPLAN_EINTRAG_FIELDS, *ABWESEND_FIELDS, *LEERSTAND_FIELDS,
    *UEBERSTEUERUNG_FIELDS,
    *BINDUNGSPARAMETER_FIELDS, *SCHREIBSCHUTZ_FIELDS,
    *BINDUNG_GATEWAY_FIELDS, *TREIBER_FIELDS, *BINDUNG_HA_FIELDS, *BINDUNG_HA_OPTIONAL, *KREIS_FIELDS, *KREIS_OPTIONAL,
    *HA_ROLLEN,
    *BEDIENUNG_FIELDS, *BEDIENUNG_KREIS_FIELDS, *ANZEIGE_FIELDS, *ANZEIGE_KREIS_FIELDS, *COMMAND_FIELDS,
    *INVENTUR_FILTER_FIELDS, *INVENTUR_FILTER_GATEWAY_FIELDS,
    *(feld for command in COMMANDS.values() for feld in (*command.payload, *command.payload_optional)),
)))
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-]+")


def canonical_string(method: str, path: str, timestamp: int, body: bytes) -> bytes:
    """Signierte Zeichenkette des Bootstraps (wie G3 2.1); `path` inklusive Query."""
    return f"{SIGNATURE_SCHEME}\n{method}\n{path}\n{timestamp}\n{hashlib.sha256(body).hexdigest()}".encode()


def claim_code_hash(device_id: str, code: str) -> str:
    return hashlib.sha256(f"{device_id}:{code}".encode()).hexdigest()


def topic(segment: str, name: str) -> str:
    """smartheat/<geraete_id>/<name>; das Segment darf keine Platzhalter und keinen Schraegstrich enthalten."""
    if not _SEGMENT_RE.fullmatch(segment or ""):
        raise ValueError("ungueltiges Topic-Segment")
    return f"{TOPIC_PREFIX}/{segment}/{name}"


def parse_topic(value: str) -> tuple[str, str] | None:
    """(Segment, Name) unter smartheat/; None fuer fremde Formen. Unbekannte Namen ignoriert der Aufrufer."""
    prefix, _, rest = value.partition("/")
    segment, _, name = rest.partition("/")
    if prefix != TOPIC_PREFIX or not _SEGMENT_RE.fullmatch(segment) or not name:
        return None
    return segment, name


def command_errors(kind: str) -> tuple[str, ...]:
    return COMMANDS[kind].errors + COMMON_ERRORS


# --- Server-Regeln (nicht im Vertrag) ---
# Nur im Geraet: Ergebnisfelder, die nie in den Wiederholungsspeicher (befehle.json) kommen, je Befehl (Felder, Grund). Gesendet
# wird das volle Ergebnis; gespeichert und bei einem Duplikat oder nach einem Neustart gesendet wird der Fehler mit dem Grund.
FLUECHTIGE_ERGEBNISSE: dict[str, tuple[tuple[str, ...], str]] = {
    "driver_login": (("authorize_url",), "login_fehlgeschlagen"),
}
# Nur im Geraet (der Server hat die Gegenstuecke in einrichtung/geraetecode.py): der Nachweis fuer den Geraetecode der
# Einrichtung. Das Geraet signiert mit canonical_string nur diese festen Werte; ein anderer Pfad oder Koerper steht
# nirgends zur Wahl.
NACHWEIS_METHOD = "POST"
NACHWEIS_PATH = "/einrichtung/v1/geraetecode"
NACHWEIS_BODY = b"{}"
#: Versionsweiche des Servers: ein Feld der Konfiguration, das erst ab einer Softwareversion des Hosts gilt (Feld -> Host ->
#: Version). Das Geraet liest sie nicht; sie steht hier, damit beide Seiten dieselben Namen tragen. Leer, solange kein
#: Feld nach dem Schnitt dazukam.
FELD_MINDESTVERSION: dict[str, dict[str, str]] = {}
