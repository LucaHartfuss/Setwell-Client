"""Waechter fuer die Laufzeit (GA-09, FR-35): bleibt der Container `runtime` ungesund (Compose-Healthcheck: Seite antwortet
nicht oder der Regel-Worker lebt nicht mehr), startet der Host ihn neu. Der Container selbst kann das nicht (`restart:
unless-stopped` greift nur beim Ende des Prozesses, nicht bei `unhealthy`).

Takt 30 s. Drei ungesunde Pruefungen in Folge ergeben einen Neustart (`docker compose -p smartheat restart runtime`, Frist
120 s), hoechstens drei je Stunde; der vierte wird nicht ausgefuehrt (`aufgegeben`, ein ERROR im Journal) und kommt wieder,
sobald der aelteste Neustart eine Stunde zurueckliegt. Die Zaehler leben nur im Speicher: ein Neustart des Waechters beginnt
neu, die Uhr ist `time.monotonic` (kein Sprung durch NTP).

Pausiert (kein Neustart, die Folge beginnt neu), solange der Updater die Container selbst umstellt oder das System wechselt
(`updater/state.json`: `in_progress` oder `system.phase` in installiere, installiert, probestart); ein `in_progress`
haelt nur 2 Stunden an. Die Pause endet, sobald eines von beiden gilt: der Auftrag (Kennung: `version` und `since`) wird in
diesem Waechter-Prozess seit 2 Stunden beobachtet (`time.monotonic`, kein Sprung durch NTP), oder die Wanduhr belegt, dass
`since` 2 Stunden zurueckliegt. Die Wanduhr zaehlt nur, wenn sie plausibel ist (`updater.zeit_aus_status`: Hoststatus
synchron und frisch) und `since` eine endliche Zahl nicht in ihrer Zukunft ist; sonst zaehlt nur der monotone Zaehler. Ein
liegengebliebener Eintrag (der Updater nimmt ihn nach dem Boot nicht auf, z. B. weil ein Geraet fehlt) haelt den Waechter
so auch nach einem Boot nicht erneut an; ein wirklich wiederaufgenommener Auftrag setzt `since` einmal je Boot neu (der
Updater merkt sich die Boot-Kennung im Auftrag) und ist jung; ohne plausible Uhr beim Wiederaufnehmen ist `since` null, dann
zaehlt nur der monotone Zaehler (ein NTP-Sprung macht den Auftrag nicht nachtraeglich alt). Ebenso pausiert, solange ein
anderer die Compose-Sperre (`updater/compose.lock`) haelt. Der Neustart nimmt die Sperre ohne zu
warten: ein `up` des Updaters oder des Erststarts und ein `restart` ueberlappen nie, und ein gerade aktualisierter Container
wird nicht nachtraeglich noch einmal neu gestartet."""
import logging
import math
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from smartheat_host import bundles, updater

logger = logging.getLogger("smartheat_host.waechter")

TAKT_SEKUNDEN = 30
UNGESUND_FOLGE = 3  # ungesunde Pruefungen in Folge bis zum Neustart
NEUSTARTS_JE_STUNDE = 3
STUNDE_SEKUNDEN = 3600
DIENST = "runtime"
PAUSE_PHASEN = ("installiere", "installiert", "probestart")
AUFTRAG_ALTER_MAX_SEKUNDEN = 2 * 3600  # ein Container-Auftrag haelt den Waechter nur so lange an (monoton ab erster Beobachtung
# oder laut plausibler Wanduhr ab `since`, je nachdem, was zuerst gilt)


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


def wanduhr_aus_status(root: Path) -> datetime | None:
    """Die plausible Wanduhr des Geraets (`updater.zeit_aus_status` auf `host/status.json`) oder None."""
    return updater.zeit_aus_status(root / "host" / "status.json")


def _since_belegt_alter(since, wanduhr: datetime | None) -> bool:
    """Belegt die plausible Wanduhr, dass `since` die Altersgrenze erreicht hat? Nur mit Uhr und einer endlichen Zahl (kein
    bool, kein NaN oder inf), die nicht in der Zukunft der Uhr liegt."""
    if wanduhr is None or isinstance(since, bool) or not isinstance(since, (int, float)) or not math.isfinite(since):
        return False
    alter = wanduhr.timestamp() - since
    return alter >= AUFTRAG_ALTER_MAX_SEKUNDEN  # ein `since` in der Zukunft hat ein negatives Alter


def auftrag_beobachten(state: updater.State, beobachtet: dict | None, jetzt: float,
                       wanduhr: datetime | None = None) -> tuple[bool, dict | None]:
    """Gilt der Container-Auftrag noch? (Pause-Ja/Nein, neuer Beobachtungseintrag.) Die Pause endet, sobald der Auftrag
    monoton seit der Altersgrenze beobachtet wird (ab der ersten Beobachtung in diesem Waechter-Prozess) ODER die plausible
    `wanduhr` (datetime oder None) belegt, dass `since` (Wanduhr des Updaters) so lange zurueckliegt; ohne plausible Uhr, bei
    NaN, inf, bool, fehlendem oder zukuenftigem `since` zaehlt nur der monotone Zaehler. Der Eintrag `{"kennung", "seit"}`
    traegt die Kennung des Auftrags (`version`, `since`) und `jetzt` der ersten Beobachtung; eine neue Kennung misst neu,
    ohne Auftrag entfaellt er. Ein Eintrag, der die Altersgrenze erreicht hat, ist liegengeblieben (der Updater raeumt ihn
    sonst binnen Minuten ab) und haelt den Waechter nicht mehr an."""
    if state.in_progress is None:
        return False, None
    since = state.in_progress.get("since")
    kennung = repr((state.in_progress.get("version"), since))
    if beobachtet is None or beobachtet.get("kennung") != kennung:
        beobachtet = {"kennung": kennung, "seit": jetzt}
    monoton_alt = jetzt - beobachtet["seit"] >= AUFTRAG_ALTER_MAX_SEKUNDEN
    return not (monoton_alt or _since_belegt_alter(since, wanduhr)), beobachtet


def pausiert(root: Path, beobachtet: dict | None, jetzt: float,
             wanduhr: Callable[[Path], datetime | None] = wanduhr_aus_status) -> tuple[bool, dict | None]:
    """Stellt der Updater gerade um (Auftrag juenger als die Altersgrenze) oder wechselt das System? Liefert (pausiert, neuer
    Beobachtungseintrag des Auftrags, siehe `auftrag_beobachten`); `jetzt` ist `time.monotonic()`, `wanduhr` die Quelle der
    plausiblen Uhr (Standard: Hoststatus; gefragt nur bei offenem Auftrag). (Eine unlesbare Zustandsdatei gilt als leer, siehe
    `updater.State.load`.)"""
    state = updater.State.load(root / "updater" / "state.json")
    uhr = wanduhr(root) if state.in_progress is not None else None
    offen, beobachtet = auftrag_beobachten(state, beobachtet, jetzt, uhr)
    return offen or systemwechsel(state), beobachtet


def _mit_beobachtung(neu: dict, beobachtet: dict | None) -> dict:
    if beobachtet is not None:
        neu["auftrag"] = beobachtet
    return neu


def schritt(root: Path, compose, zustand: dict, jetzt: float,
            wanduhr: Callable[[Path], datetime | None] = wanduhr_aus_status) -> dict:
    """Ein Takt: Zustandsdatei lesen, Health fragen, pruefen, bei `neustart` unter der Compose-Sperre neu starten.
    `compose` ist der `bundles.ComposeRunner` (in Tests eine Attrappe mit `sperre`, `health`, `restart`). Der prozesslokale
    `zustand` traegt unter `auftrag` die Beobachtung des Container-Auftrags (siehe `auftrag_beobachten`); `wanduhr` ist die
    Quelle der plausiblen Uhr (siehe `pausiert`), auch beim zweiten Lesen unter der Sperre."""
    state = updater.State.load(root / "updater" / "state.json")
    pause, beobachtet = pausiert(root, zustand.get("auftrag"), jetzt, wanduhr)
    if pause or state.current is None:
        return _mit_beobachtung(pruefe({}, zustand, jetzt, True)[1], beobachtet)
    aktion, neu = pruefe(compose.health(state.current), zustand, jetzt, False)
    if aktion != "neustart":
        return _mit_beobachtung(neu, beobachtet)
    with compose.sperre(blockieren=False) as frei:
        # Unter der Sperre noch einmal lesen: der Updater schreibt seinen Auftrag, bevor er `up` aufruft.
        if not frei:
            return _mit_beobachtung(pruefe({}, zustand, jetzt, True)[1], beobachtet)
        pause, beobachtet = pausiert(root, beobachtet, jetzt, wanduhr)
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
