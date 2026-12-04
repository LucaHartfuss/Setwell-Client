"""Diagnoseseite hinter dem Etikett-Passwort (SG-05, S-13, GW 8): statisches HTML ohne JavaScript, Selbstaktualisierung
alle 10 s. Alles ausser /anmelden verlangt eine Sitzung (anmeldung.py), auch /healthz
auf diesem Port; der Gesundheitsserver (nur_health, nur Loopback des Hosts) bleibt ohne Sitzung. Kein Server-Banner,
keine Version. Zeigt den Zustand des Geraetekerns (wie die LED), die Seriennummer, Hinweise des Dienstes
(Befehl hinweis), eigene Meldungen (Wunsch begrenzt, Soll-Quelle aus) und eine abgelehnte Konfiguration. Einen
Uebernahme-Code gibt es am Gateway nicht: die Uebernahme laeuft ueber den Etikett-Code im Portal. Die Tabelle zeigt im Stand
uebernommen die Zeile "uebernommen" und die Maske der Adresse des Kontos (`a***@e***.com`, nie die volle Adresse), solange
das Geraet eine hat.
Bei offener Anmeldung beim Hersteller (`anmeldung`) zeigt die Seite hinter der Sitzung den Abschnitt "Anmelden beim Hersteller"
mit der Adresse als Link und als QR-Code (Inline-SVG; geheimer state; nur in dieser Antwort, nie im Zustand, in
diagnostics oder im Log).
Die festen Texte stehen in lokale_texte.json (de, en); Accept-Language waehlt nur zwischen den beiden (sonst en) und wird nie ausgegeben.
Formulare hinter der Anmeldung (die WLAN-Wahl; jeder andere POST-Pfad ist unbekannt, 404): Sitzung, CSRF-Token der Sitzung (verstecktes Feld) und ein passender Origin sind
Pflicht (fehlt Origin, 403 ohne Einzelheiten); jede Antwort traegt eine CSP mit form-action und frame-ancestors.
Die WLAN-Wahl (GET und POST /wlan, Text je Grund des Hosts) gibt es nur hinter der Anmeldung und nur fuer einen Client im
Hotspot-Netz des Geraets (sonst 404, auch der Link auf der Startseite fehlt); das Passwort geht nur an den Host und
steht nie in Antwort, Log oder Formular.
Im offenen Hotspot (Client im DHCP-Bereich, Host meldet den offenen Hotspot) bekommt ein GET auf / oder /wlan ohne gueltige
Sitzung diese mit der Seite selbst (200 mit Set-Cookie), nie per Umleitung auf sich selbst: eine cross-site Kette (die
Captive-Umleitung) schickt SameSite=Strict nicht, eine Selbstumleitung liefe im Kreis und legte je Runde eine Sitzung an.
GET /anmelden leitet dort ohne Sitzung auf /. Die Umleitungen der Erkennungsabfragen zaehlt das Journal (eine Zeile je
Minute, ohne Adresse, Host-Header und Pfad).
Den Uebernahmestand meldet der Server (claim_state); bis dahin gilt der Stand des Bootstraps. /healthz
fuer den Updater.

Schutz gegen DNS-Rebinding: jede Route antwortet nur, wenn der Host-Header eine IP-Adresse, `localhost`, der Hostname
aus werk.json oder ein Name aus SHG_DIAG_HOSTNAMES (kommagetrennt) ist; sonst 403 ohne Inhalt, auch mit gueltiger Sitzung. Sonst koennte eine fremde Webseite ueber einen auf
die LAN-Adresse umgebogenen Namen den Zustand des Geraets im Browser eines Besuchers lesen. Der Befehl `diagnostics`
liefert geraet_host.snapshot()."""
import contextlib
import html
import ipaddress
import json
import logging
import socket
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

import segno

from smartheat_gateway import lokale_texte
from smartheat_gateway.anmeldung import Sitzungen, Zugang
from smartheat_gateway.wlan_uebergabe import LEERER_ZUSTAND, Ergebnis

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 10
VERBINDUNG_FRIST_SECONDS = 10.0  # Lebensdauer einer Verbindung, auch wenn der Client tropft (Angreifer im LAN)
WLAN_ARBEIT_FRIST_SECONDS = 40.0  # Lebensdauer einer WLAN-Anfrage nach dem Lesen: Scan 25 s, Speichern plus Verbinden 10 s, Reserve
UMLEITUNG_LOG_SEKUNDEN = 60.0  # hoechstens eine Journalzeile je Minute ueber die Captive-Umleitungen
SITZUNG_COOKIE ="shg_sitzung"
SITZUNG_ATTRIBUTE = "HttpOnly; SameSite=Strict; Path=/; Max-Age=3600"
ANMELDUNG_MAX_BYTES = 256  # Koerper des Anmeldeformulars; groesser wird nicht gelesen
LAENGE_STELLEN_MAX = len(str(ANMELDUNG_MAX_BYTES))  # mehr Ziffern ergeben ohnehin mehr als 256 (und kein int() ueber 4300 Stellen)
CROSS_SITE = ("cross-site", "same-site")  # Sec-Fetch-Site: eine fremde Seite loest die Anfrage aus
# Wie lange ein Scan-Ergebnis fuer weitere Seitenaufrufe gilt: jeder Scan blockiert den einthreadigen Takt des Hosts bis zu
# 20 s, ein Neuladen im Sekundentakt soll ihn nicht ausbremsen.
SCAN_CACHE_SEKUNDEN = 10.0
FORMULAR_TYP = "application/x-www-form-urlencoded"
MAX_VERBINDUNGEN = 64  # gleichzeitig bediente Verbindungen; weitere werden sofort geschlossen
ANFRAGE_MAX_BYTES = 16384  # alles, was eine Verbindung lesen darf (Anfragezeile, Kopf, Koerper); mehr schliesst sie
SCHUTZ_KOPF = "form-action 'self'; frame-ancestors 'none'"  # Content-Security-Policy jeder Antwort: Formulare nur an uns, kein Rahmen
WLAN_MAX_BYTES = 512  # Koerper der WLAN-Wahl: SSID (32 Byte) und Passwort (63) prozentkodiert plus Token passen mit Reserve
SSID_MAX_BYTES = 32
# Kopie der Adresse des Geraets im eigenen Hotspot (smartheat_host.wlan.HOTSPOT_ADRESSE); das Container-Paket importiert das
# Host-Paket nicht, ein Vertragstest im Host-Testordner haelt beide gleich.
HOTSPOT_ADRESSE = "10.213.47.1/24"
HOTSPOT_NETZ = ipaddress.ip_interface(HOTSPOT_ADRESSE).network
# Bereich, aus dem der Hotspot Adressen vergibt (Kopie von DHCP_VON/DHCP_BIS im Host, gleiche Rechnung ab Netzadresse);
# ein Vertragstest im Host-Testordner haelt beide gleich.
HOTSPOT_DHCP_VON = HOTSPOT_NETZ.network_address + 10
HOTSPOT_DHCP_BIS = HOTSPOT_NETZ.network_address + 50
# So lange dauert ein Verbindungsversuch des Hosts hoechstens (Kopie von VERBINDUNG_MAX_S in smartheat_host.wlan); danach
# oeffnet sich der Hotspot bei Misserfolg wieder. Die Erfolgsseite nennt die Zahl; ein Vertragstest im Host-Testordner haelt
# beide gleich.
VERBINDUNG_MAX_S = 90
# Ziel der Umleitung fuer Anfragen aus dem Hotspot mit fremdem Host (Erkennungsabfragen von Handys und Browsern, deren Namen
# der Hotspot-DNS auf das Geraet leitet): nur die Adresse des Geraets, nie ein Wert aus der Anfrage.
UMLEITUNG = f"http://{ipaddress.ip_interface(HOTSPOT_ADRESSE).ip}/"


def seite(geraet) -> dict:
    """Auszug fuer die lokale Seite: geraet_host.snapshot() plus Uebernahmestand und Kontomaske der letzten Anzeige.
    Ein Uebernahme-Code entsteht am Gateway nicht und steht nie in diesem Auszug."""
    data = geraet.snapshot()
    data.pop("geraet", None)  # die Geraete-ID gehoert nur in die Antwort auf `diagnostics`, nie auf die lokale Seite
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


def _client_ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Die Adresse des Clients (ohne Zonenkennung, IPv4-mapped als IPv4), None bei unlesbarer Eingabe."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def im_hotspot_netz(address: str) -> bool:
    """Kommt der Client aus dem eigenen WLAN (Hotspot) des Geraets? Nur dort ist die WLAN-Wahl erreichbar: im Hausnetz
    bliebe das Passwort des Hauses auf dem Weg ueber dessen Netz."""
    ip = _client_ip(address)
    return ip is not None and ip in HOTSPOT_NETZ


def im_hotspot_dhcp_bereich(address: str) -> bool:
    """Liegt der Client im Bereich, den der Hotspot per DHCP vergibt (nicht die Adresse des Geraets, nicht ausserhalb)?"""
    ip = _client_ip(address)
    return isinstance(ip, ipaddress.IPv4Address) and int(HOTSPOT_DHCP_VON) <= int(ip) <= int(HOTSPOT_DHCP_BIS)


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
    hersteller = ""
    if isinstance(data.get("anmelde_url"), str) and data["anmelde_url"]:
        hersteller = (f"<h2>{html.escape(t['abschnitt.anmelden'])}</h2><p>{html.escape(t['text.anmelden'])}</p>"
                      f'<p><a href="{html.escape(data["anmelde_url"])}" rel="noreferrer noopener">'
                      f"{html.escape(t['link.anmelden'])}</a></p>"
                      f'<div role="img" aria-label="{html.escape(t["alt.anmelden_qr"])}">'
                      f"{_qr_svg(data['anmelde_url'])}</div>")
    wlan = f'<p><a href="/wlan">{html.escape(t["wlan.link"])}</a></p>' if data.get("wlan_link") else ""
    if wlan and isinstance(data.get("wlan_verbindungsfehler"), str):
        fehler_texte = lokale_texte.gruppe(sprache, "wlan.verbindungsfehler")
        grund = fehler_texte.get(data["wlan_verbindungsfehler"], fehler_texte["unbekannt"])
        wlan = f"<p>{html.escape(t['wlan.label.letzter_versuch'])}: {html.escape(grund)}</p>{wlan}"
    titel = html.escape(t["titel"])
    return (
        f'<!doctype html><html lang="{sprache}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}"><title>{titel}</title>'
        "<style>body{font-family:sans-serif;margin:16px;max-width:640px}th{text-align:left;padding-right:12px}</style>"
        f"</head><body><h1>{titel}</h1><table>{rows}</table>{ablehnung}{hinweise}{meldungen}{hersteller}{wlan}"
        "</body></html>"
    )


def _ssid_anzeigbar(ssid: object) -> bool:
    """Eine SSID aus dem Scan, die die Seite zeigt: 1 bis 32 Byte UTF-8 (alles andere ist kein gueltiges Netz)."""
    if not isinstance(ssid, str) or not ssid:
        return False
    try:
        return len(ssid.encode("utf-8")) <= SSID_MAX_BYTES
    except UnicodeEncodeError:
        return False


def _wlan_kopf(sprache: str, titel: str) -> str:
    return (f'<!doctype html><html lang="{sprache}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{titel}</title>'
            "<style>body{font-family:sans-serif;margin:16px;max-width:640px}th{text-align:left;padding-right:12px}"
            "</style></head>")


def render_wlan(ergebnis: Ergebnis, csrf: str, sprache: str = lokale_texte.STANDARD, abweisung: str | None = None) -> str:
    """Die WLAN-Wahl: Netze aus dem Scan (als Vorschlagsliste, der Netzname bleibt frei tippbar), Passwortfeld (nie
    vorbelegt), Funkzustand und Meldung ganz oben: der Grund des Hosts (`ergebnis` nicht ok) oder der Grund einer
    Abweisung (`abweisung`: sitzung, herkunft oder formular, hat Vorrang); ohne Selbstaktualisierung, sonst ginge die
    Eingabe verloren. Eingaben des Besuchers stehen nie darin."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    zustand = ergebnis.zustand
    fehler = ""
    if abweisung is not None:
        fehler = f'<p role="alert"><strong>{html.escape(t[f"wlan.abweisung.{abweisung}"])}</strong></p>'
    elif not ergebnis.ok:
        grund = ergebnis.grund if ergebnis.grund in lokale_texte.gruppe(sprache, "wlan.grund") else "unbekannt"
        fehler = f'<p role="alert"><strong>{html.escape(t[f"wlan.grund.{grund}"])}</strong></p>'
    funk_texte = lokale_texte.gruppe(sprache, "wlan.funk")
    funk = funk_texte.get(zustand.funk or "", funk_texte["unbekannt"])
    zeilen = _row(t["wlan.label.funk"], funk, t)
    if zustand.verbindungsfehler is not None:
        fehler_texte = lokale_texte.gruppe(sprache, "wlan.verbindungsfehler")
        zeilen += _row(t["wlan.label.verbindungsfehler"],
                       fehler_texte.get(zustand.verbindungsfehler, fehler_texte["unbekannt"]), t)
    optionen = "".join(f'<option value="{html.escape(ssid, quote=True)}">' for ssid in zustand.netze
                       if _ssid_anzeigbar(ssid))
    titel = html.escape(t["wlan.titel"])
    return (
        f"{_wlan_kopf(sprache, titel)}<body><h1>{titel}</h1>{fehler}<table>{zeilen}</table>"
        f"<p>{html.escape(t['wlan.hinweis'])}</p>"
        f"<p>{html.escape(t['wlan.http_hinweis'])}</p>"
        f'<form method="post" action="/wlan" autocomplete="off">{_csrf_feld(csrf)}'
        f'<p><label>{html.escape(t["wlan.label.ssid"])} <input type="text" name="ssid" list="netze" required '
        'maxlength="32" autocapitalize="none" spellcheck="false"></label>'
        f'<datalist id="netze">{optionen}</datalist></p>'
        f'<p><label>{html.escape(t["wlan.label.passwort"])} <input type="password" name="passwort" required '
        'maxlength="64" autocomplete="off"></label></p>'
        f'<p><button type="submit">{html.escape(t["wlan.knopf"])}</button></p></form>'
        f'<p>{html.escape(t["wlan.loeschen.hinweis"])}</p>'
        f'<form method="post" action="/wlan/loeschen">{_csrf_feld(csrf)}'
        f'<p><button type="submit">{html.escape(t["wlan.loeschen.knopf"])}</button></p></form>'
        f'<p><a href="/">{html.escape(t["wlan.zurueck"])}</a></p></body></html>'
    )


def render_wlan_loeschen_frage(csrf: str, sprache: str = lokale_texte.STANDARD) -> str:
    """Die Rueckfrage vor dem Loeschen des gespeicherten WLANs: Folge, Bestaetigen (mit `bestaetigt=ja`) und Abbrechen
    (zurueck zur WLAN-Seite)."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    titel = html.escape(t["wlan.titel"])
    return (
        f"{_wlan_kopf(sprache, titel)}<body><h1>{titel}</h1><p>{html.escape(t['wlan.loeschen.frage'])}</p>"
        f'<form method="post" action="/wlan/loeschen">{_csrf_feld(csrf)}'
        '<input type="hidden" name="bestaetigt" value="ja">'
        f'<p><button type="submit">{html.escape(t["wlan.loeschen.bestaetigen"])}</button></p></form>'
        f'<p><a href="/wlan">{html.escape(t["wlan.loeschen.abbrechen"])}</a></p></body></html>'
    )


def render_wlan_loeschen_ergebnis(sprache: str = lokale_texte.STANDARD) -> str:
    """Die Antwort auf ein ausgefuehrtes Loeschen: das gespeicherte WLAN ist weg, der Hotspot schliesst wie sonst spaetestens 30 Minuten nach dem Start, die Regelung
    laeuft weiter; ein neues WLAN laesst sich jetzt wieder waehlen."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    titel = html.escape(t["wlan.titel"])
    return (
        f"{_wlan_kopf(sprache, titel)}<body><h1>{titel}</h1><p>{html.escape(t['wlan.loeschen.ergebnis'])}</p>"
        f"<p>{html.escape(t['wlan.loeschen.regelung'])}</p>"
        f'<p><a href="/wlan">{html.escape(t["wlan.loeschen.neu"])}</a></p></body></html>'
    )


def render_wlan_ergebnis(sprache: str = lokale_texte.STANDARD) -> str:
    """Die Antwort auf eine angenommene WLAN-Wahl: was jetzt folgt (der Hotspot schliesst, das Geraet verbindet sich, das
    Handy kehrt in sein Netz zurueck) und was bei Misserfolg geschieht (der Hotspot oeffnet nach etwa
    VERBINDUNG_MAX_S Sekunden wieder und die WLAN-Seite nennt den Grund). Weder Passwort noch Netzname kommen darin vor."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    titel = html.escape(t["wlan.titel"])
    rueckfall = t["wlan.ergebnis.rueckfall"].replace("{sekunden}", str(VERBINDUNG_MAX_S))
    inhalt = (f"<p>{html.escape(t['wlan.ergebnis.ok'])}</p><p>{html.escape(t['wlan.ergebnis.hotspot'])}</p>"
              f"<p>{html.escape(rueckfall)}</p>")
    return f"{_wlan_kopf(sprache, titel)}<body><h1>{titel}</h1>{inhalt}</body></html>"


def render_wlan_abweisung(abweisung: str, sprache: str = lokale_texte.STANDARD) -> str:
    """Die Abweisung einer WLAN-Eingabe ohne Formular (es gibt kein gueltiges Token): die Meldung und der Link zum
    Neuladen der WLAN-Seite."""
    sprache = sprache if sprache in lokale_texte.SPRACHEN else lokale_texte.STANDARD
    t = lokale_texte.alle(sprache)
    titel = html.escape(t["wlan.titel"])
    return (f'{_wlan_kopf(sprache, titel)}<body><h1>{titel}</h1>'
            f'<p role="alert"><strong>{html.escape(t[f"wlan.abweisung.{abweisung}"])}</strong></p>'
            f'<p><a href="/wlan">{html.escape(t["wlan.neu_laden"])}</a></p></body></html>')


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


class WlanAnschluss(Protocol):
    """Was die Geraeteseite vom WLAN-Client (`wlan_uebergabe.WlanUebergabe`) braucht."""

    def scan(self) -> Ergebnis: ...
    def zustand(self) -> Ergebnis: ...
    def speichern(self, ssid: str, passwort: str) -> Ergebnis: ...
    def verbinden(self) -> Ergebnis: ...
    def loeschen(self, absender: str) -> Ergebnis: ...


def start_server(
    port: int, snapshot_fn: Callable[[], dict], hostnames: Iterable[str] = (),
    *, nur_health: bool = False, zugang: Zugang | None = None, anmeldung: Callable[[], str | None] | None = None,
    wlan: WlanAnschluss | None = None, jetzt: Callable[[], float] = time.monotonic,
) -> ThreadingHTTPServer:
    """`nur_health`: der Gesundheitsserver fuer Compose-Healthcheck und Updater antwortet nur auf /healthz (kein HTML,
    kein Uebernahme-Code, keine Sitzung). Er hat eigene Plaetze und Fristen; die Compose-Datei veroeffentlicht ihn nur
    auf dem Loopback des Hosts: die Plaetze der Diagnoseseite zu fuellen nimmt ihm keine (S-10). Ob ein Gast im selben
    Netz ihn mit Docker vor Version 28 ueber direktes Routing trotzdem erreicht, ist offen (gateway-host.md, Bekannte
    Grenzen).
    Die Seite (ohne `nur_health`) verlangt `zugang`: ohne ihn gaebe es keine Anmeldung, und der Server wuerde nicht
    gestartet (nie offen). `anmeldung` liefert die Adresse einer offenen Anmeldung beim Hersteller oder None; sie kommt
    nur in die Antwort der Seite hinter der Sitzung. `wlan` bedient die WLAN-Wahl (`/wlan`, nur
    fuer Clients im Hotspot-Netz); ohne ihn gibt es weder Seite noch Link. `jetzt` ist die Uhr der Journal-Drossel
    (Captive-Umleitungen, abgewiesene WLAN-Eingaben; monotonic, im Test gefaelscht)."""
    if zugang is None and not nur_health:
        raise ValueError("Die Diagnoseseite braucht einen Zugang (Anmeldung)")
    allowed = frozenset(hostnames)
    frist = VERBINDUNG_FRIST_SECONDS
    arbeit_frist = WLAN_ARBEIT_FRIST_SECONDS
    wlan_sperre = threading.Lock()  # ein Kandidat je Zeit: speichern und verbinden zweier Anfragen mischen sich nicht
    scan_sperre = threading.Lock()  # ein Scan zugleich; wer wartet, bekommt danach dessen Ergebnis
    scan_stand: list = [None, None]  # [Zeitpunkt, Ergebnis] des letzten Scans (nur die Seitenaufrufe lesen ihn)

    def scan_holen() -> Ergebnis:
        """Das Ergebnis des Scans fuer einen Seitenaufruf: der Zwischenspeicher, solange er hoechstens
        `SCAN_CACHE_SEKUNDEN` alt ist, sonst ein neuer Scan am Host. Nur `GET /wlan` ruft das; das Absenden fragt den Host
        immer selbst."""
        assert wlan is not None
        with scan_sperre:
            if scan_stand[0] is not None and jetzt() - scan_stand[0] < SCAN_CACHE_SEKUNDEN:
                return scan_stand[1]
            ergebnis = wlan.scan()
            scan_stand[0], scan_stand[1] = jetzt(), ergebnis
            return ergebnis

    def scan_verwerfen() -> None:
        """Nach einem Verbindungsversuch ist die Netzliste veraltet."""
        with scan_sperre:
            scan_stand[0] = scan_stand[1] = None

    zaehler_sperre = threading.Lock()
    zaehler: dict[str, list] = {}  # je Schluessel: [Zahl seit der letzten Journalzeile, Zeitpunkt dieser Zeile]

    def gedrosselt_zaehlen(schluessel: str) -> int | None:
        """Zaehlt ein Ereignis; liefert die Zahl seit der letzten Journalzeile, wenn der Schluessel jetzt eine Zeile
        bekommt (die erste sofort, danach hoechstens eine je `UMLEITUNG_LOG_SEKUNDEN`), sonst None. Der Schluessel ist
        ein fester Text, nie ein Wert aus einer Anfrage."""
        with zaehler_sperre:
            eintrag = zaehler.setdefault(schluessel, [0, None])
            eintrag[0] += 1
            jetzt_ = jetzt()
            if eintrag[1] is None or jetzt_ - eintrag[1] >= UMLEITUNG_LOG_SEKUNDEN:
                anzahl = eintrag[0]
                eintrag[0], eintrag[1] = 0, jetzt_
                return anzahl
            return None

    def umleitung_zaehlen() -> None:
        """Zaehlt eine Captive-Umleitung; hoechstens eine Journalzeile je Minute mit der Zahl seit der letzten Zeile (nie
        Adresse, Host-Header oder Pfad): so zeigt das Journal eine Schleife, ohne dass jede Abfrage eine Zeile kostet."""
        anzahl = gedrosselt_zaehlen("umleitung")
        if anzahl is not None:
            logger.info("Hotspot: %d Erkennungsabfragen umgeleitet", anzahl)

    def abweisung_zaehlen(grund: str) -> None:
        """Wie `umleitung_zaehlen` fuer abgewiesene WLAN-Eingaben, je Grund (feste Schluessel der Abweisungen): im
        Journal nur Grund und Zahl."""
        anzahl = gedrosselt_zaehlen("abweisung:" + grund)
        if anzahl is not None:
            logger.warning("Geraeteseite: WLAN-Eingabe abgewiesen (%s, %dx)", grund, anzahl)

    class Handler(BaseHTTPRequestHandler):
        timeout = frist  # je Leseoperation; die Uhr in setup/finish begrenzt die ganze Verbindung
        server_version = ""  # kein Server-Banner (S-13)
        sys_version = ""
        _hotspot_frei: bool | None = None
        _host_ergebnis: tuple[Ergebnis | None] | None = None  # Zustand des Hosts, einmal je Anfrage geholt
        _neue_sitzung: tuple[str, Sitzungen] | None = None

        def setup(self):
            super().setup()
            self.rfile = _BegrenzterLeser(self.rfile, ANFRAGE_MAX_BYTES)  # pyright: ignore[reportAttributeAccessIssue]
            self._uhr = threading.Timer(frist, self._abbrechen)
            self._uhr.daemon = True
            self._uhr.start()

        def finish(self):
            self._uhr.cancel()
            super().finish()

        def _arbeitsfrist(self) -> None:
            """Ersetzt die Verbindungsuhr durch die Arbeitsfrist der WLAN-Wege. Nur aufrufen, wenn die Anfrage vollstaendig
            gelesen und Sitzung, Hotspot-Netz (und beim POST Token und Origin) geprueft sind: dann haengt die Dauer nur noch
            am Host (Scan bis 20 s), nicht mehr am Client. Vor dem Lesen bleibt die kurze Frist gegen tropfende Clients."""
            self._uhr.cancel()
            self._uhr = threading.Timer(arbeit_frist, self._abbrechen)
            self._uhr.daemon = True
            self._uhr.start()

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
            if self._neue_sitzung is not None:
                self.send_header("Set-Cookie", f"{SITZUNG_COOKIE}={self._neue_sitzung[0]}; {SITZUNG_ATTRIBUTE}")
            self.end_headers()
            self.wfile.write(raw)

        def _seite(self, code: int, text: str, extra: tuple[tuple[str, str], ...] = ()) -> None:
            self._answer(code, text.encode(), "text/html; charset=utf-8", extra)

        def _namen(self) -> frozenset[str]:
            """Erlaubte Host-Namen: SHG_DIAG_HOSTNAMES und der Hostname aus werk.json."""
            if zugang is not None and (werk := zugang.werk()) is not None:
                return allowed | {werk["hostname"]}
            return allowed

        def _fremder_ursprung(self, seite_laden: bool = False) -> bool:
            """Loest eine fremde Webseite im Browser eines Bewohners diese Anfrage aus? Dann wuerde sie die globale Sperre
            der Anmeldung herbeifuehren (Aussperren des Kunden). Sec-Fetch-Site cross-site/same-site, ein Origin `null`,
            ein Origin mit Host ausserhalb der erlaubten Namen (wie der Host-Header) oder mit einem anderen Host als der
            Host-Header der Anfrage zaehlt dazu (ein IP-Literal einer fremden Seite besteht die Namensliste, aber nicht
            den Vergleich); ohne Origin (curl, aeltere Clients) bleibt der POST erlaubt.
            `seite_laden` (nur das Laden einer Seite per GET im offenen Hotspot): das Captive-Fenster von Android und iOS
            ruft die Seite aus der Umleitung als fremde Seite ab (`cross-site`); das gilt dann nicht als fremd, solange
            es eine Navigation ist (`Sec-Fetch-Mode` fehlt oder `navigate`) und ein Dokument (`Sec-Fetch-Dest` fehlt oder
            `document`, kein Rahmen einer fremden Seite), nicht ein Abruf aus einer Seite heraus. Der
            Origin-Vergleich bleibt, und jedes Absenden ruft das ohne `seite_laden` auf."""
            if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() in CROSS_SITE:
                modus = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
                ziel = (self.headers.get("Sec-Fetch-Dest") or "").strip().lower()
                if not (seite_laden and modus in ("", "navigate") and ziel in ("", "document")):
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
                if self.command == "GET" and not nur_health and im_hotspot_netz(self.client_address[0]):
                    # Captive Portal: ein Handy im Hotspot fragt nach einem fremden Namen, den der Hotspot-DNS auf das
                    # Geraet leitet. Nur diese Umleitung, nie Inhalt und nie eine andere Methode; fuer alles, was Inhalt
                    # liefert, bleibt der Host-Header streng (Schutz gegen DNS-Rebinding).
                    umleitung_zaehlen()
                    self._answer(302, extra=(("Location", UMLEITUNG),))
                else:
                    self._answer(403)
                return False
            return True

        def handle_one_request(self):
            self._hotspot_frei = None  # die Antwort des Hosts gilt fuer eine Anfrage, nie fuer die naechste derselben Verbindung
            self._host_ergebnis = None
            self._neue_sitzung = None  # ebenso die Sitzung, die eine Anfrage selbst angelegt hat
            super().handle_one_request()

        def _hotspot_ohne_passwort(self) -> bool:
            """Ist diese Anfrage aus dem offenen Hotspot, in dem der Beitritt das Passwort vom Etikett schon verlangt hat?
            Nur wenn der Client im DHCP-Bereich des Hotspots liegt (zuerst geprueft: ein LAN-Client loest keinen Aufruf
            an den Host aus) und der Host bei dieser Anfrage den Hotspot-Funk meldet und den Hotspot als wirklich offen
            bestaetigt (`hotspot_aktiv`: das Soll allein genuegt nicht, denn ohne offenen Hotspot samt Absender-Sperre
            koennte ein Client im Hausnetz die Adresse faelschen); sonst (Host nicht erreichbar, nicht ok, anderer Funk,
            Ist falsch oder fehlend, Ausnahme) braucht es das Passwort. Je Anfrage einmal gefragt."""
            if self._hotspot_frei is None:
                self._hotspot_frei = False
                if zugang is not None and wlan is not None and not nur_health \
                        and im_hotspot_dhcp_bereich(self.client_address[0]):
                    ergebnis = self._host_zustand()
                    self._hotspot_frei = (ergebnis is not None and ergebnis.ok and ergebnis.zustand.funk == "hotspot"
                                          and ergebnis.zustand.hotspot_aktiv)
            return self._hotspot_frei

        def _host_zustand(self) -> Ergebnis | None:
            """Der Zustand des Hosts, je Anfrage einmal gefragt; `None`, wenn der Host nicht antwortet (er darf keine Seite
            verhindern)."""
            if self._host_ergebnis is None:
                try:
                    ergebnis = wlan.zustand() if wlan is not None else None
                except Exception:
                    logger.warning("Funk des Hosts nicht lesbar")
                    ergebnis = None
                self._host_ergebnis = (ergebnis,)
            return self._host_ergebnis[0]

        def _wlan_verbindungsfehler(self) -> str | None:
            """Der Grund des letzten gescheiterten Versuchs fuer die Uebersicht (`None` ohne Grund oder ohne Antwort)."""
            ergebnis = self._host_zustand()
            return ergebnis.zustand.verbindungsfehler if ergebnis is not None and ergebnis.ok else None

        def _adresse(self) -> str:
            """Die Adresse des Clients in der Form, an die eine Hotspot-Sitzung gebunden wird."""
            ip = _client_ip(self.client_address[0])
            return str(ip) if ip is not None else self.client_address[0]

        def _sitzung_treffer(self) -> tuple[str, Sitzungen] | None:
            """Token und Topf der gueltigen Sitzung aus dem Cookie, sonst None: eine Passwort-Sitzung (jede Adresse) oder
            eine Hotspot-Sitzung dieser Adresse, solange `_hotspot_ohne_passwort` jetzt gilt. Die Sitzung, die diese
            Anfrage selbst angelegt hat (`_neue_sitzung`), gilt fuer diese Anfrage; ihr Cookie traegt die Antwort."""
            if zugang is None:
                return None
            if self._neue_sitzung is not None:
                return self._neue_sitzung
            for kopf in self.headers.get_all("Cookie", []):
                for teil in kopf.split(";"):
                    name, _, wert = teil.strip().partition("=")
                    if name != SITZUNG_COOKIE:
                        continue
                    if zugang.sitzungen.gueltig(wert):
                        return wert, zugang.sitzungen
                    if zugang.hotspot_sitzungen.gueltig(wert, self._adresse()) and self._hotspot_ohne_passwort():
                        return wert, zugang.hotspot_sitzungen
            return None

        def _sitzung(self) -> str | None:
            """Das Token der gueltigen Sitzung aus dem Cookie, sonst None."""
            treffer = self._sitzung_treffer()
            return treffer[0] if treffer is not None else None

        def _csrf(self) -> str | None:
            """Das CSRF-Token der gueltigen Sitzung dieser Anfrage."""
            treffer = self._sitzung_treffer()
            return treffer[1].csrf(treffer[0], self._adresse()) if treffer is not None else None

        def _angemeldet(self) -> bool:
            return zugang is None or self._sitzung() is not None  # ohne Zugang: Gesundheitsserver, nur Loopback des Hosts

        def _sitzung_ausgeben(self, sitzungen: Sitzungen, ziel: str, adresse: str | None = None) -> None:
            """Neue Sitzung im Topf `sitzungen`: 303 auf `ziel` mit dem Sitzungs-Cookie (die Passwort-Anmeldung; die
            Hotspot-Sitzung kommt mit der Seite selbst, nie auf diesem Weg)."""
            token = sitzungen.neu(adresse)
            self._answer(303, extra=(("Location", ziel), ("Set-Cookie", f"{SITZUNG_COOKIE}={token}; {SITZUNG_ATTRIBUTE}")))

        def _hotspot_beitritt(self, seite_laden: bool = False) -> bool:
            """Darf diese Anfrage ohne Sitzung im offenen Hotspot eine bekommen (Zugang, kein Gesundheitsserver, kein
            fremder Ursprung, `_hotspot_ohne_passwort`)? Gefragt bei GET auf Seiten (`seite_laden`: mit der Ausnahme fuer
            das Captive-Fenster, s. `_fremder_ursprung`) und bei der Antwort auf eine abgewiesene WLAN-Eingabe
            (`_wlan_abweisen`), damit deren Formular ein gueltiges Token traegt."""
            return (zugang is not None and not nur_health and self._sitzung() is None
                    and not self._fremder_ursprung(seite_laden) and self._hotspot_ohne_passwort())

        def do_GET(self):
            if not self._zugelassen():
                return
            if self.path in ("/", "/wlan") and self._hotspot_beitritt(seite_laden=True):
                # Die Sitzung kommt mit der Antwort, nie per Umleitung auf sich selbst: eine cross-site Kette (Captive-
                # Umleitung) schickt SameSite=Strict nicht, eine Selbstumleitung liefe im Kreis.
                assert zugang is not None
                self._neue_sitzung = (zugang.hotspot_sitzungen.neu(self._adresse()), zugang.hotspot_sitzungen)
            elif self.path == "/anmelden" and self._hotspot_beitritt():
                self._answer(303, extra=(("Location", "/"),))  # die Sitzung entsteht erst auf der Startseite
                return
            if self.path == "/anmelden" and not nur_health:
                self._seite(200, render_anmeldung(None, self._sprache()))
                return
            if self.path == "/wlan" and not nur_health and zugang is not None:
                if not self._angemeldet():
                    self._answer(303, extra=(("Location", "/anmelden"),))
                elif not self._wlan_erreichbar():
                    self._answer(404)
                else:
                    self._wlan_seite()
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
            wlan_link = self._wlan_erreichbar()
            data = {**data, "seriennummer": werk["seriennummer"] if werk is not None else None,
                    "anmelde_url": self._anmelde_url(), "wlan_link": wlan_link,
                    "wlan_verbindungsfehler": self._wlan_verbindungsfehler() if wlan_link else None}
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
            treffer = self._sitzung_treffer()
            if treffer is None:
                if self.path in ("/wlan", "/wlan/loeschen") and self._wlan_erreichbar():
                    self._wlan_abweisen(401, "sitzung")
                else:
                    self._answer(401)
            elif self.path == "/wlan" and self._wlan_erreichbar():
                self._wlan_wahl(treffer)
            elif self.path == "/wlan/loeschen" and self._wlan_erreichbar():
                self._wlan_loeschen(treffer)
            elif self.path == "/":
                self.send_error(501)
            else:
                self.close_connection = True  # ein ungelesener Koerper darf nicht als naechste Anfrage gelten
                self._answer(404)

        def _abgewiesen(self, code: int, grund: str, als_seite: bool) -> None:
            """Die Abweisung einer Eingabe: bei `als_seite` (die WLAN-Wahl) die Formularseite mit dem Grund, sonst nur der
            Statuscode ohne Einzelheiten."""
            if als_seite:
                self._wlan_abweisen(code, grund)
            else:
                self._answer(code)

        def _formular(self, max_felder: int, max_bytes: int = ANMELDUNG_MAX_BYTES,
                      als_seite: bool = False) -> dict[str, list[str]] | None:
            """Der Koerper eines Formulars (`application/x-www-form-urlencoded`, hoechstens `max_bytes`): Typ und Laenge
            werden vor dem Lesen geprueft. Ist er unbrauchbar, ist die Antwort schon gesendet und das Ergebnis None."""
            self.close_connection = True  # ein ungelesener Koerper darf nicht als naechste Anfrage gelten
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != FORMULAR_TYP:
                self._abgewiesen(415, "formular", als_seite)
                return None
            laenge = self.headers.get("Content-Length", "")
            if self.headers.get("Transfer-Encoding") is not None or not (laenge.isascii() and laenge.isdigit()):
                self._abgewiesen(411, "formular", als_seite)
                return None
            if len(laenge) > LAENGE_STELLEN_MAX or int(laenge) > max_bytes:  # erst die Stellen, dann int()
                self._abgewiesen(413, "formular", als_seite)
                return None
            try:
                return urllib.parse.parse_qs(self.rfile.read(int(laenge)).decode(), keep_blank_values=True,
                                             strict_parsing=True, max_num_fields=max_felder, errors="strict")
            except ValueError:
                self._abgewiesen(400, "formular", als_seite)
                return None

        def _geschuetzt(self, treffer: tuple[str, Sitzungen], max_felder: int, max_bytes: int = ANMELDUNG_MAX_BYTES,
                        als_seite: bool = False) -> dict[str, list[str]] | None:
            """Der Koerper eines Formulars hinter der Anmeldung (Sitzung schon geprueft): Origin ist Pflicht (genau einer,
            kein fremder Ursprung), dann der Koerper, dann das CSRF-Token der Sitzung (genau ein Feld `csrf`). Bei jedem
            Verstoss ist die Antwort schon gesendet und das Ergebnis None: ohne Einzelheiten, bei `als_seite` (die
            WLAN-Wahl) als Formularseite mit dem Grund."""
            self.close_connection = True
            if len(self.headers.get_all("Origin", [])) != 1 or self._fremder_ursprung():
                self._abgewiesen(403, "herkunft", als_seite)
                return None
            felder = self._formular(max_felder, max_bytes, als_seite)
            if felder is None:
                return None
            eingabe = felder.get("csrf", [])
            sitzung, sitzungen = treffer
            if len(eingabe) != 1 or not sitzungen.csrf_gueltig(sitzung, eingabe[0], self._adresse()):
                self._abgewiesen(403, "herkunft", als_seite)
                return None
            return felder

        def _wlan_erreichbar(self) -> bool:
            """Gibt es die WLAN-Wahl fuer diesen Client? Nur mit Anschluss und nur aus dem Hotspot-Netz des Geraets."""
            return wlan is not None and not nur_health and im_hotspot_netz(self.client_address[0])

        def _wlan_seite(self) -> None:
            """GET /wlan (Sitzung schon geprueft): Netze und Zustand vom Host; ohne Selbstaktualisierung."""
            if wlan is None:
                self._answer(404)
                return
            self._arbeitsfrist()
            self._seite(200, render_wlan(scan_holen(), self._csrf() or "", self._sprache()))

        def _wlan_wahl(self, treffer: tuple[str, Sitzungen]) -> None:
            """POST /wlan (Sitzung und Hotspot-Netz schon geprueft): Netz und Passwort an den Host, bei Annahme der
            Verbindungsversuch. Das Passwort geht nur dorthin, nie in Antwort oder Log."""
            felder = self._geschuetzt(treffer, max_felder=3, max_bytes=WLAN_MAX_BYTES, als_seite=True)
            if felder is None or wlan is None:
                return
            ssid, passwort = felder.get("ssid", []), felder.get("passwort", [])
            if len(ssid) != 1 or len(passwort) != 1:
                self._wlan_abweisen(400, "formular")
                return
            self._arbeitsfrist()
            with wlan_sperre:
                ergebnis = wlan.speichern(ssid[0], passwort[0])
                if ergebnis.ok:
                    ergebnis = wlan.verbinden()
            scan_verwerfen()
            if ergebnis.ok:
                self._seite(200, render_wlan_ergebnis(self._sprache()))
            else:  # der Host lehnt ab: das Formular mit dem Grund oben, frisch, mit dem Token der Sitzung
                self._seite(200, render_wlan(ergebnis, self._csrf() or "", self._sprache()))

        def _wlan_loeschen(self, treffer: tuple[str, Sitzungen]) -> None:
            """POST /wlan/loeschen (Sitzung und Hotspot-Netz schon geprueft): das gespeicherte WLAN loeschen. Nur aus dem
            offenen Hotspot (Client im DHCP-Bereich, Host bestaetigt den offenen Hotspot); ohne `bestaetigt=ja` nur die
            Rueckfrage, ohne Aufruf des Hosts. Der Host prueft Hotspot und Absender noch einmal selbst."""
            felder = self._geschuetzt(treffer, max_felder=2, als_seite=True)
            if felder is None or wlan is None:
                return
            if not self._hotspot_ohne_passwort():
                self._wlan_abweisen(403, "kein_hotspot")
                return
            if felder.get("bestaetigt", []) != ["ja"]:
                self._seite(200, render_wlan_loeschen_frage(self._csrf() or "", self._sprache()))
                return
            self._arbeitsfrist()
            with wlan_sperre:
                ergebnis = wlan.loeschen(self._adresse())
            scan_verwerfen()
            if ergebnis.ok:
                self._seite(200, render_wlan_loeschen_ergebnis(self._sprache()))
            else:  # der Host lehnt ab: das Formular mit dem Grund oben, frisch, mit dem Token der Sitzung
                self._seite(200, render_wlan(ergebnis, self._csrf() or "", self._sprache()))

        def _wlan_abweisen(self, code: int, grund: str) -> None:
            """Eine abgewiesene WLAN-Eingabe (nur fuer Clients im Hotspot-Netz): der Statuscode wie bisher, der Koerper die
            WLAN-Seite mit dem Grund ganz oben (`wlan.abweisung.<grund>`), eine Journalzeile mit dem festen Schluessel, je
            Grund hoechstens eine je Minute (die erste sofort) mit der Zahl der Abweisungen seit der letzten Zeile. Das
            Formular braucht ein gueltiges Token: es gehoert zur Sitzung der Anfrage, oder, wenn der Client jetzt einer
            Hotspot-Sitzung beitreten darf, zu einer neuen, die diese Antwort mitbringt; sonst bleibt nur die Meldung mit
            dem Link zum Neuladen. Die Netzliste kommt aus dem Zustand des Hosts (kein Scan), bei nicht erreichbarem Host
            bleibt sie leer. Eingaben des Besuchers, Adressen und Kopfzeilen kommen weder in die Seite noch ins Journal."""
            self.close_connection = True  # der Koerper ist ungelesen oder nicht mehr gebraucht
            abweisung_zaehlen(grund)
            if zugang is not None and self._hotspot_beitritt():
                self._neue_sitzung = (zugang.hotspot_sitzungen.neu(self._adresse()), zugang.hotspot_sitzungen)
            csrf, sprache = self._csrf(), self._sprache()
            if csrf is None or wlan is None:
                self._seite(code, render_wlan_abweisung(grund, sprache))
                return
            try:
                zustand = wlan.zustand()
                netze = Ergebnis(True, None, zustand.zustand if zustand.ok else LEERER_ZUSTAND)
            except Exception:  # der Host darf die Abweisung nie verhindern
                netze = Ergebnis(True, None, LEERER_ZUSTAND)
            self._seite(code, render_wlan(netze, csrf, sprache, abweisung=grund))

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
                self._sitzung_ausgeben(zugang.sitzungen, "/")
                return
            if ergebnis == "falsch":
                logger.warning("Anmeldung fehlgeschlagen von %s", self.client_address[0])  # nie die Eingabe
            code = {"falsch": 401, "gesperrt": 429, "belegt": 429, "kein_werk": 503}[ergebnis]
            warten = (("Retry-After", str(zugang.pruefstelle.sperre_rest() if ergebnis == "gesperrt" else 1)),)
            self._seite(code, render_anmeldung(ergebnis, self._sprache()), warten if code == 429 else ())

    server = _BegrenzterServer(("0.0.0.0", port), Handler, MAX_VERBINDUNGEN)
    threading.Thread(target=server.serve_forever, name="diagnose", daemon=True).start()
    return server
