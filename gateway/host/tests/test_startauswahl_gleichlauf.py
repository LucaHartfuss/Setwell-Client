"""Gleichlauf: FakeStartauswahl (Updater-Tests) und RaucTryboot mit rauc_backend und echter autoboot.txt nehmen in jeder
Folge dieselbe Lage ein. Nachgestellt sind nur RAUC (welche Backend-Aufrufe ein Befehl ausloest, siehe rauc_backend.py),
systemctl reboot und die Firmware, die je nach tryboot [all] oder [tryboot] startet.

Nicht verglichen werden echtes RAUC und das Geraet. Angenommen, hier nicht belegt: RAUC haelt den Slot der DT-Partition
fuer gestartet und installiert in den anderen; rauc install scheitert, wenn das Backend set-state bad ablehnt; ein
spaeterer systemctl reboot ersetzt ein vorgemerktes tryboot; tryboot geht vor dem Neustart nicht verloren (Strom weg)."""
import itertools
import subprocess
from pathlib import Path

import pytest
from startauswahl_fake import FakeStartauswahl

from smartheat_host import rauc_backend
from smartheat_host.startauswahl import RaucTryboot, StartauswahlFehler, autoboot_text

PARTITION = {"A": 2, "B": 3}
BUNDLE = Path("/data/update/system.raucb")
SCHRITTE = ("installieren", "probestart", "bestaetigen", "zurueckschalten", "normal_neustarten", "neustart")
LAENGE = 3  # Schritt 1 erreicht jede Lage, 2 geht jeden Uebergang, 3 (neustart) zeigt das tryboot-Merkmal


class Geraet:
    """autoboot.txt und Device-Tree im Temp-Ordner, dazu run() als Ersatz fuer subprocess.run."""

    def __init__(self, ordner: Path, gestartet: str, primaer: str) -> None:
        self.autoboot, self.dt = ordner / "autoboot.txt", ordner / "dt"
        self.dt.mkdir(parents=True, exist_ok=True)
        self.autoboot.write_text(autoboot_text(primaer))
        self._starte(PARTITION[gestartet])

    def _starte(self, partition: int) -> None:
        (self.dt / "partition").write_bytes(partition.to_bytes(4, "big"))
        self.tryboot = self.neustart_angefordert = False

    def _set_state(self, welcher: str, zustand: str) -> int:
        gestartet = "A" if (self.dt / "partition").read_bytes()[-1] == PARTITION["A"] else "B"
        slot = gestartet if welcher == "booted" else {"A": "B", "B": "A"}[gestartet]
        return rauc_backend.main(["set-state", slot, zustand], autoboot=self.autoboot, dt=self.dt)

    def run(self, argv, **_):
        rc = 0
        match argv:
            case ["rauc", "install", _]:
                rc = self._set_state("other", "bad")
            case ["rauc", "status", "mark-good"]:
                rc = self._set_state("booted", "good")
            case ["rauc", "status", "mark-bad", "booted"]:
                rc = self._set_state("booted", "bad")
            case ["systemctl", "reboot", *rest]:
                assert rest in ([], ["--reboot-argument=0 tryboot"])
                self.tryboot, self.neustart_angefordert = bool(rest), True
            case _:
                raise AssertionError(f"unerwarteter Befehl {argv}")
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    def neustart(self) -> None:
        """Die Firmware: boot_partition aus [tryboot], wenn angefordert (einmalig), sonst aus [all]."""
        abschnitt = self.autoboot.read_text().split("[tryboot]")[1 if self.tryboot else 0]
        self._starte(int(abschnitt.split("boot_partition=")[1].split()[0]))


def schritt(startauswahl, geraet, name: str) -> bool:
    """Fuehrt einen Schritt aus; True, wenn er mit StartauswahlFehler scheitert."""
    if name == "neustart":
        geraet.neustart()
        return False
    try:
        getattr(startauswahl, name)(*([BUNDLE] if name == "installieren" else []))
    except StartauswahlFehler:
        return True
    return False


@pytest.mark.parametrize("primaer", ["A", "B"])
@pytest.mark.parametrize("gestartet", ["A", "B"])
def test_fake_und_echte_startauswahl_laufen_in_jeder_folge_gleich(tmp_path, gestartet, primaer):
    for nr, folge in enumerate(itertools.product(SCHRITTE, repeat=LAENGE)):
        fake = FakeStartauswahl(gestartet=gestartet, primaer=primaer)
        geraet = Geraet(tmp_path / str(nr), gestartet, primaer)
        echt = RaucTryboot(autoboot=geraet.autoboot, dt=geraet.dt, run=geraet.run)
        for i, name in enumerate(folge, 1):
            fehler = schritt(fake, fake, name), schritt(echt, geraet, name)
            lagen = [(s.gestartet(), s.primaer(), s.im_probestart(), g.neustart_angefordert)
                     for s, g in ((fake, fake), (echt, geraet))]
            assert (fehler[0], lagen[0]) == (fehler[1], lagen[1]), f"ab {gestartet}/{primaer}: {folge[:i]} (Fake, echt)"
