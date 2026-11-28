"""Diagnoseseite hinter dem Etikett-Passwort (SG-05, S-13, GW 8): statisches HTML ohne JavaScript, Selbstaktualisierung
alle 10 s. Alles ausser /anmelden verlangt eine Sitzung (anmeldung.py), auch /healthz
auf diesem Port; der Gesundheitsserver (nur_health, nur Loopback des Hosts) bleibt ohne Sitzung. Kein Server-Banner,
keine Version. Zeigt den Zustand des Geraetekerns (wie die LED), die Seriennummer, Hinweise des Dienstes
(Befehl hinweis), eigene Meldungen (Wunsch begrenzt, Soll-Quelle aus), eine abgelehnte Konfiguration und, solange das
Gateway nicht uebernommen ist (Anzeige.code_zeigen) und nach dem Druck auf "Code anzeigen" das Code-Fenster (15 min) offen
ist, Geraete-ID und Uebernahme-Code (kein QR-Code und kein Portal-Link mit dem Code) - nur lokal; sonst nach einem Druck den
Hinweis "keine Verbindung" bzw. "uebernommen". Dauerhaft, auch ohne Fenster, zeigt die Tabelle im Stand uebernommen die Zeile "uebernommen" und
die Maske der Adresse des Kontos (`a***@e***.com`, nie die volle Adresse), solange das Geraet eine hat.
Bei offener Anmeldung beim Hersteller (`anmeldung`) zeigt die Seite hinter der Sitzung den Abschnitt "Anmelden beim Hersteller"
mit der Adresse als Link und als QR-Code (Inline-SVG; geheimer state; nur in dieser Antwort, nie im Zustand, in
diagnostics oder im Log).
Die festen Texte stehen in lokale_texte.json (de, en); Accept-Language waehlt nur zwischen den beiden (sonst en) und wird nie ausgegeben.
Formulare hinter der Anmeldung (POST /code): Sitzung, CSRF-Token der Sitzung (verstecktes Feld) und ein passender Origin sind
Pflicht (fehlt Origin, 403 ohne Einzelheiten); jede Antwort traegt eine CSP mit form-action und frame-ancestors.
Den Uebernahmestand meldet der Server (claim_state, new_claim_code); bis dahin gilt der Stand des Bootstraps. /healthz
fuer den Updater.

Schutz gegen DNS-Rebinding: jede Route antwortet nur, wenn der Host-Header eine IP-Adresse, `localhost`, der Hostname
aus werk.json oder ein Name aus SHG_DIAG_HOSTNAMES (kommagetrennt) ist; sonst 403 ohne Inhalt, auch mit gueltiger Sitzung. Sonst koennte eine fremde Webseite ueber einen auf
die LAN-Adresse umgebogenen Namen den Uebernahme-Code im Browser eines Besuchers lesen. Der Befehl `diagnostics`
liefert geraet_host.snapshot() OHNE Uebernahme-Code."""
import contextlib
import html
import ipaddress
import json
import logging
import socket
import sys
import threading
import urllib.parse
from collections.abc import Callable, Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import segno

from smartheat_gateway import lokale_texte
from smartheat_gateway.anmeldung import Zugang

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 10
VERBINDUNG_FRIST_SECONDS = 10.0  # Lebensdauer einer Verbindung, auch wenn der Client tropft (Angreifer im LAN)
SITZUNG_COOKIE = "shg_sitzung"
SITZUNG_ATTRIBUTE = "HttpOnly; SameSite=Strict; Path=/; Max-Age=3600"
ANMELDUNG_MAX_BYTES = 256  # Koerper des Anmeldeformulars; groesser wird nicht gelesen
LAENGE_STELLEN_MAX = len(str(ANMELDUNG_MAX_BYTES))  # mehr Ziffern ergeben ohnehin mehr als 256 (und kein int() ueber 4300 Stellen)
CROSS_SITE = ("cross-site", "same-site")  # Sec-Fetch-Site: eine fremde Seite loest die Anfrage aus
FORMULAR_TYP = "application/x-www-form-urlencoded"
MAX_VERBINDUNGEN = 64  # gleichzeitig bediente Verbindungen; weitere werden sofort geschlossen
ANFRAGE_MAX_BYTES = 16384  # alles, was eine Verbindung lesen darf (Anfragezeile, Kopf, Koerper); mehr schliesst sie
SCHUTZ_KOPF = "form-action 'self'; frame-ancestors 'none'"  # Content-Security-Policy jeder Antwort: Formulare nur an uns, kein Rahmen


def seite(geraet, device) -> dict:
    """Auszug fuer die lokale Seite: geraet_host.snapshot() plus Geraete-ID und Uebernahme-Code (nur hier, nur im LAN,
    nur solange das Geraet nicht uebernommen ist und das Code-Fenster nach dem Druck auf "Code anzeigen" offen ist, S-2)
    und der Hinweis der letzten Anforderung ohne Code (code_hinweis: keine_verbindung, uebernommen)."""
    data = geraet.snapshot()
    sichtbar = geraet.code_sichtbar()
    data["code"] = device.uebernahme_code if device is not None and sichtbar else None
    data["geraet"] = device.identity.device_id if device is not None and sichtbar else None
    data["code_hinweis"] = geraet.code_hinweis()
    anzeige = geraet.letzte_anzeige
    data["device_state"] = anzeige.device_state if anzeige is not None else None
    data["konto_hinweis"] = anzeige.konto_hinweis if anzeige is not None and anzeige.device_state == "uebernommen" else None
    return data


def parse_hostnames(text: str) -> frozenset[str]:
    """SHG_DIAG_HOSTNAMES: kommagetrennte Namen, unter denen die Seite erreichbar sein darf."""
    return frozenset(name for name in (part.strip().rstrip(".").lower() for part in text.split(",")) if name)


def _host_name(header: str) -> str | None:
    if header.startswith("["):
        name, closed, rest = header[1:].partition("]")
        port_ok = rest == "" or (rest[:1] == ":" and rest[1:].isdigit())
        return name if closed and port_ok else None
    name, colon, port = header.partition(":")
    return None if colon and not port.isdigit() else name


def _host_vergleich(header: str | None) -> str | None:
    """Der Host ohne Port, klein geschrieben und ohne Punkt am Ende, zum Vergleich von Origin und Host-Header."""
    name = _host_name(header.strip()) if header else None
    return name.rstrip(".").lower() if name else None


def host_allowed(header: str | None, hostnames: frozenset[str]) -> bool:
    """IP-Literal (v4, v6 in Klammern), localhost oder ein erlaubter Name; alles andere ist moegliches Rebinding."""
    name = _host_name(header.strip()) if header else None
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
    except ValueError:
        name = name.rstrip(".").lower()
        return name == "localhost" or name in hostnames
    return True


def client_allowed(address: str) -> bool:
    """Nur Loopback, private Netze (inkl. IPv6-ULA) und Link-Local: der veroeffentlichte Docker-Port
    umgeht die input-Kette der Firewall, die Seite zeigt vor der Uebernahme den Uebernahme-Code."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or (ip.is_private and not ip.is_global)


def _row(label: str, value, t: dict[str, str]) -> str:
    text = (t["wert.unbekannt"] if value is None else
            t["wert.ja"] if value is True else t["wert.nein"] if value is False else str(value))
    return f"<tr><th>{html.escape(label)}</th><td>{html.escape(text)}</td></tr>"


def _liste(titel: str, eintraege: list[str]) -> str:
    if not eintraege:
        return ""
    items = "".join(f"<li>{html.escape(text)}</li>" for text in eintraege)
    return f"<h2>{html.escape(titel)}</h2><ul>{items}</ul>"


def _hinweis_text(hinweis: dict, texte: dict[str, str]) -> str:
    """Text eines Hinweises (`{key, code, params, stufe}`) aus den lokalen Texten `hinweis.<key>`; ohne Eintrag oder
    bei einer unlesbaren Form der Code selbst."""
    schluessel, code = hinweis.get("key"), hinweis.get("code")
    if isinstance(schluessel, str) and code == f"meldung.{schluessel}" and schluessel in texte:
        return texte[schluessel]
    return str(code)


def _qr_svg(url: str) -> str:
    """Die Adresse als Inline-SVG, offline erzeugt (kein Bild per URL, kein Titel, kein Skript, kein Stil-Element: die
    Seite braucht keine Lockerung). Fehlerkorrektur `l`: der Code steht auf einem Bildschirm, nicht auf Papier; die
    Adresse mit state, Challenge und redirect_uri ist rund 300 Zeichen lang, und `l` haelt sie bei Version 11 (69
    Modulen) statt 13 (77) bei `m`, also mit groesseren Modulen und besser lesbar aus dem Abstand."""
    return segno.make(url, error="l").svg_inline(scale=4, border=4, dark="#000", light="#fff")


def _csrf_feld(token: str) -> str:
    """Das versteckte Feld jedes Formulars hinter der Anmeldung."""
    return f'<input type="hidden" name="csrf" value="{html.escape(token)}">'


def render_html(data: dict, sprache: str = lokale_texte.STANDARD) -> str:
    """Die Seite in `sprache` (de oder en, sonst die Standardsprache); alle festen Texte stehen in lokale_texte.json."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    zustaende = lokale_texte.gruppe(sprache, "zustand")
    host = data.get("host", {})
    zustand = data.get("zustand", "startet")
    uebernahme = ""
    if data.get("device_state") == "uebernommen":
        hinweis = data.get("konto_hinweis")
        text = t["wert.uebernommen"] + (f" · {hinweis}" if isinstance(hinweis, str) and hinweis else "")
        uebernahme = _row(t["label.uebernahme"], text, t)
    rows = "".join([
        _row(t["label.zustand"], zustaende.get(zustand, zustand), t),
        uebernahme,
        _row(t["label.eingerichtet"], data["eingerichtet"], t),
        _row(t["label.seriennummer"], data.get("seriennummer"), t),
        _row(t["label.server_ok"], data["server_ok"], t), _row(t["label.netz"], host.get("netz"), t),
        _row(t["label.dns"], host.get("dns"), t), _row(t["label.zeit_synchron"], host.get("zeit_synchron"), t),
        _row(t["label.zigbee_stick"], data["zigbee_stick"], t), _row(t["label.regelung"], data["laufzeit"], t),
    ])
    abgelehnt = data.get("konfiguration_abgelehnt")
    hinweis_texte = lokale_texte.gruppe(sprache, "hinweis")
    hinweise = _liste(t["abschnitt.hinweise"], [_hinweis_text(eintrag, hinweis_texte)
                                                 for eintrag in data.get("hinweise", []) if isinstance(eintrag, dict)])
    meldungen = _liste(t["abschnitt.meldungen"], [eintrag.get("text", "") for eintrag in data.get("meldungen", [])])
    ablehnung = ""
    if isinstance(abgelehnt, dict):
        grund = (abgelehnt.get("params") or {}).get("grund")
        satz = hinweis_texte["konfiguration_abgelehnt"] + (f" ({t['label.ablehnung_code']}: {grund})" if grund else "")
        ablehnung = f"<h2>{html.escape(t['abschnitt.abgelehnt'])}</h2><p>{html.escape(satz)}</p>"
    claim = ""
    uebernehmen = html.escape(t["abschnitt.uebernehmen"])
    code_hinweise = lokale_texte.gruppe(sprache, "code_hinweis")
    if data.get("code"):
        code = html.escape(data["code"])
        claim = (f"<p>{html.escape(t['label.geraet'])}: "
                 f"<strong>{html.escape(str(data.get('geraet')))}</strong></p>"
                 f"<p>{html.escape(t['label.code'])}: <strong>{code}</strong></p>")
    elif data.get("code_hinweis") in code_hinweise:
        claim = f"<p>{html.escape(code_hinweise[data['code_hinweis']])}</p>"
    if isinstance(data.get("csrf"), str) and data.get("device_state") in (None, "nicht_uebernommen"):
        claim += (f'<form method="post" action="/code">{_csrf_feld(data["csrf"])}'
                  f'<p><button type="submit">{html.escape(t["knopf.code_anzeigen"])}</button></p></form>')
    if claim:
        claim = f"<h2>{uebernehmen}</h2>{claim}"
    hersteller = ""
    if isinstance(data.get("anmelde_url"), str) and data["anmelde_url"]:
        hersteller = (f"<h2>{html.escape(t['abschnitt.anmelden'])}</h2><p>{html.escape(t['text.anmelden'])}</p>"
                      f'<p><a href="{html.escape(data["anmelde_url"])}" rel="noreferrer noopener">'
                      f"{html.escape(t['link.anmelden'])}</a></p>"
                      f'<div role="img" aria-label="{html.escape(t["alt.anmelden_qr"])}">'
                      f"{_qr_svg(data['anmelde_url'])}</div>")
    titel = html.escape(t["titel"])
    return (
        f'<!doctype html><html lang="{sprache}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}"><title>{titel}</title>'
        "<style>body{font-family:sans-serif;margin:16px;max-width:640px}th{text-align:left;padding-right:12px}</style>"
        f"</head><body><h1>{titel}</h1><table>{rows}</table>{ablehnung}{hinweise}{meldungen}{claim}{hersteller}"
        "</body></html>"
    )


def render_anmeldung(ergebnis: str | None = None, sprache: str = lokale_texte.STANDARD) -> str:
    """Das Anmeldeformular: nur das Passwort, keine Daten des Geraets, keine Version."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    meldungen = lokale_texte.gruppe(sprache, "anmeldung")
    meldung = f"<p>{html.escape(meldungen[ergebnis])}</p>" if ergebnis in meldungen else ""
    titel = html.escape(t["titel"])
    return (
        f'<!doctype html><html lang="{sprache}"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{titel}</title>'
        "<style>body{font-family:sans-serif;margin:16px;max-width:640px}</style></head><body>"
        f"<h1>{titel}</h1>{meldung}"
        f'<form method="post" action="/anmelden"><p><label>{html.escape(t["formular.passwort"])} '
        '<input type="password" name="passwort" maxlength="128" autocomplete="current-password" autofocus></label></p>'
        f'<p><button type="submit">{html.escape(t["formular.knopf"])}</button></p></form></body></html>'
    )


class _BegrenzterLeser:
    """Der Lesestrom einer Verbindung mit festem Budget (ANFRAGE_MAX_BYTES). `http.server` sammelt Anfragezeile und Kopf
    sonst bis zu 100 Zeilen zu je 64 KiB, bevor es Host, Sitzung oder Anmeldung prueft: 64 Verbindungen brachten den
    Prozess, der auch die Regelung traegt, ueber 3 GB (A-01, S-13). Ist das Budget aufgebraucht oder endet eine Zeile
    darin ohne Zeilenende, wirft der Leser ConnectionAbortedError (ein OSError: handle_error des Servers schliesst die
    Verbindung ohne Traceback)."""

    def __init__(self, strom, budget: int) -> None:
        self._strom = strom
        self._rest = budget

    def readline(self, groesse: int = -1) -> bytes:
        zeile = self._strom.readline(self._erlaubt(groesse))
        self._rest -= len(zeile)
        if self._rest <= 0 and not zeile.endswith(b"\n"):
            raise ConnectionAbortedError("Anfrage ueber dem Lesebudget")  # eine Zeile, die das Budget sprengt
        return zeile

    def read(self, groesse: int = -1) -> bytes:
        daten = self._strom.read(self._erlaubt(groesse))
        self._rest -= len(daten)
        return daten

    def _erlaubt(self, groesse: int) -> int:
        if self._rest <= 0:
            raise ConnectionAbortedError("Anfrage ueber dem Lesebudget")
        return self._rest if groesse < 0 else min(groesse, self._rest)

    @property
    def closed(self) -> bool:
        return self._strom.closed

    def close(self) -> None:
        self._strom.close()


class _BegrenzterServer(ThreadingHTTPServer):
    """Ein Faden je Verbindung, aber hoechstens `maximum` gleichzeitig; jede weitere Verbindung wird sofort
    geschlossen, statt Speicher und Faeden des Prozesses zu belegen, der auch den Geraetekern traegt."""

    def __init__(self, adresse, handler, maximum: int) -> None:
        self.request_queue_size = maximum  # Rueckstau wie die Plaetze; der Vorgabewert 5 weist Schuebe schon im Kernel ab
        self._plaetze = threading.BoundedSemaphore(maximum)
        super().__init__(adresse, handler)

    def handle_error(self, request, client_address):
        """Ein Client, der mitten in der Antwort trennt oder zuruecksetzt, oder dessen Anfrage das Lesebudget sprengt
        (ConnectionAbortedError aus _BegrenzterLeser), ist kein Fehler des Dienstes: ohne Traceback. Jeder andere Fehler bleibt mit Traceback im Journal (ein Angreifer im LAN soll das Journal nicht mit
        Tracebacks fluten, S-12)."""
        if isinstance(sys.exc_info()[1], OSError):
            logger.debug("Verbindung von %s abgebrochen", client_address[0])
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        if not self._plaetze.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._plaetze.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._plaetze.release()


def start_server(
    port: int, snapshot_fn: Callable[[], dict], hostnames: Iterable[str] = (),
    *, nur_health: bool = False, zugang: Zugang | None = None, anmeldung: Callable[[], str | None] | None = None,
    code_anfordern: Callable[[], str | None] | None = None,
) -> ThreadingHTTPServer:
    """`nur_health`: der Gesundheitsserver fuer Compose-Healthcheck und Updater antwortet nur auf /healthz (kein HTML,
    kein Uebernahme-Code, keine Sitzung). Er hat eigene Plaetze und Fristen; die Compose-Datei veroeffentlicht ihn nur
    auf dem Loopback des Hosts: die Plaetze der Diagnoseseite zu fuellen nimmt ihm keine (S-10). Ob ein Gast im selben
    Netz ihn mit Docker vor Version 28 ueber direktes Routing trotzdem erreicht, ist offen (gateway-host.md, Bekannte
    Grenzen).
    Die Seite (ohne `nur_health`) verlangt `zugang`: ohne ihn gaebe es keine Anmeldung, und der Server wuerde nicht
    gestartet (nie offen). `anmeldung` liefert die Adresse einer offenen Anmeldung beim Hersteller oder None; sie kommt
    nur in die Antwort der Seite hinter der Sitzung. `code_anfordern` erzeugt auf den Druck "Code anzeigen" (POST /code)
    den Uebernahme-Code des Geraets; ohne ihn gibt es weder Knopf noch Pfad."""
    if zugang is None and not nur_health:
        raise ValueError("Die Diagnoseseite braucht einen Zugang (Anmeldung)")
    allowed = frozenset(hostnames)
    frist = VERBINDUNG_FRIST_SECONDS

    class Handler(BaseHTTPRequestHandler):
        timeout = frist  # je Leseoperation; die Uhr in setup/finish begrenzt die ganze Verbindung
        server_version = ""  # kein Server-Banner (S-13)
        sys_version = ""

        def setup(self):
            super().setup()
            self.rfile = _BegrenzterLeser(self.rfile, ANFRAGE_MAX_BYTES)  # pyright: ignore[reportAttributeAccessIssue]
            self._uhr = threading.Timer(frist, self._abbrechen)
            self._uhr.daemon = True
            self._uhr.start()

        def finish(self):
            self._uhr.cancel()
            super().finish()

        def _abbrechen(self):
            with contextlib.suppress(OSError):  # schon geschlossen
                self.connection.shutdown(socket.SHUT_RDWR)

        def log_message(self, *args):
            pass

        def send_response(self, code, message=None):
            self.send_response_only(code, message)  # ohne Server-Kopf der Basisklasse
            self.send_header("Date", self.date_time_string())

        def send_error(self, code, message=None, explain=None):
            self.close_connection = True
            self._answer(code)  # kein Fehlertext der Basisklasse (nennt die angefragte Methode)

        def _answer(self, code: int, raw: bytes = b"", kind: str | None = None,
                    extra: tuple[tuple[str, str], ...] = ()) -> None:
            self.send_response(code)
            if kind:
                self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", SCHUTZ_KOPF)
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(raw)

        def _seite(self, code: int, text: str, extra: tuple[tuple[str, str], ...] = ()) -> None:
            self._answer(code, text.encode(), "text/html; charset=utf-8", extra)

        def _namen(self) -> frozenset[str]:
            """Erlaubte Host-Namen: SHG_DIAG_HOSTNAMES und der Hostname aus werk.json."""
            if zugang is not None and (werk := zugang.werk()) is not None:
                return allowed | {werk["hostname"]}
            return allowed

        def _fremder_ursprung(self) -> bool:
            """Loest eine fremde Webseite im Browser eines Bewohners diese Anfrage aus? Dann wuerde sie die globale Sperre
            der Anmeldung herbeifuehren (Aussperren des Kunden). Sec-Fetch-Site cross-site/same-site, ein Origin `null`,
            ein Origin mit Host ausserhalb der erlaubten Namen (wie der Host-Header) oder mit einem anderen Host als der
            Host-Header der Anfrage zaehlt dazu (ein IP-Literal einer fremden Seite besteht die Namensliste, aber nicht
            den Vergleich); ohne Origin (curl, aeltere Clients) bleibt der POST erlaubt."""
            if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() in CROSS_SITE:
                return True
            namen = self._namen()
            eigener = _host_vergleich(self.headers.get("Host"))
            for ursprung in self.headers.get_all("Origin", []):
                try:
                    teile = urllib.parse.urlsplit(ursprung.strip())
                except ValueError:
                    return True
                if (teile.scheme not in ("http", "https") or not host_allowed(teile.netloc, namen)
                        or _host_vergleich(teile.netloc) != eigener):
                    return True
            return False

        def _sprache(self) -> str:
            """de oder en nach Accept-Language (sonst en); der Kopf selbst wird nie ausgegeben."""
            return lokale_texte.sprache_waehlen(self.headers.get("Accept-Language"))

        def _anmelde_url(self) -> str | None:
            """Die offene Anmeldung beim Hersteller, nur fuer eine angemeldete Anfrage an die Seite (der Aufrufer prueft
            die Sitzung); die Adresse traegt den geheimen state und steht nur in dieser Antwort, nie im Zustand, nie im Log."""
            if anmeldung is None or nur_health:
                return None
            try:
                return anmeldung()
            except (OSError, ValueError, KeyError):
                logger.warning("Offene Anmeldung beim Hersteller nicht lesbar")
                return None

        def _zugelassen(self) -> bool:
            """Client im privaten Netz und erlaubter Host-Header (auch der Hostname aus werk.json); sonst 403."""
            if not client_allowed(self.client_address[0]):
                self._answer(403)
                return False
            if not host_allowed(self.headers.get("Host"), self._namen()):
                self._answer(403)
                return False
            return True

        def _sitzung(self) -> str | None:
            """Das Token der gueltigen Sitzung aus dem Cookie, sonst None."""
            if zugang is None:
                return None
            for kopf in self.headers.get_all("Cookie", []):
                for teil in kopf.split(";"):
                    name, _, wert = teil.strip().partition("=")
                    if name == SITZUNG_COOKIE and zugang.sitzungen.gueltig(wert):
                        return wert
            return None

        def _angemeldet(self) -> bool:
            return zugang is None or self._sitzung() is not None  # ohne Zugang: Gesundheitsserver, nur Loopback des Hosts

        def do_GET(self):
            if not self._zugelassen():
                return
            if self.path == "/anmelden" and not nur_health:
                self._seite(200, render_anmeldung(None, self._sprache()))
                return
            if self.path not in (("/healthz",) if nur_health else ("/", "/healthz")):
                if nur_health or self._angemeldet():
                    self._answer(404)
                else:
                    self._answer(303, extra=(("Location", "/anmelden"),))
                return
            if not self._angemeldet():
                if self.path == "/healthz":
                    self._answer(401)
                else:
                    self._answer(303, extra=(("Location", "/anmelden"),))
                return
            data = snapshot_fn()
            if self.path == "/healthz":
                body = json.dumps({"server_ok": data["server_ok"], "runtime_status": data["laufzeit"],
                                   "zustand": data["zustand"]})
                self._answer(200, body.encode(), "application/json")
                return
            werk = zugang.werk() if zugang is not None else None
            data = {**data, "seriennummer": werk["seriennummer"] if werk is not None else None,
                    "anmelde_url": self._anmelde_url(),
                    "csrf": zugang.sitzungen.csrf(self._sitzung()) if zugang is not None and code_anfordern else None}
            self._seite(200, render_html(data, self._sprache()))

        def do_POST(self):
            if not self._zugelassen():
                return
            if zugang is None:
                self.send_error(501)
                return
            if self.path == "/anmelden":
                self._anmelden(zugang)
                return
            sitzung = self._sitzung()
            if sitzung is None:
                self._answer(401)
            elif self.path == "/code" and code_anfordern is not None:
                self._code(zugang, sitzung, code_anfordern)
            else:
                self.send_error(501)

        def _formular(self, max_felder: int) -> dict[str, list[str]] | None:
            """Der Koerper eines Formulars (`application/x-www-form-urlencoded`, hoechstens 256 Byte): Typ und Laenge
            werden vor dem Lesen geprueft. Ist er unbrauchbar, ist die Antwort schon gesendet und das Ergebnis None."""
            self.close_connection = True  # ein ungelesener Koerper darf nicht als naechste Anfrage gelten
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != FORMULAR_TYP:
                self._answer(415)
                return None
            laenge = self.headers.get("Content-Length", "")
            if self.headers.get("Transfer-Encoding") is not None or not (laenge.isascii() and laenge.isdigit()):
                self._answer(411)
                return None
            if len(laenge) > LAENGE_STELLEN_MAX or int(laenge) > ANMELDUNG_MAX_BYTES:  # erst die Stellen, dann int()
                self._answer(413)
                return None
            try:
                return urllib.parse.parse_qs(self.rfile.read(int(laenge)).decode(), keep_blank_values=True,
                                             strict_parsing=True, max_num_fields=max_felder, errors="strict")
            except ValueError:
                self._answer(400)
                return None

        def _code(self, zugang: Zugang, sitzung: str, anfordern: Callable[[], str | None]) -> None:
            """Der Knopf "Code anzeigen": Sitzung (schon geprueft), Origin (Pflicht) und CSRF-Token der Sitzung; dann
            fordert das Geraet den Code an, solange es nicht uebernommen ist (die Seite zeigt ihn oder den Hinweis).
            Fehler antworten ohne Einzelheiten."""
            self.close_connection = True
            if len(self.headers.get_all("Origin", [])) != 1 or self._fremder_ursprung():
                self._answer(403)
                return
            felder = self._formular(max_felder=2)
            if felder is None:
                return
            eingabe = felder.get("csrf", [])
            if len(eingabe) != 1 or not zugang.sitzungen.csrf_gueltig(sitzung, eingabe[0]):
                self._answer(403)
                return
            if snapshot_fn().get("device_state") in (None, "nicht_uebernommen"):
                anfordern()
            self._answer(303, extra=(("Location", "/"),))

        def _anmelden(self, zugang: Zugang) -> None:
            """Formular mit nur dem Passwort."""
            if self._fremder_ursprung():
                self.close_connection = True
                self._answer(403)  # ohne Pruefung und ohne Zaehlung
                return
            felder = self._formular(max_felder=4)
            if felder is None:
                return
            passwort = felder.get("passwort", [])
            if len(passwort) != 1:
                self._answer(400)
                return
            ergebnis = zugang.pruefstelle.anmelden(passwort[0])
            if ergebnis == "ok":
                token = zugang.sitzungen.neu()
                self._answer(303, extra=(("Location", "/"),
                                         ("Set-Cookie", f"{SITZUNG_COOKIE}={token}; {SITZUNG_ATTRIBUTE}")))
                return
            if ergebnis == "falsch":
                logger.warning("Anmeldung fehlgeschlagen von %s", self.client_address[0])  # nie die Eingabe
            code = {"falsch": 401, "gesperrt": 429, "belegt": 429, "kein_werk": 503}[ergebnis]
            warten = (("Retry-After", str(zugang.pruefstelle.sperre_rest() if ergebnis == "gesperrt" else 1)),)
            self._seite(code, render_anmeldung(ergebnis, self._sprache()), warten if code == 429 else ())

    server = _BegrenzterServer(("0.0.0.0", port), Handler, MAX_VERBINDUNGEN)
    threading.Thread(target=server.serve_forever, name="diagnose", daemon=True).start()
    return server
