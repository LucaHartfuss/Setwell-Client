"""Docker-Neuanlauf: gibt docker.service nach den Startversuchen auf und heilt die Heilung nichts, startet smartheat-
dockerneuanlauf es hoechstens dreimal je Boot neu (Zaehler unter /run, also je Boot frisch)."""
import pytest

from smartheat_host import dockerneuanlauf


class Systemctl:
    def __init__(self):
        self.aufrufe: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> None:
        self.aufrufe.append(args)


def _lauf(tmp_path, zustand: str, systemctl: Systemctl):
    return dockerneuanlauf.neuanlauf(tmp_path / "lauf", zustand=lambda: zustand, systemctl=systemctl)


def test_frischer_boot_ohne_zaehler_startet_docker_neu(tmp_path):
    systemctl = Systemctl()
    assert _lauf(tmp_path, "failed", systemctl) is True
    assert systemctl.aufrufe == [("reset-failed", "docker.service"), ("--no-block", "start", "docker.service")]
    assert (tmp_path / "lauf" / "versuche").read_text().strip() == "1"


@pytest.mark.parametrize("zustand", ["active", "activating", "reloading", "deactivating"])
def test_laeuft_docker_oder_startet_es_gerade_bleibt_alles_unberuehrt(tmp_path, zustand):
    systemctl = Systemctl()
    assert _lauf(tmp_path, zustand, systemctl) is False
    assert systemctl.aufrufe == []
    assert not (tmp_path / "lauf" / "versuche").exists()  # kein Versuch, nichts gezaehlt


@pytest.mark.parametrize("zustand", ["failed", "inactive", "unbekannt"])
def test_in_jedem_anderen_zustand_wird_neu_gestartet(tmp_path, zustand):
    systemctl = Systemctl()
    assert _lauf(tmp_path, zustand, systemctl) is True


def test_hoechstens_drei_versuche_je_boot(tmp_path):
    systemctl = Systemctl()
    ergebnisse = [_lauf(tmp_path, "failed", systemctl) for _ in range(5)]
    assert ergebnisse == [True, True, True, False, False]
    assert len(systemctl.aufrufe) == 6  # je Versuch reset-failed und start
    assert dockerneuanlauf.HOECHSTENS == 3


@pytest.mark.parametrize("inhalt", ["", "kaputt", "-1", "99999999999999999999"])
def test_ein_unlesbarer_zaehler_gilt_als_ausgeschoepft(tmp_path, inhalt):
    (tmp_path / "lauf").mkdir()
    (tmp_path / "lauf" / "versuche").write_text(inhalt)
    systemctl = Systemctl()
    assert _lauf(tmp_path, "failed", systemctl) is False and systemctl.aufrufe == []


def test_der_zaehler_steht_vor_dem_start(tmp_path):
    """Ein Abbruch mitten im Start darf den Versuch nicht ungezaehlt lassen."""
    gesehen = []

    def systemctl(*args):
        gesehen.append((tmp_path / "lauf" / "versuche").read_text().strip())

    dockerneuanlauf.neuanlauf(tmp_path / "lauf", zustand=lambda: "failed", systemctl=systemctl)
    assert gesehen == ["1", "1"]


def test_der_zustand_wird_ueber_systemctl_show_gelesen():
    aufrufe = []

    class Ergebnis:
        stdout = "failed\n"

    def run(cmd, **kwargs):
        aufrufe.append(cmd)
        return Ergebnis()

    assert dockerneuanlauf._zustand(run) == "failed"
    assert aufrufe == [["systemctl", "show", "docker.service", "-p", "ActiveState", "--value"]]


def test_ein_lesefehler_des_zustands_ist_unbekannt():
    def run(cmd, **kwargs):
        raise OSError("weg")

    assert dockerneuanlauf._zustand(run) == "unbekannt"
