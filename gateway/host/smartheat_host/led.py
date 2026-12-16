"""LED des Gateways: spielt je Zustand des Geraetekerns (wire.ZUSTAENDE) ein Muster
auf der ACT-LED. Zustand aus data/agent_state.json (die Laufzeit schreibt mindestens alle 60 s; der Name stammt aus
0.5.0); aelter als 5 min oder unlesbar = stoerung. Die Schluessel von PATTERNS sind genau die Zustaende des
Geraetekerns. Dazu ein Muster nur am Host, das Vorrang vor dem Zustand hat: hotspot_offen, solange der WLAN-Dienst den
Hotspot der Einrichtung offen meldet. Es ist nach Zahl und Klasse der Pulse (kurz, lang) von allen anderen unterscheidbar.
Weitere Felder der Zustandsdatei ausser `zustand` und der Zeit der Datei liest die LED nicht."""
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

from smartheat_host import lesen

STALE_SECONDS = 300
_PULSE = 0.15
PATTERNS: dict[str, tuple[tuple[bool, float], ...]] = {
    "startet": ((True, 0.1), (False, 0.1)),
    "nicht_uebernommen": ((True, _PULSE), (False, _PULSE), (True, _PULSE), (False, 2.0 - 3 * _PULSE)),
    # Uebernommen, die Einrichtung steht aus: ruhiges langsames Blinken (eine Sekunde an, eine aus), anders als der
    # Doppelblitz von nicht_uebernommen (wartet auf den Code).
    "wartet_auf_einrichtung": ((True, 1.0), (False, 1.0)),
    "keine_verbindung": ((True, 0.5), (False, 0.5)),
    "regelt": ((True, 1.0),),
    "stoerung": ((True, _PULSE), (False, _PULSE)) * 2 + ((True, _PULSE), (False, 2.0 - 5 * _PULSE)),
    # Gesperrt = lang an, kurz aus (dauerhaft, Support noetig); update_noetig = zwei lange Pulse.
    "gesperrt": ((True, 1.7), (False, 0.3)),
    "update_noetig": ((True, 0.6), (False, 0.2), (True, 0.6), (False, 0.6)),
}
# Pulsklassen (test_led.py): kurz hoechstens 0,2 s, lang mindestens 0,6 s. Die Signatur eines Musters ist die Folge der
# Klassen seiner An-Phasen; hotspot_offen teilt sie mit keinem anderen Muster.
# Muster ausserhalb von wire.ZUSTAENDE (der Geraetekern kennt es nicht): Hotspot der WLAN-Einrichtung offen: kurz, lang, dann Pause (3,0 s). Es hat Vorrang vor jedem anderen Muster,
# weil der Kunde dann das Heimnetz am Handy auswaehlen muss.
HOTSPOT_OFFEN: tuple[tuple[bool, float], ...] = ((True, 0.2), (False, 0.4), (True, 1.2), (False, 1.2))
# Muster nur am Host: der Start hat keine Laufzeit hervorgebracht (kein frischer Stand, firstboot hat den Start nicht
# beendet und die Frist von 15 min ist um): lang, kurz, kurz, dann Pause. Fuer den Kunden: neu starten, sonst Support.
LAUFZEIT_FEHLT: tuple[tuple[bool, float], ...] = ((True, 1.2), (False, 0.3), (True, 0.15), (False, 0.3), (True, 0.15),
                                                  (False, 1.2))
MUSTER = {**PATTERNS, "hotspot_offen": HOTSPOT_OFFEN, "laufzeit_fehlt": LAUFZEIT_FEHLT}
# Wie lange `startet` ohne frischen Stand gilt, gemessen in Sekunden seit dem Boot (time.monotonic, ohne NTP).
START_FRIST_S = 15 * 60
BOOT_ID_DATEI = Path("/proc/sys/kernel/random/boot_id")
# Der WLAN-Dienst schreibt `{"hotspot_offen": bool}` mindestens alle 20 s; eine Datei, die laenger als 60 s liegt, gilt nicht.
WLAN_DATEI = Path("/run/smartheat/led_wlan.json")
WLAN_STALE_SECONDS = 60


def hotspot_offen(path: Path, now: Callable[[], float] = time.time) -> bool:
    """True nur, wenn die frische Datei `hotspot_offen: true` meldet; fehlende, alte oder kaputte Dateien zaehlen nicht."""
    inhalt = lesen.frisch_json(path, now(), WLAN_STALE_SECONDS)
    return isinstance(inhalt, dict) and inhalt.get("hotspot_offen") is True


def start_beendet(startphasen: Path, boot_id: Callable[[], str]) -> bool:
    """True nur, wenn host/startphasen zu diesem Boot gehoert (Kopfzeile `boot <Kennung>`) und `gestartet` traegt; fehlende,
    kaputte oder fremde Phasen (frueherer Boot, firstboot nie gelaufen) zaehlen als nicht beendet."""
    try:
        zeilen = lesen.read_bytes(startphasen).decode().splitlines()
        return zeilen[:1] == [f"boot {boot_id()}"] and any(z.split()[:1] == ["gestartet"] for z in zeilen[1:])
    except (OSError, ValueError):
        return False


def _boot_id() -> str:
    return BOOT_ID_DATEI.read_text().strip()


def state_from_file(path: Path, now: Callable[[], float] = time.time, wlan_datei: Path | None = None,
                    startphasen: Path | None = None, boot_id: Callable[[], str] = _boot_id,
                    monoton: Callable[[], float] = time.monotonic) -> str:
    """Zustand des Geraetekerns; veraltete, unlesbare oder unbekannte Angaben zeigen stoerung. Ein gueltiger, frischer
    Zustand vorausgesetzt, gilt der Vorrang: hotspot_offen (frische `wlan_datei`, vor allem anderen, auch bei stoerung) >
    Zustand. Fehlt der frische Stand und gibt es `startphasen`, gilt solange der Start dieses Boots nicht beendet ist:
    startet bis 15 min nach dem Boot, danach laufzeit_fehlt; ist er beendet, bleibt es stoerung."""
    if wlan_datei is not None and hotspot_offen(wlan_datei, now):
        return "hotspot_offen"

    def ohne_frischen_stand() -> str:
        if startphasen is None or start_beendet(startphasen, boot_id):
            return "stoerung"
        return "startet" if monoton() < START_FRIST_S else "laufzeit_fehlt"

    try:
        data, info = lesen.read_stat(path)  # data/ ist fuer Container schreibbar: begrenzt, ohne Symlink, ohne FIFO
    except OSError:
        return ohne_frischen_stand()
    try:
        if not 0 <= now() - info.st_mtime <= STALE_SECONDS:  # ein Stempel in der Zukunft (Wanduhr zurueck) ist nicht frisch
            return ohne_frischen_stand()
        inhalt = lesen.parse_json(data)
        zustand = inhalt.get("zustand")
    except (OSError, ValueError, AttributeError):
        return "stoerung"
    if not (isinstance(zustand, str) and zustand in PATTERNS):
        return "stoerung"
    return zustand


def soll(root: Path, wlan_datei: Path = WLAN_DATEI, **optionen) -> str:
    """Das Muster, das die LED jetzt zeigen soll, gelesen unter dem Wurzelordner `root` (SHG_ROOT) wie im LED-Dienst: Zustand
    aus data/agent_state.json, Startphasen aus host/startphasen, Hotspot-Meldung aus `wlan_datei`. `optionen` reichen
    Uhr und Boot-Kennung an `state_from_file` weiter (Tests)."""
    return state_from_file(root / "data" / "agent_state.json", wlan_datei=wlan_datei,
                           startphasen=root / "host" / "startphasen", **optionen)


def find_led(leds_dir: Path = Path("/sys/class/leds")) -> Path | None:
    for name in ("ACT", "led0"):
        if (leds_dir / name).is_dir():
            return leds_dir / name
    return None


class Led:
    def __init__(self, base: Path) -> None:
        self._base = base
        self._previous: str | None = None

    def take(self) -> None:
        """Merkt sich den aktiven Trigger (in eckigen Klammern) und schaltet auf none."""
        text = (self._base / "trigger").read_text()
        self._previous = next((word[1:-1] for word in text.split() if word.startswith("[") and word.endswith("]")),
                              None)
        (self._base / "trigger").write_text("none")

    def set(self, on: bool) -> None:
        (self._base / "brightness").write_text("1" if on else "0")

    def restore(self) -> None:
        if self._previous:
            (self._base / "trigger").write_text(self._previous)


def play(led: Led, read_state: Callable[[], str], clock: Callable[[], float], sleep: Callable[[float], None],
         steps: int | None = None) -> None:
    """Spielt Muster ab; der Zustand wird hoechstens alle 0,5 s neu gelesen. steps begrenzt die Schritte (Tests)."""
    state, read_at, done = read_state(), clock(), 0
    while steps is None or done < steps:
        for on, seconds in MUSTER[state]:
            if steps is not None and done >= steps:
                return
            led.set(on)
            sleep(seconds)
            done += 1
            if clock() - read_at >= 0.5:
                new_state, read_at = read_state(), clock()
                if new_state != state:
                    state = new_state
                    break


def _terminate(signum, frame) -> None:  # pragma: no cover - Signalhandler
    raise SystemExit(0)


def main() -> None:  # systemd-Einstieg
    base = find_led()
    if base is None:
        raise SystemExit("Keine LED gefunden (/sys/class/leds/ACT oder led0)")
    state_path = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat")) / "data" / "agent_state.json"
    # systemd beendet mit SIGTERM: als SystemExit abfangen, damit der Trigger im finally zurueckgesetzt wird.
    signal.signal(signal.SIGTERM, _terminate)
    led = Led(base)
    try:
        # take liegt im try: SIGTERM kann schon zwischen dem Schreiben von none und der Rueckkehr aus take eintreffen.
        led.take()
        phasen = state_path.parent.parent / "host" / "startphasen"
        play(led, lambda: state_from_file(state_path, wlan_datei=WLAN_DATEI, startphasen=phasen), time.monotonic,
             time.sleep)
    finally:
        led.restore()


if __name__ == "__main__":
    main()
