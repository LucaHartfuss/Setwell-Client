"""rauc_bundle.py: Manifest, Bundle-Verzeichnis, Versionspruefung im Image und die Verdrahtung des rauc-Containers. `docker`
und `openssl` sind Attrappen im PATH (rauc_attrappe.py); die Attrappe von `docker run` fuehrt das Programm im Container nach
und prueft dabei, was der echte Container braucht: jeder Pfad, den er bekommt, liegt im gemounteten Ordner. Ob echtes rauc
das Ergebnis annimmt, zeigt tests/test_gateway_rauc.sh (Signieren) und der Lauf mit echten Images (Bericht Task 5).
"""
import configparser
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest
import rauc_attrappe

import rauc_bundle
import rauc_signieren
from rauc_bundle import BundleFehler
from signieren import SigniereFehler
from smartheat_host import bundles

VERSION = "1.2.3"
URI = "pkcs11:token=Setwell%20Release;object=release-key;type=private?pin-value=GEHEIME-PIN-4711"



@pytest.fixture
def umgebung(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("docker", "openssl"):
        (bin_dir / name).write_text(rauc_attrappe.skript())
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("ATTRAPPE_LOG", str(tmp_path / "aufrufe.log"))
    monkeypatch.setenv("ATTRAPPE_IMAGE", json.dumps({rauc_bundle.IMAGE_VERSION_PY: f'GATEWAY_VERSION = "{VERSION}"\n',
                                                     rauc_bundle.IMAGE_VERSION_DATEI: f"{VERSION}\n"}))
    for name in ("ATTRAPPE_FEHLER", "ATTRAPPE_MELDUNG"):
        monkeypatch.delenv(name, raising=False)
    for name, inhalt in (("system.ext4", b"S" * 4096), ("boot.vfat", b"B" * 2048), ("release.crt", b"cert"),
                         ("release.key", b"key"), ("roots.pem", b"roots")):
        (tmp_path / name).write_bytes(inhalt)

    class Umgebung:
        system, boot, zertifikat = tmp_path / "system.ext4", tmp_path / "boot.vfat", tmp_path / "release.crt"
        schluessel, roots = str(tmp_path / "release.key"), tmp_path / "roots.pem"
        ziel, arbeit = tmp_path / "out" / "system.raucb", tmp_path / "out" / "arbeit"

        @staticmethod
        def aufrufe(prog: str | None = None) -> list[dict]:
            pfad = tmp_path / "aufrufe.log"
            alle = [json.loads(zeile) for zeile in pfad.read_text().splitlines()] if pfad.exists() else []
            return [a for a in alle if prog is None or a["prog"] == prog]

        @classmethod
        def baue(cls, schluessel: str | None = None, version: str = VERSION, hook: bool = False) -> str | None:
            cls.ziel.parent.mkdir(exist_ok=True)
            return rauc_bundle.baue(version, cls.system, cls.boot, cls.ziel, zertifikat=cls.zertifikat,
                                    schluessel=schluessel or cls.schluessel, roots=cls.roots, arbeit=cls.arbeit, hook=hook)

    return Umgebung


def test_manifest_des_bundles():
    text = rauc_bundle.manifest_text(VERSION)
    assert text == ("[update]\ncompatible=smartheat-gateway-pi5\nversion=1.2.3\n\n[bundle]\nformat=verity\n\n"
                    "[image.rootfs]\nfilename=system-1.2.3.ext4\n\n[image.boot]\nfilename=boot-1.2.3.vfat\n")
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.read_string(text)
    assert dict(parser["update"]) == {"compatible": "smartheat-gateway-pi5", "version": VERSION}
    assert dict(parser["bundle"]) == {"format": "verity"}
    # die Slot-Klassen heissen wie die der system.conf des Geraets
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(rauc_signieren.SYSTEM_CONF_IN.read_text())
    klassen = {s.split(".")[1] for s in conf.sections() if s.startswith("slot.")}
    assert klassen == {s.split(".")[1] for s in parser.sections() if s.startswith("image.")} == {"rootfs", "boot"}


@pytest.mark.parametrize("version", ["1.2", "v1.2.3", "1.2.3-rc1", "../x", ""])
def test_manifest_lehnt_eine_ungueltige_version_ab(version):
    with pytest.raises(bundles.ManifestError, match="X.Y.Z"):
        rauc_bundle.manifest_text(version)


def test_compatible_ist_das_des_manifests_der_bundles():
    assert f"compatible={bundles.SYSTEM_COMPATIBLE}\n" in rauc_bundle.manifest_text(VERSION)


def test_ablauf_und_dateien_im_bundle(umgebung):
    u = umgebung
    u.baue()
    assert u.ziel.read_bytes() == b"SYSTEM-BUNDLE" and stat.S_IMODE(u.ziel.stat().st_mode) == 0o644
    (bundle,) = (a for a in u.aufrufe("docker-run") if a["programm"][:2] == ["rauc", "bundle"])
    assert [a["programm"][0] for a in u.aufrufe("docker-run")] == ["debugfs", "debugfs"] + ["rauc"] * 5
    assert bundle["raucm"] == rauc_bundle.manifest_text(VERSION)
    assert sorted(bundle["inhalt"]) == ["boot-1.2.3.vfat", "manifest.raucm", "system-1.2.3.ext4"]
    # harte Verknuepfung: dieselben Bytes ohne Kopie von mehreren GB
    assert bundle["inhalt"]["system-1.2.3.ext4"] == [u.system.stat().st_ino, 4096]
    assert bundle["inhalt"]["boot-1.2.3.vfat"] == [u.boot.stat().st_ino, 2048]
    assert bundle["kette_da"] is True  # die Wegwerf-Kette lag beim Bau da
    assert (u.system.read_bytes(), u.boot.read_bytes()) == (b"S" * 4096, b"B" * 2048)  # die Quellen bleiben


def test_container_sieht_genau_die_buehne_unter_demselben_pfad(umgebung):
    """Review Task 1 (a): rauc in einem Container sieht nur gemountete Pfade. Alle Arbeitsdateien (system.conf, sig.cms,
    sig.neu), das Rohbundle, das Ergebnis, die Roots und die Wegwerf-CA liegen in der Buehne, die 1:1 gemountet ist."""
    u = umgebung
    u.baue()
    buehne = str(u.arbeit.resolve())
    laeufe = u.aufrufe("docker-run")
    assert len(laeufe) == 7
    for lauf in laeufe:
        o = lauf["optionen"]
        assert o[:5] == ["--rm", "--network", "none", "--security-opt", "label=disable"], o
        assert o[o.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        assert o[o.index("-v") + 1] == f"{buehne}:{buehne}" and o.count("-v") == 1  # nur die Buehne, sonst nichts
        assert o[o.index("-w") + 1] == buehne
        assert lauf["bild"] == rauc_bundle.RAUC_IMAGE
        assert lauf["ausserhalb"] == [], lauf
    # die Schritte der Signierung nennen die Buehne wirklich (Gegenprobe: der Test sieht die Pfade)
    sigs = [eintrag["programm"] for eintrag in laeufe if "extract-signature" in eintrag["programm"]]
    assert sigs and all(a.startswith(f"{buehne}/") for a in sigs[0] if a.startswith("/"))
    assert any(a.startswith(f"{buehne}/arbeit/rauc-signieren-") for a in sigs[0])
    assert any(a.endswith(f"{buehne}/kette/root.crt") for a in sigs[0])
    ersetzen = next(eintrag["programm"] for eintrag in laeufe if "replace-signature" in eintrag["programm"])
    assert f"{buehne}/roots.pem" in ersetzen  # die Roots als Kopie in der Buehne, nicht der Pfad des Aufrufers
    assert str(u.roots) not in " ".join(sum((eintrag["programm"] for eintrag in laeufe), []))


def test_buehne_ist_danach_weg_samt_wegwerf_schluessel(umgebung):
    u = umgebung
    u.baue()
    assert not u.arbeit.exists()
    assert sorted(p.name for p in u.ziel.parent.iterdir()) == ["system.raucb"]


def test_rauc_bild_wird_gebaut_mit_digest_gepinnt_und_tag_nach_inhalt(umgebung):
    u = umgebung
    u.baue()
    (bau,) = u.aufrufe("docker")
    assert bau["argv"] == ["build", "--quiet", "-t", rauc_bundle.RAUC_IMAGE, "-"]
    assert bau["stdin"] == rauc_bundle.DOCKERFILE
    assert bau["stdin"].startswith(f"FROM {rauc_bundle.BASIS_IMAGE}\n")
    assert rauc_bundle.BASIS_IMAGE.split("@")[1] == "sha256:913f6706df59a68922d1dd08f78c2476560a8d367897200a6005b00e5f67c2d5"
    assert all(p in bau["stdin"] for p in ("rauc", "squashfs-tools", "e2fsprogs", "1\\.13", "install -d -m 1777 /var/lib/rauc"))
    assert "setwell-rauc:" + hashlib.sha256(rauc_bundle.DOCKERFILE.encode()).hexdigest()[:12] == rauc_bundle.RAUC_IMAGE


def test_basis_image_ist_in_den_docker_tests_derselbe_digest():
    tests = Path(__file__).resolve().parents[3] / "tests"
    for skript in ("test_gateway_install.sh", "test_gateway_rauc.sh"):
        assert rauc_bundle.BASIS_IMAGE in (tests / skript).read_text(), skript


def test_openssl_laeuft_auf_dem_rechner_der_schluessel_kommt_nie_in_den_container(umgebung):
    u = umgebung
    u.baue(URI)
    signiert = [a["argv"] for a in u.aufrufe("openssl") if "-sign" in a["argv"]]
    assert len(signiert) == 1 and signiert[0][signiert[0].index("-inkey") + 1] == URI
    assert signiert[0][:6] == ["cms", "-sign", "-provider", "pkcs11", "-provider", "default"]
    container = u.aufrufe("docker-run") + u.aufrufe("docker")
    assert len(container) == 8  # Gegenprobe: es gibt Aufrufe, die hier geprueft werden
    for aufruf in container:
        assert "GEHEIME-PIN" not in json.dumps(aufruf) and "pkcs11" not in json.dumps(aufruf)


@pytest.mark.parametrize("antwort", [
    {rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "1.2.4"\n', rauc_bundle.IMAGE_VERSION_DATEI: "1.2.3\n"},
    {rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "1.2.3"\n', rauc_bundle.IMAGE_VERSION_DATEI: "1.2.4\n"},
    {rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "0.9.0"\n', rauc_bundle.IMAGE_VERSION_DATEI: "0.9.0\n"},
    {rauc_bundle.IMAGE_VERSION_PY: "nichts\n", rauc_bundle.IMAGE_VERSION_DATEI: "1.2.3\n"},
    {rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "1.2.3"\n', rauc_bundle.IMAGE_VERSION_DATEI: "1.2.3.4\n"},
    {rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "1.2.3"\n', rauc_bundle.IMAGE_VERSION_DATEI: ""},
], ids=["version.py", "VERSION", "beide-anders", "version.py-leer", "VERSION-vier-teile", "VERSION-leer"])
def test_image_mit_anderer_version_wird_abgelehnt_bevor_gebaut_wird(umgebung, monkeypatch, antwort):
    """Review Task 3 (uebergreifend): traegt das Host-Paket im Image nicht die Release-Version, fiele jedes Geraet mit
    `start_fehlgeschlagen` zurueck. Gelesen wird die Datei im Image, vor `rauc bundle`."""
    u = umgebung
    monkeypatch.setenv("ATTRAPPE_IMAGE", json.dumps(antwort))
    with pytest.raises(BundleFehler, match="Image"):
        u.baue()
    assert not u.ziel.exists() and not u.arbeit.exists()
    assert all(a["programm"][0] == "debugfs" for a in u.aufrufe("docker-run"))  # kein rauc bundle, kein openssl
    assert u.aufrufe("openssl") == []


def test_version_wird_in_der_datei_des_images_gelesen_nicht_im_namen(umgebung):
    u = umgebung
    u.baue()
    gelesen = [(a["programm"][2], a["image"]) for a in u.aufrufe("docker-run") if a["programm"][0] == "debugfs"]
    buehne = u.arbeit.resolve()
    assert gelesen == [(f"cat {rauc_bundle.IMAGE_VERSION_PY}", f"{buehne}/inhalt/system-1.2.3.ext4"),
                       (f"cat {rauc_bundle.IMAGE_VERSION_DATEI}", f"{buehne}/inhalt/system-1.2.3.ext4")]
    assert [a["programm"][:2] for a in u.aufrufe("docker-run") if a["programm"][0] == "debugfs"] == [["debugfs", "-R"]] * 2


@pytest.mark.parametrize("schritt", ["build", "debugfs", "bundle", "extract-signature", "verify", "sign",
                                     "replace-signature", "info", "info-hooks"])
def test_fehler_in_jedem_schritt_laesst_weder_ergebnis_noch_buehne_zurueck(umgebung, monkeypatch, capfd, schritt):
    u = umgebung
    monkeypatch.setenv("ATTRAPPE_FEHLER", schritt)
    monkeypatch.setenv("ATTRAPPE_MELDUNG", f"Grund {schritt} {URI}")
    with pytest.raises(SigniereFehler):
        u.baue(URI)
    assert not u.ziel.exists() and not u.arbeit.exists()
    ausgabe = capfd.readouterr()
    assert f"Grund {schritt} [Schluessel]" in ausgabe.err and ausgabe.out == ""  # die Meldung kommt geschwaerzt durch
    assert "GEHEIME-PIN" not in ausgabe.err and "pkcs11:" not in ausgabe.err


def test_vorhandenes_ergebnis_oder_vorhandene_buehne_wird_nie_ueberschrieben(umgebung):
    u = umgebung
    u.ziel.parent.mkdir()
    u.ziel.write_bytes(b"ALT")
    with pytest.raises(BundleFehler, match="existiert"):
        u.baue()
    assert u.ziel.read_bytes() == b"ALT" and u.aufrufe() == []
    u.ziel.unlink()
    u.arbeit.mkdir()
    (u.arbeit / "fremd").write_text("meins")
    with pytest.raises(BundleFehler, match="existiert"):
        u.baue()
    assert (u.arbeit / "fremd").read_text() == "meins" and u.aufrufe() == []


@pytest.mark.parametrize("fehlt", ["system", "boot", "zertifikat", "roots"])
def test_fehlende_eingabe_scheitert_ohne_aufruf(umgebung, fehlt):
    u = umgebung
    getattr(u, fehlt).unlink()
    with pytest.raises(BundleFehler, match="fehlt"):
        u.baue()
    assert u.aufrufe() == [] and not u.arbeit.exists()


def test_ungueltige_version_scheitert_ohne_aufruf(umgebung):
    u = umgebung
    with pytest.raises(bundles.ManifestError, match="X.Y.Z"):
        u.baue(version="1.2")
    assert u.aufrufe() == [] and not u.arbeit.exists()


def test_kopie_wenn_verknuepfen_nicht_geht(umgebung, monkeypatch):
    """Andere Dateisysteme (os.link scheitert): die Images werden kopiert, das Bundle entsteht trotzdem."""
    u = umgebung

    def kein_link(*_):
        raise OSError("Invalid cross-device link")

    monkeypatch.setattr(os, "link", kein_link)
    u.baue()
    (bundle,) = (a for a in u.aufrufe("docker-run") if a["programm"][:2] == ["rauc", "bundle"])
    assert bundle["inhalt"]["system-1.2.3.ext4"][0] != u.system.stat().st_ino
    assert bundle["inhalt"]["system-1.2.3.ext4"][1] == 4096 and bundle["inhalt"]["boot-1.2.3.vfat"][1] == 2048


def _main_args(u, *zusatz, version=VERSION):
    return ["--version", version, "--system", str(u.system), "--boot", str(u.boot), "--zertifikat", str(u.zertifikat),
            "--schluessel", u.schluessel, "--roots", str(u.roots), "--arbeit", str(u.arbeit), "--out", str(u.ziel), *zusatz]


def test_main_exit_0_und_1(umgebung, capfd, monkeypatch):
    u = umgebung
    u.ziel.parent.mkdir()
    args = _main_args(u, "--ohne-hook")
    assert rauc_bundle.main(args) == 0
    assert u.ziel.read_bytes() == b"SYSTEM-BUNDLE"
    assert "OK" in capfd.readouterr().err
    assert rauc_bundle.main(args) == 1  # Ergebnis existiert: nichts ueberschrieben
    assert "existiert" in capfd.readouterr().err
    monkeypatch.setenv("ATTRAPPE_IMAGE", json.dumps({rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "9.9.9"\n',
                                                     rauc_bundle.IMAGE_VERSION_DATEI: "9.9.9\n"}))
    u.ziel.unlink()
    assert rauc_bundle.main(args) == 1
    assert "Release hat 1.2.3" in capfd.readouterr().err and not u.ziel.exists()


def test_main_falscher_aufruf_exit_2():
    with pytest.raises(SystemExit) as ende:
        rauc_bundle.main(["--version", VERSION])
    assert ende.value.code == 2


# --- Hook fuer Bestandsgeraete: Manifest, Pflichtangabe, Nachpruefung des fertigen Bundles, Ausbau ---------------------------
HOOK_ABSCHNITT = "[hooks]\nfilename=rauc_hook_bestand.sh\nhooks=install-check\n\n"


def info_json(hooks=(), *, version=VERSION, compatible=bundles.SYSTEM_COMPATIBLE, images=None, ohne=()) -> str:
    """`rauc info --output-format=json` wie in RAUC 1.13 (src/main.c); `ohne` nennt Schluessel, die fehlen."""
    info = {"compatible": compatible, "version": version, "description": "", "build": "", "format": "verity",
            "hooks": list(hooks), "hash": "0" * 64,
            "images": [{"slot-class": "rootfs"}, {"slot-class": "boot"}] if images is None else images}
    return json.dumps({k: v for k, v in info.items() if k not in ohne}) + "\n"


@pytest.mark.parametrize("info", [info_json(ohne=("images",)), info_json(images=[]), info_json(images={}),
                                  info_json(images=[{"slot-class": "rootfs"}])], ids=["fehlt", "leer", "keine-liste", "eines"])
def test_images_unvollstaendig_ist_nicht_verstanden(info):
    with pytest.raises(rauc_bundle.BundleFehler, match="images"):
        rauc_bundle.hooks_aus_info(info, VERSION)


def test_manifest_mit_hook_nennt_hook_datei_und_install_check():
    ohne = rauc_bundle.manifest_text(VERSION)
    mit = rauc_bundle.manifest_text(VERSION, hook=True)
    assert HOOK_ABSCHNITT not in ohne and "hooks" not in ohne  # ohne Wunsch bytegleich wie zuvor
    assert mit == ohne.replace("[image.rootfs]", HOOK_ABSCHNITT + "[image.rootfs]")
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.read_string(mit)
    assert dict(parser["hooks"]) == {"filename": "rauc_hook_bestand.sh", "hooks": "install-check"}


def test_bau_mit_hook_legt_die_datei_ausfuehrbar_ins_bundle_und_gibt_die_pruefsumme(umgebung):
    u = umgebung
    summe = u.baue(hook=True)
    assert summe == hashlib.sha256(rauc_bundle.HOOK_DATEI.read_bytes()).hexdigest()
    (bundle,) = (a for a in u.aufrufe("docker-run") if a["programm"][:2] == ["rauc", "bundle"])
    assert sorted(bundle["inhalt"]) == ["boot-1.2.3.vfat", "manifest.raucm", "rauc_hook_bestand.sh", "system-1.2.3.ext4"]
    assert bundle["raucm"] == rauc_bundle.manifest_text(VERSION, hook=True)
    assert bundle["modi"]["rauc_hook_bestand.sh"] == 0o755


def test_die_pruefsumme_gehoert_der_verpackten_kopie_nicht_der_quelle_danach(umgebung, monkeypatch, tmp_path):
    quelle = tmp_path / rauc_bundle.HOOK_DATEI.name
    quelle.write_bytes(b"#!/bin/sh\nexit 10\n")
    monkeypatch.setattr(rauc_bundle, "HOOK_DATEI", quelle)
    echt = rauc_bundle.pruefe_hooks

    def aendern(*args):
        quelle.write_bytes(b"geaendert waehrend des Baus")
        echt(*args)

    monkeypatch.setattr(rauc_bundle, "pruefe_hooks", aendern)
    assert umgebung.baue(hook=True) == hashlib.sha256(b"#!/bin/sh\nexit 10\n").hexdigest()


def test_bau_ohne_hook_hat_keine_hook_datei_und_keine_pruefsumme(umgebung):
    u = umgebung
    assert u.baue() is None
    (bundle,) = (a for a in u.aufrufe("docker-run") if a["programm"][:2] == ["rauc", "bundle"])
    assert sorted(bundle["inhalt"]) == ["boot-1.2.3.vfat", "manifest.raucm", "system-1.2.3.ext4"]
    assert bundle["raucm"] == rauc_bundle.manifest_text(VERSION)


@pytest.mark.parametrize("hook", [False, True])
def test_fertiges_bundle_wird_mit_rauc_info_ausgewertet_nach_dem_signieren(umgebung, hook):
    u = umgebung
    u.baue(hook=hook)
    programme = [a["programm"] for a in u.aufrufe("docker-run")]
    assert programme[-1][:4] == ["rauc", "info", "--no-verify", "--output-format=json"]
    assert "replace-signature" in programme[-3] and "info" in programme[-2] and "--no-verify" not in programme[-2]
    buehne = str(u.arbeit.resolve())
    assert programme[-1][4].startswith(f"{buehne}/") and programme[-1][4].endswith(bundles.SYSTEM_NAME)
    assert len(programme[-1]) == 5
    assert u.ziel.read_bytes() == b"SYSTEM-BUNDLE"


@pytest.mark.parametrize("hook, info, grund", [
    (True, info_json(), "install-check"),                                                  # verlangt, aber nicht drin
    (False, info_json(["install-check"]), "install-check"),                                # nicht verlangt, aber drin
    (True, info_json(["install-check", "pre-install"]), "pre-install"),                    # mehr als install-check
    (True, info_json(["install-check"], images=[{"slot-class": "rootfs", "hooks": ["post-install"]}, {"slot-class": "boot"}]),
     "post-install"),                                                                      # Hook an einem Image
    (False, info_json(["pre-install"]), "pre-install"),
    (False, "", "verstanden"),                                                             # leere Ausgabe ist kein „kein Hook“
    (False, "irgendwas ganz anderes\n", "verstanden"),
    (True, info_json(ohne=("hooks",)), "verstanden"),                                      # Schluessel hooks fehlt
    (False, info_json(version="1.2.4"), "verstanden"),                                     # falsche Version
    (False, info_json(compatible="fremd"), "verstanden"),
])
def test_nachpruefung_scheitert_ohne_liegengebliebenes_ergebnis(umgebung, monkeypatch, hook, info, grund):
    u = umgebung
    monkeypatch.setenv("ATTRAPPE_INFO", info)
    with pytest.raises(BundleFehler, match=grund):
        u.baue(hook=hook)
    assert not u.ziel.exists() and not u.arbeit.exists()
    assert sorted(p.name for p in u.ziel.parent.iterdir()) == []


@pytest.mark.parametrize("text, erwartet", [
    (info_json(), frozenset()),
    (info_json(["install-check"]), frozenset({"install-check"})),
    (info_json(["install-check"], images=[{"slot-class": "rootfs", "hooks": []}, {"hooks": {}}]),
     frozenset({"install-check"})),                                                        # leere Slot-Hooks sind kein Hook
    (info_json(["install-check", "post-install"]), frozenset({"install-check", "post-install"})),
    (info_json(["pre-install", "install-check"]), frozenset({"install-check", "pre-install"})),
])
def test_hooks_aus_info_liest_die_hooks_aus_dem_json(text, erwartet):
    assert rauc_bundle.hooks_aus_info(text, VERSION) == erwartet


@pytest.mark.parametrize("text", [
    "", "x\n", "[]", "null", info_json(ohne=("hooks",)), info_json(ohne=("version",)), info_json(ohne=("compatible",)),
    info_json(version="1.2.4"), info_json(compatible="fremd"), json.dumps({"hooks": "install-check"}),
    info_json(["evil-hook"]), info_json([1]), info_json(["install-check"]).replace('["install-check"]', '"install-check"'),
    info_json(images=[{"slot-class": "rootfs", "hooks": ["post-install"]}, {"slot-class": "boot"}]),
    info_json(images=[{"slot-class": "rootfs", "tiefer": {"hooks": {"post-install": "x.sh"}}}, {"slot-class": "boot"}]),
    info_json(images=[{"slot-class": "rootfs"}, {"boot": {"hooks": ["pre-install"]}}]),
])
def test_hooks_aus_info_lehnt_unverstaendliches_ab(text):
    with pytest.raises(BundleFehler, match="rauc info"):
        rauc_bundle.hooks_aus_info(text, VERSION)


@pytest.mark.parametrize("version", ["1.3.0", "1.3.1", "2.0.0"])
def test_hook_ab_1_3_0_wird_im_bau_abgelehnt_ohne_aufruf(umgebung, version):
    u = umgebung
    with pytest.raises(BundleFehler, match="1.3.0"):
        u.baue(version=version, hook=True)
    assert u.aufrufe() == [] and not u.arbeit.exists()


def test_fehlt_die_hook_datei_scheitert_der_bau_ohne_aufruf(umgebung, monkeypatch, tmp_path):
    u = umgebung
    monkeypatch.setattr(rauc_bundle, "HOOK_DATEI", tmp_path / "fehlt.sh")
    with pytest.raises(BundleFehler, match="fehlt"):
        u.baue(hook=True)
    assert u.aufrufe() == [] and not u.arbeit.exists()


@pytest.mark.parametrize("version, hook, ohne, ergebnis", [
    ("1.2.9", True, False, True), ("1.2.9", False, True, False), ("1.3.0", False, False, False),
    ("1.3.0", False, True, False), ("2.0.0", False, False, False),
])
def test_hook_wahl_gueltige_angaben(version, hook, ohne, ergebnis):
    assert rauc_bundle.hook_wahl(version, hook, ohne) is ergebnis


@pytest.mark.parametrize("version, hook, ohne", [
    ("1.2.9", False, False), ("1.2.9", True, True), ("1.1.4", False, False), ("1.3.0", True, False),
    ("1.3.0", True, True), ("1.4.0", True, False), ("2.0.0", True, False),
])
def test_hook_wahl_ungueltige_angaben(version, hook, ohne):
    with pytest.raises(rauc_bundle.AufrufFehler):
        rauc_bundle.hook_wahl(version, hook, ohne)


@pytest.mark.parametrize("zusatz, version", [
    ((), "1.2.3"), (("--hook-bestand", "--ohne-hook"), "1.2.3"), (("--hook-bestand",), "1.3.0"),
    (("--hook-bestand",), "1.3.1"), (("--hook-bestand", "--ohne-hook"), "1.3.0"),
])
def test_main_falsche_hook_angabe_exit_2_ohne_aufruf(umgebung, zusatz, version):
    u = umgebung
    u.ziel.parent.mkdir()
    with pytest.raises(SystemExit) as ende:
        rauc_bundle.main(_main_args(u, *zusatz, version=version))
    assert ende.value.code == 2
    assert u.aufrufe() == [] and not u.ziel.exists() and not u.arbeit.exists()


def test_main_mit_hook_bestand_gibt_die_pruefsumme_aus(umgebung, capfd):
    u = umgebung
    u.ziel.parent.mkdir()
    assert rauc_bundle.main(_main_args(u, "--hook-bestand")) == 0
    fehlerausgabe = capfd.readouterr().err
    summe = hashlib.sha256(rauc_bundle.HOOK_DATEI.read_bytes()).hexdigest()
    assert f"sha256 {summe}" in fehlerausgabe and "install-check" in fehlerausgabe


def test_main_ohne_hook_sagt_es_in_der_ausgabe(umgebung, capfd):
    u = umgebung
    u.ziel.parent.mkdir()
    assert rauc_bundle.main(_main_args(u, "--ohne-hook")) == 0
    assert "ohne Hook" in capfd.readouterr().err


def test_main_ab_1_3_0_geht_ohne_angabe(umgebung, capfd, monkeypatch):
    u = umgebung
    monkeypatch.setenv("ATTRAPPE_IMAGE", json.dumps({rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "1.3.0"\n',
                                                     rauc_bundle.IMAGE_VERSION_DATEI: "1.3.0\n"}))
    u.ziel.parent.mkdir()
    assert rauc_bundle.main(_main_args(u, version="1.3.0")) == 0


# --- Ausbau-Waechter: ab 1.3.0 darf die Hook-Datei nicht mehr existieren ---------------------------------------------------
def ausbau_faellig(version: str, hook_datei_existiert: bool) -> bool:
    """Wahr, wenn die Frist des Hooks abgelaufen ist (Version mindestens 1.3.0) und die Datei noch da ist."""
    return hook_datei_existiert and bundles.parse_version(version) >= rauc_bundle.HOOK_ENDE


@pytest.mark.parametrize("version, existiert, faellig", [
    ("1.2.9", True, False), ("1.3.0", True, True), ("1.3.0", False, False), ("1.10.0", True, True), ("2.0.0", True, True),
    ("1.1.2", True, False),
])
def test_ausbau_waechter_logik(version, existiert, faellig):
    assert ausbau_faellig(version, existiert) is faellig


def test_hook_datei_ist_nach_der_frist_geloescht():
    """Rot, sobald gateway/VERSION mindestens 1.3.0 ist und rauc_hook_bestand.sh noch existiert: dann die Datei samt
    Pflichtangabe in rauc_bundle.py und release_lokal.sh entfernen (kein Gateway mit 1.1.x darf mehr im Feld sein)."""
    version = (Path(__file__).resolve().parents[2] / "VERSION").read_text().strip()
    assert not ausbau_faellig(version, rauc_bundle.HOOK_DATEI.exists()), (
        f"gateway/VERSION {version}: rauc_hook_bestand.sh, --hook-bestand und --ohne-hook ausbauen")
