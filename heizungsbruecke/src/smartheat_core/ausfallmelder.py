"""Wann ein fehlender Messwert eine Logzeile wert ist: beim Ausfall, danach einmal am Tag (das Log rotiert), und einmal,
wenn der Wert `RUHE_S` am Stueck wieder da war. Ein Fuehler, der dauernd fehlt oder staendig wechselt, fuellt das Log damit
nicht. Reine Buchfuehrung: die Zeit (monoton, Sekunden) kommt vom Aufrufer, die Logzeile schreibt er selbst."""
from collections.abc import Hashable

ERINNERUNG_S = 86400.0
RUHE_S = 3600.0


class Ausfallmelder:
    def __init__(self) -> None:
        self._stand: dict[Hashable, tuple[float, float]] = {}  # Schluessel -> (letzte Meldung, zuletzt gefehlt)

    def fehlt(self, schluessel: Hashable, jetzt: float) -> bool:
        """Der Wert fehlt gerade; `True`: jetzt melden."""
        stand = self._stand.get(schluessel)
        if stand is None or jetzt - stand[0] >= ERINNERUNG_S:
            self._stand[schluessel] = (jetzt, jetzt)
            return True
        self._stand[schluessel] = (stand[0], jetzt)
        return False

    def da(self, schluessel: Hashable, jetzt: float) -> bool:
        """Der Wert ist gerade da; `True`: die Rueckkehr melden, der Ausfall ist abgeschlossen."""
        stand = self._stand.get(schluessel)
        if stand is None or jetzt - stand[1] < RUHE_S:
            return False
        del self._stand[schluessel]
        return True

    def clear(self) -> None:
        self._stand.clear()
