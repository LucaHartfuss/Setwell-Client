"""Waechter fuer die Laufzeit (GA-09, FR-35): bleibt der Container `runtime` ungesund (Compose-Healthcheck: Seite antwortet
nicht oder der Regel-Worker lebt nicht mehr), startet der Host ihn neu. Der Container selbst kann das nicht (`restart:
unless-stopped` greift nur beim Ende des Prozesses, nicht bei `unhealthy`).

Takt 30 s. Drei ungesunde Pruefungen in Folge ergeben einen Neustart (`docker compose -p smartheat restart runtime`, Frist
120 s), hoechstens drei je Stunde; der vierte wird nicht ausgefuehrt (`aufgegeben`, ein ERROR im Journal) und kommt wieder,
sobald der aelteste Neustart eine Stunde zurueckliegt. Die Zaehler leben nur im Speicher: ein Neustart des Waechters beginnt
neu, die Uhr ist `time.monotonic` (kein Sprung durch NTP).

Pausiert (kein Neustart, die Folge beginnt neu), solange der Updater die Container selbst umstellt oder das System wechselt
(`updater/state.json`: `in_progress` oder `system.phase` in installiere, installiert, probestart); ein `in_progress`
haelt nur 2 Stunden an, gemessen mit `time.monotonic` ab der ersten Beobachtung dieses Auftrags (Kennung: `version` und
`since`) in diesem Waechter-Prozess, nicht an der Wanduhr: ein liegengebliebener Eintrag soll eine haengende Laufzeit nicht
fuer immer vor dem Neustart schuetzen, ein Stromausfall aber keinen frisch wiederaufgenommenen Auftrag alt wirken lassen.
Folge: je Prozessstart (Boot) pausiert ein liegengebliebener Eintrag hoechstens 2 Stunden. Ebenso pausiert, solange ein
anderer die Compose-Sperre (`updater/compose.lock`) haelt. Der Neustart nimmt die Sperre ohne zu
warten: ein `up` des Updaters oder des Erststarts und ein `restart` ueberlappen nie, und ein gerade aktualisierter Container
wird nicht nachtraeglich noch einmal neu gestartet."""
import logging
import os
import time
from pathlib import Path

from smartheat_host import bundles, updater

logger = logging.getLogger("smartheat_host.waechter")

TAKT_SEKUNDEN = 30
UNGESUND_FOLGE = 3  # ungesunde Pruefungen in Folge bis zum Neustart
NEUSTARTS_JE_STUNDE = 3
STUNDE_SEKUNDEN = 3600
DIENST = "runtime"
PAUSE_PHASEN = ("installiere", "installiert", "probestart")
AUFTRAG_ALTER_MAX_SEKUNDEN = 2 * 3600  # ein Container-Auftrag haelt den Waechter nur so lange an (monoton, ab erster Beobachtung)


def pruefe(health: dict[str, str], zustand: dict, jetzt: float, pausiert: bool) -> tuple[str, dict]:
    """Eine Pruefung: (Aktion, neuer Zustand). `health` ist die Antwort von `ComposeRunner.health` (Dienst -> Health),
    `zustand` hat `unhealthy_folge`, `neustarts` (Zeitpunkte der letzten Stunde) und `aufgegeben` (schon gemeldet). Aktion:
    `nichts`, `neustart` (der Zeitpunkt steht schon in `neustarts`) oder `aufgegeben` (Grenze je Stunde erreicht)."""
    neustarts = [t for t in zustand.get("neustarts", []) if jetzt - t < STUNDE_SEKUNDEN]
    if pausiert or health.get(DIENST) != "unhealthy":
        # Weder pausiert noch ungesund: keine Beobachtung, die Folge (und die Meldung "aufgegeben") beginnt neu.
        return "nichts", {"unhealthy_folge": 0, "neustarts": neustarts, "aufgegeben": False}
    folge = zustand.get("unhealthy_folge", 0) + 1
    gemeldet = bool(zustand.get("aufgegeben"))
    if folge < UNGESUND_FOLGE:
        return "nichts", {"unhealthy_folge": folge, "neustarts": neustarts, "aufgegeben": gemeldet}
    if len(neustarts) >= NEUSTARTS_JE_STUNDE:
        if not gemeldet:
            logger.error("Laufzeit bleibt ungesund: %d Neustarts in der letzten Stunde, weiterer Neustart erst nach Ablauf "
                         "der Stunde", len(neustarts))
        return "aufgegeben", {"unhealthy_folge": folge, "neustarts": neustarts, "aufgegeben": True}
    return "neustart", {"unhealthy_folge": 0, "neustarts": [*neustarts, jetzt], "aufgegeben": False}


def systemwechsel(state: updater.State) -> bool:
    """Wechselt das System gerade (Phase installiere, installiert oder probestart)?"""
    return state.system is not None and state.system["phase"] in PAUSE_PHASEN


def auftrag_beobachten(state: updater.State, beobachtet: dict | None, jetzt: float) -> tuple[bool, dict | None]:
    """Gilt der Container-Auftrag noch? (Pause-Ja/Nein, neuer Beobachtungseintrag.) Gemessen wird monoton ab der ersten
    Beobachtung des Auftrags in diesem Waechter-Prozess, nicht an `since` (Wanduhr des Updaters): ein Stromausfall oder ein
    Uhrsprung, NaN oder ein fehlendes `since` aendern nichts. Der Eintrag `{"kennung", "seit"}` traegt die Kennung des
    Auftrags (`version`, `since`) und `jetzt` der ersten Beobachtung; eine neue Kennung misst neu, ohne Auftrag entfaellt er.
    Ein Eintrag, der die Altersgrenze erreicht hat, ist liegengeblieben (der Updater raeumt ihn sonst binnen Minuten ab)
    und haelt den Waechter nicht mehr an. Folge: je Prozessstart (Boot) pausiert ein liegengebliebener Eintrag hoechstens
    2 Stunden."""
    if state.in_progress is None:
        return False, None
    kennung = repr((state.in_progress.get("version"), state.in_progress.get("since")))
    if beobachtet is None or beobachtet.get("kennung") != kennung:
        beobachtet = {"kennung": kennung, "seit": jetzt}
    return jetzt - beobachtet["seit"] < AUFTRAG_ALTER_MAX_SEKUNDEN, beobachtet


def pausiert(root: Path, beobachtet: dict | None, jetzt: float) -> tuple[bool, dict | None]:
    """Stellt der Updater gerade um (Auftrag juenger als die Altersgrenze) oder wechselt das System? Liefert (pausiert, neuer
    Beobachtungseintrag des Auftrags, siehe `auftrag_beobachten`); `jetzt` ist `time.monotonic()`. (Eine unlesbare
    Zustandsdatei gilt als leer, siehe `updater.State.load`.)"""
    state = updater.State.load(root / "updater" / "state.json")
    offen, beobachtet = auftrag_beobachten(state, beobachtet, jetzt)
    return offen or systemwechsel(state), beobachtet


def _mit_beobachtung(neu: dict, beobachtet: dict | None) -> dict:
    if beobachtet is not None:
        neu["auftrag"] = beobachtet
    return neu


def schritt(root: Path, compose, zustand: dict, jetzt: float) -> dict:
    """Ein Takt: Zustandsdatei lesen, Health fragen, pruefen, bei `neustart` unter der Compose-Sperre neu starten.
    `compose` ist der `bundles.ComposeRunner` (in Tests eine Attrappe mit `sperre`, `health`, `restart`). Der prozesslokale
    `zustand` traegt unter `auftrag` die Beobachtung des Container-Auftrags (siehe `auftrag_beobachten`)."""
    state = updater.State.load(root / "updater" / "state.json")
    pause, beobachtet = pausiert(root, zustand.get("auftrag"), jetzt)
    if pause or state.current is None:
        return _mit_beobachtung(pruefe({}, zustand, jetzt, True)[1], beobachtet)
    aktion, neu = pruefe(compose.health(state.current), zustand, jetzt, False)
    if aktion != "neustart":
        return _mit_beobachtung(neu, beobachtet)
    with compose.sperre(blockieren=False) as frei:
        # Unter der Sperre noch einmal lesen: der Updater schreibt seinen Auftrag, bevor er `up` aufruft.
        if not frei:
            return _mit_beobachtung(pruefe({}, zustand, jetzt, True)[1], beobachtet)
        pause, beobachtet = pausiert(root, beobachtet, jetzt)
        if pause:
            return _mit_beobachtung(pruefe({}, zustand, jetzt, True)[1], beobachtet)
        logger.warning("Laufzeit %s ist ungesund: Neustart von %s", state.current, DIENST)
        try:
            compose.restart(state.current, DIENST)
        except bundles.ComposeError as error:
            logger.warning("Neustart von %s gescheitert: %s", DIENST, error)  # zaehlt trotzdem zu den dreien je Stunde
    return _mit_beobachtung(neu, beobachtet)


def main() -> None:  # pragma: no cover - systemd-Einstieg
    logging.basicConfig(level=logging.INFO)
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    compose = bundles.ComposeRunner(root)
    zustand: dict = {"unhealthy_folge": 0, "neustarts": [], "aufgegeben": False}
    while True:
        try:
            zustand = schritt(root, compose, zustand, time.monotonic())
        except Exception:  # Fangnetz: ein unerwarteter Fehler beendet den Waechter nicht, der naechste Takt folgt
            logger.exception("Takt des Waechters mit unerwartetem Fehler abgebrochen")
        time.sleep(TAKT_SEKUNDEN)


if __name__ == "__main__":
    main()
