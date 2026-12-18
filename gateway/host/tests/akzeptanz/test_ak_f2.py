"""AK-F2-01: Hotspot bei frischem Geraet ohne Netz. Ein Geraet, das nie registriert war und kein Netz hat (register
scheitert), schreibt trotzdem je Takt data/agent_state.json; der Leser des Hosts erkennt die lebende Laufzeit und die
Zeitsteuerung oeffnet nach 2 Minuten den Hotspot. Ohne diese Datei bleibt er zu. Echt sind Geraete-Host, Geraetekern,
Leser und Entscheidung; ersetzt sind nur die Uhr, der Bus (keiner), das register des Servers und der Link."""
import base64
import json

import pytest
from smartheat_device import bootstrap
from smartheat_device.device import Device

from smartheat_gateway.geraet_host import GatewayDeviceHost
from smartheat_gateway.paths import Paths
from smartheat_gateway.zigbee import ZigbeeMirror
from smartheat_host import wlan

WAND = 1_800_000_000.0  # Wanduhr in Sekunden
MIN = 60


class _KeinServer:
    """Ohne Netz: register scheitert, certificate gibt es ohne Zugang nicht."""

    def register(self, **kwargs):
        raise bootstrap.BootstrapError("register: kein Netz")

    def certificate(self):
        raise bootstrap.BootstrapError("certificate: kein Netz")


class _Link:
    def __init__(self, *args, **kwargs) -> None:
        raise AssertionError("ohne Zugang darf kein Link entstehen")


def _werk_ablegen(host_dir) -> None:
    passwort = {"verfahren": "scrypt", "n": 131072, "r": 8, "p": 1,
                "salz": base64.b64encode(bytes(16)).decode(), "hash": base64.b64encode(bytes(32)).decode()}
    werk = {"format": "smartheat-werk-3", "seriennummer": "AKZ-0001", "hostname": "akzeptanz", "passwort": passwort,
            "uebernahme_hash": "0" * 64, "bespielt": "2026-01-01", "hardware": "test"}
    (host_dir / "werk.json").write_text(json.dumps(werk))


def _frisches_geraet(tmp_path) -> Paths:
    """Ein Geraet nach dem ersten Start: nie registriert, kein Netz; ein Takt des Geraetekerns."""
    paths = Paths(tmp_path / "data")
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    _werk_ablegen(host_dir)
    uhr = {"t": 1000.0}
    monoton = lambda: uhr["t"]  # noqa: E731
    wand = lambda: WAND + uhr["t"]  # noqa: E731
    host = GatewayDeviceHost(paths, ZigbeeMirror(None, monoton), host_dir=host_dir, clock=monoton, wall=wand, echt=wand)
    device = Device(host, paths.data, "https://accounts.example.test", clock=monoton, wall=wand, echt=wand,
                    bootstrap_client=lambda ident: _KeinServer(), link_factory=_Link)
    host.verbinden(device)
    device.schritt()
    return paths


def _eingabe(sekunden: float, lebt: bool) -> wlan.Eingabe:
    return wlan.Eingabe(sekunden=sekunden, kabel_adresse=False, wlan_adresse=False, profil_gespeichert=False,
                        uebernommen=False, probestart=False, laufzeit_lebt=lebt)


def _hotspot_nach_zwei_minuten(pfad) -> bool:
    """Das Geraet startet ohne Netz; der Dienst fragt bei jedem Takt den Leser. True, wenn der Hotspot nach 2 min offen ist."""
    zustand = wlan.Zustand()
    funk = None
    for sekunden in range(0, 2 * MIN + 1, 10):
        zustand, entscheidung = wlan.schritt(zustand, _eingabe(sekunden, wlan.laufzeit_lebt(pfad)))
        funk = entscheidung.funk
        if sekunden < 2 * MIN:
            assert funk != wlan.FUNK_HOTSPOT, f"zu frueh offen bei {sekunden} s"
    return funk == wlan.FUNK_HOTSPOT


@pytest.mark.akzeptanz("AK-F2-01")
def test_ak_f2_01_frisches_geraet_ohne_netz_oeffnet_den_hotspot(tmp_path):
    paths = _frisches_geraet(tmp_path)
    assert bootstrap.laden(paths.device_dir) is None, "das Geraet war nie registriert"
    assert paths.agent_state.is_file(), "die Laufzeit schreibt den Stand auch ohne Netz und ohne register"
    assert wlan.laufzeit_lebt(paths.agent_state) is True
    assert _hotspot_nach_zwei_minuten(paths.agent_state) is True


@pytest.mark.akzeptanz("AK-F2-02")
def test_ak_f2_02_ohne_stand_der_laufzeit_bleibt_der_hotspot_zu(tmp_path):
    paths = Paths(tmp_path / "data")  # keine Laufzeit: es gibt keine agent_state.json
    assert wlan.laufzeit_lebt(paths.agent_state) is False
    assert _hotspot_nach_zwei_minuten(paths.agent_state) is False
