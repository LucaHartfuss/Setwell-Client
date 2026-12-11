"""Die Hotspot-Tabelle mit echtem nft und echtem Docker (Marke `docker`, Lauf: `scripts/check.sh --only docker` bzw. `--full`).

Ein privilegierter Debian-Container bringt sein eigenes dockerd und seine eigene Netz-Umgebung mit; darin spielen zwei
Netz-Namespaces das "Handy" am Hotspot (veth `wlan0`) und das Hausnetz (zweites veth). Auf dem Host aendert sich nichts.
Die Pruefungen stehen in `hotspot_firewall_checks.sh` und melden je eine Zeile `ERGEBNIS <name> ok|fail`; dieser Test
startet den Container einmal und prueft jede Zeile einzeln. Ohne Docker wird er uebersprungen."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

HOST = Path(__file__).resolve().parents[1]
REPO = HOST.parents[1]
# Basis-Image und Pin wie der Installer-Test (eine Stelle)
_INSTALL_TEST = (REPO / "tests" / "test_gateway_install.sh").read_text()

# Kontrollen: ohne die Hotspot-Tabelle sind diese Wege offen (die Pruefung ist empfindlich); danach die Sperren; zuletzt das
# Loeschen (alles wie zuvor) und der Rest des Geraets.
PRUEFUNGEN = [
    "kontrolle_tcp22_ohne_hotspot_tabelle_offen", "kontrolle_haus_ohne_tabelle_erreichbar",
    "tcp80_ohne_hotspot_tabelle_zu", "tabelle_zweimal_ladbar",
    "tcp80_antwortet", "quelladresse_des_handys", "udp67_kommt_an", "udp67_anderer_quellport_nicht", "udp53_kommt_an", "udp53_anderer_quellport_kommt_an",
    "tcp22_nicht", "mqtt_nicht", "container_direkt_nicht", "haus_nicht", "tcp8080_an_hotspot_adresse_nicht",
    "haus_tcp22_bleibt_offen", "haus_tcp80_nicht", "tabelle_loeschbar", "nach_loeschen_tcp22_wie_zuvor",
    "nach_loeschen_haus_wie_zuvor", "nach_loeschen_tcp80_zu",
    # IPv6 am Hotspot (Auflage Planung 2026-11-28): ohne Tabelle offen, mit Tabelle verworfen, danach wie zuvor;
    # dazu der Bus-Container direkt (Weiterleitung in ein Docker-Netz)
    "kontrolle_ipv6_tcp22_ohne_tabelle_offen", "ipv6_tcp22_nicht", "bus_direkt_nicht", "nach_loeschen_ipv6_wie_zuvor",
    # Absender aus dem Hotspot-Netz: nur ueber wlan0 (und lo); ueber haus0 (eth0-Ersatz) und eine Bridge mit eigener Adresse
    # verworfen; ohne die Tabelle kommen die gefaelschten Pakete an (Kontrollen); https aus dem Hotspot bekommt den Reset
    "kontrolle_absender_ueber_haus0_ohne_tabelle_zaehlt", "kontrolle_absender_ueber_bridge_ohne_tabelle_zaehlt",
    "kontrolle_absender_ueber_lo_ohne_tabelle_zaehlt", "absender_ueber_haus0_nicht", "absender_ueber_bridge_nicht",
    "absender_ueber_wlan0_kommt_durch", "absender_ueber_lo_bleibt_unberuehrt", "tcp443_aus_dem_hotspot_bekommt_reset",
]


@pytest.fixture(scope="module")
def ergebnisse() -> dict[str, str]:
    if shutil.which("docker") is None:
        pytest.skip("docker nicht verfuegbar")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker-Daemon nicht erreichbar")
    image = re.search(r'DEBIAN_IMAGE="([^"]+)"', _INSTALL_TEST)
    assert image is not None
    lauf = subprocess.run(
        ["docker", "run", "--rm", "--privileged", "--security-opt", "label=disable", "-v", f"{REPO}:/src:ro", image.group(1),
         "bash", "/src/gateway/host/tests/hotspot_firewall_checks.sh"],
        capture_output=True, text=True, timeout=1500)
    zeilen = (lauf.stdout + lauf.stderr).splitlines()
    setup = [z for z in zeilen if z.startswith("SETUP ")]
    assert not setup and lauf.returncode != 3, "Einrichtung der Pruefumgebung gescheitert:\n" + "\n".join(zeilen[-30:])
    assert "FERTIG" in zeilen, "Pruefskript nicht bis zum Ende gelaufen:\n" + "\n".join(zeilen[-30:])
    return dict(z.split()[1:3] for z in zeilen if z.startswith("ERGEBNIS "))


@pytest.mark.parametrize("name", PRUEFUNGEN)
def test_hotspot_table_with_real_nft_and_docker(ergebnisse, name):
    assert ergebnisse.get(name) == "ok", f"{name}: {ergebnisse.get(name, 'nicht gelaufen')}"


def test_every_reported_check_is_known(ergebnisse):
    """Das Skript meldet keine Pruefung, die dieser Test nicht kennt (und keine fehlt)."""
    assert set(ergebnisse) == set(PRUEFUNGEN)
