import contextlib
import fcntl
import inspect
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

from smartheat_host import bundles, firstboot, updater

COMPOSE = ('services:\n  zigbee2mqtt:\n    image: koenkk/zigbee2mqtt@sha256:' + "a" * 64 +
           '\n    devices: ["/dev/zigbee:/dev/zigbee"]\n')
FIXTURE_BUNDLE = Path(__file__).parent / "fixtures" / "bundle"
ARCHIV_A, ARCHIV_B = "a" * 64, "b" * 64  # Archive heissen nach der SHA-256 ihres Inhalts


class FakeCompose:
    def __init__(self, fail=False):
        self.ups, self.fail, self.gehalten = [], fail, False
        self.up_unter_sperre = []
        self.dienste = []  # je `up` die Dienstliste (None = alle)
        self.fehlende_images = set()  # Images, die der Docker des Geraets nicht kennt
        self.geprueft = []

    def has_image(self, ref):
        self.geprueft.append(ref)
        return ref not in self.fehlende_images

    @contextlib.contextmanager
    def sperre(self):
        self.gehalten = True
        try:
            yield
        finally:
            self.gehalten = False

    def up(self, version, dienste=None):
        self.ups.append(version)
        self.dienste.append(dienste)
        self.up_unter_sperre.append(self.gehalten)
        if self.fail:
            raise bundles.ComposeError("boom")


@pytest.fixture
def root(tmp_path):
    bundles.BundleStore(tmp_path / "daten").install(
        "0.3.0", {"docker-compose.yml": COMPOSE.encode(), "mosquitto.conf": b""})
    updater.State(current="0.3.0").save(tmp_path / "daten" / "updater" / "state.json")
    return tmp_path / "daten"


@pytest.fixture
def werkein(tmp_path):
    """Die Werkseinstellung im Image: zwei Container-Archive."""
    ordner = tmp_path / "werkseinstellung"
    (ordner / "images").mkdir(parents=True)
    for digest in (ARCHIV_A, ARCHIV_B):
        (ordner / "images" / f"{digest}.tar").write_bytes(b"x")
    return ordner


def _lauf(root, compose, werkein, **kwargs):
    kwargs.setdefault("path_exists", lambda p: True)
    kwargs.setdefault("load", lambda p: None)
    kwargs.setdefault("adapter", lambda: None)
    return firstboot.run(root, compose, werkein, **kwargs)


def _merker(root):
    ordner = root / "host" / "geladen"
    return sorted(p.name for p in ordner.iterdir()) if ordner.is_dir() else []


def test_loads_starts_and_keeps_the_archives(root, werkein):
    loaded, compose = [], FakeCompose()
    assert _lauf(root, compose, werkein, load=lambda path: loaded.append(path.name)) == 0
    assert loaded == [f"{ARCHIV_A}.tar", f"{ARCHIV_B}.tar"] and compose.ups == ["0.3.0"]
    assert sorted(p.name for p in (werkein / "images").iterdir()) == [f"{ARCHIV_A}.tar", f"{ARCHIV_B}.tar"]
    assert _merker(root) == [ARCHIV_A, ARCHIV_B]


def test_the_bundle_is_started_under_the_compose_lock(root, werkein):
    compose = FakeCompose()
    assert _lauf(root, compose, werkein) == 0
    assert compose.ups == ["0.3.0"] and compose.up_unter_sperre == [True] and compose.gehalten is False


def test_every_start_starts_the_bundle_but_each_archive_is_loaded_only_once(root, werkein):
    """GPC31: jeder Start ruft compose.up(current); je Archiv-Digest laedt er einmal (Merker unter host/geladen/)."""
    loaded, compose = [], FakeCompose()
    for _ in range(3):
        assert _lauf(root, compose, werkein, load=lambda path: loaded.append(path.name)) == 0
    assert loaded == [f"{ARCHIV_A}.tar", f"{ARCHIV_B}.tar"]
    assert compose.ups == ["0.3.0"] * 3


def test_a_new_archive_in_a_new_system_is_loaded_and_the_known_ones_are_not(root, werkein):
    loaded = []
    _lauf(root, FakeCompose(), werkein, load=lambda path: loaded.append(path.stem))
    neu = "c" * 64
    (werkein / "images" / f"{neu}.tar").write_bytes(b"y")
    loaded.clear()
    _lauf(root, FakeCompose(), werkein, load=lambda path: loaded.append(path.stem))
    assert loaded == [neu] and _merker(root) == [ARCHIV_A, ARCHIV_B, neu]


def test_a_marker_is_only_written_after_a_successful_load(root, werkein):
    def zweites_scheitert(path):
        if path.stem == ARCHIV_B:
            raise bundles.LoadError(path.name)
    compose = FakeCompose()
    with pytest.raises(bundles.LoadError):
        _lauf(root, compose, werkein, load=zweites_scheitert)
    assert _merker(root) == [ARCHIV_A] and compose.ups == []
    assert sorted(p.name for p in (werkein / "images").iterdir()) == [f"{ARCHIV_A}.tar", f"{ARCHIV_B}.tar"]
    loaded = []  # der naechste Versuch holt nur nach, was fehlt
    _lauf(root, compose, werkein, load=lambda path: loaded.append(path.stem))
    assert loaded == [ARCHIV_B] and compose.ups == ["0.3.0"]


IMAGE = "koenkk/zigbee2mqtt@sha256:" + "a" * 64


def test_ein_fehlendes_image_ignoriert_die_merker_und_laedt_alle_archive_neu(root, werkein):
    """P-0003: Merker standen, der Docker-Speicher war leer. Fehlt ein Image der Compose-Datei, gelten die Merker nicht."""
    _lauf(root, FakeCompose(), werkein)
    assert _merker(root) == [ARCHIV_A, ARCHIV_B]
    compose, geladen = FakeCompose(), []
    compose.fehlende_images = {IMAGE}

    def laden(path):
        geladen.append(path.stem)
        compose.fehlende_images.clear()
    assert _lauf(root, compose, werkein, load=laden) == 0
    assert geladen == [ARCHIV_A, ARCHIV_B] and _merker(root) == [ARCHIV_A, ARCHIV_B] and compose.ups == ["0.3.0"]


def test_ein_abbruch_beim_laden_laesst_keinen_merker_fuer_dieses_archiv(root, werkein):
    def zweites_bricht_ab(path):
        if path.stem == ARCHIV_B:
            raise RuntimeError("Strom weg")
    compose = FakeCompose()
    with pytest.raises(RuntimeError):
        _lauf(root, compose, werkein, load=zweites_bricht_ab)
    assert _merker(root) == [ARCHIV_A] and compose.ups == []


def test_fehlt_das_image_nach_dem_laden_weiter_gibt_es_keinen_merker_und_exit_1_ohne_up(root, werkein, caplog):
    compose = FakeCompose()
    compose.fehlende_images = {IMAGE}
    with caplog.at_level(logging.ERROR):
        assert _lauf(root, compose, werkein) == 1
    assert _merker(root) == [] and compose.ups == []
    assert f"FEHLER: Container-Images fehlen nach dem Laden der Archive: {IMAGE}" in caplog.text


def test_sind_alle_images_da_wird_nichts_geladen_und_gestartet(root, werkein):
    _lauf(root, FakeCompose(), werkein)
    compose, geladen = FakeCompose(), []
    assert _lauf(root, compose, werkein, load=lambda path: geladen.append(path.stem)) == 0
    assert geladen == [] and compose.ups == ["0.3.0"] and IMAGE in compose.geprueft


def test_files_in_the_archive_folder_that_are_no_digest_archives_are_skipped_with_a_warning(root, werkein, caplog):
    for name in ("README", "01.tar", ("A" * 64) + ".tar", ("a" * 63) + ".tar", ("a" * 64) + ".tar.part"):
        (werkein / "images" / name).write_bytes(b"x")
    (werkein / "images" / ("d" * 64 + ".tar")).mkdir()  # ein Ordner mit dem Namen eines Archivs
    loaded = []
    with caplog.at_level(logging.WARNING):
        assert _lauf(root, FakeCompose(), werkein, load=lambda path: loaded.append(path.name)) == 0
    assert loaded == [f"{ARCHIV_A}.tar", f"{ARCHIV_B}.tar"]
    uebergangen = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(uebergangen) == 6
    assert any("README" in text for text in uebergangen)


def test_without_an_archive_folder_the_bundle_is_still_started(root, tmp_path):
    compose = FakeCompose()
    assert _lauf(root, compose, tmp_path / "gibt-es-nicht") == 0 and compose.ups == ["0.3.0"]


COMPOSE_VOLL = (
    "services:\n  init:\n    image: gateway@sha256:" + "b" * 64 + "\n  runtime:\n    image: gateway@sha256:" + "b" * 64 +
    "\n  mosquitto:\n    image: eclipse-mosquitto@sha256:" + "c" * 64 + "\n  zigbee2mqtt:\n    image: koenkk/zigbee2mqtt@sha256:" +
    "a" * 64 + '\n    devices: ["/dev/zigbee:/dev/zigbee"]\n')
OHNE_Z2M = ("init", "runtime", "mosquitto")


@pytest.fixture
def root_voll(tmp_path):
    """Bundle mit allen Diensten des Gateways; zigbee2mqtt traegt das Geraet /dev/zigbee."""
    wurzel = tmp_path / "voll"
    bundles.BundleStore(wurzel).install("0.3.0", {"docker-compose.yml": COMPOSE_VOLL.encode(), "mosquitto.conf": b""})
    updater.State(current="0.3.0").save(wurzel / "updater" / "state.json")
    return wurzel


def test_ohne_stick_wird_geladen_alles_ausser_zigbee2mqtt_gestartet_und_mit_exit_0_beendet(root_voll, werkein):
    loaded, compose = [], FakeCompose()
    code = _lauf(root_voll, compose, werkein, load=lambda p: loaded.append(p.stem), path_exists=lambda p: False)
    assert code == 0
    assert loaded == [ARCHIV_A, ARCHIV_B] and len(_merker(root_voll)) == 2
    assert compose.ups == ["0.3.0"] and compose.dienste == [OHNE_Z2M] and compose.up_unter_sperre == [True]
    assert not (root_voll / "host" / "zigbee_adapter").exists()


def test_ohne_stick_prueft_das_geraet_erst_nach_dem_laden_und_der_imagepruefung(root_voll, werkein):
    compose = FakeCompose()
    compose.fehlende_images = {"koenkk/zigbee2mqtt@sha256:" + "a" * 64}
    assert _lauf(root_voll, compose, werkein, path_exists=lambda p: False) == 1  # Images fehlen: wie mit Stick, ohne up
    assert compose.ups == [] and _merker(root_voll) == []


def test_mit_stick_startet_das_ganze_bundle_und_schreibt_den_adapter_vor_dem_start(root_voll, werkein):
    gesehen = []

    class Pruefend(FakeCompose):
        def up(self, version, dienste=None):
            gesehen.append((root_voll / "host" / "zigbee_adapter").read_text())
            super().up(version, dienste)

    compose = Pruefend()
    assert _lauf(root_voll, compose, werkein, adapter=lambda: "zstack") == 0
    assert compose.ups == ["0.3.0"] and compose.dienste == [None] and gesehen == ["zstack\n"]


def test_ohne_lesbaren_adapter_bleibt_die_adapterdatei_unberuehrt(root_voll, werkein):
    (root_voll / "host").mkdir(exist_ok=True)
    (root_voll / "host" / "zigbee_adapter").write_text("ember\n")
    assert _lauf(root_voll, FakeCompose(), werkein, adapter=lambda: None) == 0
    assert (root_voll / "host" / "zigbee_adapter").read_text() == "ember\n"


def test_open_updater_job_only_loads(root, werkein):
    updater.State(current="0.3.0", in_progress={"version": "0.3.1", "previous": "0.3.0", "since": 1.0}).save(
        root / "updater" / "state.json")
    compose, loaded = FakeCompose(), []
    assert _lauf(root, compose, werkein, load=lambda p: loaded.append(p.stem), path_exists=lambda p: False) == 0
    assert loaded == [ARCHIV_A, ARCHIV_B] and compose.ups == []


SYSTEM_AUFTRAG = {"version": "0.3.1", "phase": "installiere", "slot_alt": "A", "seit": None, "grund": None, "ablehnen": None}


def test_firstboot_startet_nichts_bei_offenem_systemauftrag(root, werkein):
    """Ein offener Systemwechsel (Phase `installiere`, noch ohne in_progress) gehoert dem Updater: der Start laedt nur."""
    updater.State(current="0.3.0", system=dict(SYSTEM_AUFTRAG)).save(root / "updater" / "state.json")
    compose, loaded = FakeCompose(), []
    assert _lauf(root, compose, werkein, load=lambda p: loaded.append(p.stem), path_exists=lambda p: False) == 0
    assert loaded == [ARCHIV_A, ARCHIV_B] and compose.ups == []


def test_firstboot_startet_nichts_wenn_der_systemauftrag_waehrend_des_ladens_beginnt(root, werkein):
    """Wie der Auftrag mit in_progress: eroeffnet der Updater den Systemwechsel erst waehrend des Ladens, startet der
    Start danach nichts."""
    def laden(archiv):
        updater.State(current="0.3.0", system=dict(SYSTEM_AUFTRAG)).save(root / "updater" / "state.json")

    compose = FakeCompose()
    assert _lauf(root, compose, werkein, load=laden) == 0
    assert compose.ups == []


def test_without_current_bundle_only_loads(root, werkein):
    updater.State().save(root / "updater" / "state.json")
    loaded, compose = [], FakeCompose()
    assert _lauf(root, compose, werkein, load=lambda p: loaded.append(p.stem), path_exists=lambda p: False) == 0
    assert loaded == [ARCHIV_A, ARCHIV_B] and compose.ups == []


def test_failures_keep_the_archives_and_start_nothing(root, werkein):
    def broken(path):
        raise bundles.LoadError(path.name)
    with pytest.raises(bundles.LoadError):
        _lauf(root, FakeCompose(), werkein, load=broken)
    with pytest.raises(bundles.ComposeError):
        _lauf(root, FakeCompose(fail=True), werkein)
    assert len(list((werkein / "images").iterdir())) == 2


def test_updater_job_opened_while_loading_wins_over_the_start(root, werkein):
    compose = FakeCompose()

    def load_while_updater_takes_over(path):
        updater.State(current="0.3.0", in_progress={"version": "0.3.1", "previous": "0.3.0", "since": 1.0}).save(
            root / "updater" / "state.json")
    assert _lauf(root, compose, werkein, load=load_while_updater_takes_over) == 0
    assert compose.ups == []


def test_current_switched_while_loading_is_not_started_again(root, werkein):
    compose = FakeCompose()

    def load_while_updater_switches(path):
        updater.State(current="0.3.1", previous="0.3.0").save(root / "updater" / "state.json")
    assert _lauf(root, compose, werkein, load=load_while_updater_switches) == 0
    assert compose.ups == []


def test_the_start_loads_with_the_docker_load_of_the_bundles_module():
    """Ein `docker load` mit Frist fuer den Start und den Updater (bundles.docker_load); firstboot hat keine eigene."""
    assert inspect.signature(firstboot.run).parameters["load"].default is bundles.docker_load
    assert not hasattr(firstboot, "docker_load") and not hasattr(firstboot, "LoadError")


def test_a_hanging_docker_load_fails_the_start_and_leaves_no_marker(root, werkein, monkeypatch):
    def hanging(cmd, **kw):
        assert kw["timeout"] == bundles.LOAD_TIMEOUT_SECONDS == 600
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(bundles.subprocess, "run", hanging)
    compose = FakeCompose()
    with pytest.raises(bundles.LoadError, match="Frist"):
        firstboot.run(root, compose, werkein, path_exists=lambda p: True)
    assert compose.ups == [] and _merker(root) == []


def test_run_defaults_to_the_werkseinstellung_of_the_image():
    assert inspect.signature(firstboot.run).parameters["werkseinstellung"].default == Path("/opt/smartheat/werkseinstellung")
    assert str(firstboot.WERKSEINSTELLUNG) == "/opt/smartheat/werkseinstellung"


# --- zigbee (Nachstart per udev) ----------------------------------------------------------------------------------


def _zigbee(root, compose, adapter="ember"):
    return firstboot.zigbee(root, compose, adapter=lambda: adapter, path_exists=lambda p: True)


def test_zigbee_startet_mit_images_init_und_zigbee2mqtt_unter_der_sperre_und_schreibt_den_adapter(root_voll):
    compose = FakeCompose()
    assert _zigbee(root_voll, compose, "zstack") == 0
    assert compose.ups == ["0.3.0"] and compose.dienste == [("init", "zigbee2mqtt")] and compose.up_unter_sperre == [True]
    assert (root_voll / "host" / "zigbee_adapter").read_text() == "zstack\n"


def test_zigbee_ohne_images_tut_nichts_und_endet_mit_exit_0(root_voll):
    compose = FakeCompose()
    compose.fehlende_images = {"gateway@sha256:" + "b" * 64}
    assert _zigbee(root_voll, compose) == 0
    assert compose.ups == [] and not (root_voll / "host" / "zigbee_adapter").exists()


def test_zigbee_ohne_bundle_tut_nichts_und_endet_mit_exit_0(root_voll):
    compose = FakeCompose()
    updater.State(current=None).save(root_voll / "updater" / "state.json")
    assert _zigbee(root_voll, compose) == 0 and compose.ups == []
    updater.State(current="9.9.9").save(root_voll / "updater" / "state.json")  # Bundle nicht abgelegt
    assert _zigbee(root_voll, compose) == 0 and compose.ups == []


def test_zigbee_mit_offenem_updater_auftrag_tut_nichts_und_endet_mit_exit_0(root_voll):
    compose = FakeCompose()
    updater.State(current="0.3.0", in_progress={"version": "0.3.1", "previous": "0.3.0", "since": 1.0}).save(
        root_voll / "updater" / "state.json")
    assert _zigbee(root_voll, compose) == 0 and compose.ups == []
    updater.State(current="0.3.0", system=SYSTEM_AUFTRAG).save(root_voll / "updater" / "state.json")
    assert _zigbee(root_voll, compose) == 0 and compose.ups == []
    assert not (root_voll / "host" / "zigbee_adapter").exists()


def test_zigbee_ohne_lesbaren_adapter_startet_trotzdem_und_laesst_die_datei_stehen(root_voll):
    compose = FakeCompose()
    assert firstboot.zigbee(root_voll, compose, adapter=lambda: None, path_exists=lambda p: True) == 0
    assert compose.dienste == [("init", "zigbee2mqtt")] and not (root_voll / "host" / "zigbee_adapter").exists()


@pytest.mark.parametrize("ausgabe, erwartet", [
    ("DEVNAME=/dev/ttyUSB0\nSMARTHEAT_ZIGBEE_ADAPTER=ember\nID_MODEL=x\n", "ember"),
    ("SMARTHEAT_ZIGBEE_ADAPTER=zstack\n", "zstack"),
    ("DEVNAME=/dev/ttyUSB0\n", None),
    ("SMARTHEAT_ZIGBEE_ADAPTER=ember; rm -rf /\n", None),
    ("SMARTHEAT_ZIGBEE_ADAPTER=\n", None),
])
def test_der_adapter_kommt_aus_den_udev_eigenschaften_des_geraets(ausgabe, erwartet):
    aufrufe = []

    def lauf(cmd, **kw):
        aufrufe.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, ausgabe, "")
    assert firstboot.zigbee_adapter(run=lauf) == erwartet
    assert aufrufe == [["udevadm", "info", "-q", "property", "-n", "/dev/zigbee"]]


def test_ein_scheiternder_udevadm_liefert_keinen_adapter():
    assert firstboot.zigbee_adapter(run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "x")) is None

    def fehlt(cmd, **kw):
        raise FileNotFoundError("udevadm")
    assert firstboot.zigbee_adapter(run=fehlt) is None


def test_main_zigbee_ruft_den_nachstart_und_bildet_fehler_auf_exit_1_ab(root, monkeypatch):
    monkeypatch.setenv("SHG_ROOT", str(root))
    monkeypatch.setattr(firstboot, "zigbee", lambda wurzel, compose: 0)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["zigbee"])
    assert stop.value.code == 0

    def kaputt(wurzel, compose):
        raise bundles.ComposeError("boom")
    monkeypatch.setattr(firstboot, "zigbee", kaputt)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["zigbee"])
    assert stop.value.code == 1


# --- main ---------------------------------------------------------------------------------------------------------


def test_main_start_maps_failures_to_exit_code_1(root, monkeypatch):
    monkeypatch.setenv("SHG_ROOT", str(root))

    def broken(*args, **kwargs):
        raise bundles.LoadError("boom")
    monkeypatch.setattr(firstboot, "run", broken)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["start"])
    assert stop.value.code == 1


def test_main_starts_the_bundle_in_the_project_smartheat_whatever_the_environment_says(root, monkeypatch):
    """Der Projektname ist `bundles.COMPOSE_PROJECT` (install.sh startet mit `-p smartheat`); `SHG_COMPOSE_PROJECT`
    aus der Umgebung gilt nicht mehr."""
    monkeypatch.setenv("SHG_ROOT", str(root))
    monkeypatch.setenv("SHG_COMPOSE_PROJECT", "anders")
    seen = []
    monkeypatch.setattr(firstboot, "run", lambda wurzel, compose: seen.append(compose) or 0)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["start"])
    assert stop.value.code == 0
    command = seen[0]._command("0.3.0")
    assert command[command.index("-p") + 1] == bundles.COMPOSE_PROJECT == "smartheat"


@pytest.mark.parametrize("argv", [[], ["stop"], ["start", "ablage"], ["ablage", "x"]])
def test_main_knows_only_ablage_and_start(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        firstboot.main(argv)
    assert stop.value.code == 2 and "ablage|start|zigbee|heilen" in capsys.readouterr().err


def test_main_ablage_gleicht_die_ordner_an_und_legt_die_werkseinstellung_an(root, monkeypatch):
    monkeypatch.setenv("SHG_ROOT", str(root))
    aufrufe = []
    monkeypatch.setattr(firstboot, "ordner_angleichen", lambda wurzel: aufrufe.append(("ordner", wurzel)))
    monkeypatch.setattr(firstboot, "anlegen", lambda wurzel: aufrufe.append(("anlegen", wurzel)) or True)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["ablage"])
    assert stop.value.code == 0 and aufrufe == [("ordner", root), ("anlegen", root)]  # erst die Ordner, dann der Zustand


@pytest.mark.parametrize("fehler", [firstboot.AblageFehler("bus ist ein Symlink"), bundles.ManifestError("kaputt"),
                                    PermissionError("nein")])
def test_main_ablage_maps_failures_to_exit_code_1_and_logs_the_cause(root, monkeypatch, caplog, fehler):
    monkeypatch.setenv("SHG_ROOT", str(root))

    def kaputt(wurzel):
        raise fehler
    monkeypatch.setattr(firstboot, "ordner_angleichen", kaputt)
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as stop:
        firstboot.main(["ablage"])
    assert stop.value.code == 1
    assert any(str(fehler) in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


# --- anlegen ------------------------------------------------------------------------------------------------------


@pytest.fixture
def werkbundle(tmp_path):
    """Werkseinstellung mit dem ersten Bundle (Fixture-Bundle 0.2.0, plus Signatur) und der state.json-Vorlage."""
    ordner = tmp_path / "werkseinstellung"
    shutil.copytree(FIXTURE_BUNDLE, ordner / "bundle")
    (ordner / "bundle" / "manifest.json.sig").write_text('{"format": "smartheat-kette-1"}')
    vorlage = {"current": "0.2.0", "in_progress": None, "previous": None, "rejected": [],
               "zertifikat_untergrenze": "2026-03-01T00:00:00+00:00"}
    (ordner / "state.json").write_text(json.dumps(vorlage))
    return ordner


def test_anlegen_legt_das_erste_bundle_und_den_zustand_an(tmp_path, werkbundle):
    root = tmp_path / "daten"
    (root / "updater").mkdir(parents=True)
    assert firstboot.anlegen(root, werkbundle) is True
    for name in ("docker-compose.yml", "mosquitto.conf", "manifest.json", "manifest.json.sig"):
        assert (root / "bundles" / "0.2.0" / name).read_bytes() == (werkbundle / "bundle" / name).read_bytes(), name
    state = root / "updater" / "state.json"
    assert state.read_bytes() == (werkbundle / "state.json").read_bytes()
    assert (state.stat().st_mode & 0o777) == 0o644
    geladen = updater.State.load(state)
    assert geladen.current == "0.2.0" and geladen.zertifikat_untergrenze == "2026-03-01T00:00:00+00:00"
    assert bundles.BundleStore(root).exists("0.2.0")


def test_anlegen_legt_fehlende_ordner_an_und_braucht_keine_signatur(tmp_path, werkbundle):
    (werkbundle / "bundle" / "manifest.json.sig").unlink()
    root = tmp_path / "daten"
    assert firstboot.anlegen(root, werkbundle) is True
    assert not (root / "bundles" / "0.2.0" / "manifest.json.sig").exists()
    assert (root / "updater" / "state.json").is_file()


def test_anlegen_laesst_einen_bestehenden_stand_stehen(tmp_path, werkbundle):
    root = tmp_path / "daten"
    firstboot.anlegen(root, werkbundle)
    updater.State(current="0.4.0", previous="0.2.0").save(root / "updater" / "state.json")  # der Updater hat gearbeitet
    (root / "bundles" / "0.2.0" / "mosquitto.conf").write_text("geaendert")
    assert firstboot.anlegen(root, werkbundle) is False
    assert updater.State.load(root / "updater" / "state.json").current == "0.4.0"
    assert (root / "bundles" / "0.2.0" / "mosquitto.conf").read_text() == "geaendert"


@pytest.mark.parametrize("inhalt", ["", "{", "kaputt"])
def test_anlegen_ueberschreibt_auch_keinen_kaputten_zustand(tmp_path, werkbundle, inhalt):
    root = tmp_path / "daten"
    (root / "updater").mkdir(parents=True)
    (root / "updater" / "state.json").write_text(inhalt)
    assert firstboot.anlegen(root, werkbundle) is False
    assert (root / "updater" / "state.json").read_text() == inhalt and not (root / "bundles").exists()


def test_anlegen_ohne_werkseinstellung_tut_nichts(tmp_path, caplog):
    root = tmp_path / "daten"
    with caplog.at_level(logging.WARNING):
        assert firstboot.anlegen(root, tmp_path / "gibt-es-nicht") is False
    assert not (root / "updater" / "state.json").exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("fehlt", ["bundle", "state.json"])
def test_anlegen_mit_unvollstaendiger_werkseinstellung_tut_nichts(tmp_path, werkbundle, fehlt):
    ziel = werkbundle / fehlt
    shutil.rmtree(ziel) if ziel.is_dir() else ziel.unlink()
    root = tmp_path / "daten"
    assert firstboot.anlegen(root, werkbundle) is False
    assert not (root / "updater" / "state.json").exists() and not (root / "bundles").exists()


def test_anlegen_lehnt_eine_vorlage_mit_anderer_version_ab_und_legt_nichts_an(tmp_path, werkbundle):
    (werkbundle / "state.json").write_text('{"current": "0.9.9"}')
    root = tmp_path / "daten"
    with pytest.raises(firstboot.AblageFehler, match="0.2.0"):
        firstboot.anlegen(root, werkbundle)
    assert not (root / "updater" / "state.json").exists() and not (root / "bundles").exists()


def test_anlegen_lehnt_eine_kaputte_vorlage_ab(tmp_path, werkbundle):
    (werkbundle / "state.json").write_text("kaputt")
    with pytest.raises(firstboot.AblageFehler):
        firstboot.anlegen(tmp_path / "daten", werkbundle)


def test_anlegen_lehnt_ein_kaputtes_manifest_ab_und_legt_nichts_an(tmp_path, werkbundle):
    (werkbundle / "bundle" / "manifest.json").write_text('{"version": "0.2.0"}')
    root = tmp_path / "daten"
    with pytest.raises(bundles.ManifestError):
        firstboot.anlegen(root, werkbundle)
    assert not (root / "updater" / "state.json").exists() and not (root / "bundles").exists()


def test_anlegen_holt_nach_einem_abbruch_vor_dem_zustand_alles_nach(tmp_path, werkbundle, monkeypatch):
    """Der Zustand kommt zuletzt: bricht der Strom nach dem Bundle ab, fehlt state.json und der naechste Start legt an."""
    root = tmp_path / "daten"
    echt = firstboot.dateien.schreiben

    def bricht_ab(*args, **kwargs):
        raise OSError("Strom weg")
    monkeypatch.setattr(firstboot.dateien, "schreiben", bricht_ab)
    with pytest.raises(OSError):
        firstboot.anlegen(root, werkbundle)
    assert bundles.BundleStore(root).exists("0.2.0") and not (root / "updater" / "state.json").exists()
    monkeypatch.setattr(firstboot.dateien, "schreiben", echt)
    assert firstboot.anlegen(root, werkbundle) is True
    assert (root / "updater" / "state.json").is_file()


# --- ordner_angleichen --------------------------------------------------------------------------------------------

ERWARTET = {
    ".": (0o755, 0, 0),
    "data": (0o755, 1000, 1000),
    "zigbee2mqtt": (0o700, 1000, 1000),
    "bus": (0o700, 1000, 1000),
    "bus/mosquitto": (0o700, 1000, 1000),
    "bus/mosquitto-daten": (0o700, 1000, 1000),
    "bus/credentials": (0o700, 1000, 1000),
    "bus/credentials/runtime": (0o700, 1000, 1000),
    "bus/credentials/zigbee2mqtt": (0o700, 1000, 1000),
    "host": (0o755, 0, 0),
    "host/geladen": (0o755, 0, 0),
    "host/wlan": (0o755, 0, 0),
    "bundles": (0o755, 0, 0),
    "updater": (0o755, 0, 0),
}


class Besitzer:
    """Ersatz fuer os.fchown (die Tests laufen ohne root): merkt sich je Ordner (Inode) den verlangten Besitzer."""

    def __init__(self):
        self.gesetzt: dict[int, tuple[int, int]] = {}

    def __call__(self, fd, uid, gid):
        self.gesetzt[os.fstat(fd).st_ino] = (uid, gid)

    def von(self, pfad: Path):
        return self.gesetzt.get(pfad.stat().st_ino)


def _stand(root: Path, besitzer: Besitzer) -> dict[str, tuple[int, int, int]]:
    stand = {}
    for rel in ERWARTET:
        pfad = root if rel == "." else root / rel
        if pfad.is_dir():
            uid, gid = besitzer.von(pfad) or (None, None)
            stand[rel] = (stat.S_IMODE(pfad.stat().st_mode), uid, gid)
    return stand


def test_ordner_angleichen_legt_alles_mit_modus_und_besitzer_an(tmp_path):
    root, besitzer = tmp_path / "daten", Besitzer()
    firstboot.ordner_angleichen(root, fchown=besitzer)
    assert _stand(root, besitzer) == ERWARTET


def test_die_tabelle_deckt_die_ordner_des_alten_installers_und_mosquitto_daten(tmp_path):
    assert {rel or "." for rel, *_ in firstboot.ORDNER} == set(ERWARTET)


def test_ordner_angleichen_setzt_falsche_modi_neu_und_laesst_den_inhalt_stehen(tmp_path):
    root, besitzer = tmp_path / "daten", Besitzer()
    firstboot.ordner_angleichen(root, fchown=besitzer)
    for rel in ("bus", "bus/credentials/runtime", "data", "host", "."):
        (root if rel == "." else root / rel).chmod(0o777)
    (root / "data" / "geraet.json").write_text("bleibt")
    (root / "archive").mkdir()
    (root / "archive" / "x").write_text("fremd")
    (root / "archive").chmod(0o711)
    firstboot.ordner_angleichen(root, fchown=besitzer)
    assert _stand(root, besitzer) == ERWARTET
    assert (root / "data" / "geraet.json").read_text() == "bleibt"
    assert stat.S_IMODE((root / "archive").stat().st_mode) == 0o711 and (root / "archive" / "x").read_text() == "fremd"


def test_ordner_angleichen_setzt_den_besitzer_auch_bei_vorhandenen_ordnern_neu(tmp_path):
    root = tmp_path / "daten"
    firstboot.ordner_angleichen(root, fchown=Besitzer())
    frisch = Besitzer()
    firstboot.ordner_angleichen(root, fchown=frisch)
    assert _stand(root, frisch) == ERWARTET  # jeder Ordner wurde (wieder) auf den Besitzer gesetzt


def test_ordner_angleichen_ist_idempotent(tmp_path):
    root, besitzer = tmp_path / "daten", Besitzer()
    firstboot.ordner_angleichen(root, fchown=besitzer)
    erste = {p: (p.stat().st_mtime_ns, stat.S_IMODE(p.stat().st_mode)) for p in [root, *root.rglob("*")]}
    firstboot.ordner_angleichen(root, fchown=besitzer)
    zweite = {p: (p.stat().st_mtime_ns, stat.S_IMODE(p.stat().st_mode)) for p in [root, *root.rglob("*")]}
    assert erste == zweite and _stand(root, besitzer) == ERWARTET


CONTAINER_ORDNER = ["bus", "bus/credentials", "bus/credentials/runtime", "bus/mosquitto-daten", "data", "zigbee2mqtt"]
ROOT_ORDNER = ["host", "host/geladen", "host/wlan", "updater", "bundles"]


def _symlink_statt_ordner(tmp_path, rel):
    root, besitzer = tmp_path / "daten", Besitzer()
    firstboot.ordner_angleichen(root, fchown=besitzer)
    ziel = tmp_path / "fremd"
    ziel.mkdir()
    ziel.chmod(0o755)
    (ziel / "datei").write_text("keep")
    opfer = root / rel
    shutil.rmtree(opfer)
    opfer.symlink_to(ziel)
    (root / ("host" if rel == "bundles" else "bundles")).chmod(0o777)  # ein anderer, der trotzdem angeglichen werden muss
    return root, ziel, opfer


@pytest.mark.parametrize("rel", CONTAINER_ORDNER)
def test_ein_untergeschobener_symlink_im_container_bereich_wird_gemeldet_aber_blockiert_nichts(tmp_path, rel, caplog):
    """Der Container (uid 1000) schreibt diese Ordner und kann einen Symlink hinlegen. Das darf den Updater und die Ablage
    nicht blockieren: ERROR mit dem Pfad, der Symlink wird nicht angefasst, der Rest wird angeglichen, kein Fehler."""
    root, ziel, opfer = _symlink_statt_ordner(tmp_path, rel)
    frisch = Besitzer()
    with caplog.at_level(logging.ERROR):
        firstboot.ordner_angleichen(root, fchown=frisch)  # wirft nicht
    fehler = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(fehler) >= 1 and all("Symlink" in text for text in fehler) and any(rel in text for text in fehler)
    assert all(str(ziel) not in text and "keep" not in text for text in fehler)  # nur der Pfad, kein Inhalt
    assert stat.S_IMODE(ziel.stat().st_mode) == 0o755 and frisch.von(ziel) is None
    assert (ziel / "datei").read_text() == "keep" and opfer.is_symlink()
    assert stat.S_IMODE((root / "bundles").stat().st_mode) == 0o755


@pytest.mark.parametrize("rel", CONTAINER_ORDNER)
def test_eine_untergeschobene_datei_im_container_bereich_wird_gemeldet_aber_blockiert_nichts(tmp_path, rel, caplog):
    root = tmp_path / "daten"
    firstboot.ordner_angleichen(root, fchown=Besitzer())
    shutil.rmtree(root / rel)
    (root / rel).write_text("datei")
    (root / "updater").chmod(0o777)
    with caplog.at_level(logging.ERROR):
        firstboot.ordner_angleichen(root, fchown=Besitzer())
    assert any(rel in r.getMessage() and "kein Ordner" in r.getMessage() for r in caplog.records)
    assert (root / rel).read_text() == "datei" and stat.S_IMODE((root / "updater").stat().st_mode) == 0o755


@pytest.mark.parametrize("rel", ROOT_ORDNER)
def test_ein_symlink_in_einem_root_ordner_ist_ein_harter_fehler_der_rest_wird_angeglichen(tmp_path, rel):
    """updater/, bundles/ und host/ gehoeren root; ein Symlink dort kann nicht vom Container kommen und der Zustand des
    Geraets ist nicht mehr zu trauen."""
    root, ziel, opfer = _symlink_statt_ordner(tmp_path, rel)
    frisch = Besitzer()
    with pytest.raises(firstboot.AblageFehler, match="Symlink") as fehler:
        firstboot.ordner_angleichen(root, fchown=frisch)
    assert opfer.name in str(fehler.value)
    assert stat.S_IMODE(ziel.stat().st_mode) == 0o755 and frisch.von(ziel) is None
    assert (ziel / "datei").read_text() == "keep" and opfer.is_symlink()
    anderer = root / ("host" if rel == "bundles" else "bundles")
    assert stat.S_IMODE(anderer.stat().st_mode) == 0o755


def test_ein_symlink_auf_dem_weg_wird_nicht_durchschritten(tmp_path, caplog):
    """bus ist ein Symlink: bus/mosquitto darf weder durch ihn angelegt noch angeglichen werden."""
    root = tmp_path / "daten"
    root.mkdir()
    ziel = tmp_path / "fremd"
    ziel.mkdir()
    (root / "bus").symlink_to(ziel)
    besitzer = Besitzer()
    with caplog.at_level(logging.ERROR):
        firstboot.ordner_angleichen(root, fchown=besitzer)
    assert list(ziel.iterdir()) == [] and besitzer.von(ziel) is None
    assert sum("Symlink" in r.getMessage() for r in caplog.records) == 6  # bus und die fuenf Ordner darunter


def test_ein_symlink_als_wurzel_wird_abgelehnt(tmp_path):
    echt = tmp_path / "echt"
    echt.mkdir()
    echt.chmod(0o700)
    link = tmp_path / "daten"
    link.symlink_to(echt)
    besitzer = Besitzer()
    with pytest.raises(firstboot.AblageFehler, match="Symlink"):
        firstboot.ordner_angleichen(link, fchown=besitzer)
    assert stat.S_IMODE(echt.stat().st_mode) == 0o700 and list(echt.iterdir()) == []


def test_mehrere_verstoesse_in_root_ordnern_werden_zusammen_gemeldet(tmp_path, caplog):
    root = tmp_path / "daten"
    root.mkdir()
    (root / "data").symlink_to(tmp_path)  # Container-Bereich: nur ERROR im Protokoll
    (root / "host").write_text("datei")
    (root / "updater").symlink_to(tmp_path)
    with caplog.at_level(logging.ERROR), pytest.raises(firstboot.AblageFehler) as fehler:
        firstboot.ordner_angleichen(root, fchown=Besitzer())
    assert "host" in str(fehler.value) and "updater" in str(fehler.value) and "data" not in str(fehler.value)
    assert (root / "bundles").is_dir()  # der Rest wurde trotzdem angelegt
    assert any("data" in r.getMessage() for r in caplog.records)


def test_ordner_angleichen_nutzt_standardmaessig_os_fchown():
    assert inspect.signature(firstboot.ordner_angleichen).parameters["fchown"].default is os.fchown


# --- Compose-Sperre ------------------------------------------------------------------------------------------------


def _runner(root, aufrufe):
    def lauf(cmd, **kw):
        if "-f" in cmd:  # nur die Compose-Aufrufe zaehlen; `docker image inspect` (has_image) kennt das Image
            aufrufe.append(cmd[cmd.index("-f") + 2:])
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return bundles.ComposeRunner(root, run=lauf)


def test_up_wartet_auf_die_sperre_eines_anderen_prozesses(root):
    """Updater und Erststart sind zwei Prozesse mit je einem Runner: ein `up` laeuft erst, wenn der andere die Sperre loest."""
    aufrufe = []
    halter, anderer = _runner(root, aufrufe), _runner(root, aufrufe)
    fertig = threading.Event()
    with halter.sperre():
        faden = threading.Thread(target=lambda: (anderer.up("0.3.0"), fertig.set()), daemon=True)
        faden.start()
        assert not fertig.wait(0.4) and aufrufe == []  # blockiert, ruft docker nicht auf
    assert fertig.wait(5) and aufrufe == [["rm", "-f"], ["up", "-d", "--remove-orphans"]]
    faden.join(5)


def test_up_ohne_dienstliste_startet_alle_dienste_und_mit_liste_nur_diese(root):
    aufrufe = []
    runner = _runner(root, aufrufe)
    runner.up("0.3.0")
    runner.up("0.3.0", ("init", "zigbee2mqtt"))
    assert aufrufe == [["rm", "-f"], ["up", "-d", "--remove-orphans"],
                       ["rm", "-f", "init", "zigbee2mqtt"], ["up", "-d", "--remove-orphans", "init", "zigbee2mqtt"]]


def test_up_unter_der_eigenen_sperre_wartet_nicht_auf_sich_selbst(root):
    aufrufe = []
    runner = _runner(root, aufrufe)
    with runner.sperre():
        runner.up("0.3.0")
        with runner.sperre():
            runner.up("0.3.0")
    assert len(aufrufe) == 4  # je `up`: rm und up
    runner.up("0.3.0")  # und danach ist die Sperre wieder frei
    assert len(aufrufe) == 6


def test_die_sperre_ist_nach_einer_ausnahme_frei(root):
    aufrufe = []
    runner, anderer = _runner(root, aufrufe), _runner(root, aufrufe)
    with pytest.raises(RuntimeError), runner.sperre():
        raise RuntimeError("boom")
    anderer.up("0.3.0")  # haengt nicht
    assert len(aufrufe) == 2


def test_die_sperrdatei_liegt_in_updater_mit_modus_0600_und_ein_symlink_wird_nicht_befolgt(root, tmp_path):
    runner = _runner(root, [])
    with runner.sperre():
        pass
    sperre = root / "updater" / "compose.lock"
    assert stat.S_IMODE(sperre.stat().st_mode) == 0o600 and sperre.stat().st_size == 0
    sperre.unlink()
    fremd = tmp_path / "fremd"
    fremd.write_text("keep")
    sperre.symlink_to(fremd)
    with pytest.raises(OSError), runner.sperre():
        pass
    assert fremd.read_text() == "keep"


def test_der_erststart_wartet_auf_die_sperre_und_sieht_dann_einen_neuen_auftrag(root, werkein):
    """Der Updater haelt die Sperre, schreibt seinen Auftrag und startet; der Erststart wartet, liest danach den Zustand neu
    und startet die alte Version nicht mehr."""
    aufrufe = []
    updater_seite = _runner(root, aufrufe)
    erststart = _runner(root, aufrufe)
    ergebnis = []
    faden = threading.Thread(target=lambda: ergebnis.append(_lauf(root, erststart, werkein)), daemon=True)
    with updater_seite.sperre():
        faden.start()
        faden.join(0.4)
        assert faden.is_alive() and aufrufe == []  # wartet vor dem Lesen des Zustands und vor `up`
        updater.State(current="0.3.0", in_progress={"version": "0.3.1", "previous": "0.3.0", "since": 1.0}).save(
            root / "updater" / "state.json")
        updater_seite.up("0.3.1")
    faden.join(5)
    assert ergebnis == [0] and [a[0] for a in aufrufe] == ["rm", "up"]  # nur das `up` des Updaters
    assert "0.3.0" not in str(aufrufe)


def test_das_laden_der_archive_liegt_ausserhalb_der_sperre(root, werkein):
    """Wer die Sperre haelt, wartet hoechstens auf ein `up`, nie auf das Laden (R10: der Probestart des Updaters)."""
    runner = _runner(root, [])
    gehalten = []
    probe = bundles.ComposeRunner(root, run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))

    def laden(archiv):
        frei = threading.Event()
        faden = threading.Thread(target=lambda: (probe.up("0.3.0"), frei.set()), daemon=True)
        faden.start()
        gehalten.append(frei.wait(2))  # der Updater kann waehrend des Ladens ein `up` machen
        faden.join(2)
    assert _lauf(root, runner, werkein, load=laden) == 0
    assert gehalten == [True, True]


# --- Nachstart ohne Stick, Phase gestartet, leere Dienstliste ------------------------------------------------------------


def test_zigbee_ohne_geraet_startet_nichts_und_endet_mit_exit_0(root_voll, caplog):
    compose = FakeCompose()
    with caplog.at_level(logging.INFO):
        code = firstboot.zigbee(root_voll, compose, adapter=lambda: "ember", path_exists=lambda p: False)
    assert code == 0 and compose.ups == []
    assert not (root_voll / "host" / "zigbee_adapter").exists()
    assert "/dev/zigbee" in caplog.text


def test_zigbee_mit_geraet_startet_wie_bisher(root_voll):
    compose = FakeCompose()
    assert firstboot.zigbee(root_voll, compose, adapter=lambda: "ember", path_exists=lambda p: True) == 0
    assert compose.dienste == [("init", "zigbee2mqtt")]


def _phasen_namen(root):
    return [z.split()[0] for z in (root / "host" / "startphasen").read_text().splitlines()[1:]]


def test_die_phase_gestartet_fehlt_wenn_der_updater_uebernommen_hat(root, werkein):
    updater.State(current="0.3.0", system=SYSTEM_AUFTRAG).save(root / "updater" / "state.json")
    compose = FakeCompose()
    assert _lauf(root, compose, werkein) == 0 and compose.ups == []
    assert "gestartet" not in _phasen_namen(root)


def test_die_phase_gestartet_fehlt_wenn_der_updater_waehrend_des_ladens_uebernimmt(root, werkein):
    def laden(_archiv):
        updater.State(current="0.3.0", system=SYSTEM_AUFTRAG).save(root / "updater" / "state.json")

    compose = FakeCompose()
    assert _lauf(root, compose, werkein, load=laden) == 0 and compose.ups == []
    assert "gestartet" not in _phasen_namen(root)


def test_die_phase_gestartet_steht_nach_dem_teilstart_und_nach_dem_vollstart(root_voll, werkein):
    assert _lauf(root_voll, FakeCompose(), werkein, path_exists=lambda p: False) == 0
    assert "gestartet" in _phasen_namen(root_voll)
    assert _lauf(root_voll, FakeCompose(), werkein) == 0
    assert "gestartet" in _phasen_namen(root_voll)


def test_ohne_erkannte_dienste_startet_der_teilstart_nichts_und_endet_mit_exit_1(root, werkein, caplog):
    # `root` kennt nur zigbee2mqtt: ohne Stick bliebe nichts uebrig, `up` ohne Dienstliste startete alles
    compose = FakeCompose()
    with caplog.at_level(logging.INFO):
        code = _lauf(root, compose, werkein, path_exists=lambda p: False)
    assert code == 1 and compose.ups == []
    assert "Teilstart: keine Dienste erkannt" in caplog.text
    assert "gestartet" not in _phasen_namen(root)


# --- Lade-Sperre: der Merker `laden-offen` gehoert dem, der gerade laedt -------------------------------------------------


def _lade_sperre_frei(root):
    """Ist die Lade-Sperre frei? (Nicht blockierend: ein zweiter Besitzer scheitert, solange sie gehalten wird.)"""
    fd = os.open(root / "updater" / "laden.lock", os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_der_erststart_haelt_die_lade_sperre_vom_merker_bis_zu_dessen_loeschen(root, werkein):
    offen = root / "host" / "laden-offen"
    beim_laden, andere = [], []

    def laden(archiv):
        beim_laden.append((_lade_sperre_frei(root), offen.exists()))
        if archiv.stem == ARCHIV_B and not andere:  # ein Updater will mitten im Rest-Laden laden
            def updater_seite():
                with bundles.laden_sperre(root):
                    andere.append(offen.exists())  # er sieht den Merker des Erststarts nicht mehr
            faden = threading.Thread(target=updater_seite, daemon=True)
            faden.start()
            faden.join(0.3)
            andere.append(faden.is_alive())  # er wartet
    assert _lauf(root, FakeCompose(), werkein, load=laden) == 0
    assert beim_laden == [(False, True), (False, True)]
    assert andere[0] is True
    deadline = time.monotonic() + 5
    while len(andere) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert andere == [True, False] and not offen.exists() and _lade_sperre_frei(root)


def test_der_erststart_wartet_auf_einen_ladenden_updater(root, werkein):
    offen = root / "host" / "laden-offen"
    geladen, fertig = [], threading.Event()
    with bundles.laden_sperre(root):  # der Updater laedt gerade
        faden = threading.Thread(target=lambda: (_lauf(root, FakeCompose(), werkein, load=geladen.append), fertig.set()),
                                 daemon=True)
        faden.start()
        assert not fertig.wait(0.5) and geladen == [] and not offen.exists()
    assert fertig.wait(5)
    faden.join(5)
    assert len(geladen) == 2 and not offen.exists()


def test_die_lade_sperre_ist_nach_einem_fehler_im_laden_frei_und_der_merker_bleibt(root, werkein):
    def laden(archiv):
        raise bundles.LoadError("Frist")
    with pytest.raises(bundles.LoadError):
        _lauf(root, FakeCompose(), werkein, load=laden)
    assert (root / "host" / "laden-offen").exists() and _lade_sperre_frei(root)
