"""Startphasen, Sicherung nach dem Laden und Heilung eines defekten Docker-Speichers (firstboot.heilen)."""
import contextlib
import errno
import inspect
import io
import json
import logging
import os
import tarfile
from pathlib import Path

import pytest

from smartheat_host import bundles, firstboot, updater

COMPOSE = ('services:\n  zigbee2mqtt:\n    image: koenkk/zigbee2mqtt@sha256:' + "a" * 64 +
           '\n    devices: ["/dev/zigbee:/dev/zigbee"]\n')
ARCHIV_A, ARCHIV_B = "a" * 64, "b" * 64  # Archive heissen nach der SHA-256 ihres Inhalts


class FakeCompose:
    def __init__(self):
        self.ups = []

    @contextlib.contextmanager
    def sperre(self):
        yield

    def up(self, version):
        self.ups.append(version)


@pytest.fixture
def root(tmp_path):
    bundles.BundleStore(tmp_path / "daten").install(
        "0.3.0", {"docker-compose.yml": COMPOSE.encode(), "mosquitto.conf": b""})
    updater.State(current="0.3.0").save(tmp_path / "daten" / "updater" / "state.json")
    return tmp_path / "daten"


@pytest.fixture
def werkein(tmp_path):
    ordner = tmp_path / "werkseinstellung"
    (ordner / "images").mkdir(parents=True)
    for digest in (ARCHIV_A, ARCHIV_B):
        (ordner / "images" / f"{digest}.tar").write_bytes(b"x")
    return ordner


def _lauf(root, compose, werkein, **kwargs):
    kwargs.setdefault("path_exists", lambda p: True)
    kwargs.setdefault("load", lambda p: None)
    kwargs.setdefault("sync", lambda: None)
    return firstboot.run(root, compose, werkein, **kwargs)


def _merker(root):
    ordner = root / "host" / "geladen"
    return sorted(p.name for p in ordner.iterdir()) if ordner.is_dir() else []


# --- Startphasen und Sicherung nach dem Laden ---------------------------------------------------------------------------


def _phasen(root):
    zeilen = (root / "host" / "startphasen").read_text().splitlines()
    return zeilen[0], [z.split()[0] for z in zeilen[1:]]


def test_der_start_haelt_die_phasen_je_boot_fest(root, werkein):
    compose = FakeCompose()
    _lauf(root, compose, werkein, boot_id=lambda: "boot-1")
    kopf, phasen = _phasen(root)
    assert kopf == "boot boot-1" and phasen == ["docker", "geladen", "gestartet"]
    for zeile in (root / "host" / "startphasen").read_text().splitlines()[1:]:
        assert len(zeile.split()) == 2 and float(zeile.split()[1]) >= 0
    _lauf(root, compose, werkein, boot_id=lambda: "boot-1")  # derselbe Boot: Phasen ersetzt, nicht verdoppelt
    assert _phasen(root)[1] == ["docker", "geladen", "gestartet"]
    _lauf(root, compose, werkein, boot_id=lambda: "boot-2")  # neuer Boot: neu begonnen
    assert _phasen(root) == ("boot boot-2", ["docker", "geladen", "gestartet"])


def test_ein_wartender_start_haelt_nur_die_phase_docker_fest(root, werkein):
    assert _lauf(root, FakeCompose(), werkein, path_exists=lambda p: False) == firstboot.EXIT_RETRY
    assert _phasen(root)[1] == ["docker"]


def test_nach_jedem_geladenen_archiv_wird_synchronisiert_bevor_der_merker_steht(root, werkein):
    ereignisse = []

    def sync():
        ereignisse.append(("sync", _merker(root)))

    _lauf(root, FakeCompose(), werkein, load=lambda a: ereignisse.append(("laden", a.stem[:1])), sync=sync)
    # erster Docker-Start, dann je Archiv: laden, sync (der Merker des Archivs ist noch nicht da)
    assert ereignisse == [("sync", []), ("laden", "a"), ("sync", []), ("laden", "b"), ("sync", [ARCHIV_A])]


def test_der_erste_docker_start_wird_nur_einmal_synchronisiert(root, werkein):
    zaehler = []
    _lauf(root, FakeCompose(), werkein, sync=lambda: zaehler.append(1))
    assert len(zaehler) == 3  # erster Start und zwei Archive
    _lauf(root, FakeCompose(), werkein, sync=lambda: zaehler.append(1))
    assert len(zaehler) == 3  # nichts neu zu sichern


def test_ein_gescheitertes_laden_synchronisiert_nicht_und_schreibt_keinen_merker(root, werkein):
    zaehler = []

    def kaputt(archiv):
        raise bundles.LoadError("boom")

    with pytest.raises(bundles.LoadError):
        _lauf(root, FakeCompose(), werkein, load=kaputt, sync=lambda: zaehler.append(1))
    assert zaehler == [1] and _merker(root) == []  # nur der erste Docker-Start


def test_run_synchronisiert_standardmaessig_mit_os_sync():
    assert inspect.signature(firstboot.run).parameters["sync"].default is os.sync


# --- Heilung ------------------------------------------------------------------------------------------------------------


class FakeSystemctl:
    """Zeichnet die Aufrufe auf und haelt je Aufruf fest, ob der Docker-Speicher dabei schon leer war."""

    def __init__(self, speicher):
        self.aufrufe, self.leer, self.speicher = [], [], speicher

    def __call__(self, *args):
        self.aufrufe.append(args)
        self.leer.append([not any(ordner.iterdir()) for ordner in self.speicher])


def _oci_archiv(pfad, digests):
    index = json.dumps({"schemaVersion": 2, "manifests": [{"digest": d, "mediaType": "x", "size": 1} for d in digests]})
    with tarfile.open(pfad, "w") as tar:
        daten = index.encode()
        info = tarfile.TarInfo("index.json")
        info.size = len(daten)
        tar.addfile(info, io.BytesIO(daten))


class Heil:
    boot = "boot-1"

    def __init__(self, tmp_path, root):
        docker, containerd = tmp_path / "lib" / "docker", tmp_path / "lib" / "containerd"
        for ordner, name in ((docker, "buildkit"), (containerd, "io.containerd.metadata.v1.bolt")):
            (ordner / name).mkdir(parents=True)
            (ordner / name / "meta.db").write_bytes(b"\0" * 8)
        self.werk = tmp_path / "werk"
        (self.werk / "images").mkdir(parents=True)
        _oci_archiv(self.werk / "images" / f"{ARCHIV_A}.tar", ["sha256:" + "a" * 64])
        _oci_archiv(self.werk / "images" / f"{ARCHIV_B}.tar", ["sha256:" + "c" * 64])
        for rel in ("host/geladen/" + ARCHIV_A, "host/geladen/" + ARCHIV_B, "host/dockerbereit", "host/startphasen"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x\n")
        for rel in ("data/db", "zigbee2mqtt/conf", "bus/mosquitto-daten/m"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("nutzdaten")
        self.root, self.speicher, self.persistent = root, (docker, containerd), tmp_path / "persistent"
        self.persistent.mkdir()
        self.systemctl = FakeSystemctl(self.speicher)
        self.stempel = iter(f"2026120{n}T100000Z" for n in range(1, 9))

    def heilen(self):
        return firstboot.heilen(self.root, self.werk, systemctl=self.systemctl, speicher=self.speicher,
                                fs_wurzel=self.persistent, boot_id=lambda: self.boot, stempel=lambda: next(self.stempel))

    def beiseite(self):
        ordner = self.persistent / "defekt"
        return sorted(p.name for p in ordner.iterdir()) if ordner.is_dir() else []


@pytest.fixture
def heil(tmp_path, root):
    return Heil(tmp_path, root)


AUFRUFE = [
    ("stop", "docker.socket", "docker.service", "containerd.service"),
    ("reset-failed", "docker.service", "containerd.service", *firstboot.DOCKER_ABHAENGIGE),
    ("start", "containerd.service"),
    ("start", "docker.service"),
    ("--no-block", "start", *firstboot.DOCKER_ABHAENGIGE),
]


def test_heilen_verschiebt_beide_speicher_und_startet_in_der_reihenfolge(heil):
    assert heil.heilen() == 0
    assert all(not any(ordner.iterdir()) for ordner in heil.speicher)
    (beiseite,) = heil.beiseite()
    assert (heil.persistent / "defekt" / beiseite / "docker" / "buildkit" / "meta.db").is_file()
    assert (heil.persistent / "defekt" / beiseite / "containerd" / "io.containerd.metadata.v1.bolt" / "meta.db").is_file()
    assert heil.systemctl.aufrufe == AUFRUFE
    # beim Stoppen ist der Speicher noch voll, ab dem Zuruecksetzen leer: erst stoppen, dann verschieben
    assert heil.systemctl.leer[0] == [False, False] and heil.systemctl.leer[1] == [True, True]


def test_heilen_leert_die_geladen_merker_und_laesst_nutzdaten_und_andere_host_dateien(heil):
    (heil.root / "host" / "wlan").mkdir()
    (heil.root / "host" / "wlan" / "w").write_text("w")
    assert heil.heilen() == 0
    assert _merker(heil.root) == [] and not (heil.root / "host" / "dockerbereit").exists()
    assert (heil.root / "host" / "wlan" / "w").read_text() == "w"
    for rel in ("data/db", "zigbee2mqtt/conf", "bus/mosquitto-daten/m"):
        assert (heil.root / rel).read_text() == "nutzdaten"
    assert "heilung" in (heil.root / "host" / "startphasen").read_text()


def test_heilen_nimmt_den_pfad_auf_dem_datentraeger_statt_des_eingehaengten(heil):
    """Die Speicher sind Bind-Mounts von /persistent/shared/...: ein rename darueber hinweg scheitert (EXDEV), darum wird der
    Inhalt unter dem Pfad des Datentraegers verschoben."""
    echt = heil.persistent / "shared" / heil.speicher[0].relative_to("/")
    echt.mkdir(parents=True)
    (echt / "eintrag").write_text("e")
    assert heil.heilen() == 0
    assert not (echt / "eintrag").exists()
    (beiseite,) = heil.beiseite()
    assert (heil.persistent / "defekt" / beiseite / "docker" / "eintrag").read_text() == "e"
    assert (heil.speicher[0] / "buildkit").exists()  # der eingehaengte Pfad ist hier ein anderer Ordner: unberuehrt


@pytest.mark.parametrize("archive", [
    [],  # kein Archiv
    [("d" * 64, ["sha256:" + "d" * 64])],  # nur ein Archiv eines anderen Images
])
def test_fehlt_ein_archiv_wird_nichts_verschoben(heil, caplog, archive):
    for pfad in (heil.werk / "images").iterdir():
        pfad.unlink()
    for name, digests in archive:
        _oci_archiv(heil.werk / "images" / f"{name}.tar", digests)
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert heil.systemctl.aufrufe == [] and heil.beiseite() == []
    assert (heil.speicher[0] / "buildkit" / "meta.db").is_file() and (heil.root / "host" / "geladen" / ARCHIV_A).exists()
    assert "Archiv" in caplog.text


def test_mit_kaputtem_archiv_wird_nichts_verschoben(heil):
    (heil.werk / "images" / f"{ARCHIV_A}.tar").write_bytes(b"kein tar")
    assert heil.heilen() == 0 and heil.systemctl.aufrufe == []


def test_ohne_laufendes_bundle_wird_nichts_verschoben(heil):
    (heil.root / "updater" / "state.json").unlink()
    assert heil.heilen() == 0 and heil.systemctl.aufrufe == []


def test_je_start_hoechstens_ein_heilversuch(heil, caplog):
    assert heil.heilen() == 0
    n = len(heil.systemctl.aufrufe)
    (heil.speicher[0] / "neu").mkdir()  # der Speicher ist wieder defekt, im selben Boot
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert len(heil.systemctl.aufrufe) == n and (heil.speicher[0] / "neu").is_dir() and "Heilversuch" in caplog.text
    heil.boot = "boot-2"  # neuer Start: wieder erlaubt
    assert heil.heilen() == 0
    assert len(heil.systemctl.aufrufe) == 2 * n and not (heil.speicher[0] / "neu").exists()


def test_nur_der_juengste_beiseite_ordner_bleibt(heil):
    (heil.persistent / "defekt" / "20200101T000000Z" / "docker").mkdir(parents=True)
    assert heil.heilen() == 0
    assert heil.beiseite() == ["20261201T100000Z"]
    heil.boot = "boot-2"
    (heil.speicher[0] / "x").mkdir()
    assert heil.heilen() == 0
    assert heil.beiseite() == ["20261202T100000Z"]


def test_ein_gescheitertes_verschieben_startet_trotzdem_und_meldet_fehler(heil, monkeypatch):
    def kaputt(quelle, ziel, **kw):
        raise OSError(errno.EXDEV, "kaputt")

    monkeypatch.setattr(firstboot.os, "rename", kaputt)
    assert heil.heilen() == 1
    assert heil.systemctl.aufrufe == AUFRUFE


def test_der_merker_steht_vor_dem_verschieben(heil, monkeypatch):
    """Bricht der Dienst mitten im Heilen ab, darf ein zweiter Lauf im selben Start nicht noch einmal loslegen."""
    gesehen = []

    def kaputt(quelle, ziel, **kw):
        gesehen.append((heil.root / "host" / "heilung").read_text().strip())
        raise OSError(errno.EIO, "x")

    monkeypatch.setattr(firstboot.os, "rename", kaputt)
    heil.heilen()
    assert gesehen and set(gesehen) == {"boot-1"}


def test_main_heilen_ruft_heilen_mit_der_wurzel(root, monkeypatch):
    monkeypatch.setenv("SHG_ROOT", str(root))
    gesehen = []
    monkeypatch.setattr(firstboot, "heilen", lambda wurzel: gesehen.append(wurzel) or 0)
    with pytest.raises(SystemExit) as stop:
        firstboot.main(["heilen"])
    assert stop.value.code == 0 and gesehen == [root]


def test_die_speicher_stehen_fest():
    erwartet = (Path("/var/lib/docker"), Path("/var/lib/containerd"))
    assert firstboot.DOCKER_SPEICHER == erwartet
