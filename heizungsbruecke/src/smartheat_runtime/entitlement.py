"""Abo-Status des Tenants (aus dem Konfigurationsdokument) und die 30-Tage-Frist des Abo-inaktiv-Modus.
Die Frist wird in /data/entitlement_state.json persistiert, damit sie Add-on-Neustarts ueberlebt."""
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from smartheat_core import dateien
from smartheat_runtime.runtime_config import RuntimeConfig

logger = logging.getLogger(__name__)

GRACE_PERIOD = timedelta(days=30)

ACTIVE = "active"
INACTIVE = "inactive"
UNKNOWN = "unknown"


def query(config: RuntimeConfig) -> str:
    """Der Abo-Status aus dem Konfigurationsdokument (abo_source), nie ein Abruf beim Server. Eine kritische
    Mindestversion (update_noetig_source) schaltet denselben Notbetrieb wie ein inaktives Abo ein und geht vor jedem
    Abo-Status."""
    if config.update_noetig_source():
        return INACTIVE
    return config.abo_source()


def kritisch_allein(config: RuntimeConfig) -> bool:
    """Ob allein die kritische Mindestversion den Notbetrieb verlangt: kritisch, das Abo selbst aber nicht inaktiv. Ist
    auch das Abo inaktiv, gilt der Abo-Anlass mit seinen Meldungen."""
    return bool(config.update_noetig_source()) and config.abo_source() != INACTIVE


def load_inactive_since(path: Path) -> datetime | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
        since = datetime.fromisoformat(raw["inactive_since"])
        if since.tzinfo is None:
            raise ValueError("Zeitpunkt ohne Zeitzone")
        return since
    except Exception as error:
        logger.warning("%s nicht lesbar, Frist beginnt neu: %s", path, error)
        return None


def mark_inactive(path: Path, now: datetime, *, kritisch: bool = False) -> tuple[datetime, bool]:
    """Setzt inactive_since nur, wenn noch keiner (lesbar) gespeichert ist. Gibt
    (inactive_since, neu_gesetzt) zurueck. Eine korrupte Datei zaehlt konservativ als
    "jetzt erstmals inaktiv": die Frist beginnt neu, der Notbetrieb bleibt. `kritisch` merkt bei einem neuen Beginn,
    dass die kritische Mindestversion ihn ausgeloest hat (ein vorhandener Beginn bleibt, wie er ist)."""
    existing = load_inactive_since(path)
    if existing is not None:
        return existing, False
    inhalt: dict = {"inactive_since": now.isoformat()}
    if kritisch:
        inhalt["kritisch"] = True
    dateien.schreiben_json(path, inhalt, modus=dateien.PRIVAT)
    return now, True


def _lesen(path: Path) -> dict:
    """Der Inhalt der Datei als Objekt; fehlende oder unlesbare Datei: leer."""
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def ist_beendet(path: Path) -> bool:
    """Ob die Regelung dieses Kreises beendet ist (das Ende der Frist wurde schon einmal abgewickelt). Ein fehlendes
    Feld, eine fehlende oder eine unlesbare Datei heisst "nicht beendet": nur ein ausdruecklich gespeichertes True gilt."""
    return _lesen(path).get("beendet") is True


def ist_kritisch(path: Path) -> bool:
    """Ob die kritische Mindestversion den gespeicherten Beginn ausgeloest hat; nur ein ausdruecklich gespeichertes True
    gilt, jede andere oder unlesbare Datei ist ein Abo-Beginn."""
    return _lesen(path).get("kritisch") is True


def kritisch_aufheben(path: Path) -> None:
    """Die kritische Mindestversion ist vorbei (Beginn und Ende des Notbetriebs fallen weg): loescht die Datei, wenn
    sie von ihr stammt. Die Datei eines Abo-Beginns bleibt."""
    if ist_kritisch(path):
        clear(path)


def ohne_schreiben(path: Path) -> bool:
    """Ob das Ende im Lesebetrieb gemerkt wurde, ohne dass die Laufzeit je an die Anlage geschrieben hat: ein Start ohne
    Sperre geht dann in den Ruhezustand, ohne etwas zurueckzuschreiben. Nur ein ausdruecklich gespeichertes True gilt."""
    return _lesen(path).get("ohne_schreiben") is True


def mark_beendet(path: Path, *, ohne_schreiben: bool = False) -> None:
    """Merkt das Ende der Regelung dauerhaft, neben dem Beginn der Frist. Das Ende gilt ueber Neustarts hinweg, auch bei
    unsicherer Uhr, bis das Abo wieder aktiv ist (`clear`). `ohne_schreiben`: das Ende kam im Lesebetrieb und die Laufzeit
    hat nie geschrieben (`ohne_schreiben()`); die Kennung steht nur in dieser Datei, nie im Dokument. Wirft bei einem
    Schreibfehler."""
    inhalt = _lesen(path)
    inhalt["beendet"] = True
    if ohne_schreiben:
        inhalt["ohne_schreiben"] = True
    dateien.schreiben_json(path, inhalt, modus=dateien.PRIVAT)


def clear(path: Path) -> None:
    path.unlink(missing_ok=True)


def grace_end(inactive_since: datetime) -> datetime:
    return inactive_since + GRACE_PERIOD


def grace_expired(inactive_since: datetime, now: datetime) -> bool:
    """Ob die 30 Tage ab dem gespeicherten Beginn um sind; Abo und kritische Mindestversion zaehlen gleich."""
    return kritische_mindestversion_abgelaufen(inactive_since, now)


def kritische_mindestversion_abgelaufen(wirksam_ab: datetime | None, jetzt: datetime) -> bool:
    """Der Vergleich der 30 Tage. Der Beginn ist nie ein vom Server genanntes "wirksam ab", sondern wird lokal ab dem
    ersten Empfang gezaehlt, gemessen mit vertrauenswuerdiger Uhr und dauerhaft gespeichert (wie `inactive_since`). Die
    lokale Frostnaehe-Sicherung bleibt dabei aktiv. Das Ende nach dieser Frist laeuft ueber `abo.finish_grace` (Ende
    dauerhaft mit `mark_beendet`, das erste Ende braucht eine vertrauenswuerdige Uhr). None: nichts kritisch."""
    return wirksam_ab is not None and jetzt >= wirksam_ab + GRACE_PERIOD
