"""Dateien unter /data. Ein Schreiber je Datei: Geraetekern = device/ (Identitaet,
Zertifikat, Dokumente, Befehle); Laufzeit = runtime/, agent_state.json (LED), inventur.json,
aufraeumen.json, software_soll.json, updates_soll.json, software_quittung.json, startbericht_boot.json (Ferndiagnose: Boot-Kennung des gesendeten Startberichts), laufzeit_start.json (Ferndiagnose,
laufzeitstart.erfassen: Boot-Kennung und Zaehler der Starts der Laufzeit; ein Schreibversuch je Start), secrets/drivers/
(Treiber-Anmeldungen); Host-Updater =
software_meldungen.json, updates_veraltet.json; quota/ unter einem Lock je Pfad im Prozess."""
import os
from dataclasses import dataclass
from pathlib import Path

# Die Namen stehen hier woertlich, weil der Host dieses Modul ohne den Geraetekern installiert (nur `dateien.py` daneben);
# ein Test haelt sie gleich `smartheat_core.zustandspfade`.
_ANLAGE_BUDGET = "anlage_budget.json"
_BACKUP = "backup.json"
_FAILSAFE = "failsafe_state.json"
_ENTITLEMENT = "entitlement_state.json"
_ROOM_TARGET = "room_target.json"
_URSPRUNG_MARKER = "ursprung_offen"


@dataclass(frozen=True)
class Paths:
    data: Path

    driver_secrets_dir = property(lambda self: self.data / "secrets" / "drivers")
    device_dir = property(lambda self: self.data / "device")
    rastung = property(lambda self: self.data / "device" / "sicherheitssatz.json")  # = device_dir / rastung.DATEI
    agent_state = property(lambda self: self.data / "agent_state.json")
    wlan_gesehen = property(lambda self: self.data / "wlan_gesehen.json")  # zuletzt gemeldeter Stand von host/wlan_wechsel.json
    startbericht_boot = property(lambda self: self.data / "startbericht_boot.json")  # Kernel-boot_id des gesendeten Startberichts
    laufzeit_start = property(lambda self: self.data / "laufzeit_start.json")  # boot_id und Zaehler der Starts der Laufzeit
    schutz_offen = property(lambda self: self.data / "schutz_offen.json")  # Kreise mit Ausloesung, die noch auf die Verbindung warten
    runtime_dir = property(lambda self: self.data / "runtime")
    inventur = property(lambda self: self.data / "inventur.json")
    #: Sicherung im Format vor der Kreisordnung; die Laufzeit liest sie nie, nur ihr Vorhandensein stoppt den Start
    alter_backup = property(lambda self: self.data / "runtime" / "backup.json")
    anlage_budget = property(lambda self: self.runtime_dir / _ANLAGE_BUDGET)
    abgemeldet = property(lambda self: self.data / "runtime" / "abgemeldet.json")
    aufraeumen = property(lambda self: self.data / "aufraeumen.json")
    software_soll = property(lambda self: self.data / "software_soll.json")
    software_meldungen = property(lambda self: self.data / "software_meldungen.json")
    software_quittung = property(lambda self: self.data / "software_quittung.json")
    updates_soll = property(lambda self: self.data / "updates_soll.json")
    updates_veraltet = property(lambda self: self.data / "updates_veraltet.json")
    quota_dir = property(lambda self: self.data / "quota")
    sim_dir = property(lambda self: self.data / "sim")

    def kreis_dir(self, kreis: int) -> Path:
        """Zustandsordner eines Heizkreises: runtime/kreis-<n>/."""
        if isinstance(kreis, bool) or not isinstance(kreis, int) or not 1 <= kreis <= 9999:
            raise ValueError("Kreisnummer ausserhalb des Bereichs")
        return self.runtime_dir / f"kreis-{kreis}"

    def backup(self, kreis: int) -> Path:
        return self.kreis_dir(kreis) / _BACKUP

    def failsafe(self, kreis: int) -> Path:
        return self.kreis_dir(kreis) / _FAILSAFE

    def entitlement(self, kreis: int) -> Path:
        return self.kreis_dir(kreis) / _ENTITLEMENT

    def room_target(self, kreis: int) -> Path:
        return self.kreis_dir(kreis) / _ROOM_TARGET

    def ursprung_marker(self, kreis: int) -> Path:
        """Marker: der Kreis lief unter der Schreibsperre, seine Ursprungswerte sind neu zu merken, sobald sie endet."""
        return self.kreis_dir(kreis) / _URSPRUNG_MARKER


def from_env() -> Paths:
    return Paths(Path(os.environ.get("SHG_DATA_DIR", "/data")))
