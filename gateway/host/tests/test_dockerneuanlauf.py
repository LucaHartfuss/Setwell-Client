"""Docker-Neuanlauf: gibt docker.service nach den Startversuchen auf und heilt die Heilung nichts, startet smartheat-
dockerneuanlauf es hoechstens dreimal je Boot neu (Zaehler unter /run, also je Boot frisch)."""
import os

import pytest

from smartheat_host import dockerneuanlauf, firstboot


class Systemctl:
    def __init__(self):
        self.aufrufe: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> None:
        self.aufrufe.append(args)


def _lauf(tmp_path, zustand: str, systemctl: Systemctl, heilung: str = "inactive"):
    return dockerneuanlauf.neuanlauf(tmp_path / "lauf", zustand=lambda: zustand, systemctl=systemctl,
                                     heilung=lambda: heilung)


def test_frischer_boot_ohne_zaehler_startet_docker_neu(tmp_path):
    systemctl = Systemctl()
    assert _lauf(tmp_path, "failed", systemctl) is True
    assert systemctl.aufrufe == [
        ("reset-failed", "docker.service", *firstboot.DOCKER_ABHAENGIGE),
        ("--no-block", "start", "docker.service"),
        ("--no-block", "start", *firstboot.DOCKER_ABHAENGIGE),
    ]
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
    assert len(systemctl.aufrufe) == 9  # je Versuch reset-failed, Start von Docker und Start der abhaengigen Units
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

    dockerneuanlauf.neuanlauf(tmp_path / "lauf", zustand=lambda: "failed", systemctl=systemctl, heilung=lambda: "inactive")
    assert gesehen == ["1", "1", "1"]


def test_neuanlauf_und_heilung_nutzen_dieselbe_liste_abhaengiger_units():
    assert dockerneuanlauf.DOCKER_ABHAENGIGE is firstboot.DOCKER_ABHAENGIGE


@pytest.mark.parametrize("heilung", ["active", "activating"])
def test_eine_laufende_heilung_wird_nicht_ueberholt_und_nichts_gezaehlt(tmp_path, heilung):
    systemctl = Systemctl()
    assert _lauf(tmp_path, "failed", systemctl, heilung) is False
    assert systemctl.aufrufe == []
    assert not (tmp_path / "lauf" / "versuche").exists()


@pytest.mark.parametrize("heilung", ["inactive", "failed", "unbekannt"])
def test_eine_beendete_heilung_haelt_den_neuanlauf_nicht_auf(tmp_path, heilung):
    assert _lauf(tmp_path, "failed", Systemctl(), heilung) is True


def test_ein_zaehler_mit_ungueltigen_bytes_gilt_als_ausgeschoepft(tmp_path):
    (tmp_path / "lauf").mkdir()
    (tmp_path / "lauf" / "versuche").write_bytes(b"\xff\xfe")
    systemctl = Systemctl()
    assert _lauf(tmp_path, "failed", systemctl) is False and systemctl.aufrufe == []


def test_laeuft_docker_hat_vorrang_vor_ausgeschoepft(tmp_path):
    """Ein ausgeschoepfter Zaehler aendert nichts an "Docker laeuft": gleiche Antwort, aber ohne Warnung."""
    (tmp_path / "lauf").mkdir()
    (tmp_path / "lauf" / "versuche").write_text("3\n")
    systemctl = Systemctl()
    assert _lauf(tmp_path, "active", systemctl) is False and systemctl.aufrufe == []
    assert (tmp_path / "lauf" / "versuche").read_text() == "3\n"


def test_ein_schreibfehler_des_zaehlers_startet_nichts(tmp_path):
    """Laesst sich der Zaehler nicht schreiben, gibt es keinen Versuch (der Fehler steigt auf, systemctl wird nicht gerufen)."""
    systemctl = Systemctl()
    (tmp_path / "lauf").mkdir()
    (tmp_path / "lauf").chmod(0o500)
    try:
        if os.access(tmp_path / "lauf", os.W_OK):
            pytest.skip("schreibbar trotz 0500 (root)")
        with pytest.raises(OSError):
            _lauf(tmp_path, "failed", systemctl)
    finally:
        (tmp_path / "lauf").chmod(0o700)
    assert systemctl.aufrufe == []


def test_der_zustand_wird_ueber_systemctl_show_gelesen():
    aufrufe = []

    class Ergebnis:
        stdout = "failed\n"

    def run(cmd, **kwargs):
        aufrufe.append(cmd)
        return Ergebnis()

    assert dockerneuanlauf._zustand(run) == "failed"
    assert aufrufe == [["systemctl", "show", "docker.service", "-p", "ActiveState", "--value"]]


def test_die_heilung_wird_ueber_ihre_unit_gelesen(monkeypatch):
    aufrufe = []

    class Ergebnis:
        stdout = "activating\n"

    def run(cmd, **kwargs):
        aufrufe.append(cmd)
        return Ergebnis()

    monkeypatch.setattr(dockerneuanlauf.subprocess, "run", run)
    assert dockerneuanlauf._heilung_zustand() == "activating"
    assert aufrufe[0][:3] == ["systemctl", "show", "smartheat-dockerheilung.service"]


def test_ein_lesefehler_des_zustands_ist_unbekannt():
    def run(cmd, **kwargs):
        raise OSError("weg")

    assert dockerneuanlauf._zustand(run) == "unbekannt"
