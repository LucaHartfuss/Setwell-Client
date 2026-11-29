"""Schmale Welt des Gateway-Hosts fuer die Akzeptanzsuite: ein Wurzelordner (SHG_ROOT) in tmp_path mit `updater/state.json`,
der echte `bundles.ComposeRunner` mit einer `subprocess.run`-Attrappe (sie antwortet auf `docker compose ... ps` mit dem
eingestellten Health und merkt sich jeden Aufruf) und die Uhr als Zahl. Beobachtet werden Aufrufprotokolle und Dateien,
nie Zustaende oder Stores der Host-Module. Kein Import aus tests/ oder testhilfen/."""
import json
import subprocess
from pathlib import Path

from smartheat_host import bundles, waechter

VERSION = "0.3.0"
NEUE_VERSION = "0.4.0"
MONOTON_START = 1000.0


class Docker:
    """`subprocess.run` des Hosts. `ps` liefert den Health von `runtime`; alle Aufrufe stehen in `aufrufe`."""

    def __init__(self) -> None:
        self.health = "healthy"
        self.aufrufe: list[list[str]] = []

    def __call__(self, argv, *, capture_output, text, check, timeout):
        self.aufrufe.append(list(argv))
        befehl = list(argv[8:])  # docker compose -p <projekt> --env-file <datei> -f <datei> <befehl...>
        ausgabe = json.dumps({"Service": "runtime", "Health": self.health}) if befehl[:1] == ["ps"] else ""
        return subprocess.CompletedProcess(argv, 0, stdout=ausgabe, stderr="")


class Welt:
    def __init__(self, tmp_path: Path, ordner: str = "geraet") -> None:
        self.root = tmp_path / ordner
        self.tmp_path = tmp_path
        self.docker = Docker()
        self.compose = bundles.ComposeRunner(self.root, run=self.docker, env_datei=tmp_path / "gateway.env")
        self.monoton = MONOTON_START
        self.zustand: dict = {}
        self.neustart_zeiten: list[float] = []
        if not self.root.exists():
            self.state()

    # --- Dateien ---

    def _schreiben(self, rel: str, inhalt: str) -> None:
        pfad = self.root / rel
        pfad.parent.mkdir(parents=True, exist_ok=True)
        pfad.write_text(inhalt)

    def state(self, **mehr) -> None:
        """`updater/state.json` neu schreiben (laufende Version, dazu Auftrag oder Systemwechsel)."""
        self._schreiben("updater/state.json", json.dumps({"current": VERSION, **mehr}))

    def pause_setzen(self, art: str) -> None:
        """Ein Grund, aus dem der Waechter nichts neu starten darf: Phase des Systemwechsels oder Updater-Auftrag."""
        if art == "auftrag":
            self.state(in_progress={"version": NEUE_VERSION})
        else:
            self.state(system={"version": NEUE_VERSION, "phase": art, "slot_alt": "A"})

    def pause_aufheben(self) -> None:
        self.state()

    # --- Waechter ---

    def takt(self, health: str, anzahl: int = 1) -> None:
        """Ein Takt des Waechters je 30 s: Health einstellen, `schritt` aufrufen."""
        self.docker.health = health
        for _ in range(anzahl):
            vorher = len(self.neustarts())
            self.zustand = waechter.schritt(self.root, self.compose, self.zustand, self.monoton)
            self.neustart_zeiten += [self.monoton] * (len(self.neustarts()) - vorher)
            self.monoton += 30.0

    def neustarts(self) -> list[list[str]]:
        return [aufruf for aufruf in self.docker.aufrufe if aufruf[8:] == ["restart", "runtime"]]
