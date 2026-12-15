"""Konfiguration des Gateways als Dokument vom Server: die Laufzeit-Konfiguration liest
smartheat_runtime.dokument_config, die Bindung (Treiber, Thermostat, Raumfuehler) dieses Modul. Dazu die Pruefung der
Treiberparameter fuer config_check, der Startwert des Soll-Speichers und die Abmelde-Markierung (sign_off)."""
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from smartheat_core import kreisansicht
from smartheat_device import fehler
from smartheat_gateway.drivers import registry
from smartheat_gateway.drivers.registry import driver_ids
from smartheat_gateway.drivers.weishaupt_modbus.adresse import CODE_UNGUELTIG, AdresseFehler, adresse_pruefen
from smartheat_gateway.paths import Paths
from smartheat_runtime import dokument_config
from smartheat_runtime.dokument_config import ConfigError
from smartheat_runtime.plan_quelle import PlanEingabe
from smartheat_runtime.runtime_config import RuntimeConfig

logger = logging.getLogger(__name__)

IEEE = re.compile(r"0x[0-9a-f]{16}")
ROOM_SENSOR_REF = re.compile(r"zigbee:0x[0-9a-f]{16}:(temperature|local_temperature)|treiber:room_temperature")


@dataclass(frozen=True)
class GatewayBindung:
    driver_id: str
    driver_parameter: dict
    room_sensors: tuple[str, ...]
    thermostat: str | None
    raeume: tuple[tuple[int, tuple[str, ...]], ...] = ()  # (Nummer, Fuehler) jedes Raums mit Fuehler, auch Kontrollraeume

    def driver_spec(self) -> dict:
        return {"id": self.driver_id, "parameter": dict(self.driver_parameter)}


def bindung(konfiguration, kreis: int | None = None) -> GatewayBindung:
    """Bindung des Heizkreises `kreis` (ohne Angabe des ersten) aus dem Konfigurationsdokument: bindung.treiber,
    bindung.thermostat, raumfuehler. Wirft ConfigError (StartFailure beim Start); config_check hat das Dokument beim
    Uebernehmen geprueft."""
    sicht = kreisansicht.sicht(konfiguration, kreis)
    raw = sicht.get("bindung")
    treiber = raw.get("treiber") if isinstance(raw, Mapping) else None
    driver_id = treiber.get("id") if isinstance(treiber, Mapping) else None
    parameter = treiber.get("parameter") if isinstance(treiber, Mapping) else None
    if driver_id not in driver_ids() or not isinstance(parameter, Mapping):
        raise ConfigError(f"Treiber {driver_id!r} unbekannt oder ohne Parameter – {dokument_config.RECONFIGURE_HINT}")
    sensors = sicht["raumfuehler"]  # nur die Fuehler der Referenzraeume
    if not isinstance(sensors, list) or not sensors or any(
            not isinstance(ref, str) or not ROOM_SENSOR_REF.fullmatch(ref) for ref in sensors):
        raise ConfigError(f"Raumfühler ({sensors!r}) ungültig – {dokument_config.RECONFIGURE_HINT}")
    thermostat = raw.get("thermostat") if isinstance(raw, Mapping) else None
    if thermostat is not None and (not isinstance(thermostat, str) or not IEEE.fullmatch(thermostat)):
        raise ConfigError(f"Thermostat ({thermostat!r}) ist keine IEEE-Adresse – {dokument_config.RECONFIGURE_HINT}")
    raeume = tuple((nummer, tuple(fuehler)) for nummer, fuehler in kreisansicht.raeume_fuehler(konfiguration, kreis))
    if any(not ROOM_SENSOR_REF.fullmatch(ref) for _, fuehler in raeume for ref in fuehler):
        raise ConfigError(f"Raumfühler eines Raums ungültig – {dokument_config.RECONFIGURE_HINT}")
    return GatewayBindung(driver_id, dict(parameter), tuple(sensors), thermostat, raeume)


def parse_dokument(konfiguration, paths: Paths, abo_source: Callable[[], str], kreis: int | None = None,
                   zustand_source: Callable[[], str] | None = None,
                   update_noetig_source: Callable[[], bool] | None = None,
                   plan_source: Callable[[], PlanEingabe | None] | None = None) -> tuple[RuntimeConfig, GatewayBindung]:
    """Laufzeitkonfiguration und Bindung des Heizkreises `kreis` (ohne Angabe des ersten)."""
    nummer = dokument_config.kreisnummer(konfiguration, kreis)
    runtime = dokument_config.runtime_config(
        konfiguration, rastung_pfad=paths.rastung, entitlement_path=paths.entitlement(nummer), abo_source=abo_source,
        kreis=kreis, zustand_source=zustand_source, update_noetig_source=update_noetig_source, plan_source=plan_source)
    return runtime, bindung(konfiguration, kreis)


def hebelsatz_passt(driver, hebelsatz) -> bool:
    """Der Treiber bedient genau diesen Hebelsatz (Regel 4: Binding und lokale Sicherheitswerte meinen denselben)."""
    return isinstance(hebelsatz, str) and driver.lever_set_id == hebelsatz


def treiber_pruefen(paths: Paths, bindung_inhalt) -> dict | None:
    """Rueckruf fuer config_check (DeviceHost.treiber_pruefen): der Treiber nimmt die Parameter an und bedient den
    Hebelsatz des Kreises (config_check legt ihn als `hebelsatz` in die Bindung; fehlt er, wird abgelehnt). Das
    geschieht vor dem Einrasten: ein Hebelsatz, den der Treiber nicht kann, liesse das Gateway danach nie mehr starten
    (host.check_lever_set). Ohne Schreiben (writer=False, die Simulation legt keine Anlage an), ohne Netz; details
    nennen nur das Feld, die Fehlerart steht im Log (Regel 6)."""
    treiber = bindung_inhalt.get("treiber") if isinstance(bindung_inhalt, Mapping) else None
    driver_id = treiber.get("id") if isinstance(treiber, Mapping) else None
    if driver_id not in registry.DRIVERS:
        return fehler.details("id", "unbekannt")
    parameter = treiber.get("parameter") if isinstance(treiber, Mapping) else None
    if isinstance(parameter, Mapping) and "adresse" in parameter:
        try:
            adresse_pruefen(parameter["adresse"])
        except AdresseFehler as error:
            logger.info("Treiberadresse abgelehnt (%s)", error.code)
            # Der Vertrag kennt noch kein eigenes Feld und keine eigenen Regeln fuer die Adresse: Feld "parameter",
            # die Unterscheidung des Codes bleibt im Geraet (Anzeige, Log).
            return fehler.details("parameter", "ungueltig" if error.code == CODE_UNGUELTIG else "nicht_erlaubt")
    try:
        driver = registry.create(driver_id, dict(parameter or {}), paths, writer=False)
    except (KeyError, TypeError, ValueError) as error:
        logger.info("Treiberparameter abgelehnt (%s)", type(error).__name__)
        return fehler.details("parameter", "ungueltig")
    if not hebelsatz_passt(driver, bindung_inhalt.get("hebelsatz")):
        logger.info("Hebelsatz des Kreises vom Treiber nicht bedient")
        return fehler.details("hebelsatz", "nicht_erlaubt")
    return None


def abgemeldet(paths: Paths, konfiguration) -> bool:
    """Abmelde-Markierung (sign_off) fuer die Anlage der aktuellen Konfiguration?"""
    return dokument_config.abgemeldet(paths.abgemeldet, konfiguration)


def abmelden(paths: Paths, anlage: str) -> bool:
    """Markierung setzen (Befehl sign_off); True, wenn sie neu ist (dann startet die Laufzeit neu)."""
    return dokument_config.abmelden(paths.abgemeldet, anlage)
