"""Startphasen, Sicherung nach dem Laden und Heilung eines defekten Docker-Speichers (firstboot.heilen)."""
import contextlib
import errno
import fcntl
import inspect
import io
import json
import logging
import os
import subprocess
import tarfile
import threading
from pathlib import Path

import pytest

from smartheat_host import bundles, firstboot, updater

COMPOSE = ('services:\n  zigbee2mqtt:\n    image: koenkk/zigbee2mqtt@sha256:' + "a" * 64 +
           '\n    devices: ["/dev/zigbee:/dev/zigbee"]\n')
ARCHIV_A, ARCHIV_B = "a" * 64, "b" * 64  # Archive heissen nach der SHA-256 ihres Inhalts


class FakeCompose:
    def __init__(self):
        self.ups = []

    def has_image(self, ref):
        return True

    @contextlib.contextmanager
    def sperre(self):
        yield

    def up(self, version, dienste=None):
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
    kwargs.setdefault("adapter", lambda: None)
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


def test_ein_start_ohne_stick_haelt_alle_phasen_fest_und_endet_mit_exit_0(root, werkein):
    compose_datei = root / "bundles" / "0.3.0" / "docker-compose.yml"
    compose_datei.write_text(COMPOSE + "  mosquitto:\n    image: m@sha256:" + "c" * 64 + "\n")
    assert _lauf(root, FakeCompose(), werkein, path_exists=lambda p: False) == 0
    assert _phasen(root)[1] == ["docker", "geladen", "gestartet"]


def test_nach_jedem_geladenen_archiv_wird_synchronisiert_bevor_der_merker_steht(root, werkein):
    ereignisse = []

    def sync():
        ereignisse.append(("sync", _merker(root)))

    _lauf(root, FakeCompose(), werkein, load=lambda a: ereignisse.append(("laden", a.stem[:1])), sync=sync)
    # erster Docker-Start, Merker "laden-offen" gesichert, dann je Archiv: laden, sync (der Merker des Archivs fehlt noch)
    assert ereignisse == [("sync", []), ("sync", []), ("laden", "a"), ("sync", []), ("laden", "b"), ("sync", [ARCHIV_A])]


def test_der_erste_docker_start_wird_nur_einmal_synchronisiert(root, werkein):
    zaehler = []
    _lauf(root, FakeCompose(), werkein, sync=lambda: zaehler.append(1))
    assert len(zaehler) == 4  # erster Start, Lade-Merker und zwei Archive
    _lauf(root, FakeCompose(), werkein, sync=lambda: zaehler.append(1))
    assert len(zaehler) == 4  # nichts neu zu sichern


def test_ein_gescheitertes_laden_synchronisiert_nicht_und_schreibt_keinen_merker(root, werkein):
    zaehler = []

    def kaputt(archiv):
        raise bundles.LoadError("boom")

    with pytest.raises(bundles.LoadError):
        _lauf(root, FakeCompose(), werkein, load=kaputt, sync=lambda: zaehler.append(1))
    assert zaehler == [1, 1] and _merker(root) == []  # nur erster Docker-Start und Lade-Merker, nichts nach dem Laden


def test_run_synchronisiert_standardmaessig_mit_os_sync():
    assert inspect.signature(firstboot.run).parameters["sync"].default is os.sync


# --- Merker "laden-offen" und Anstoss der Heilung -----------------------------------------------------------------------


def _host(root, name):
    datei = root / "host" / name
    return datei.read_text().strip() if datei.exists() else None


def _setze(root, name, text):
    datei = root / "host" / name
    datei.parent.mkdir(parents=True, exist_ok=True)
    datei.write_text(text + "\n")


def _z10(root, alter_boot="boot-alt"):
    """Z10: Archiv A geladen, B fehlt (Schnitt waehrend des Ladens), der Merker des alten Boots steht."""
    _setze(root, "geladen/" + ARCHIV_A, "geladen")
    _setze(root, "laden-offen", alter_boot)


def test_z10_merker_eines_vorigen_boots_loest_exit_76_aus_ohne_laden_und_up(root, werkein):
    _z10(root)
    geladen, compose = [], FakeCompose()
    code = _lauf(root, compose, werkein, boot_id=lambda: "boot-neu", load=geladen.append)
    assert code == firstboot.EXIT_HEILEN == 76
    assert geladen == [] and compose.ups == []
    assert _host(root, "heilgrund") == "boot-neu laden-offen boot-alt"
    assert _host(root, "laden-offen") == "boot-alt"  # bleibt, bis die Heilung oder der Lauf ihn aufraeumt


def test_merker_desselben_boots_ist_kein_ausloeser(root, werkein):
    _z10(root, alter_boot="boot-neu")
    geladen = []
    code = _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu", load=geladen.append)
    assert code == 0 and [a.stem[0] for a in geladen] == ["b"]
    assert _host(root, "heilgrund") is None and _host(root, "laden-offen") is None


def _im_faden(root, werkein, **kwargs):
    """Erststart in einem Faden (Ergebnis in der Liste); der Aufrufer haelt die Lade-Sperre."""
    ergebnis = []
    faden = threading.Thread(target=lambda: ergebnis.append(_lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu", **kwargs)),
                             daemon=True)
    faden.start()
    return faden, ergebnis


def test_die_ausgeschoepfte_heilung_loescht_den_merker_unter_der_lade_sperre_und_nur_wenn_er_unveraendert_ist(root, werkein):
    _z10(root)
    _setze(root, "geladen/" + ARCHIV_B, "geladen")  # nichts zu laden: nur die Pruefung des Merkers
    _setze(root, "speicherheilungen", "2")
    with bundles.laden_sperre(root):  # der Updater schreibt gerade seinen Merker
        faden, ergebnis = _im_faden(root, werkein)
        faden.join(0.5)
        assert faden.is_alive() and _host(root, "laden-offen") == "boot-alt"  # kein Loeschen ohne Sperre
        _setze(root, "laden-offen", "boot-neu")  # der Updater ersetzt den alten Merker durch seinen eigenen
    faden.join(5)
    assert ergebnis == [0] and _host(root, "laden-offen") == "boot-neu"


def test_die_ausgeschoepfte_heilung_loescht_einen_unveraenderten_merker_nach_der_lade_sperre(root, werkein):
    _z10(root)
    _setze(root, "geladen/" + ARCHIV_B, "geladen")
    _setze(root, "speicherheilungen", "2")
    with bundles.laden_sperre(root):
        faden, ergebnis = _im_faden(root, werkein)
        faden.join(0.5)
        assert faden.is_alive() and _host(root, "laden-offen") == "boot-alt"
    faden.join(5)
    assert ergebnis == [0] and _host(root, "laden-offen") is None


def test_ein_fremder_merker_laedt_unter_der_lade_sperre_und_bleibt_unberuehrt(root, werkein):
    updater.State(current="0.3.0", in_progress={"version": "0.3.1"}).save(root / "updater" / "state.json")
    _z10(root)  # Archiv B fehlt
    stand, geladen = [], []

    def laden(archiv):
        stand.append(_lade_sperre_frei(root))
        geladen.append(archiv)
    with bundles.laden_sperre(root):  # der Updater laedt gerade
        faden, ergebnis = _im_faden(root, werkein, load=laden)
        faden.join(0.5)
        assert faden.is_alive() and geladen == []
    faden.join(5)
    assert ergebnis == [0] and len(geladen) == 1 and stand == [False]
    assert _host(root, "laden-offen") == "boot-alt" and _lade_sperre_frei(root)


SYSTEM = {"version": "0.3.1", "phase": "installiere", "slot_alt": "A", "seit": None, "grund": None, "ablehnen": None}


@pytest.mark.parametrize("zustand", [{"in_progress": {"version": "0.3.1"}}, {"system": SYSTEM}], ids=["in_progress", "system"])
def test_ein_offener_updater_auftrag_haelt_die_heilung_an_der_merker_bleibt(root, werkein, zustand, caplog):
    updater.State(current="0.3.0", **zustand).save(root / "updater" / "state.json")
    _z10(root)
    with caplog.at_level(logging.INFO):
        code = _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu")
    assert code == 0 and _host(root, "heilgrund") is None
    assert _host(root, "laden-offen") == "boot-alt"  # auch nach dem Laden: der Auftrag gehoert dem Updater
    assert any("laden-offen" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("zaehler, heilmerker", [("2", None), ("3", None), ("-1", None), ("viel", None), (None, "heilung"),
                                                  (None, "heilung-neustart")])
def test_ausgeschoepfte_heilung_meldet_fehler_ohne_76_und_loescht_den_merker(root, werkein, caplog, zaehler, heilmerker):
    _z10(root)
    if zaehler:
        _setze(root, "speicherheilungen", zaehler)
    if heilmerker:
        _setze(root, heilmerker, "boot-neu")
    with caplog.at_level(logging.ERROR):
        code = _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu")
    assert code == 0 and _host(root, "heilgrund") is None
    assert "FEHLER: Docker-Speicher verdaechtig, Heilung ausgeschoepft" in caplog.text
    assert _host(root, "laden-offen") is None  # sonst heilte jeder Folgeboot neu


def test_zaehler_eins_oder_heilmerker_eines_alten_boots_sperren_nicht(root, werkein):
    _z10(root)
    _setze(root, "speicherheilungen", "1")
    _setze(root, "heilung", "boot-vorvorher")
    _setze(root, "heilung-neustart", "boot-vorvorher")
    assert _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu") == firstboot.EXIT_HEILEN


def test_der_zaehler_der_speicherheilungen_faellt_nach_der_phase_gestartet(root, werkein):
    _setze(root, "speicherheilungen", "1")
    _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu")
    assert _host(root, "speicherheilungen") is None


def test_der_zaehler_bleibt_stehen_wenn_nichts_gestartet_wurde(root, werkein):
    updater.State(current="0.3.0", in_progress={"version": "0.3.1"}).save(root / "updater" / "state.json")
    _setze(root, "speicherheilungen", "1")
    _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-neu")
    assert _host(root, "speicherheilungen") == "1"


def test_merker_und_sync_stehen_vor_dem_ersten_load(root, werkein):
    ereignisse = []

    def sync():
        ereignisse.append(("sync", _host(root, "laden-offen")))

    _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-1", sync=sync,
          load=lambda a: ereignisse.append(("laden", _host(root, "laden-offen"))))
    erstes_laden = next(i for i, e in enumerate(ereignisse) if e[0] == "laden")
    assert ("sync", "boot-1") in ereignisse[:erstes_laden]  # Merker steht und ist gesichert, bevor geladen wird
    assert [e for e in ereignisse if e[0] == "laden"] == [("laden", "boot-1"), ("laden", "boot-1")]


def test_merker_steht_auch_im_zweig_image_fehlt_alle_neu_laden(root, werkein):
    for digest in (ARCHIV_A, ARCHIV_B):
        _setze(root, "geladen/" + digest, "geladen")
    antworten = iter([False] + [True] * 10)

    class OhneImage(FakeCompose):
        def has_image(self, ref):
            return next(antworten)

    ereignisse, syncs = [], []
    _lauf(root, OhneImage(), werkein, boot_id=lambda: "boot-1", sync=lambda: syncs.append(_host(root, "laden-offen")),
          load=lambda a: ereignisse.append((_host(root, "laden-offen"), len(syncs))))
    assert [e[0] for e in ereignisse] == ["boot-1", "boot-1"]
    assert "boot-1" in syncs[:ereignisse[0][1]]  # gesichert vor dem ersten load


def test_der_merker_faellt_erst_nach_dem_sync_des_letzten_load(root, werkein):
    ereignisse = []

    def sync():
        ereignisse.append(("sync", _host(root, "laden-offen")))

    _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-1", sync=sync, load=lambda a: ereignisse.append(("laden",)))
    assert ereignisse[-1] == ("sync", "boot-1")  # das sync nach dem letzten load sieht den Merker noch
    assert _host(root, "laden-offen") is None
    assert _host(root, "geladen/" + ARCHIV_B) == "geladen"  # Lade-Merker stehen, bevor der Merker faellt


def test_ohne_zu_ladendes_archiv_kein_merker(root, werkein):
    for digest in (ARCHIV_A, ARCHIV_B):
        _setze(root, "geladen/" + digest, "geladen")
    syncs = []
    _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-1", sync=lambda: syncs.append(_host(root, "laden-offen")))
    assert set(syncs) <= {None} and _host(root, "laden-offen") is None


def test_ein_gescheitertes_laden_laesst_den_merker_stehen(root, werkein):
    def kaputt(archiv):
        raise bundles.LoadError("boom")

    with pytest.raises(bundles.LoadError):
        _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-1", load=kaputt)
    assert _host(root, "laden-offen") == "boot-1"
    # der Wiederholungslauf im selben Boot (30 s) ist kein Ausloeser
    assert _lauf(root, FakeCompose(), werkein, boot_id=lambda: "boot-1") == 0


def test_fehlende_images_nach_dem_laden_loeschen_auch_den_merker(root, werkein):
    class OhneImage(FakeCompose):
        def has_image(self, ref):
            return False

    assert _lauf(root, OhneImage(), werkein, boot_id=lambda: "boot-1") == 1
    assert _host(root, "laden-offen") is None


# --- Heilung ------------------------------------------------------------------------------------------------------------


class FakeSystemctl:
    """Zeichnet die Aufrufe auf und haelt je Aufruf fest, ob der Docker-Speicher dabei schon leer war."""

    def __init__(self, speicher, ereignisse=None):
        self.aufrufe, self.leer, self.speicher = [], [], speicher
        self.ereignisse = [] if ereignisse is None else ereignisse

    def __call__(self, *args):
        self.aufrufe.append(args)
        self.ereignisse.append(args)
        self.leer.append([not any(ordner.iterdir()) for ordner in self.speicher])

    def docker_aufrufe(self):
        """Alle Aufrufe ausser dem Neustart von smartheat-firstboot nach einer Verweigerung."""
        return [a for a in self.aufrufe if a != NEUSTART]


class SperrFake:
    """Compose-Sperre, die ihr Betreten und Verlassen in die Ereignisliste schreibt."""

    def __init__(self, ereignisse):
        self.ereignisse = ereignisse

    @contextlib.contextmanager
    def sperre(self):
        self.ereignisse.append("sperre-auf")
        try:
            yield
        finally:
            self.ereignisse.append("sperre-zu")


def _oci_archiv(pfad, digests):
    index = json.dumps({"schemaVersion": 2, "manifests": [{"digest": d, "mediaType": "x", "size": 1} for d in digests]})
    with tarfile.open(pfad, "w") as tar:
        daten = index.encode()
        info = tarfile.TarInfo("index.json")
        info.size = len(daten)
        tar.addfile(info, io.BytesIO(daten))


NEUSTART = ("--no-block", "start", "smartheat-firstboot.service")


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
        self.ereignisse = []
        self.systemctl = FakeSystemctl(self.speicher, self.ereignisse)
        self.compose = SperrFake(self.ereignisse)
        self.stempel = iter(f"2026120{n}T100000Z" for n in range(1, 9))
        self.ergebnis = "exit-code"  # Result von docker.service

    def heilen(self):
        return firstboot.heilen(self.root, self.werk, systemctl=self.systemctl, speicher=self.speicher,
                                fs_wurzel=self.persistent, boot_id=lambda: self.boot, stempel=lambda: next(self.stempel),
                                docker_ergebnis=lambda: self.ergebnis, compose=self.compose,
                                sync=lambda: self.ereignisse.append("sync"))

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


def test_die_heilung_nennt_zu_beginn_den_grund_aus_dem_ergebnis_von_docker(heil, caplog):
    with caplog.at_level(logging.INFO):
        assert firstboot.heilen(heil.root, heil.werk, systemctl=heil.systemctl, speicher=heil.speicher,
                                fs_wurzel=heil.persistent, boot_id=lambda: heil.boot, stempel=lambda: "2026120T",
                                docker_ergebnis=lambda: "exit-code", compose=heil.compose, sync=lambda: None) == 0
    zeilen = [r.getMessage() for r in caplog.records if "Heilung" in r.getMessage()]
    assert "exit-code" in zeilen[0] and "docker.service" in zeilen[0]


def test_ein_nicht_lesbares_docker_ergebnis_heisst_unbekannt():
    def kaputt(*args, **kwargs):
        raise OSError("kein systemctl")

    assert firstboot._docker_ergebnis(run=kaputt) == "unbekannt"
    leer = subprocess.CompletedProcess([], 0, stdout="\n")
    assert firstboot._docker_ergebnis(run=lambda *a, **k: leer) == "unbekannt"
    fehler = subprocess.CompletedProcess([], 1, stdout="exit-code\n")
    assert firstboot._docker_ergebnis(run=lambda *a, **k: fehler) == "unbekannt"
    gut = subprocess.CompletedProcess([], 0, stdout="exit-code\n")
    assert firstboot._docker_ergebnis(run=lambda *a, **k: gut) == "exit-code"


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
    assert heil.systemctl.docker_aufrufe() == [] and heil.beiseite() == []
    assert (heil.speicher[0] / "buildkit" / "meta.db").is_file() and (heil.root / "host" / "geladen" / ARCHIV_A).exists()
    assert "Archiv" in caplog.text


def test_mit_kaputtem_archiv_wird_nichts_verschoben(heil):
    (heil.werk / "images" / f"{ARCHIV_A}.tar").write_bytes(b"kein tar")
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == []


def test_ohne_laufendes_bundle_wird_nichts_verschoben(heil):
    (heil.root / "updater" / "state.json").unlink()
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == []


def test_je_start_hoechstens_ein_heilversuch(heil, caplog):
    assert heil.heilen() == 0
    n = len(heil.systemctl.docker_aufrufe())
    (heil.speicher[0] / "neu").mkdir()  # der Speicher ist wieder defekt, im selben Boot
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert len(heil.systemctl.docker_aufrufe()) == n and (heil.speicher[0] / "neu").is_dir() and "Heilversuch" in caplog.text
    heil.boot = "boot-2"  # neuer Start: wieder erlaubt
    assert heil.heilen() == 0
    assert len(heil.systemctl.docker_aufrufe()) == 2 * n and not (heil.speicher[0] / "neu").exists()


def test_nur_der_juengste_beiseite_ordner_bleibt(heil):
    (heil.persistent / "defekt" / "20200101T000000Z" / "docker").mkdir(parents=True)
    assert heil.heilen() == 0
    assert heil.beiseite() == ["20261201T100000Z-boot-1"]
    heil.boot = "boot-2"
    (heil.speicher[0] / "x").mkdir()
    assert heil.heilen() == 0
    assert heil.beiseite() == ["20261202T100000Z-boot-2"]


def test_der_beiseite_ordner_ist_je_start_eindeutig_auch_bei_gleichem_stempel(heil):
    """Ohne RTC/NTP kann der Sekundenstempel in einem neuen Start wiederkehren: die Boot-Kennung trennt die Ordner."""
    heil.stempel = iter(["20260101T000000Z"] * 3)
    heil.boot = "0123456789abcdef"
    assert heil.heilen() == 0
    heil.boot = "fedcba9876543210"
    (heil.speicher[0] / "x").mkdir()
    assert heil.heilen() == 0
    assert heil.beiseite() == ["20260101T000000Z-fedcba98"]  # der neue Ordner entstand ohne ENOTEMPTY, der alte ist weg


def test_aeltere_ordner_werden_erst_nach_dem_start_von_docker_geloescht(heil):
    alt = heil.persistent / "defekt" / "20200101T000000Z-aaaaaaaa" / "docker"
    alt.mkdir(parents=True)
    zustand = []
    grund = heil.systemctl

    def systemctl(*args):
        grund(*args)
        zustand.append((args, heil.beiseite()))

    heil.systemctl = systemctl
    assert heil.heilen() == 0
    bei = dict(zustand)
    assert "20200101T000000Z-aaaaaaaa" in bei[("start", "docker.service")]
    assert heil.beiseite() == ["20261201T100000Z-boot-1"]


def test_ein_gescheitertes_verschieben_loescht_aeltere_ordner_nicht(heil, monkeypatch):
    (heil.persistent / "defekt" / "20200101T000000Z-aaaaaaaa").mkdir(parents=True)

    def kaputt(quelle, ziel, **kw):
        raise OSError(errno.EIO, "x")

    monkeypatch.setattr(firstboot.os, "rename", kaputt)
    assert heil.heilen() == 1
    assert "20200101T000000Z-aaaaaaaa" in heil.beiseite()


def test_ein_gescheitertes_verschieben_startet_trotzdem_und_meldet_fehler(heil, monkeypatch):
    def kaputt(quelle, ziel, **kw):
        raise OSError(errno.EXDEV, "kaputt")

    monkeypatch.setattr(firstboot.os, "rename", kaputt)
    assert heil.heilen() == 1
    assert heil.systemctl.aufrufe == AUFRUFE


def test_ein_teilfehler_laesst_die_merker_nicht_stehen(heil, monkeypatch):
    """Docker startet auf halb geleertem Speicher: die Archive gelten dann als nicht geladen und werden neu geladen."""
    aufrufe = []
    echt = os.rename

    def zweiter_scheitert(quelle, ziel, **kw):
        aufrufe.append(quelle)
        if len(aufrufe) == 2:
            raise OSError(errno.EIO, "x")
        echt(quelle, ziel, **kw)

    monkeypatch.setattr(firstboot.os, "rename", zweiter_scheitert)
    assert heil.heilen() == 1
    assert _merker(heil.root) == [] and not (heil.root / "host" / "dockerbereit").exists()


def test_die_merker_sind_vor_dem_ersten_verschieben_geloescht(heil, monkeypatch):
    """Bricht der Lauf mit einem anderen Fehler als OSError mitten im Verschieben ab, bleibt kein Merker stehen."""
    zustand = []
    echt = os.rename

    def zweiter_bricht_ab(quelle, ziel, **kw):
        zustand.append((_merker(heil.root), (heil.root / "host" / "dockerbereit").exists()))
        if len(zustand) == 2:
            raise RuntimeError("Abbruch")
        echt(quelle, ziel, **kw)

    monkeypatch.setattr(firstboot.os, "rename", zweiter_bricht_ab)
    with pytest.raises(RuntimeError):
        heil.heilen()
    assert zustand == [([], False), ([], False)]
    assert _merker(heil.root) == [] and not (heil.root / "host" / "dockerbereit").exists()


# Form der echten Werks-Archive von P-0003 (gateway-v1.1.0), Stand 2026-12-06
GATEWAY_DIGEST = "sha256:f8b54ba6f85a52f21ae039fc8da7a15922aad5d4e47ea976ed7f9c86caf33e4b"
MOSQUITTO_DIGEST = "sha256:75d6662dee52c947dc9dd9c29f1d8d7ffef78ddaf38001caa09755681e8bbc98"
INDEX_EIGENES_IMAGE = {
    "schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [{"mediaType": "application/vnd.oci.image.index.v1+json", "digest": GATEWAY_DIGEST, "size": 857,
                   "annotations": {"org.opencontainers.image.created": "2026-12-03T14:19:38Z",
                                   "io.containerd.image.name": f"docker.io/library/smartheat-gateway@{GATEWAY_DIGEST}"}}]}
INDEX_FREMD_IMAGE = {
    "schemaVersion": 2,
    "manifests": [{"mediaType": "application/vnd.oci.image.index.v1+json", "digest": MOSQUITTO_DIGEST, "size": 7818,
                   "annotations": {"org.opencontainers.image.ref.name": f"eclipse-mosquitto:2@{MOSQUITTO_DIGEST}"}}]}


def _archiv_mit_index(pfad, index):
    daten = json.dumps(index).encode()
    with tarfile.open(pfad, "w") as tar:
        info = tarfile.TarInfo("index.json")
        info.size = len(daten)
        tar.addfile(info, io.BytesIO(daten))


@pytest.mark.parametrize("fehlend", [None, "gateway", "mosquitto"])
def test_archive_in_der_form_der_echten_werksarchive_decken_das_bundle(root, tmp_path, fehlend):
    text = ("services:\n  gateway:\n    image: smartheat-gateway@" + GATEWAY_DIGEST +
            "\n  mosquitto:\n    image: eclipse-mosquitto:2@" + MOSQUITTO_DIGEST + "\n")
    (bundles.BundleStore(root).dir("0.3.0") / "docker-compose.yml").write_text(text)
    werk = tmp_path / "echt"
    (werk / "images").mkdir(parents=True)
    if fehlend != "gateway":
        _archiv_mit_index(werk / "images" / ("1" * 64 + ".tar"), INDEX_EIGENES_IMAGE)
    if fehlend != "mosquitto":
        _archiv_mit_index(werk / "images" / ("2" * 64 + ".tar"), INDEX_FREMD_IMAGE)
    assert firstboot._archive_decken_bundle(root, werk) is (fehlend is None)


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
    assert erwartet == firstboot.DOCKER_SPEICHER


# --- Zaehler, Sperre, Heilgrund, Verweigerung ---------------------------------------------------------------------------


def _zaehler(heil):
    return _host(heil.root, "speicherheilungen")


def test_der_zaehler_steht_gesichert_vor_dem_stopp_von_docker(heil):
    stand = []

    def systemctl(*args):
        if args[0] == "stop":
            stand.append((_zaehler(heil), list(heil.ereignisse)))
        heil.systemctl(*args)

    assert firstboot.heilen(heil.root, heil.werk, systemctl=systemctl, speicher=heil.speicher, fs_wurzel=heil.persistent,
                            boot_id=lambda: heil.boot, stempel=lambda: "S", docker_ergebnis=lambda: "x",
                            compose=heil.compose, sync=lambda: heil.ereignisse.append("sync")) == 0
    ((zaehler, davor),) = stand
    assert zaehler == "1"
    assert davor == ["sperre-auf", "sync"]  # Zaehler geschrieben, dann sync, dann erst stop (unter der Sperre)


def test_der_zaehler_zaehlt_hoch_und_bei_zwei_wird_verweigert(heil, caplog):
    _setze(heil.root, "speicherheilungen", "1")
    assert heil.heilen() == 0
    assert _zaehler(heil) == "2" and len(heil.systemctl.docker_aufrufe()) == 5
    heil.boot = "boot-2"
    (heil.speicher[0] / "neu").mkdir()
    _setze(heil.root, "laden-offen", "boot-alt")
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert len(heil.systemctl.docker_aufrufe()) == 5 and (heil.speicher[0] / "neu").is_dir()
    assert _zaehler(heil) == "2" and not (heil.root / "host" / "laden-offen").exists()


def test_ein_unlesbarer_zaehler_gilt_als_erreicht(heil):
    _setze(heil.root, "speicherheilungen", "viel")
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == []


def test_ein_negativer_zaehler_gilt_als_erreicht(heil):
    _setze(heil.root, "speicherheilungen", "-1")
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == []
    assert (heil.speicher[0] / "buildkit" / "meta.db").is_file() and _zaehler(heil) == "-1"


def test_die_sperre_umschliesst_stopp_und_start(heil):
    assert heil.heilen() == 0
    e = heil.ereignisse
    assert e[0] == "sperre-auf" and e[-1] == "sperre-zu"
    assert e.index(("stop", "docker.socket", "docker.service", "containerd.service")) > 0


@pytest.mark.parametrize("zustand", [{"in_progress": {"version": "0.4.0"}}, {"system": SYSTEM}], ids=["in_progress", "system"])
def test_ein_auftrag_unter_der_sperre_verweigert_und_laesst_laden_offen_stehen(heil, caplog, zustand):
    heil.ergebnis = "success"
    _setze(heil.root, "laden-offen", "boot-alt")
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    updater.State(current="0.3.0", **zustand).save(heil.root / "updater" / "state.json")
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert heil.systemctl.docker_aufrufe() == [] and (heil.speicher[0] / "buildkit" / "meta.db").is_file()
    assert _host(heil.root, "laden-offen") == "boot-alt" and _host(heil.root, "heilung") is None
    assert _zaehler(heil) is None
    assert _host(heil.root, "heilung-neustart") == "boot-1"


def test_der_auftrag_wird_unter_der_sperre_erneut_geprueft(heil):
    """Der Updater eroeffnet den Auftrag erst, nachdem die Sperre genommen wurde (Wettlauf)."""

    class Wettlauf(SperrFake):
        @contextlib.contextmanager
        def sperre(self):
            with super().sperre():
                updater.State(current="0.3.0", in_progress={"version": "0.4.0"}).save(heil.root / "updater" / "state.json")
                yield

    heil.ergebnis = "success"
    heil.compose = Wettlauf(heil.ereignisse)
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    assert heil.heilen() == 0
    assert heil.systemctl.docker_aufrufe() == [] and _zaehler(heil) is None


def test_die_verweigerung_loescht_laden_offen(heil):
    _setze(heil.root, "laden-offen", "boot-alt")
    (heil.root / "updater" / "state.json").unlink()  # kein Bundle: nichts zu heilen
    assert heil.heilen() == 0
    assert _host(heil.root, "laden-offen") is None


def test_eine_verweigerung_startet_firstboot_genau_einmal_je_boot(heil):
    (heil.root / "updater" / "state.json").unlink()
    assert heil.heilen() == 0
    assert heil.systemctl.aufrufe == [NEUSTART] and _host(heil.root, "heilung-neustart") == "boot-1"
    assert heil.heilen() == 0
    assert heil.systemctl.aufrufe == [NEUSTART]  # der Merker dieses Boots: kein zweiter Start
    heil.boot = "boot-2"
    assert heil.heilen() == 0
    assert heil.systemctl.aufrufe == [NEUSTART, NEUSTART]


def test_eine_erfolgreiche_heilung_startet_firstboot_nicht_zusaetzlich(heil):
    assert heil.heilen() == 0
    assert NEUSTART not in heil.systemctl.aufrufe and _host(heil.root, "heilung-neustart") is None


def test_die_erste_zeile_nennt_den_heilgrund_statt_des_docker_ergebnisses(heil, caplog):
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    zeilen = [r.getMessage() for r in caplog.records if "Heilung" in r.getMessage()]
    assert "boot-1 laden-offen boot-alt" in zeilen[0] and "exit-code" not in zeilen[0]


def test_ein_heilgrund_eines_anderen_boots_wird_nicht_genannt(heil, caplog):
    _setze(heil.root, "heilgrund", "boot-0 laden-offen boot-x")
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    zeilen = [r.getMessage() for r in caplog.records if "Heilung" in r.getMessage()]
    assert "exit-code" in zeilen[0] and "boot-0" not in zeilen[0]


def test_stufe_2_loescht_laden_offen_und_heilgrund_aber_nie_die_geschuetzten_ordner(heil):
    _setze(heil.root, "laden-offen", "boot-alt")
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    _setze(heil.root, "zigbee_adapter", "ember")
    (heil.root / "updater" / "bundles").mkdir(parents=True, exist_ok=True)
    (heil.root / "updater" / "bundles" / "b").write_text("b")
    assert heil.heilen() == 0
    host = heil.root / "host"
    assert not (host / "laden-offen").exists() and not (host / "heilgrund").exists()
    assert (host / "zigbee_adapter").is_file() and (host / "startphasen").is_file()
    assert (heil.root / "data" / "db").read_text() == "nutzdaten" and (heil.root / "updater" / "bundles" / "b").is_file()
    assert (heil.root / "zigbee2mqtt" / "conf").is_file() and (heil.root / "bus" / "mosquitto-daten" / "m").is_file()


# --- Anstoss: Auftragspruefung nur beim Weg laden-offen, Heilung nur bei Anstoss ----------------------------------------


@pytest.mark.parametrize("zustand", [{"in_progress": {"version": "0.4.0"}}, {"system": SYSTEM}], ids=["in_progress", "system"])
def test_bei_gescheitertem_docker_heilt_stufe_2_auch_bei_offenem_auftrag(heil, zustand):
    """Den Auftrag raeumt nur der Updater ab, und der braucht Docker: ohne Heilung bliebe der Client dauerhaft tot."""
    updater.State(current="0.3.0", **zustand).save(heil.root / "updater" / "state.json")
    assert heil.heilen() == 0
    assert heil.systemctl.docker_aufrufe() == AUFRUFE and all(not any(o.iterdir()) for o in heil.speicher)
    assert _zaehler(heil) == "1" and _host(heil.root, "heilung") == "boot-1"


@pytest.mark.parametrize("zustand", [{"in_progress": {"version": "0.4.0"}}, {"system": SYSTEM}], ids=["in_progress", "system"])
def test_ein_heilgrund_dieses_boots_verweigert_bei_offenem_auftrag_der_merker_bleibt(heil, zustand):
    heil.ergebnis = "success"
    _setze(heil.root, "laden-offen", "boot-alt")
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    updater.State(current="0.3.0", **zustand).save(heil.root / "updater" / "state.json")
    assert heil.heilen() == 0
    assert heil.systemctl.docker_aufrufe() == [] and _zaehler(heil) is None
    assert _host(heil.root, "laden-offen") == "boot-alt"


@pytest.mark.parametrize("zustand", [{"in_progress": {"version": "0.4.0"}}, {"system": SYSTEM}], ids=["in_progress", "system"])
def test_ein_heilgrund_dieses_boots_heilt_bei_gescheitertem_docker_trotz_offenem_auftrag(heil, zustand):
    """Ein Auftrag entsteht im Fenster vor der Sperre, heilen verweigert, firstboot startet neu, Docker scheitert im selben
    Boot: der zweite Aufruf darf nicht erneut verweigern, der Updater braucht Docker."""
    heil.ergebnis = "start-limit-hit"
    _setze(heil.root, "laden-offen", "boot-alt")
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    updater.State(current="0.3.0", **zustand).save(heil.root / "updater" / "state.json")
    assert heil.heilen() == 0
    assert heil.systemctl.docker_aufrufe() == AUFRUFE and _zaehler(heil) == "1"
    assert _host(heil.root, "heilung") == "boot-1" and _host(heil.root, "laden-offen") is None


def test_ein_heilgrund_eines_anderen_boots_zaehlt_nicht_als_weg_laden_offen(heil):
    _setze(heil.root, "heilgrund", "boot-0 laden-offen boot-x")
    updater.State(current="0.3.0", in_progress={"version": "0.4.0"}).save(heil.root / "updater" / "state.json")
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == AUFRUFE


def test_ohne_anstoss_heilt_heilen_nicht(heil, caplog):
    """Weder Heilgrund dieses Boots noch gescheitertes docker.service: gesunder Speicher bleibt, Docker unberuehrt."""
    heil.ergebnis = "success"
    _setze(heil.root, "laden-offen", "boot-alt")
    with caplog.at_level(logging.INFO):
        assert heil.heilen() == 0
    assert heil.systemctl.aufrufe == [] and (heil.speicher[0] / "buildkit" / "meta.db").is_file()
    assert _zaehler(heil) is None and _host(heil.root, "heilung") is None
    assert any("Anstoss" in r.getMessage() for r in caplog.records)


def test_ein_heilgrund_dieses_boots_heilt_auch_bei_gesundem_docker(heil):
    heil.ergebnis = "success"
    _setze(heil.root, "heilgrund", "boot-1 laden-offen boot-alt")
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == AUFRUFE


def test_ein_nicht_lesbares_docker_ergebnis_gilt_als_nicht_erfolgreich(heil):
    heil.ergebnis = "unbekannt"
    assert heil.heilen() == 0 and heil.systemctl.docker_aufrufe() == AUFRUFE


# --- Lade-Sperre: die Heilung loescht den Merker `laden-offen` und setzt Docker zurueck, nie unter einem ladenden Updater ---


def _heilen_im_faden(heil):
    """Startet `heil.heilen()` in einem Faden; liefert (Faden, Ergebnisliste)."""
    ergebnis = []
    faden = threading.Thread(target=lambda: ergebnis.append(heil.heilen()), daemon=True)
    faden.start()
    return faden, ergebnis


def _lade_sperre_frei(root):
    (root / "updater").mkdir(parents=True, exist_ok=True)
    fd = os.open(root / "updater" / "laden.lock", os.O_RDONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_die_heilung_wartet_auf_einen_ladenden_updater_und_laesst_docker_und_merker_in_ruhe(heil):
    _setze(heil.root, "laden-offen", "boot-alt")
    with bundles.laden_sperre(heil.root):  # der Updater laedt gerade
        faden, ergebnis = _heilen_im_faden(heil)
        faden.join(0.5)
        assert faden.is_alive() and heil.systemctl.aufrufe == [] and heil.ereignisse == []
        assert _host(heil.root, "laden-offen") == "boot-alt" and _host(heil.root, "heilung") is None
    faden.join(5)
    assert ergebnis == [0] and heil.systemctl.docker_aufrufe() == AUFRUFE


def test_die_verweigerung_loescht_den_merker_erst_nach_der_lade_sperre(heil):
    _setze(heil.root, "laden-offen", "boot-alt")
    _setze(heil.root, "speicherheilungen", "2")  # Obergrenze erreicht: Verweigerung
    with bundles.laden_sperre(heil.root):
        faden, ergebnis = _heilen_im_faden(heil)
        faden.join(0.5)
        assert faden.is_alive() and _host(heil.root, "laden-offen") == "boot-alt" and heil.systemctl.aufrufe == []
    faden.join(5)
    assert ergebnis == [0] and _host(heil.root, "laden-offen") is None and heil.systemctl.docker_aufrufe() == []


def test_ohne_anstoss_wartet_die_heilung_nicht_auf_die_lade_sperre(heil):
    heil.ergebnis = "success"  # kein Heilgrund, docker.service gesund
    with bundles.laden_sperre(heil.root):
        faden, ergebnis = _heilen_im_faden(heil)
        faden.join(2)
        assert not faden.is_alive() and ergebnis == [0]


def test_die_lade_sperre_wird_vor_der_compose_sperre_genommen_und_danach_frei(heil):
    stand = []

    class Pruefsperre:
        @contextlib.contextmanager
        def sperre(self):
            stand.append(_lade_sperre_frei(heil.root))  # unter der Compose-Sperre haelt die Heilung die Lade-Sperre schon
            yield

    heil.compose = Pruefsperre()
    assert heil.heilen() == 0
    assert stand == [False] and _lade_sperre_frei(heil.root)
