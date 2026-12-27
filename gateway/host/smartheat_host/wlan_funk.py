"""WLAN-Einrichtung am Gateway, Schicht Funk-Anbindung: Hotspot (hostapd und dnsmasq als Kindprozesse, Adresse ueber
systemd-networkd) und Heim-WLAN (iwd-Station mit gespeicherter Passphrase). Je Zustand laeuft nur einer von beiden: der
Hotspot oeffnet, indem `iwd` gestoppt und `hostapd`, dann `dnsmasq` gestartet werden, und schliesst umgekehrt; `iwd` startet
erst, wenn beide Prozesse weg sind (kein fremder DHCP/DNS-Server im Heimnetz). Zum Hotspot gehoert die Firewall-Tabelle
`inet smartheat_hotspot`: sie wird vor hostapd geladen und geprueft (sonst oeffnet kein Hotspot) und nach dem Ende beider
Prozesse, vor dem Start von iwd, geloescht; scheitert das Loeschen, ist das Schliessen unvollstaendig.

Alle Prozessaufrufe laufen ueber einen `Laeufer` (Liste als Argumente, nie eine Shell, `stdin` leer); im Test eine
Attrappe. Dateien liegen unter einem Arbeitsordner (`/run/smartheat-wlan-priv`), der networkd-Datei und dem iwd-Ordner.

Das Heim-WLAN-Profil sendet den Hostnamen per DHCP (`SendHostname=true`, iwd tut das sonst nicht), damit die Adresse
vom Geraeteetikett (`http://setwell-p-nnnn/`) am Router bei reinem WLAN aufloest.

Geheimnisse: die Passphrase des Heim-WLANs steht nur im iwd-Profil (0600), der PMK des Hotspots nur in `hostapd.conf`
(0600). Beides erscheint nie in Argumenten, Log oder Ausnahmetexten; Ausnahmen haben feste Texte, das Log nennt weder
SSID noch Passwort.

Ablauf von `verbinden`: gespeicherte Profile in `<iwd>/.sicherung` kopieren (Ordner 0700, dauerhaft, nicht in `/run`),
erst dann die Originale loeschen und den Kandidaten schreiben (mit `AutoConnect=false`, damit iwd nicht von selbst mit dem
ungeprueften Profil verbindet), Hotspot schliessen (falls offen), mit `iwctl` verbinden, auf eine IPv4-Adresse an `wlan0`
warten. Erfolg: Kandidat sofort ohne die Zeile `AutoConnect=false` neu schreiben, dann Ordner weg. Misserfolg: Kandidat
weg, Altprofile zurueck, Ordner weg; das Ergebnis liefert `ergebnis_abholen` (`wlan.VERSUCH_*`) fuer die Zeitsteuerung. Der Ordner
`.sicherung` heisst: ein Versuch laeuft oder wurde unterbrochen (Stromausfall); `profile_zurueckspielen` stellt dann beim
Start den Altstand her."""
import contextlib
import ipaddress
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from smartheat_core import dateien

from smartheat_host import diag, wlan
from smartheat_host.wlan_uebergabe import passwort_pruefen, ssid_pruefen

log = logging.getLogger(__name__)
_AUTORISIERT = re.compile(r"[ \t]*authorized:[ \t]*yes[ \t]*")  # Zeile im Station-Block von `iw station dump`

ARBEITSORDNER = "/run/smartheat-wlan-priv"  # nicht in den Container eingehaengt (dort liegt nur der Uebergabe-Socket)
NETWORKD_DATEI = "/run/systemd/network/60-smartheat-hotspot.network"
# Merker im Arbeitsordner: networkd kennt die Hotspot-Konfiguration noch und muss neu laden. Er steht vor der networkd-Datei
# und faellt erst nach gelungenem `networkctl reload`; er ueberlebt den Dienst (Laufzeitordner bleibt) und verfaellt mit dem
# Neustart des Geraets zusammen mit dem Zustand von networkd.
NETWORKD_MERKER = "networkd-neu-laden-offen"
IWD_ORDNER = "/var/lib/iwd"
SCHNITTSTELLE = "wlan0"
NFT_HOTSPOT_DATEI = "/etc/smartheat/nftables-hotspot.conf"  # legt install.sh ab; die Haupttabelle laedt sie nicht
NFT_HOTSPOT_TABELLE = ["inet", "smartheat_hotspot"]
NFT_FEHLT = "No such file or directory"  # Antwort von `nft delete table` auf eine nicht vorhandene Tabelle (LC_ALL=C)
HOSTAPD_BEREIT = "AP-ENABLED"
DNSMASQ_BEREIT = "started,"  # "dnsmasq: started, version ..." (LC_ALL=C)

BEFEHL_FRIST_S = 20.0
STATION_ABFRAGE_FRIST_S = 3.0  # iw station dump im 2-s-Takt des Hotspot-Fensters: haengt iw, blockiert es sonst den Dienst
HOSTAPD_FRIST_S = 15.0  # bis hostapd "AP-ENABLED" meldet
HOTSPOT_ADRESSE_FRIST_S = 10.0  # nach AP-ENABLED, bis networkd die Hotspot-Adresse an wlan0 gesetzt hat
BEENDEN_FRIST_S = 5.0  # terminate -> kill
IWD_BEREIT_FRIST_S = 10.0  # nach dem Start von iwd bis die Station antwortet
NETZ_SUCHE_FRIST_S = 15.0  # danach, bis das gewaehlte Netz im Scan steht
VERBINDEN_FRIST_S = 30.0  # iwctl connect
CONNECT_VERSUCHE = 2  # `connect` bei "busy" einmal wiederholen
CONNECT_BUSY_WARTEN_S = 2.0  # Wartezeit vor der Wiederholung
ADRESSE_FRIST_S = 20.0  # Verbindung steht bis IPv4 an wlan0
SCAN_WARTEN_S = 3.0  # nach dem Scan-Auftrag, bis iwd Ergebnisse hat
HOSTAPD_SSID_MAX = 32
PMK_HEX = 64
SICHERUNG = ".sicherung"  # Ordner im iwd-Ordner; iwd laedt nur Profile direkt im Ordner, nie diesen
SICHERUNG_BAU = ".sicherung.neu"  # waehrend des Kopierens; erst der fertige Ordner heisst SICHERUNG
PROFIL_ENDUNGEN = (".psk", ".open", ".8021x")

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_NETZZEILE = re.compile(r"^\s*(?:>\s+)?(.+?)\s{2,}(?:open|psk|8021x|wep)\s+\S+\s*$")
_IW_SSID = re.compile(r"^\s*SSID:\s?(.*)$")
_IW_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})|(.)", re.DOTALL)
_HEX = frozenset("0123456789abcdefABCDEF")
_AUTOCONNECT_AUS = re.compile(r"^\s*AutoConnect\s*=\s*false\s*$", re.IGNORECASE)
_IWD_ROH = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_- ")


def _iwd_maskiert(passwort: str) -> str:
    """Passphrase fuer eine iwd-Profildatei (ELL wertet Escapes aus): `\\` wird `\\\\`, fuehrende und nachgestellte
    Leerzeichen werden `\\s` (sonst schneidet der Leser sie ab)."""
    text = passwort.replace("\\", "\\\\")
    vorn = len(text) - len(text.lstrip(" "))
    hinten = 0 if vorn == len(text) else len(text) - len(text.rstrip(" "))
    return "\\s" * vorn + text[vorn:len(text) - hinten] + "\\s" * hinten


def _connect_kategorie(ausgabe: str) -> str:
    """Ordnet die Fehlerantwort von `iwctl connect` einer festen Kategorie zu (nur diese darf ins Log)."""
    text = ausgabe.lower()
    if "not found" in text or "invalid network name" in text:
        return "not_found"
    if "operation failed" in text:
        return "operation_failed"
    if "aborted" in text:
        return "aborted"
    if "busy" in text or "in progress" in text:
        return "busy"
    return "andere"


class Prozess(Protocol):
    """Ein gestarteter Kindprozess (`Kindprozess`; im Test eine Attrappe)."""

    def poll(self) -> int | None: ...
    def zeile(self, frist_s: float) -> str | None:
        """Naechste Ausgabezeile, None nach Ablauf der Frist oder am Ende des Stroms."""
        ...
    def verwerfen(self) -> None:
        """Ab jetzt wird die Ausgabe gelesen und verworfen (der Strom darf nie volllaufen)."""
        ...
    def weiterleiten(self, filter_fn: Callable[[str], str | None]) -> None:
        """Ab jetzt wird die Ausgabe gelesen; was `filter_fn` je Zeile liefert, geht ins Journal, der Rest wird verworfen."""
        ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, frist_s: float) -> None:
        """Wartet auf das Ende; wirft `TimeoutError` nach der Frist."""
        ...


DHCP_EREIGNISSE = ("DHCPDISCOVER", "DHCPOFFER", "DHCPREQUEST", "DHCPACK", "DHCPNAK", "DHCPDECLINE", "DHCPRELEASE", "DHCPINFORM")
_DHCP_ZEILE = re.compile(r"^dnsmasq-dhcp\[\d+\]: (" + "|".join(DHCP_EREIGNISSE) + r")\(")


def dhcp_ereignis(zeile: str) -> str | None:
    """Nur die Ereignisart einer dnsmasq-DHCP-Zeile (`DHCPACK`), sonst None. Adresse, MAC und Name bleiben ausserhalb des
    Ergebnisses; jede andere Zeile (DNS, Namen, Meldungen) wird verworfen."""
    treffer = _DHCP_ZEILE.match(zeile)
    return treffer.group(1) if treffer else None


class Laeufer(Protocol):
    def ausfuehren(self, argv: list[str], frist_s: float) -> tuple[int, str]:
        """Rueckgabecode und Ausgabe (stdout und stderr). `OSError` (auch `TimeoutError`), wenn der Befehl nicht laeuft."""
        ...

    def starten(self, argv: list[str]) -> Prozess: ...


class Kindprozess:
    """`subprocess.Popen` mit einem Leser-Thread, der die Ausgabe zeilenweise bereitstellt."""

    def __init__(self, argv: list[str]):
        self._popen = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       bufsize=0, env={**os.environ, "LC_ALL": "C"})
        self._zeilen: queue.Queue[str | None] = queue.Queue()
        self._verwerfen = threading.Event()
        self._filter: Callable[[str], str | None] | None = None
        threading.Thread(target=self._lesen, daemon=True).start()

    def _lesen(self) -> None:
        assert self._popen.stdout is not None
        with contextlib.suppress(OSError, ValueError):
            for roh in iter(self._popen.stdout.readline, b""):
                zeile = roh.decode("utf-8", "replace").rstrip("\r\n")
                filter_fn = self._filter
                if filter_fn is not None:
                    art = filter_fn(zeile)
                    if art:
                        log.info("Hotspot-DHCP: %s", art)
                elif not self._verwerfen.is_set():
                    self._zeilen.put(zeile)
        self._zeilen.put(None)  # Ende des Stroms

    def poll(self) -> int | None:
        return self._popen.poll()

    def zeile(self, frist_s: float) -> str | None:
        try:
            zeile = self._zeilen.get(timeout=max(frist_s, 0.0))
        except queue.Empty:
            return None
        if zeile is None:
            self._zeilen.put(None)  # das Ende bleibt fuer weitere Aufrufe sichtbar
        return zeile

    def verwerfen(self) -> None:
        self._verwerfen.set()

    def weiterleiten(self, filter_fn: Callable[[str], str | None]) -> None:
        self._filter = filter_fn

    def terminate(self) -> None:
        self._popen.terminate()

    def kill(self) -> None:
        self._popen.kill()

    def wait(self, frist_s: float) -> None:
        try:
            self._popen.wait(timeout=frist_s)
        except subprocess.TimeoutExpired:
            raise TimeoutError("Prozess beendet sich nicht") from None


class SystemLaeufer:
    """Der echte Laeufer: Argumentliste, nie eine Shell, `stdin` leer (iwctl fragt sonst nach der Passphrase)."""

    def ausfuehren(self, argv: list[str], frist_s: float) -> tuple[int, str]:
        try:
            fertig = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=frist_s, check=False, text=True, errors="replace",
                                    env={**os.environ, "LC_ALL": "C"})
        except subprocess.TimeoutExpired:
            raise TimeoutError("Befehl nicht rechtzeitig fertig") from None
        return fertig.returncode, fertig.stdout or ""

    def starten(self, argv: list[str]) -> Prozess:
        return Kindprozess(argv)


def profil_dateiname(ssid: str) -> str:
    """Dateiname des iwd-Profils: die SSID selbst bei Buchstaben, Ziffern, `_`, `-` und Leerzeichen, sonst `=` und die SSID
    in Hex (so findet iwd das Profil wieder); nie ein Pfadbestandteil aus der SSID."""
    if ssid and all(z in _IWD_ROH for z in ssid):
        return f"{ssid}.psk"
    return f"={ssid.encode('utf-8').hex()}.psk"


def _ohne_autoconnect_false(text: str) -> str | None:
    """Das Profil ohne die Zeile `AutoConnect=false` (ein dadurch leerer Abschnitt `[Settings]` entfaellt); None, wenn die
    Zeile fehlt."""
    zeilen = text.splitlines()
    rest = [z for z in zeilen if not _AUTOCONNECT_AUS.match(z)]
    if len(rest) == len(zeilen):
        return None
    neu: list[str] = []
    for i, zeile in enumerate(rest):
        folgt = rest[i + 1].strip() if i + 1 < len(rest) else ""
        if zeile.strip() == "[Settings]" and (not folgt or folgt.startswith("[")):
            continue
        if not zeile.strip() and neu and not neu[-1].strip():
            continue
        neu.append(zeile)
    while neu and not neu[-1].strip():
        neu.pop()
    return "\n".join(neu) + "\n"


def _ssid_ascii(ssid: str) -> bool:
    return 1 <= len(ssid) <= HOSTAPD_SSID_MAX and all(0x20 <= ord(z) <= 0x7E for z in ssid)


def _netzdatei() -> str:
    """Nur die Adresse; DHCP und DNS liefert dnsmasq."""
    return ("[Match]\n"
            f"Name={SCHNITTSTELLE}\n\n"
            "[Network]\n"
            f"Address={wlan.HOTSPOT_ADRESSE}\n")


def _ssids_aus_iw(ausgabe: str) -> list[str]:
    netze: list[str] = []
    for zeile in ausgabe.splitlines():
        treffer = _IW_SSID.match(zeile)
        if treffer is None:
            continue
        roh = bytearray()
        for hexwert, zeichen in _IW_ESCAPE.findall(treffer.group(1)):
            roh += bytes([int(hexwert, 16)]) if hexwert else zeichen.encode("utf-8")
        ssid = roh.decode("utf-8", "replace")
        if ssid and not any(ord(z) < 0x20 for z in ssid) and ssid not in netze:
            netze.append(ssid)
    return netze


def _ssids_aus_iwctl(ausgabe: str) -> list[str]:
    netze: list[str] = []
    for zeile in _ANSI.sub("", ausgabe).splitlines():
        treffer = _NETZZEILE.match(zeile)
        if treffer is not None and treffer.group(1) not in netze:
            netze.append(treffer.group(1))
    return netze


def _randleerzeichen_ergaenzen(iwctl_netze: list[str], iw_netze: list[str]) -> list[str]:
    """Ersetzt einen iwctl-Namen n durch den iw-Namen m, wenn m != n, `m.strip() == n` und m der einzige solche Name ist
    und kein iw-Name gleich n steht (sonst ist offen, welches Netz gemeint ist). Menge und Reihenfolge bleiben."""
    ergebnis: list[str] = []
    for name in iwctl_netze:
        treffer = [m for m in iw_netze if m != name and m.strip() == name]
        ergebnis.append(treffer[0] if len(treffer) == 1 and name not in iw_netze else name)
    return ergebnis


class SchliessenOffen(OSError):
    """Das Oeffnen scheiterte und auch das Aufraeumen danach: ein Rest (Prozess, Tabelle, Adresse, gestopptes iwd) bleibt,
    der Aufrufer muss das Schliessen wiederholen."""


class _VersuchAbgelaufen(Exception):
    """Die Gesamtfrist des Verbindungsversuchs ist aufgebraucht (kein `OSError`: kein Fehler des Funks)."""


class FunkAnbindung:
    """Hotspot und Heim-WLAN hinter der Schnittstelle der Uebergabe (`scan`, `verbinden`, `profil_ersetzen`) plus
    `hotspot_oeffnen`/`hotspot_schliessen` fuer die Zeitsteuerung. Nicht threadsicher."""

    def __init__(self, laeufer: Laeufer, arbeitsordner: str | Path = ARBEITSORDNER,
                 networkd_datei: str | Path = NETWORKD_DATEI, iwd_ordner: str | Path = IWD_ORDNER,
                 uhr: Callable[[], float] = time.monotonic, schlafen: Callable[[float], None] = time.sleep,
                 zaehler: diag.WlanZaehler | None = None):
        self._laeufer = laeufer
        self._zaehler = zaehler if zaehler is not None else diag.WlanZaehler()
        self._untergrund: str | None = None  # feinerer Grund des letzten Misserfolgs (nur fuer die Diagnose)
        self._arbeit = Path(arbeitsordner)
        # systemd legt den Ordner mit dem Modus aller Laufzeitordner der Unit an und mit der Gruppe des Containers;
        # Konfigurationen, Leases und Profilsicherungen duerfen nur root sehen.
        self._arbeit.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._arbeit, 0o700)
        self._netzdatei = Path(networkd_datei)
        self._merker = self._arbeit / NETWORKD_MERKER
        self._iwd = Path(iwd_ordner)
        self._uhr = uhr
        self._schlafen = schlafen
        self._prozess: Prozess | None = None  # hostapd
        self._dns: Prozess | None = None  # dnsmasq: gleicher Lebenszyklus, nie im Station-Betrieb
        self._zuletzt: list[str] = []  # zuletzt gescannte Netze (fuer den Hotspot-Zustand)
        self._ergebnis: str | None = None
        self._deckel: float | None = None  # Ende des laufenden Verbindungsversuchs auf der Uhr (`wlan.VERBINDUNG_MAX_S`)

    # --- Hilfen ---

    def _befehl(self, argv: list[str], frist_s: float = BEFEHL_FRIST_S) -> str:
        rc, ausgabe = self._ausfuehren(argv, frist_s)
        if rc != 0:
            raise OSError(f"Befehl {argv[0]} fehlgeschlagen")
        return ausgabe

    def _ausfuehren(self, argv: list[str], frist_s: float) -> tuple[int, str]:
        """Fuehrt einen Befehl aus. Laeuft ein Verbindungsversuch (`_deckel` gesetzt), bekommt er hoechstens die Restzeit bis
        zum Ende des Versuchs; ist sie aufgebraucht oder laeuft der Befehl in die gekuerzte Frist, endet der Versuch."""
        if self._deckel is None:
            return self._laeufer.ausfuehren(argv, frist_s)
        rest = self._deckel - self._uhr()
        if rest <= 0:
            raise _VersuchAbgelaufen
        try:
            return self._laeufer.ausfuehren(argv, min(frist_s, rest))
        except TimeoutError:
            if rest < frist_s:
                raise _VersuchAbgelaufen from None
            raise

    def _warten(self, sekunden: float) -> None:
        """Schlaeft, im Verbindungsversuch nicht ueber dessen Ende hinaus."""
        if self._deckel is not None:
            sekunden = min(sekunden, max(self._deckel - self._uhr(), 0.0))
        self._schlafen(sekunden)

    def _ende(self, frist_s: float) -> float:
        """Ende einer Wartefrist, im Verbindungsversuch hoechstens das Ende des Versuchs."""
        ende = self._uhr() + frist_s
        return ende if self._deckel is None else min(ende, self._deckel)

    @property
    def hotspot_offen(self) -> bool:
        return self._prozess is not None or self._dns is not None

    def hotspot_lebt(self) -> bool:
        """hostapd und dnsmasq laufen noch (False, wenn kein Hotspot offen ist oder einer der beiden sich beendet hat)."""
        return (self._prozess is not None and self._prozess.poll() is None
                and self._dns is not None and self._dns.poll() is None)

    def hotspot_clients(self) -> bool:
        """Ist ein Geraet am offenen Hotspot angemeldet (`iw station dump` zeigt eine Station mit `authorized: yes`, also
        bestandenem Handshake; nur assoziierte Stationen zaehlen nicht)? Ohne offenen Hotspot, bei Fehlschlag,
        Zeitueberschreitung oder unlesbarer Ausgabe `False`: dann endet das Fenster nach der Uhr. Ein Fehler der Abfrage
        wird mit dem Ausnahmetyp (ohne MAC) geloggt."""
        if not self.hotspot_offen:
            return False
        try:
            rc, ausgabe = self._laeufer.ausfuehren(["iw", "dev", SCHNITTSTELLE, "station", "dump"], STATION_ABFRAGE_FRIST_S)
        except OSError as fehler:  # auch TimeoutError
            log.warning("Hotspot-Clients nicht lesbar: %s", type(fehler).__name__)
            return False
        if rc != 0:
            return False
        im_block = autorisiert = False  # Block der aktuellen Station
        for zeile in ausgabe.splitlines():
            if zeile.startswith("Station "):
                if autorisiert:
                    return True
                im_block, autorisiert = True, False
            elif im_block and _AUTORISIERT.fullmatch(zeile):
                autorisiert = True
        return autorisiert

    def ergebnis_abholen(self) -> str | None:
        """Ergebnis des letzten Verbindungsversuchs (`wlan.VERSUCH_ERFOLG`, `VERSUCH_PASSWORT_FALSCH`, `VERSUCH_NETZ_FEHLT`),
        einmal; sonst None."""
        ergebnis, self._ergebnis = self._ergebnis, None
        return ergebnis

    # --- Hotspot ---

    def hotspot_oeffnen(self, ssid: str, pmk_hex: str) -> None:
        """Stoppt iwd, laedt die Firewall-Tabelle des Hotspots, schreibt Konfiguration und networkd-Datei, startet hostapd, danach dnsmasq (die Adresse steht dann am
        laufenden Zugangspunkt) und wartet jeweils auf die Bereitschaft. Scheitert es, ist alles zurueckgenommen (iwd laeuft
        wieder, sofern beide Prozesse beendet sind) und `OSError` geworfen; bleibt beim Aufraeumen ein Rest, ist es die
        Unterklasse `SchliessenOffen`."""
        if not _ssid_ascii(ssid) or len(pmk_hex) != PMK_HEX or any(z not in _HEX for z in pmk_hex):
            raise ValueError("SSID oder PMK des Hotspots ungueltig")
        if self.hotspot_offen:
            if self.hotspot_lebt():
                return
            if not self.hotspot_schliessen_still():
                raise SchliessenOffen("Hotspot nicht sauber geschlossen")  # ein Altprozess lebt: nie ein zweiter hostapd
        with contextlib.suppress(OSError):
            self._station_scan()  # die Liste fuer den Hotspot-Zustand, solange iwd noch laeuft
        try:
            self._befehl(["systemctl", "stop", "iwd"])
            # Erst die Firewall-Tabelle des Hotspots (DHCP, DNS, forward-, IPv6- und 443-Sperre), dann hostapd: ohne sie
            # liessen die Haupttabelle DHCP und DNS auf wlan0 nicht durch. Scheitert das, oeffnet kein Hotspot.
            self._befehl(["nft", "-f", NFT_HOTSPOT_DATEI])
            self._befehl(["nft", "list", "table", *NFT_HOTSPOT_TABELLE])
            conf = self._arbeit / "hostapd.conf"
            dateien.schreiben_text(conf, self._hostapd_conf(ssid, pmk_hex), modus=dateien.PRIVAT)
            dateien.schreiben_text(self._merker, "", modus=dateien.PRIVAT)  # vor der Datei: sie kann nie ohne Merker da sein
            dateien.schreiben_text(self._netzdatei, _netzdatei(), modus=dateien.LESBAR)
            self._befehl(["networkctl", "reload"])
            self._prozess = self._laeufer.starten(["hostapd", str(conf)])
            self._auf_bereit_warten(self._prozess, HOSTAPD_BEREIT)
            self._auf_hotspot_adresse_warten()  # networkd setzt sie erst nach dem Carrier; vorher bindet dnsmasq nicht
            dns_conf = self._arbeit / "dnsmasq.conf"
            dateien.schreiben_text(dns_conf, self._dnsmasq_conf(), modus=dateien.LESBAR)
            self._dns = self._laeufer.starten(["dnsmasq", "--keep-in-foreground", f"--conf-file={dns_conf}"])
            self._auf_bereit_warten(self._dns, DNSMASQ_BEREIT)
        except Exception:
            sauber = self.hotspot_schliessen_still()
            log.error("Hotspot konnte nicht geoeffnet werden")
            raise (OSError if sauber else SchliessenOffen)("Hotspot konnte nicht geoeffnet werden") from None
        self._prozess.verwerfen()
        self._dns.weiterleiten(dhcp_ereignis)  # nur die DHCP-Ereignisart ins Journal, nie Adresse, MAC oder Name
        log.info("Hotspot offen")

    def _dnsmasq_conf(self) -> str:
        """DHCP und DNS nur auf der Hotspot-Adresse: jede Namensanfrage wird auf sie beantwortet (Anmeldeseite); die Captive-Portal-Erkennung
        laeuft nur ueber diesen DNS und die Umleitung der Geraeteseite, ohne `dhcp-option` 114 (RFC 8910: URI der JSON-API,
        eine HTML-Seite dort hindert iOS am Captive-Fenster). `user=nobody`: dnsmasq liest Pakete aus dem Hotspot
        und gibt nach dem Start die Rechte ab (die Unit erlaubt dafuer CAP_SETUID/CAP_SETGID im Bounding-Set).
        Weder `log-queries` noch `log-dhcp`: keine Geraeteadressen oder Namen im Journal."""
        adresse = str(ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).ip)
        netz = ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).network
        return "\n".join([
            f"interface={SCHNITTSTELLE}", "bind-interfaces", f"listen-address={adresse}", "except-interface=lo",
            "no-resolv", "no-hosts", "no-poll", "user=nobody", "group=nogroup", "pid-file=", f"address=/#/{adresse}",
            f"dhcp-range={netz.network_address + wlan.DHCP_VON},{netz.network_address + wlan.DHCP_BIS},{netz.netmask},5m",
            f"dhcp-option=3,{adresse}", f"dhcp-option=6,{adresse}",
            f"dhcp-leasefile={self._arbeit}/dnsmasq.leases", "log-facility=-", ""])

    def _hostapd_conf(self, ssid: str, pmk_hex: str) -> str:
        return "\n".join([
            f"interface={SCHNITTSTELLE}", "driver=nl80211", f"ssid={ssid}", "country_code=DE", "hw_mode=g", "channel=1",
            "wpa=2", "wpa_key_mgmt=WPA-PSK", "rsn_pairwise=CCMP", f"wpa_psk={pmk_hex}",
            "logger_syslog=0", ""])  # hostapd meldet Clients sonst mit MAC per syslog ins Journal; stdout geht nur in die Pipe

    def _auf_bereit_warten(self, prozess: Prozess, marke: str) -> None:
        ende = self._uhr() + HOSTAPD_FRIST_S
        while self._uhr() < ende:
            zeile = prozess.zeile(min(1.0, max(ende - self._uhr(), 0.0)))
            if zeile is not None and marke in zeile:
                return
            if prozess.poll() is not None:
                raise OSError("Hotspot-Prozess beendet")
            if zeile is None:
                self._schlafen(0.2)  # Frist verstrichen oder Strom zu: nicht im Kreis laufen
        raise OSError("Hotspot-Prozess nicht rechtzeitig bereit")

    def hotspot_schliessen(self) -> None:
        """Beendet dnsmasq und hostapd (beide, auch wenn einer schon tot ist), raeumt die Dateien auf und startet iwd erst,
        wenn beide Prozesse nachweislich weg sind. Alle uebrigen Schritte laufen, auch wenn einer scheitert; der erste Fehler
        wird als `OSError` gemeldet. Ohne offenen Hotspot geschieht nichts."""
        if not self.hotspot_offen:
            return
        if not self.hotspot_schliessen_still():
            raise OSError("Hotspot nicht sauber geschlossen")
        log.info("Hotspot geschlossen")

    def hotspot_schliessen_still(self) -> bool:
        """Wie `hotspot_schliessen`, aber ohne Ausnahme; True, wenn alle Schritte gelangen. Bleibt ein Prozess am Leben,
        wird er weiter gemerkt (`hotspot_offen`), und iwd wird nicht gestartet: dnsmasq darf nie neben einer Station laufen.
        Eine Verbindung im Client-Betrieb bleibt unberuehrt: networkd laedt nur neu, wenn eine Hotspot-Datei oder ein Prozess
        da war (Prozess, Datei oder Merker eines frueheren Laufs), und von den Adressen faellt nur die des Hotspots (kein `flush`).
        Scheitert der reload, bleibt der Merker und das Schliessen gilt als nicht gelungen; das naechste holt den reload nach."""
        ok = True
        altlast = (self._prozess is not None or self._dns is not None or self._netzdatei.exists()
                   or self._merker.exists())
        dns, self._dns = self._dns, None
        hostapd, self._prozess = self._prozess, None
        if dns is not None and not self._beenden(dns):
            self._dns = dns
            ok = False
        if hostapd is not None and not self._beenden(hostapd):
            self._prozess = hostapd
            ok = False
        if ok and not self._tabelle_loeschen():  # erst nach dem Ende beider Prozesse, immer vor dem Start von iwd
            ok = False
        for datei in (self._arbeit / "hostapd.conf", self._arbeit / "dnsmasq.conf", self._arbeit / "dnsmasq.leases",
                      self._netzdatei):
            try:
                datei.unlink(missing_ok=True)
            except OSError:
                ok = False
        iwd_starten = ok
        if altlast:
            try:
                self._befehl(["networkctl", "reload"])
                self._merker.unlink(missing_ok=True)
            except OSError:
                ok = False
        if not self._hotspot_adresse_entfernen():
            ok = False
        if iwd_starten:
            try:
                self._befehl(["systemctl", "start", "iwd"])
            except OSError:
                ok = False
        return ok

    def _hotspot_adresse_entfernen(self) -> bool:
        """Entfernt die Adresse des Hotspots von wlan0, wenn sie dort steht (oder nicht lesbar ist); True, wenn danach
        nichts Eigenes mehr da ist. Andere Adressen (Heim-WLAN) bleiben."""
        adresse = str(ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).ip)
        try:
            da = f" inet {adresse}/" in self._befehl(["ip", "-4", "-o", "addr", "show", "dev", SCHNITTSTELLE, "to", adresse])
        except OSError:
            da = True  # nicht lesbar: im Zweifel loeschen, ein Fehler dabei bleibt offen
        if not da:
            return True
        try:
            self._befehl(["ip", "addr", "del", wlan.HOTSPOT_ADRESSE, "dev", SCHNITTSTELLE])
        except OSError:
            return False
        return True

    def _tabelle_loeschen(self) -> bool:
        """True, wenn die Hotspot-Tabelle nachweislich weg ist (auch eine nie geladene); sonst bleibt das Schliessen offen."""
        try:
            rc, ausgabe = self._laeufer.ausfuehren(["nft", "delete", "table", *NFT_HOTSPOT_TABELLE], BEFEHL_FRIST_S)
        except OSError:
            return False
        return rc == 0 or NFT_FEHLT in ausgabe

    def _beenden(self, prozess: Prozess) -> bool:
        """True erst, wenn der Prozess nachweislich beendet ist (terminate, Frist, kill, Frist)."""
        try:
            prozess.terminate()
            prozess.wait(BEENDEN_FRIST_S)
        except TimeoutError:
            try:
                prozess.kill()
                prozess.wait(BEENDEN_FRIST_S)
            except OSError as fehler:
                log.error("Prozess nicht beendet: %s", type(fehler).__name__)
                return False
        except OSError as fehler:  # z. B. PermissionError ohne CAP_KILL (dnsmasq laeuft dann als nobody)
            log.error("Prozess nicht beendet: %s", type(fehler).__name__)
            return False
        return prozess.poll() is not None

    # --- Scan ---

    def scan(self) -> list[str]:
        """Sichtbare Netze. Im Hotspot `iw ... scan ap-force`, bei Misserfolg die zuletzt vor dem Oeffnen gescannte Liste;
        sonst `iwctl ... scan` und `iwctl get-networks` (Randleerzeichen aus `iw ... scan dump`; `OSError`, wenn iwctl nicht
        antwortet)."""
        if not self.hotspot_offen:
            return self._station_scan()
        try:
            rc, ausgabe = self._laeufer.ausfuehren(["iw", "dev", SCHNITTSTELLE, "scan", "ap-force"], BEFEHL_FRIST_S)
        except OSError:
            return list(self._zuletzt)
        if rc != 0:
            return list(self._zuletzt)
        netze = _ssids_aus_iw(ausgabe)
        if netze:
            self._zuletzt = netze
        return list(netze)

    def _station_scan(self) -> list[str]:
        """Scan unter iwd. Menge und Reihenfolge der Netze bestimmt `iwctl get-networks`: nur was iwd kennt, laesst sich
        verbinden (der Kernel-Cache von `iw ... scan dump` haelt nach einem Hotspot-Scan auch Netze, die iwd nicht kennt).
        `iwctl` polstert seine Spalten und verliert Leerzeichen am Rand des Namens; diese stellt der Cache wieder her
        (Name aus `iw`, dessen Abschnitt ohne Rand dem iwctl-Namen gleicht). Scheitert `iw`, bleibt die iwctl-Liste."""
        with contextlib.suppress(OSError):  # laeuft schon ein Scan, liefert get-networks trotzdem die bekannte Liste
            self._ausfuehren(["iwctl", "station", SCHNITTSTELLE, "scan"], BEFEHL_FRIST_S)
        self._warten(SCAN_WARTEN_S)
        netze = _ssids_aus_iwctl(self._befehl(["iwctl", "station", SCHNITTSTELLE, "get-networks"]))
        try:
            rc, ausgabe = self._ausfuehren(["iw", "dev", SCHNITTSTELLE, "scan", "dump"], BEFEHL_FRIST_S)
            if rc == 0:
                netze = _randleerzeichen_ergaenzen(netze, _ssids_aus_iw(ausgabe))
        except OSError:
            pass
        self._zuletzt = netze
        return list(netze)

    # --- Heim-WLAN ---

    def verbinden(self, ssid: str, passwort: str) -> None:
        """Siehe Modul. Wirft `ValueError` bei ungueltigen Werten (vor jeder Aenderung) und `OSError`, wenn der Funk nicht
        arbeitet (Altprofile sind dann zurueck); Misserfolg der Verbindung ist ein Ergebnis, keine Ausnahme."""
        if ssid_pruefen(ssid) or passwort_pruefen(passwort):
            raise ValueError("SSID oder Passwort ungueltig")
        self._ergebnis = None
        self._untergrund = None
        self._zaehler.versuch()
        beginn = self._uhr()
        try:
            self.profile_zurueckspielen()  # Rest eines frueheren Versuchs zuerst auf den Altstand
            self._sichern()
            self._profil_schreiben(ssid, passwort)
            if self.hotspot_offen:
                self.hotspot_schliessen()  # nicht gekuerzt (ein halb geschlossener Hotspot waere gefaehrlicher), zaehlt aber mit
            self._deckel = beginn + wlan.VERBINDUNG_MAX_S
            try:
                ergebnis = self._versuch(ssid)
            except _VersuchAbgelaufen:
                log.info("Verbindungsversuch: Gesamtfrist aufgebraucht")
                ergebnis = wlan.VERSUCH_NETZ_FEHLT
            finally:
                self._deckel = None
        except Exception:
            self._zaehler.fehlschlag("funk_fehler")
            with contextlib.suppress(OSError):  # bleibt der Ordner, spielt ihn der naechste Start oder Versuch zurueck
                self.profile_zurueckspielen()
            log.error("Verbindungsversuch nicht moeglich")
            raise OSError("Verbindungsversuch nicht moeglich") from None
        if ergebnis != wlan.VERSUCH_ERFOLG:
            self._zaehler.fehlschlag(self._untergrund or ergebnis)
        try:
            if ergebnis != wlan.VERSUCH_ERFOLG:
                self.profile_zurueckspielen()
            else:
                # Das Netz ist belegt erreichbar: das Profil darf ab jetzt selbst verbinden, bevor die Sicherung faellt (sonst
                # bliebe `AutoConnect=false` stehen, wenn `profil_ersetzen` scheitert oder der Strom ausfaellt).
                self._profil_schreiben(ssid, passwort, autoconnect=True)
                self._sicherung_leeren()  # der Kandidat bleibt, die Altprofile sind bewusst ersetzt
        except OSError:
            log.error("Sicherung nicht aufgeloest")
        self._ergebnis = ergebnis
        log.info("Verbindungsversuch beendet: %s", ergebnis)

    def profil_ersetzen(self, ssid: str, passwort: str) -> None:
        """Nach bestaetigtem Erfolg: das Profil steht, andere Profile und die Sicherung entfallen."""
        if ssid_pruefen(ssid) or passwort_pruefen(passwort):
            raise ValueError("SSID oder Passwort ungueltig")
        self._profil_schreiben(ssid, passwort, autoconnect=True)  # ab jetzt darf iwd selbst verbinden (Neustart)
        neu = profil_dateiname(ssid)
        for datei in self._iwd.glob("*.psk"):
            if datei.name != neu:
                datei.unlink(missing_ok=True)
        self._sicherung_leeren()
        log.info("Profil ersetzt")

    def profile_loeschen(self) -> None:
        """Alle gespeicherten Profile und die Sicherung entfernen; bliebe die Sicherung, holte der naechste Start die
        Profile zurueck. `OSError`, wenn ein Profil bleibt."""
        if not self._iwd.is_dir():
            return
        fehler: OSError | None = None
        for datei in self._profile(self._iwd):
            try:
                datei.unlink()
            except OSError as e:
                fehler = e
        self._sicherung_leeren()
        self._sync(self._iwd)
        if fehler is not None:
            raise fehler
        log.info("Gespeicherte Profile geloescht")

    def _profil_schreiben(self, ssid: str, passwort: str, autoconnect: bool = False) -> None:
        """Der Kandidat (ohne `autoconnect`) steht unter `AutoConnect=false`: sonst verbindet iwd beim Start selbst mit dem
        noch ungeprueften Profil und stoert unser `connect` (Labor 2026-12-01)."""
        if len(passwort) == PMK_HEX:
            inhalt = f"[Security]\nPreSharedKey={passwort.lower()}\n"
        else:
            inhalt = f"[Security]\nPassphrase={_iwd_maskiert(passwort)}\n"
        inhalt += "\n[IPv4]\nSendHostname=true\n"
        if not autoconnect:
            inhalt += "\n[Settings]\nAutoConnect=false\n"
        dateien.schreiben_text(self._iwd / profil_dateiname(ssid), inhalt, modus=dateien.PRIVAT)

    def profile_heilen(self) -> None:
        """Beim Start ohne `.sicherung` (kein Versuch laeuft): ein Profil mit der Zeile `AutoConnect=false` ist ein Rest des
        Kandidaten (iwd schrieb den Wert zurueck, oder der Strom fiel zwischen Erfolg und Neuschreiben aus). Es wird ohne die
        Zeile atomar neu geschrieben; sonst verbindet iwd nach dem Start nie selbst. `OSError`, wenn eine Datei bleibt."""
        if (self._iwd / SICHERUNG).exists() or not self._iwd.is_dir():
            return
        fehler = False
        for datei in sorted(self._iwd.glob("*.psk")):
            try:
                neu = _ohne_autoconnect_false(datei.read_text())
                if neu is not None:
                    dateien.schreiben_text(datei, neu, modus=dateien.PRIVAT)
                    log.warning("Profil ohne AutoConnect=false neu geschrieben")
            except (OSError, UnicodeDecodeError):
                fehler = True
        if fehler:
            raise OSError("Profile nicht geheilt")

    def iwd_neustarten(self) -> None:
        self._befehl(["systemctl", "restart", "iwd"])

    # --- Profilsicherung: `<iwd>/.sicherung` vorhanden = ein Versuch laeuft oder wurde unterbrochen ---

    def _profile(self, ordner: Path) -> list[Path]:
        return sorted(d for endung in PROFIL_ENDUNGEN for d in ordner.glob(f"*{endung}") if d.is_file())

    def _sync(self, ordner: Path) -> None:
        fd = os.open(ordner, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _sicherung_leeren(self) -> None:
        """Entfernt Sicherung und Rest einer unvollstaendigen Sicherung (der Kandidat und die iwd-Profile bleiben)."""
        for ordner in (self._iwd / SICHERUNG, self._iwd / SICHERUNG_BAU):
            if ordner.exists():
                shutil.rmtree(ordner)
        if self._iwd.is_dir():
            self._sync(self._iwd)

    def _sichern(self) -> None:
        """Alle Profile in den Ordner `.sicherung` kopieren (erst unter einem Baunamen, dann atomar umbenannt: der Ordner
        ist nie unvollstaendig) und danach die Originale loeschen."""
        bau = self._iwd / SICHERUNG_BAU
        self._iwd.mkdir(parents=True, exist_ok=True)
        if bau.exists():
            shutil.rmtree(bau)
        bau.mkdir(mode=0o700)
        os.chmod(bau, 0o700)
        alt = self._profile(self._iwd)
        try:
            for datei in alt:
                dateien.schreiben(bau / datei.name, datei.read_bytes(), modus=dateien.PRIVAT)
            self._sync(bau)
            os.rename(bau, self._iwd / SICHERUNG)
        except Exception:  # ein Abbruch von aussen (Stromausfall) raeumt nichts auf: der Start spielt zurueck
            shutil.rmtree(bau, ignore_errors=True)
            raise
        self._sync(self._iwd)
        self._alte_loeschen(alt)

    def _alte_loeschen(self, alt: list[Path]) -> None:
        for datei in alt:
            datei.unlink()
        self._sync(self._iwd)

    def profile_zurueckspielen(self) -> None:
        """Ist `.sicherung` da: alle Profile loeschen, die nicht in der Sicherung stehen (ein unverifizierter Kandidat),
        die Sicherung mit Ueberschreiben zurueckspielen, den Ordner loeschen. Sonst tut es nichts. `OSError`, wenn ein
        Rest bleibt (der Ordner bleibt dann fuer den naechsten Versuch)."""
        bau = self._iwd / SICHERUNG_BAU
        if bau.exists():
            shutil.rmtree(bau)
        sicherung = self._iwd / SICHERUNG
        if not sicherung.is_dir():
            return
        gesichert = self._profile(sicherung)
        namen = {d.name for d in gesichert}
        fehler = False
        for datei in self._profile(self._iwd):
            if datei.name not in namen:
                try:
                    datei.unlink()
                except OSError:
                    fehler = True
        for datei in gesichert:
            try:
                dateien.schreiben(self._iwd / datei.name, datei.read_bytes(), modus=dateien.PRIVAT)
            except OSError:
                fehler = True
        if fehler:
            log.error("Profile nicht vollstaendig zurueckgespielt")
            raise OSError("Profile nicht zurueckgespielt")
        self._sicherung_leeren()
        log.info("Profile zurueckgespielt")

    def hotspot_tabelle_da(self) -> bool:
        """True, wenn die Firewall-Tabelle des Hotspots geladen ist; ein Fehler oder ein nicht laufendes `nft` heisst fehlt."""
        try:
            rc, _ = self._laeufer.ausfuehren(["nft", "list", "table", *NFT_HOTSPOT_TABELLE], BEFEHL_FRIST_S)
        except OSError:
            return False
        return rc == 0

    def _versuch(self, ssid: str) -> str:
        """Das Netz stand vor `connect` im Scan. Nur "Operation failed" (die Ablehnung der Anmeldung, belegt: SAE-Status 16)
        gilt als falsches Passwort; "not found" ist `netz_fehlt`. "busy" wird einmal nach kurzer Wartezeit wiederholt, bleibt
        es so, und bei "aborted" oder einer unbekannten Antwort ist es kein Beleg fuer das Passwort: `OSError` (Funk-Fehler,
        Altprofile kommen zurueck). Ist die Gesamtfrist des Versuchs (`_deckel`) aufgebraucht, wirft ein Befehl oder eine
        Wartezeit `_VersuchAbgelaufen`."""
        if not self._auf_station_warten() or not self._auf_netz_warten(ssid):
            return wlan.VERSUCH_NETZ_FEHLT
        for versuch in range(CONNECT_VERSUCHE):
            rc, ausgabe = self._ausfuehren(["iwctl", "station", SCHNITTSTELLE, "connect", ssid], VERBINDEN_FRIST_S)
            if rc == 0:
                # Verbunden, aber ohne IPv4: fuer die Entscheidung weiter netz_fehlt. Der Untergrund steht schon vor dem
                # Warten, damit er auch bleibt, wenn die Gesamtfrist waehrend der Adresssuche ablaeuft.
                self._untergrund = "keine_adresse"
                if self._auf_adresse_warten():
                    self._untergrund = None
                    return wlan.VERSUCH_ERFOLG
                return wlan.VERSUCH_NETZ_FEHLT
            kategorie = _connect_kategorie(ausgabe)
            log.info("Antwort von iwctl connect: %s", kategorie)  # feste Kategorie, nie der Text (kann SSID oder MAC nennen)
            if kategorie == "not_found":
                return wlan.VERSUCH_NETZ_FEHLT
            if kategorie == "operation_failed":
                return wlan.VERSUCH_PASSWORT_FALSCH
            if kategorie == "busy" and versuch + 1 < CONNECT_VERSUCHE:
                self._warten(CONNECT_BUSY_WARTEN_S)
                continue
            break
        raise OSError("iwctl connect ohne verwertbare Antwort")

    def _auf_station_warten(self) -> bool:
        ende = self._ende(IWD_BEREIT_FRIST_S)
        while True:
            rc, _ = self._ausfuehren(["iwctl", "station", SCHNITTSTELLE, "show"], BEFEHL_FRIST_S)
            if rc == 0:
                return True
            if self._uhr() >= ende:
                return False
            self._warten(1.0)

    def _auf_netz_warten(self, ssid: str) -> bool:
        """True, sobald `ssid` im Scan der Station steht. Direkt nach dem Start antwortet iwd schon, kennt aber noch kein
        Netz, und connect scheitert sofort mit "Network not found" (Labor 2026-11-29)."""
        ende = self._ende(NETZ_SUCHE_FRIST_S)
        while True:
            try:
                if ssid in self._station_scan():  # wartet selbst SCAN_WARTEN_S
                    return True
            except OSError:
                pass
            if self._uhr() >= ende:
                return False

    def _auf_hotspot_adresse_warten(self) -> None:
        """Wartet, bis die Hotspot-Adresse an wlan0 steht (Labor: rund 50 ms nach AP-ENABLED); sonst `OSError`."""
        adresse = str(ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).ip)
        argv = ["ip", "-4", "-o", "addr", "show", "dev", SCHNITTSTELLE, "to", adresse]
        ende = self._uhr() + HOTSPOT_ADRESSE_FRIST_S
        while True:
            rc, ausgabe = self._laeufer.ausfuehren(argv, BEFEHL_FRIST_S)
            if rc == 0 and f" inet {adresse}/" in ausgabe:
                return
            if self._uhr() >= ende:
                raise OSError("Adresse des Hotspots fehlt an wlan0")
            self._schlafen(0.2)

    def _auf_adresse_warten(self) -> bool:
        ende = self._ende(ADRESSE_FRIST_S)
        while True:
            rc, ausgabe = self._ausfuehren(["ip", "-4", "-o", "addr", "show", "dev", SCHNITTSTELLE], BEFEHL_FRIST_S)
            if rc == 0 and " inet " in ausgabe:
                return True
            if self._uhr() >= ende:
                return False
            self._warten(1.0)
