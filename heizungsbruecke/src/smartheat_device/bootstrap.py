"""HTTPS-Bootstrap: register mit CSR liefert Zertifikat, Broker-Endpunkt und Broker-CA, certificate ist
Rettungsweg und Erneuerung. Signiert wie der Vertrag G3 (SHG1, 300-s-Fenster). Der Server antwortet bei jedem
Anmeldefehler gleich (401), auch fuer ein gesperrtes Geraet: das Geraet wertet "401 auf certificate und register" als
gesperrt und versucht es nach GESPERRT_SECONDS erneut, aber nur bei synchroner Uhr. Ohne synchrone Uhr (Pi
ohne Echtzeituhr nach einem Stromausfall) liegt der Zeitstempel womoeglich ausserhalb des Fensters: dann kein Urteil,
sondern ein Versuch nach Backoff. Zertifikat, Endpunkt und Uebernahmestatus liegen unter
<daten>/device/; der Broker-CA wird vertraut, weil sie ueber die HTTPS-Verbindung kam. Ein Zertifikat, das
nicht zum eigenen TLS-Schluessel passt, wird nie gespeichert. Logs nennen Route und Status, nie Inhalte (Regel 6)."""
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import requests

from smartheat_core import dateien
from smartheat_core.zeitquelle import echte_epoche
from smartheat_device import anker, commands, fehler, nachrichten, wire
from smartheat_device import identity as identity_module
from smartheat_device.json_strikt import dumps_strikt, loads_strikt
from smartheat_device.tls import ALPN_443, IOT_PORTS

logger = logging.getLogger(__name__)

CERTIFICATE_FILE = "certificate.pem"
NEU_SUFFIX = ".neu"  # Dateien eines laufenden Zertifikatswechsels neben den aktuellen
#: Marker eines begonnenen Tauschs von neuem und altem Paar: liegt vor dem ersten Tausch und geht nach dem letzten.
UEBERNAHME_MARKER = "zertifikat_tausch.marker"
ENDPOINT_FILE = "endpoint.json"
STATE_FILE = "bootstrap.json"
GESPERRT_SECONDS = 6 * 3600
RETRY_MIN_SECONDS = 30
RETRY_MAX_SECONDS = 900
TIMEOUT_SECONDS = 10.0
_TRANSIENT_4XX = (408, 429)
_PEM_CERT = "-----BEGIN CERTIFICATE-----"
#: Maske der Adresse des uebernehmenden Kontos, wie der Server sie bildet (`a***@e***.com`, Endung nur mit Punkt in der
#: Domain); alles andere (Steuerzeichen, Leerraum, volle Adressen) ist kein Hinweis und wird weder gespeichert noch gezeigt.
_KONTO_HINWEIS = re.compile(wire.KONTO_HINWEIS_MUSTER)
(_ALPN,) = wire.BOOTSTRAP_OPTIONAL  # fehlt = kein Rueckfall auf Port 443; bei einer Drift scheitert der Import


class BootstrapError(Exception):
    """Bootstrap gescheitert; der Text nennt Route und Status, nie Antwortinhalte."""


class Verschoben(BootstrapError):
    """Die Anfrage geht nicht hinaus: dem Geraet fehlt, was der Host fuer register liefern muss (Werk)."""


class NotAuthenticated(BootstrapError):
    """401: Anmeldefehler, Zeitstempel ausserhalb des Fensters oder gesperrt (fuer alle gleich)."""


class Unavailable(BootstrapError):
    """Netz, Zeitueberschreitung, 5xx, 408/429 oder eine unbrauchbare Antwort: spaeter erneut."""


class AnkerUngueltig(Unavailable):
    """Die Antwort trägt keine gueltige Signatur des Vertrauensankers (smartheat_device/anker.py): Backoff wie bei einer
    unbrauchbaren Antwort, nie "gesperrt" (ein Angreifer auf dem Weg soll das Geraet nicht stilllegen)."""


class Rejected(BootstrapError):
    """Anderes 4xx: die Anfrage selbst ist falsch; eine sofortige Wiederholung hilft nicht."""


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    ca_pem: str = field(repr=False)
    alpn: str | None = None


@dataclass(frozen=True)
class Zugang:
    certificate_pem: str = field(repr=False)
    endpoint: Endpoint


@dataclass(frozen=True)
class Antwort:
    device_state: str | None
    zugang: Zugang


def _antwort(body) -> Antwort:
    # die Ankerfelder prueft _request vor dem Lesen (anker.pruefen); hier zaehlen nur die Felder, die gelesen werden
    if not isinstance(body, dict) or any(key not in body for key in wire.BOOTSTRAP_RESPONSE
                                         if key not in anker.ANKER_FELDER):
        raise Unavailable("Bootstrap-Antwort unvollstaendig")
    host, port, ca, cert = body["mqtt_endpoint"], body["mqtt_port"], body["mqtt_ca"], body["certificate"]
    alpn = body.get(_ALPN)
    if not (isinstance(host, str) and host and isinstance(port, int) and not isinstance(port, bool)
            and port in IOT_PORTS and isinstance(ca, str) and _PEM_CERT in ca and isinstance(cert, str)
            and _PEM_CERT in cert and alpn in (None, ALPN_443)
            and fehler.kodierbar((host, ca, cert))):  # speichern() koennte ein Surrogat nicht schreiben
        raise Unavailable("Bootstrap-Antwort ungueltig")
    state = body["device_state"] if body["device_state"] in wire.DEVICE_STATES else None
    return Antwort(state, Zugang(cert, Endpoint(host, port, ca, alpn)))


#: Letzter gesendeter Zeitstempel je Geraet. Prozessweit, weil der Client je Aufruf neu gebaut wird.
_LETZTER_TS: dict[str, int] = {}
_LETZTER_TS_SPERRE = threading.Lock()


def _naechster_zeitstempel(device_id: str, jetzt: int) -> int:
    """Streng wachsend je Geraet. Der Server uebernimmt einen neuen Code-Hash beim register nur, wenn dessen Zeitstempel
    juenger ist als der gespeicherte; zwei Anfragen in derselben Sekunde (Erstanmeldung, dann neuer Uebernahmecode) wuerden
    sonst den zweiten Code verlieren. Der Vorlauf von einer Sekunde liegt weit im Fenster von 300 s."""
    with _LETZTER_TS_SPERRE:
        zeitstempel = max(jetzt, _LETZTER_TS.get(device_id, jetzt - 1) + 1)
        _LETZTER_TS[device_id] = zeitstempel
        return zeitstempel


class BootstrapClient:
    """Signierte Anfragen an register und certificate (Signatur wie die Polling-API)."""

    def __init__(self, base_url: str, ident: identity_module.Identity, *, session=None,
                 now: Callable[[], float] = echte_epoche, timeout: float = TIMEOUT_SECONDS) -> None:
        self._base = base_url.rstrip("/")
        self._ident, self._now, self._timeout = ident, now, timeout
        self._session = session or requests.Session()

    def register(self, *, version: str, host: str, capabilities: dict, **felder) -> Antwort:
        """felder: die Felder des Hosts (Gateway: Seriennummer und Hash aus dem Werk), siehe identity.register_body."""
        body = identity_module.register_body(self._ident, version=version, host=host, capabilities=capabilities,
                                             **felder)
        return _antwort(self._request("register", body))

    def certificate(self, *, erneuerung: bool = False) -> Antwort:
        return _antwort(self._request("certificate", nachrichten.zertifikat(identity_module.csr_pem(self._ident),
                                                                            erneuerung=erneuerung)))

    def _request(self, route: str, body: dict):
        method, template = wire.ROUTES[route]
        path = template.format(device_id=self._ident.device_id)
        # allow_nan=False und MAX_BODY_BYTES (V1): ein ValueError faengt Bootstrap.holen
        # (Backoff) bzw. der Befehls-Handler (_new_claim_code, commands._guarded); gesendet wird dann nichts
        data = dumps_strikt(body, separators=(",", ":"), sort_keys=True).encode()
        if len(data) > wire.MAX_BODY_BYTES:
            raise ValueError(f"{route}: Koerper hat {len(data)} Bytes, erlaubt {wire.MAX_BODY_BYTES}")
        timestamp = _naechster_zeitstempel(self._ident.device_id, int(self._now()))
        headers = {
            wire.HEADER_DEVICE: self._ident.device_id,
            wire.HEADER_TIMESTAMP: str(timestamp),
            wire.HEADER_SIGNATURE: identity_module.sign(self._ident.signing_key, method, path, timestamp, data),
            "Content-Type": "application/json",
        }
        try:
            response = self._session.request(method, self._base + path, data=data, headers=headers,
                                             timeout=self._timeout)
        except requests.RequestException as error:
            raise Unavailable(f"{route}: {type(error).__name__}") from None
        if response.status_code == 401:
            raise NotAuthenticated(route)
        if 400 <= response.status_code < 500 and response.status_code not in _TRANSIENT_4XX:
            raise Rejected(f"{route}: HTTP {response.status_code}")
        if response.status_code >= 300:
            raise Unavailable(f"{route}: HTTP {response.status_code}")
        try:
            antwort = loads_strikt(response.content)
        except ValueError:
            raise Unavailable(f"{route}: keine gueltige Antwort") from None
        # Vor jeder Auswertung: nur eine Antwort des Servers fuer genau diese Anfrage darf Zustand und Broker setzen
        if not anker.pruefen(antwort, route=f"{method} {path}", device_id=self._ident.device_id, ts=timestamp):
            raise AnkerUngueltig("anker_ungueltig")
        return antwort


def device_state(device_dir: Path) -> str | None:
    raw = dateien.lesen_json(device_dir / STATE_FILE)
    state = raw.get("device_state") if isinstance(raw, dict) else None
    return state if state in wire.DEVICE_STATES else None


def device_state_speichern(device_dir: Path, state: str | None) -> None:
    """Ein neuer Stand ersetzt die Datei ganz: der Hinweis auf das Konto gilt nur fuer den Stand, in dem er kam (jede
    Freigabe loescht ihn). Derselbe Stand laesst die Datei und damit den Hinweis unberuehrt."""
    if state in wire.DEVICE_STATES and state != device_state(device_dir):
        dateien.schreiben_json(device_dir / STATE_FILE, {"device_state": state}, modus=dateien.PRIVAT)


def konto_hinweis_gueltig(hinweis: object) -> str | None:
    """Der Hinweis, wenn er die Laenge und Form der Maske hat (wire.KONTO_HINWEIS_MAX_ZEICHEN); sonst None."""
    if (isinstance(hinweis, str) and len(hinweis) <= wire.KONTO_HINWEIS_MAX_ZEICHEN
            and _KONTO_HINWEIS.fullmatch(hinweis)):
        return hinweis
    return None


def konto_hinweis(device_dir: Path) -> str | None:
    """Maske der Adresse des uebernehmenden Kontos; nur im Stand uebernommen, ohne Feld (alter Stand) oder bei
    unbrauchbarem Inhalt None."""
    raw = dateien.lesen_json(device_dir / STATE_FILE)
    if not isinstance(raw, dict) or raw.get("device_state") != "uebernommen":
        return None
    return konto_hinweis_gueltig(raw.get("konto_hinweis"))


def konto_hinweis_speichern(device_dir: Path, hinweis: str | None) -> None:
    """Hinweis neben den Stand uebernommen schreiben, None loescht ihn; ohne diesen Stand oder bei gleichem Inhalt
    bleibt die Datei, wie sie ist."""
    if device_state(device_dir) != "uebernommen" or hinweis == konto_hinweis(device_dir):
        return
    inhalt = {"device_state": "uebernommen", **({"konto_hinweis": hinweis} if hinweis is not None else {})}
    dateien.schreiben_json(device_dir / STATE_FILE, inhalt, modus=dateien.PRIVAT)


def speichern(device_dir: Path, antwort: Antwort) -> None:
    """Endpunkt zuerst, Zertifikat danach (seine Datei heisst: Bootstrap fertig), dann der Uebernahmestatus."""
    endpoint = antwort.zugang.endpoint
    dateien.schreiben_json(device_dir / ENDPOINT_FILE,
                           {"host": endpoint.host, "port": endpoint.port, "ca_pem": endpoint.ca_pem,
                            "alpn": endpoint.alpn}, modus=dateien.PRIVAT)
    dateien.schreiben_text(device_dir / CERTIFICATE_FILE, antwort.zugang.certificate_pem, modus=dateien.PRIVAT)
    device_state_speichern(device_dir, antwort.device_state)


def _neu(name: str) -> str:
    return name + NEU_SUFFIX


def erneuerung_ablegen(device_dir: Path, ident: identity_module.Identity, certificate_pem: str) -> None:
    """Neuer TLS-Schluessel und neues Zertifikat neben die alten Dateien (mit Endung); die alten bleiben unberuehrt."""
    dateien.schreiben_text(device_dir / _neu(identity_module.TLS_KEY_FILE), identity_module.tls_key_pem(ident),
                           modus=dateien.PRIVAT)
    dateien.schreiben_text(device_dir / _neu(CERTIFICATE_FILE), certificate_pem, modus=dateien.PRIVAT)


def erneuerung_uebernehmen(device_dir: Path) -> None:
    """Das neue Paar ersetzt das alte (je Datei atomar, Zertifikat zuletzt: seine Datei heisst Bootstrap fertig).
    Ein Marker liegt vor dem ersten Tausch und geht nach dem letzten; bricht der Prozess dazwischen ab, fuehrt
    `erneuerung_fortsetzen` beim Start die Tausche zu Ende, sodass nie Schluessel und Zertifikat verschiedener Paare bleiben."""
    dateien.schreiben_text(device_dir / UEBERNAHME_MARKER, "", modus=dateien.PRIVAT)
    _tauschen(device_dir)


def _tauschen(device_dir: Path) -> None:
    """Die Tausche, die noch ausstehen (Datei mit Endung vorhanden), dann der Marker; wiederholbar."""
    for name in (identity_module.TLS_KEY_FILE, CERTIFICATE_FILE):
        neu = device_dir / _neu(name)
        if neu.exists():
            os.replace(neu, device_dir / name)
    (device_dir / UEBERNAHME_MARKER).unlink(missing_ok=True)


def erneuerung_fortsetzen(device_dir: Path) -> None:
    """Beim Start: ein begonnener Tausch wird zu Ende gefuehrt, ein nicht begonnener Wechsel verworfen."""
    if (device_dir / UEBERNAHME_MARKER).exists():
        _tauschen(device_dir)
        logger.info("Zertifikatswechsel nach Abbruch zu Ende gefuehrt")
    else:
        erneuerung_verwerfen(device_dir)


def erneuerung_verwerfen(device_dir: Path) -> None:
    """Die Dateien eines nicht abgeschlossenen Wechsels loeschen; das alte Paar gilt weiter."""
    for name in (identity_module.TLS_KEY_FILE, CERTIFICATE_FILE):
        try:
            (device_dir / _neu(name)).unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.warning("Datei eines Zertifikatswechsels nicht geloescht (%s)", type(error).__name__)


def laden(device_dir: Path) -> Zugang | None:
    raw = dateien.lesen_json(device_dir / ENDPOINT_FILE)
    try:
        cert = (device_dir / CERTIFICATE_FILE).read_text()
    except OSError:
        return None
    if not (isinstance(raw, dict) and isinstance(raw.get("host"), str) and isinstance(raw.get("port"), int)
            and isinstance(raw.get("ca_pem"), str) and _PEM_CERT in cert):
        return None
    alpn = raw.get("alpn")
    return Zugang(cert, Endpoint(raw["host"], raw["port"], raw["ca_pem"], alpn if isinstance(alpn, str) else None))


class Bootstrap:
    """Ablauf im Geraete-Thread: holen(rettung=False) beim ersten Start (register), holen(rettung=True) als Rettungsweg
    (certificate, bei 401 register). uhr_synchron darf nicht werfen (das Geraet reicht seinen abgesicherten Rueckruf:
    gescheitert gilt als None, also kein Urteil "gesperrt"). Ein neuer Zugang wird gespeichert und zurueckgegeben; None
    heisst: spaeter erneut (faellig() sagt wann). Lieferte register ein Zertifikat fuer einen fremden Schluessel, nimmt
    der naechste Versuch den Rettungsweg (certificate stellt fuer den eigenen CSR aus), sonst kaeme bei jedem Versuch
    dasselbe Zertifikat."""

    def __init__(self, device_dir: Path, client: Callable[[], BootstrapClient], *, register_args: Callable[[], dict],
                 uhr_synchron: Callable[[], bool | None], identity: Callable[[], identity_module.Identity],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._dir, self._client, self._register_args = device_dir, client, register_args
        self._uhr_synchron, self._identity, self._clock = uhr_synchron, identity, clock
        self.gesperrt = False
        self._failures = 0
        self._next = 0.0
        self._fremdes_zertifikat = False

    def faellig(self) -> bool:
        return self._clock() >= self._next

    def holen(self, *, rettung: bool, register_args: dict | None = None) -> Zugang | None:
        """register_args: schon gebaute Argumente fuer register (das Geraet hat die Faehigkeiten gerade geprueft),
        sonst der Rueckruf aus dem Konstruktor."""
        client = self._client()
        args = self._register_args if register_args is None else (lambda: register_args)
        try:
            if rettung or self._fremdes_zertifikat:
                try:
                    antwort = client.certificate()
                except NotAuthenticated:
                    logger.warning("Zertifikat erneuern: nicht authentifiziert, registriere neu")
                    antwort = client.register(**args())
            else:
                antwort = client.register(**args())
        except NotAuthenticated:
            return self._nicht_angemeldet()
        except BootstrapError as error:
            logger.warning("Bootstrap gescheitert (%s), naechster Versuch spaeter", error)
            return self._spaeter()
        except nachrichten.Vertragsfehler as error:
            # Anfrage verletzt den Vertrag (z. B. Faehigkeiten des Hosts); nur Art und Ort, nie der Text (Regel 6)
            logger.error("Bootstrap: Anfrage nicht gebaut (%s)%s, naechster Versuch spaeter", type(error).__name__,
                         commands.fehlerort(error))
            return self._spaeter()
        except Exception as error:
            # Jede andere Ausnahme (z. B. aus dem Host-Rueckruf faehigkeiten() in _register_args): nur Art und Ort, nie
            # der Text (Regel 6). Mit Backoff statt ohne: sonst loggte der Geraete-Thread jede Sekunde neu.
            logger.error("Bootstrap: unerwarteter Fehler (%s)%s, naechster Versuch spaeter", type(error).__name__,
                         commands.fehlerort(error))
            return self._spaeter()
        if not identity_module.passt_zum_schluessel(self._identity(), antwort.zugang.certificate_pem):
            logger.error("Bootstrap: Zertifikat passt nicht zum eigenen Schluessel, verworfen")
            self._fremdes_zertifikat = True
            return self._spaeter()
        speichern(self._dir, antwort)
        self.gesperrt = False
        self.erfolg()
        return antwort.zugang

    def erfolg(self) -> None:
        """Der Zugang funktioniert (neu geholt oder der Link hat mit dem bisherigen verbunden): Backoff zuruecksetzen.
        Eine Sperre hebt nur ein neu geholter Zugang auf."""
        self._fremdes_zertifikat = False
        self._failures, self._next = 0, 0.0

    def spaeter(self) -> None:
        """Fehlschlag ausserhalb des Bootstraps (Link startet mit dem Zugang nicht): naechster Versuch erst nach dem
        normalen Backoff, sonst holte jeder Takt ein neues Zertifikat."""
        self._spaeter()

    def _nicht_angemeldet(self) -> None:
        if self._uhr_synchron() is not True:
            logger.warning(
                "Bootstrap: nicht authentifiziert, Uhr nicht synchron - kein Urteil, erneuter Versuch spaeter")
            return self._spaeter()
        self.gesperrt = True
        self._next = self._clock() + GESPERRT_SECONDS
        logger.error("Bootstrap: Geraet gesperrt (401 bei synchroner Uhr), naechster Versuch in %d h",
                     GESPERRT_SECONDS // 3600)
        return None

    def _spaeter(self) -> None:
        self._failures += 1
        self._next = self._clock() + min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * 2 ** min(self._failures - 1, 5))
        return None
