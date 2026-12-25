"""release_lokal.sh: Bau, Pruefung, Signatur und Upload am Betreiberrechner. `docker` (Image-Bau, rauc-Container) und `scp` sind
Attrappen im PATH; Git, build_bundle.py, verify_bundle.py und signieren.py laufen echt. Das Skript liegt in einem
Wegwerf-Repo (`gateway` ist dort ein Symlink auf den Checkout; fuer das System-Bundle ein Ordner aus Symlinks mit eigener
VERSION, Attrappe make_image.sh und eigenem Schluesselbund, `werk_system`), damit Tag und Arbeitsbaum echt geprueft werden,
ohne dass der Checkout selbst angefasst wird. Tags tragen eine SSH-Signatur (git tag -s mit gpg.format=ssh); die Schluesselliste
kommt aus origin/main (ein Wegwerf-Repo `ablage`), nicht aus dem Checkout und nicht aus der Git-Konfiguration; ebenso die
gepinnte Liste der Release-Roots (`gateway/host/release-roots.sha256`). `werk.kette` ist eine Kette mit Produktions-Root (ohne
"(Test)" im Namen), deren Root in dieser Liste steht, wie bei einem echten Release; `werk.test_kette` ist die Wegwerf-Kette
des Probelaufs."""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import rauc_attrappe
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import ca
import rauc_bundle

GW = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
TAG = f"gateway-v{VERSION}"
ZIEL = "bundles@ablage.example.org:/srv/setwell/gateway"
BASIS = "https://download.example.org/gateway"
PASSPHRASE = "passphrase-fuer-den-test"
LISTE = "gateway/host/release-roots.sha256"
PLATZHALTER_LISTE = "# Liste\n# SMARTHEAT-PLATZHALTER - die Fingerabdruecke der echten Roots kommen vor dem ersten Release\n"

DOCKER = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from oci_helper import make_oci_archive
logs = Path(os.environ["ATTRAPPE_LOGS"])
if sys.argv[1:3] == ["buildx", "version"]:  # Werkzeug-Versionen fuer den Cache-Schluessel: nicht protokolliert
    print(os.environ.get("ATTRAPPE_BUILDX_VERSION", "github.com/docker/buildx v0.0.0"))
    sys.exit(0)
if sys.argv[1:3] == ["context", "show"]:  # Docker-Kontext fuer den Cache-Schluessel: nicht protokolliert
    print(os.environ.get("ATTRAPPE_DOCKER_CONTEXT", "default"))
    sys.exit(0)
if sys.argv[1:2] == ["version"]:
    print(os.environ.get("ATTRAPPE_DOCKER_VERSION", "0.0.0"))
    sys.exit(0)
if sys.argv[1:3] == ["buildx", "inspect"]:  # Builder fuer den Cache-Schluessel (mit Rauschen, das nicht zaehlen darf): nicht protokolliert
    print(os.environ.get("ATTRAPPE_BUILDX_INSPECT", "Name:   default\\nDriver: docker\\nLast Activity: " + os.environ.get("ATTRAPPE_ZEIT", "0")
                         + "\\nBuildKit version: v0.0.0\\nPlatforms: linux/amd64"))
    sys.exit(0)
with (logs / "docker.log").open("a") as protokoll:
    protokoll.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[0] == "build" or any(a.startswith("setwell-rauc:") for a in args):  # der rauc-Container (rauc_attrappe.py)
    import rauc_attrappe
    sys.argv[0] = "docker"
    rauc_attrappe.main()
    sys.exit(0)
if args[0] == "buildx":  # der Build-Kontext (letztes Argument) zum Zeitpunkt des Aufrufs: danach kann er weg sein
    kontext = Path(args[-1])
    anker = kontext / "heizungsbruecke/src/smartheat_device/anker.pem"
    with (logs / "kontext.log").open("a") as protokoll:
        protokoll.write(json.dumps(dict(kontext=str(kontext), datei=args[args.index("-f") + 1],
                                        anker=anker.read_text() if anker.is_file() else None,
                                        nachtrag=(kontext / "Nachtrag.txt").read_text() if (kontext / "Nachtrag.txt").is_file() else None,
                                        git=(kontext / ".git").exists())) + "\\n")
if args[0] == "buildx" and os.environ.get("ATTRAPPE_BAU_SCHREIBT"):  # der Bau veraendert eine unversionierte Datei im Repo
    Path(os.environ["ATTRAPPE_BAU_SCHREIBT"]).write_text("vom Bau\\n")
if os.environ.get("ATTRAPPE_DOCKER_FEHLER") and sys.argv[1] != "run":
    sys.exit(1)
if args[0] == "run":  # syft: CycloneDX-SBOM auf stdout
    if os.environ.get("ATTRAPPE_SYFT_FEHLER"):
        sys.exit(1)
    print(os.environ.get("ATTRAPPE_SBOM") or json.dumps(dict(bomFormat="CycloneDX", specVersion="1.7", components=[])))
    sys.exit(0)
ziel = [t.split("=", 1)[1] for t in args[args.index("--output") + 1].split(",") if t.startswith("dest=")][0]
make_oci_archive(Path(ziel), gesperrt=not os.environ.get("ATTRAPPE_OHNE_SPERRE"))
'''
OPENSSL = rauc_attrappe.skript()
SCP = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
quelle = Path(args[args.index("--") + 1])
with (Path(os.environ["ATTRAPPE_LOGS"]) / "scp.log").open("a") as protokoll:
    protokoll.write(json.dumps({{"argv": args, "dateien": sorted(p.name for p in quelle.iterdir())}}) + "\\n")
'''


def _git(repo: Path, *args: str, **env: str) -> str:
    umgebung = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **env}
    return subprocess.run(["git", "-C", str(repo), *args], env=umgebung, capture_output=True, text=True, check=True).stdout


def _echte_kette_anlegen(ziel: Path) -> None:
    """Kette wie ein echtes Release: Root ohne "(Test)" im Namen (ca.root_anlegen), Blatt per ca.ausstellen."""
    ca.root_anlegen(ziel, PASSPHRASE)
    key = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Setwell Release")])).sign(key, hashes.SHA256())
    blatt = ca.ausstellen((ziel / "root.crt").read_bytes(), (ziel / "root.key").read_bytes(), PASSPHRASE,
                          csr.public_bytes(serialization.Encoding.PEM), 12)
    (ziel / "release.crt").write_bytes(blatt)
    (ziel / "release.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                         serialization.NoEncryption()))


@pytest.fixture(scope="module")
def echte_kette_vorlage(tmp_path_factory):
    ziel = tmp_path_factory.mktemp("echte-kette") / "kette"
    _echte_kette_anlegen(ziel)
    return ziel


def _abdruck(root_crt: Path) -> str:
    return x509.load_pem_x509_certificate(root_crt.read_bytes()).fingerprint(hashes.SHA256()).hex()


def _liste_text(*roots: Path) -> str:
    return "# Liste\n" + "".join(f"{_abdruck(root)}  Root {nummer}\n" for nummer, root in enumerate(roots, start=1))


def _liste_auf_origin_main(werk, text: str | None) -> None:
    """Setzt die gepinnte Liste im Remote (Zweig main); `None` entfernt die Datei."""
    datei = werk.ablage / LISTE
    if text is None:
        _git(werk.ablage, "rm", "-q", LISTE)
    else:
        datei.parent.mkdir(parents=True, exist_ok=True)
        datei.write_text(text)
        _git(werk.ablage, "add", LISTE)
    _git(werk.ablage, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "-m", "Liste der Roots")


def _ssh_schluessel(pfad: Path) -> Path:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test@example.org", "-f", str(pfad)], check=True)
    return pfad


@pytest.fixture
def werk(tmp_path, echte_kette_vorlage):
    """Wegwerf-Repo mit einem Commit; Attrappen docker und scp im PATH; erlaubte Signierschluessel in `signers`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "gateway").symlink_to(GW)
    erlaubt = _ssh_schluessel(tmp_path / "erlaubt")
    fremd = _ssh_schluessel(tmp_path / "fremd")
    zeile = 'test@example.org namespaces="git" {}'
    # Die Konfiguration des Betreibers traut hier beiden Schluesseln; massgeblich ist nur origin/main (M-5).
    signers = tmp_path / "signers"
    signers.write_text(zeile.format(erlaubt.with_suffix(".pub").read_text()) + zeile.format(fremd.with_suffix(".pub").read_text()))
    _git(repo, "init", "-q", "-b", "main")
    for schluessel, wert in (("user.name", "Test"), ("user.email", "test@example.org"), ("commit.gpgsign", "false"),
                             ("tag.gpgsign", "false"), ("gpg.format", "ssh"), ("user.signingkey", str(erlaubt)),
                             ("gpg.ssh.allowedSignersFile", str(signers))):
        _git(repo, "config", schluessel, wert)
    kette = tmp_path / "kette"
    shutil.copytree(echte_kette_vorlage, kette)
    test_kette = tmp_path / "test-kette"
    ca.test_kette_anlegen(test_kette)
    ablage = tmp_path / "ablage"  # der Remote origin: sein Zweig main haelt die Schluesselliste und die Liste der Roots
    (ablage / ".github").mkdir(parents=True)
    (ablage / ".github" / "allowed_signers").write_text(zeile.format(erlaubt.with_suffix(".pub").read_text()))
    (ablage / LISTE).parent.mkdir(parents=True)
    (ablage / LISTE).write_text(_liste_text(kette / "root.crt"))
    _git(ablage, "init", "-q", "-b", "main")
    _git(ablage, "add", ".github", "gateway")
    _git(ablage, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "-m", "Liste")
    _git(repo, "remote", "add", "origin", str(ablage))
    _git(repo, "add", "gateway")
    _git(repo, "commit", "-q", "-m", "Stand")
    bin_dir, logs = tmp_path / "bin", tmp_path / "logs"
    bin_dir.mkdir()
    logs.mkdir()
    for name, text in (("docker", DOCKER), ("scp", SCP), ("openssl", OPENSSL)):
        datei = bin_dir / name
        datei.write_text(text)
        datei.chmod(datei.stat().st_mode | stat.S_IXUSR)
    werk = type("Werk", (), {})()
    werk.repo, werk.bin, werk.logs, werk.kette, werk.erlaubt, werk.fremd = repo, bin_dir, logs, kette, erlaubt, fremd
    werk.ablage, werk.test_kette = ablage, test_kette
    werk.aus = tmp_path / "labor-aus"
    werk.cache = tmp_path / "cache"
    return werk


def _signierter_tag(werk, schluessel: Path | None = None):
    _git(werk.repo, "-c", f"user.signingkey={schluessel or werk.erlaubt}", "tag", "-s", "-m", "Release", TAG)


OPENSSL_ECHT = shutil.which("openssl") or "openssl"


def _lauf(werk, *args, version=VERSION, umgebung=None, ohne_system=True, art="funktion"):
    """Ruft das Skript auf. Die meisten Tests pruefen das Container-Bundle: `ohne_system` haengt `--ohne-system` an.

    `art` haengt `--art <art>` an, wenn die Argumente keine `--art` nennen; `art=None` laesst sie weg."""
    argumente = args or ("--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                         "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus))
    if ohne_system:
        argumente = (*argumente, "--ohne-system")
    if art is not None and "--art" not in argumente:
        argumente = (*argumente, "--art", art)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "PATH": f"{werk.bin}:{os.environ['PATH']}", "ATTRAPPE_LOGS": str(werk.logs), "PYTHON": sys.executable,
           "TMPDIR": str(werk.bin.parent), "ATTRAPPE_LOG": str(werk.logs / "rauc.log"),
           "ATTRAPPE_OPENSSL_ECHT": OPENSSL_ECHT, "SHG_RELEASE_CACHE": str(werk.cache),
           "ATTRAPPE_IMAGE": json.dumps({rauc_bundle.IMAGE_VERSION_PY: f'GATEWAY_VERSION = "{VERSION}"\n',
                                         rauc_bundle.IMAGE_VERSION_DATEI: f"{VERSION}\n"})}
    env.pop("SHG_BUNDLE_ZIEL", None)
    env.pop("SHG_BUNDLE_BASIS", None)
    env.update(umgebung or {})
    return subprocess.run(["bash", str(werk.repo / "gateway" / "release" / "release_lokal.sh"), version, *argumente],
                          env=env, capture_output=True, text=True, timeout=300)


def _log(werk, name) -> list:
    pfad = werk.logs / name
    return [json.loads(zeile) for zeile in pfad.read_text().splitlines()] if pfad.exists() else []


def _pruefen(werk, bundle: Path, kette: Path | None = None) -> int:
    umgebung = {**os.environ, "PYTHONPATH": str(GW / "host")}
    return subprocess.run([sys.executable, "-m", "smartheat_host.kette", str((kette or werk.kette) / "root.crt"),
                           str(bundle / "manifest.json"), str(bundle / "manifest.json.sig")], env=umgebung,
                          capture_output=True, text=True).returncode


DATEIEN = ["docker-compose.yml", "gateway-image.oci.tar", "manifest.json", "manifest.json.sig", "mosquitto.conf"]


def _probe(werk, **kwargs):
    return _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                 "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"),
                 "--aus", str(werk.aus), **kwargs)


@pytest.mark.parametrize("art", ["funktion", "treiberfix"])
def test_die_art_der_anfrage_steht_im_signierten_manifest(werk, art):
    ergebnis = _probe(werk, art=art)
    assert ergebnis.returncode == 0, ergebnis.stderr
    manifest = json.loads((werk.aus / VERSION / "manifest.json").read_text())
    assert manifest["art"] == art
    assert manifest["ablauf"].endswith("Z")
    assert _pruefen(werk, werk.aus / VERSION, werk.test_kette) == 0


def test_ohne_art_exit_2_vor_jedem_aufruf(werk):
    ergebnis = _probe(werk, art=None)
    assert ergebnis.returncode == 2
    assert _log(werk, "docker.log") == []
    assert not werk.aus.exists()


def test_unbekannte_art_exit_2_vor_jedem_aufruf(werk):
    ergebnis = _probe(werk, art="wichtig")
    assert ergebnis.returncode == 2
    assert _log(werk, "docker.log") == []
    assert not werk.aus.exists()


def test_sicherheit_ohne_changelog_abschnitt_bricht_vor_der_signatur_ab(werk):
    """Das Gate greift im Ablauf: die Version 9.9.9 hat keinen Abschnitt im Changelog, also nichts signiert, nichts hoch."""
    ergebnis = _probe(werk, art="sicherheit")
    assert ergebnis.returncode == 1
    assert "Changelog" in ergebnis.stderr
    assert not (werk.aus / VERSION / "manifest.json.sig").exists()
    assert _log(werk, "scp.log") == []


def test_release_lokal_probe_baut_und_signiert_ohne_upload(werk):
    (werk.repo / "unversioniert.txt").write_text("Probe darf einen unsauberen Baum haben, ohne Tag\n")
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"),
                     "--aus", str(werk.aus))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert ergebnis.stdout == ""  # keine Werte fuer bundle add: nichts wurde hochgeladen
    assert _log(werk, "scp.log") == []
    bundle = werk.aus / VERSION
    assert sorted(p.name for p in bundle.iterdir()) == DATEIEN
    assert _pruefen(werk, bundle, werk.test_kette) == 0
    build, syft = _log(werk, "docker.log")
    assert build[:2] == ["buildx", "build"] and "--sbom=true" not in build
    assert build[build.index("--attest") + 1] == "type=sbom,generator=" + _sbom_generator()
    assert build[build.index("--platform") + 1] == "linux/arm64"
    assert build[build.index("-f") + 1] == str(werk.repo / "gateway" / "Dockerfile")
    assert build[build.index("--output") + 1] == f"type=oci,dest={werk.aus}/image.oci.tar,rewrite-timestamp=true"
    epoche = _git(werk.repo, "log", "-1", "--format=%ct").strip()
    assert f"SOURCE_DATE_EPOCH={epoche}" in build
    assert build[-1] == str(werk.repo)  # Kontext: die Repo-Wurzel, wie bei docker build -f gateway/Dockerfile .
    assert syft[0] == "run" and (werk.aus / f"gateway-{VERSION}.cdx.json").is_file()


def test_cyclonedx_sbom_per_gepinntem_syft_neben_dem_bundle(werk):
    """SG-16: CycloneDX aus dem OCI-Archiv per syft-Container (Digest gepinnt, ohne Netz, Archiv nur lesend); die Datei
    liegt neben dem Bundle, nicht darin, und geht nicht in die Ablage."""
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 0, ergebnis.stderr
    build, syft = _log(werk, "docker.log")
    assert build[:2] == ["buildx", "build"]
    assert syft[0] == "run" and "--rm" in syft and syft[syft.index("--network") + 1] == "none"
    image = next(a for a in syft if a.startswith("anchore/syft:"))
    assert re.fullmatch(r"anchore/syft:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image), image
    assert syft[syft.index(image) + 1:] == ["scan", "oci-archive:/image.oci.tar", "-o", "cyclonedx-json"]
    assert f"{werk.aus.resolve()}/image.oci.tar:/image.oci.tar:ro" in syft
    sbom = werk.aus / f"gateway-{VERSION}.cdx.json"
    assert json.loads(sbom.read_text())["bomFormat"] == "CycloneDX"
    assert sbom.name not in {p.name for p in (werk.aus / VERSION).iterdir()}
    (hochgeladen,) = _log(werk, "scp.log")
    assert sbom.name not in hochgeladen["dateien"]


@pytest.mark.parametrize("umgebung", [{"ATTRAPPE_SYFT_FEHLER": "1"}, {"ATTRAPPE_SBOM": "kein cyclonedx"}])
def test_fehlt_das_cyclonedx_sbom_wird_nichts_signiert_oder_hochgeladen(werk, umgebung):
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, **umgebung})
    assert ergebnis.returncode == 1 and "syft" in ergebnis.stderr and ergebnis.stdout == ""
    assert _log(werk, "scp.log") == []
    assert not (werk.aus / VERSION).exists() and not list(werk.aus.glob("*.json"))


def test_syft_image_ist_im_skript_und_in_der_ci_derselbe_digest():
    skript = (GW / "release" / "release_lokal.sh").read_text()
    release = (GW.parent / ".github" / "workflows" / "release.yml").read_text()
    (image,) = re.findall(r'^SYFT_IMAGE="([^"]+)"', skript, flags=re.MULTILINE)
    assert re.fullmatch(r"anchore/syft:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image)
    assert image in release


def _sbom_generator() -> str:
    (generator,) = re.findall(r'^SBOM_GENERATOR="([^"]+)"', (GW / "release" / "release_lokal.sh").read_text(), flags=re.MULTILINE)
    return generator


def test_sbom_generator_von_buildx_ist_per_digest_gepinnt_und_in_ci_gleich():
    """Ohne generator= zieht buildkit docker/buildkit-syft-scanner:stable-1 ungepinnt (Probebau 1.1.0, 2026-12-03)."""
    generator = _sbom_generator()
    assert re.fullmatch(r"docker/buildkit-syft-scanner:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", generator)
    release = (GW.parent / ".github" / "workflows" / "release.yml").read_text()
    assert f"SBOM_GENERATOR: {generator}" in release and "--sbom=true" not in release


def test_release_lokal_laedt_per_scp_und_gibt_die_vier_werte_aus(werk):
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL + "/", "SHG_BUNDLE_BASIS": BASIS + "/"})
    assert ergebnis.returncode == 0, ergebnis.stderr
    bundle = werk.aus.resolve() / VERSION
    sha = hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest()
    assert ergebnis.stdout.splitlines() == [
        f"version={VERSION}",
        f"manifest_url={BASIS}/{VERSION}/manifest.json",
        f"sha256={sha}",
        f"signaturdatei={bundle}/manifest.json.sig",
    ]
    (hochgeladen,) = _log(werk, "scp.log")
    assert hochgeladen["argv"] == ["-r", "--", str(bundle), ZIEL + "/"]  # der Ordner <version> landet in der Ablage
    assert hochgeladen["dateien"] == DATEIEN
    assert _pruefen(werk, bundle) == 0
    assert [aufruf[0] for aufruf in _log(werk, "docker.log")] == ["buildx", "run"]


def test_release_lokal_ohne_signierten_tag_bricht_ab(werk):
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode != 0 and ergebnis.stdout == ""
    assert TAG in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "scp.log") == [] and not werk.aus.exists()


def _kein_tag(werk):
    pass


def _leichter_tag(werk):
    _git(werk.repo, "tag", TAG)


def _unsignierter_tag(werk):
    _git(werk.repo, "tag", "-a", "-m", "Release", TAG)


def _tag_eines_fremden_schluessels(werk):
    _signierter_tag(werk, werk.fremd)


def _tag_nur_mit_der_liste_im_eigenen_checkout(werk):
    """Der fremde Schluessel steht in .github/allowed_signers des getaggten Commits (und in der Git-Konfiguration des
    Betreibers), aber nicht auf origin/main: die Liste im Checkout zaehlt nicht (M-5)."""
    (werk.repo / ".github").mkdir()
    (werk.repo / ".github" / "allowed_signers").write_text(
        f'test@example.org namespaces="git" {werk.fremd.with_suffix(".pub").read_text()}')
    _git(werk.repo, "add", ".github")
    _git(werk.repo, "commit", "-q", "-m", "eigene Liste")
    _signierter_tag(werk, werk.fremd)


def _liste_auf_origin_main_fehlt(werk):
    _git(werk.ablage, "rm", "-q", ".github/allowed_signers")
    _git(werk.ablage, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "-m", "ohne Liste")
    _signierter_tag(werk)


def _liste_auf_origin_main_ist_der_platzhalter(werk):
    (werk.ablage / ".github" / "allowed_signers").write_text('# Platzhalter\nSMARTHEAT-PLATZHALTER namespaces="git" ssh-ed25519 AAAA\n')
    _git(werk.ablage, "add", ".github")
    _git(werk.ablage, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "-m", "Platzhalter")
    _signierter_tag(werk)


def _tag_auf_altem_commit(werk):
    _signierter_tag(werk)
    _git(werk.repo, "commit", "-q", "--allow-empty", "-m", "danach")


def _unsauberer_baum(werk):
    _signierter_tag(werk)
    (werk.repo / "neu.txt").write_text("nicht eingecheckt\n")


@pytest.mark.parametrize("vorbereitung", [_kein_tag, _leichter_tag, _unsignierter_tag, _tag_eines_fremden_schluessels,
                                          _tag_nur_mit_der_liste_im_eigenen_checkout, _liste_auf_origin_main_fehlt,
                                          _liste_auf_origin_main_ist_der_platzhalter, _tag_auf_altem_commit,
                                          _unsauberer_baum])
def test_release_lokal_lehnt_jeden_unsauberen_stand_ab_bevor_gebaut_wird(werk, vorbereitung):
    vorbereitung(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert ergebnis.stdout == ""
    assert _log(werk, "docker.log") == [] and _log(werk, "scp.log") == [] and not werk.aus.exists()
    # Gegenprobe: derselbe Stand mit gueltigem Tag und sauberem Baum wird gebaut (siehe laedt_per_scp)


@pytest.mark.parametrize("umgebung", [
    {}, {"SHG_BUNDLE_ZIEL": ZIEL}, {"SHG_BUNDLE_BASIS": BASIS},
    {"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": "http://download.example.org/gateway"},
    {"SHG_BUNDLE_ZIEL": "ablage.example.org:/srv", "SHG_BUNDLE_BASIS": BASIS},
    {"SHG_BUNDLE_ZIEL": "-oProxyCommand=x@y:/z", "SHG_BUNDLE_BASIS": BASIS},
    {"SHG_BUNDLE_ZIEL": ZIEL + " /etc", "SHG_BUNDLE_BASIS": BASIS},
])
def test_release_lokal_ohne_ziel_und_basis_bricht_laut_ab(werk, umgebung):
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus), umgebung=umgebung)
    assert ergebnis.returncode == 1 and "SHG_BUNDLE" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "scp.log") == []


def test_probe_braucht_weder_ziel_noch_tag(werk):
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _log(werk, "scp.log") == []
    assert not list(werk.bin.parent.glob("setwell-release.*"))  # der Wegwerf-Ordner ist weg


def test_docker_fehler_laesst_nichts_zurueck_und_laedt_nichts_hoch(werk):
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, "ATTRAPPE_DOCKER_FEHLER": "1"})
    assert ergebnis.returncode != 0 and ergebnis.stdout == ""
    assert _log(werk, "scp.log") == []
    assert not (werk.aus / VERSION).exists()


def test_signatur_gegen_fremde_roots_bricht_vor_dem_upload_ab(werk, tmp_path):
    _signierter_tag(werk)
    _echte_kette_anlegen(tmp_path / "andere")
    _liste_auf_origin_main(werk, _liste_text(werk.kette / "root.crt", tmp_path / "andere" / "root.crt"))
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(tmp_path / "andere" / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode != 0 and ergebnis.stdout == ""
    assert _log(werk, "scp.log") == []
    assert not (werk.aus / VERSION / "manifest.json.sig").exists()


def test_echter_lauf_ohne_aus_baut_nach_home_setwell_release_version(werk):
    """Ohne --aus landet das Ergebnis dort, wo bespielen.py Werks-Images sucht, nicht in einem Temp-Ordner."""
    _signierter_tag(werk)
    heim = werk.bin.parent / "heim"
    ergebnis = _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"),
                     umgebung={"HOME": str(heim), "SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 0, ergebnis.stderr
    ziel = heim / "setwell-release" / VERSION
    assert sorted(p.name for p in (ziel / VERSION).iterdir()) == DATEIEN
    assert (ziel / f"gateway-{VERSION}.cdx.json").is_file()
    assert not list(werk.bin.parent.glob("setwell-release.*"))


def test_probe_ohne_aus_schreibt_nichts_nach_home(werk):
    heim = werk.bin.parent / "heim"
    heim.mkdir()
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"),
                     umgebung={"HOME": str(heim)})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert not (heim / "setwell-release").exists()


def test_fehler_im_standardordner_raeumt_nur_selbst_angelegtes_weg(werk):
    _signierter_tag(werk)
    heim = werk.bin.parent / "heim"
    vorhanden = heim / "setwell-release" / VERSION
    vorhanden.mkdir(parents=True)
    (vorhanden / "alt.txt").write_text("bleibt\n")
    argumente = ("--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                 "--roots", str(werk.kette / "root.crt"))
    umgebung = {"HOME": str(heim), "SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, "ATTRAPPE_DOCKER_FEHLER": "1"}
    assert _lauf(werk, *argumente, umgebung=umgebung).returncode != 0
    assert (vorhanden / "alt.txt").read_text() == "bleibt\n"
    assert not (vorhanden / VERSION).exists()


def test_vorhandenes_ergebnis_wird_nie_ueberschrieben(werk):
    args = ("--probe", "--schluessel", str(werk.test_kette / "release.key"), "--zertifikat", str(werk.test_kette / "release.crt"),
            "--roots", str(werk.test_kette / "root.crt"), "--aus", str(werk.aus))
    assert _lauf(werk, *args).returncode == 0
    vorher = (werk.aus / VERSION / "manifest.json").read_bytes()
    zweiter = _lauf(werk, *args)
    assert zweiter.returncode == 1 and "existiert" in zweiter.stderr
    assert (werk.aus / VERSION / "manifest.json").read_bytes() == vorher


@pytest.mark.parametrize("args", [
    [],
    ["--probe"],
    ["--probe", "--schluessel", "k"],
    ["--probe", "--zertifikat", "z"],
    ["--probe", "--schluessel", "k", "--zertifikat", "z", "--unbekannt"],
    ["--probe", "--schluessel"],
])
def test_falscher_aufruf_exit_2_ohne_aufruf(werk, args):
    ergebnis = _lauf(werk, *args, ohne_system=False) if args else _lauf(werk, "--probe")
    assert ergebnis.returncode == 2
    assert _log(werk, "docker.log") == []


@pytest.mark.parametrize("version", ["1.2", "v1.2.3", "1.2.3-rc1", "../x", "1.2.3.4", ""])
def test_ungueltige_version_exit_2(werk, version):
    ergebnis = _lauf(werk, "--probe", "--schluessel", "k", "--zertifikat", "z", version=version)
    assert ergebnis.returncode == 2 and _log(werk, "docker.log") == []


def test_fehlende_schluesseldatei_oder_zertifikat_bricht_vor_dem_bau_ab(werk):
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "gibt-es-nicht.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"))
    assert ergebnis.returncode == 1 and _log(werk, "docker.log") == []
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "fehlt.crt"), "--roots", str(werk.test_kette / "root.crt"))
    assert ergebnis.returncode == 1 and _log(werk, "docker.log") == []


def test_pkcs11_uri_wird_ohne_dateipruefung_durchgereicht(werk):
    """Eine pkcs11:-URI ist keine Datei: das Skript reicht sie an signieren.py durch (hier scheitert openssl ohne Token)."""
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", "pkcs11:token=gibt-es-nicht;object=x?pin-value=GEHEIME-PIN",
                     "--zertifikat", str(werk.kette / "release.crt"), "--roots", str(werk.kette / "root.crt"),
                     "--aus", str(werk.aus), umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 1
    # die URI selbst darf nicht erscheinen; ein installiertes pkcs11-Modul meldet eigene Fehler mit "…:pkcs11:p11prov…"
    assert "GEHEIME-PIN" not in ergebnis.stdout + ergebnis.stderr
    assert "pkcs11:token=" not in ergebnis.stdout + ergebnis.stderr
    assert [aufruf[0] for aufruf in _log(werk, "docker.log")] == ["buildx", "run"]  # gebaut wurde, signiert nicht
    assert not (werk.aus / VERSION / "manifest.json.sig").exists() and _log(werk, "scp.log") == []


@pytest.mark.parametrize("schluessel", ["pkcs11:token=echt;object=release", "pkcs11:token=echt?pin-value=GEHEIME-PIN"])
def test_probe_lehnt_einen_pkcs11_schluessel_ab(werk, schluessel):
    """M-4: --probe baut und signiert ohne Tag- und Baum-Check, also nie mit dem echten Token."""
    ergebnis = _lauf(werk, "--probe", "--schluessel", schluessel, "--zertifikat", str(werk.test_kette / "release.crt"),
                     "--roots", str(werk.test_kette / "root.crt"), "--aus", str(werk.aus))
    assert ergebnis.returncode == 1 and "pkcs11" in ergebnis.stderr and ergebnis.stdout == ""
    assert "GEHEIME-PIN" not in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()


@pytest.mark.parametrize("roots", [None, "gateway/host/release-roots.pem", "gateway/../gateway/host/release-roots.pem"])
def test_probe_lehnt_den_standard_schluesselbund_ab(werk, roots):
    argumente = ["--probe", "--schluessel", str(werk.test_kette / "release.key"), "--zertifikat", str(werk.test_kette / "release.crt"),
                 "--aus", str(werk.aus)]
    if roots:
        argumente += ["--roots", str(werk.repo / roots)]
    ergebnis = _lauf(werk, *argumente)
    assert ergebnis.returncode == 1 and "Schluesselbund" in ergebnis.stderr and ergebnis.stdout == ""
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()


# --- System-Bundle (GPC5, GPC6): Werks-Image, RAUC-Bundle, ein Bundle mit `system.raucb` --------------------------------
MAKE_IMAGE = """#!/bin/bash
set -euo pipefail
version="$(cat "$(dirname "$0")/../VERSION")"
out="" bundle=""
args=("$@")
while [ $# -gt 0 ]; do
  case "$1" in --out) out="$2" ;; --bundle) bundle="$2" ;; esac
  shift
done
"$PYTHON" - "$ATTRAPPE_LOGS/make_image.log" "$bundle" "${args[@]}" <<'PY'
import json, os, sys
log, bundle, *argv = sys.argv[1:]
manifest = json.load(open(os.path.join(bundle, "manifest.json")))
roots = open(argv[argv.index("--release-roots") + 1]).read() if "--release-roots" in argv else None
with open(log, "a") as datei:
    datei.write(json.dumps({"argv": argv, "dateien": sorted(os.listdir(bundle)), "system": "system" in manifest,
                            "min": manifest["min_updater_version"], "roots": roots}) + "\\n")
PY
if [ -n "${ATTRAPPE_MAKE_IMAGE_FEHLER:-}" ]; then
  echo "FEHLER: linux/arm64 braucht einen arm64-Docker-Host oder QEMU-binfmt fuer aarch64" >&2
  exit 1
fi
mkdir -p "$out"
for name in smartheat-gateway-$version.img.zst system-$version.ext4 boot-$version.vfat smartheat-gateway-$version.sbom.zst; do
  printf 'Inhalt von %s\\n' "$name" >"$out/$name"
  (cd "$out" && sha256sum "$name" >"$name.sha256")
done
"""
API_URL = "https://geraete.setwell.de"
PORTAL_URL = "https://portal.setwell.de"
SYSTEM_VERSION_DATEI = "9.9.9"


@pytest.fixture
def werk_system(werk):
    """Wie `werk`, aber `gateway` ist ein Ordner aus Symlinks auf den Checkout mit eigener VERSION (9.9.9), einer
    Attrappe make_image.sh, dem Schluesselbund der Test-Kette als host/release-roots.pem (der Standard-Schluesselbund) und
    einer Kopie der gepinnten Liste (host/release-roots.sha256) des Checkouts."""
    gw = werk.repo / "gateway"
    gw.unlink()
    gw.mkdir()
    for eintrag in GW.iterdir():
        if eintrag.name not in ("image", "host", "VERSION", "__pycache__", ".pytest_cache", ".ruff_cache"):
            (gw / eintrag.name).symlink_to(eintrag)
    (gw / "VERSION").write_text(f"{SYSTEM_VERSION_DATEI}\n")
    (gw / "host").mkdir()
    (gw / "host" / "release-roots.pem").write_text((werk.kette / "root.crt").read_text())
    (gw / "host" / "release-roots.sha256").write_text((GW / "host" / "release-roots.sha256").read_text())
    (gw / "image").mkdir()
    (gw / "image" / "own_url.sh").symlink_to(GW / "image" / "own_url.sh")
    (gw / "image" / "make_image.sh").write_text(MAKE_IMAGE)
    _git(werk.repo, "add", "-A")
    _git(werk.repo, "commit", "-q", "-m", "System")
    werk.make_image = gw / "image" / "make_image.sh"
    return werk


def _system_args(werk, *, roots=True, api=API_URL, portal=PORTAL_URL):
    args = ["--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
            "--aus", str(werk.aus)]
    if roots:
        args += ["--roots", str(werk.kette / "root.crt")]
    if api is not None:
        args += ["--device-api-url", api]
    if portal is not None:
        args += ["--portal-base-url", portal]
    return args


def _system_lauf(werk, *zusatz, umgebung=None, **kwargs):
    return _lauf(werk, *_system_args(werk, **kwargs), *zusatz, ohne_system=False,
                 umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, **(umgebung or {})})


def _sha(inhalt: bytes) -> str:
    return hashlib.sha256(inhalt).hexdigest()


def test_system_bundle_wird_gebaut_signiert_und_genau_das_bundle_hochgeladen(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, roots=False)  # Standard-Schluesselbund: gateway/host/release-roots.pem
    assert ergebnis.returncode == 0, ergebnis.stderr
    bundle = werk.aus.resolve() / VERSION
    assert ergebnis.stdout.splitlines() == [
        f"version={VERSION}", f"manifest_url={BASIS}/{VERSION}/manifest.json",
        f"sha256={_sha((bundle / 'manifest.json').read_bytes())}", f"signaturdatei={bundle}/manifest.json.sig"]
    # hochgeladen wird genau das Bundle: sechs Dateien, mit dem System-Bundle
    (hochgeladen,) = _log(werk, "scp.log")
    assert hochgeladen["argv"] == ["-r", "--", str(bundle), ZIEL + "/"]
    assert hochgeladen["dateien"] == sorted([*DATEIEN, "system.raucb"])
    assert hochgeladen["dateien"] == ["docker-compose.yml", "gateway-image.oci.tar", "manifest.json", "manifest.json.sig",
                                      "mosquitto.conf", "system.raucb"]
    assert (bundle / "system.raucb").read_bytes() == b"SYSTEM-BUNDLE"
    assert _pruefen(werk, bundle) == 0
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["system"] == {"datei": "system.raucb", "sha256": _sha(b"SYSTEM-BUNDLE"), "groesse": 13,
                                  "compatible": "smartheat-gateway-pi5"}
    assert manifest["min_updater_version"] == "0.9.0" and manifest["version"] == VERSION
    # Werks-Image, Slot-Images und SBOM des Systems bleiben lokal, das Bundle ohne System auch
    assert sorted(p.name for p in (werk.aus / "image").iterdir() if not p.name.endswith(".sha256")) == [
        f"boot-{SYSTEM_VERSION_DATEI}.vfat", f"smartheat-gateway-{SYSTEM_VERSION_DATEI}.img.zst",
        f"smartheat-gateway-{SYSTEM_VERSION_DATEI}.sbom.zst", f"system-{SYSTEM_VERSION_DATEI}.ext4"]
    assert (werk.aus / f"gateway-{VERSION}.cdx.json").is_file() and not (werk.aus / "rauc-buehne").exists()
    assert (werk.aus / "werk-bundle" / "manifest.json").is_file()


def _ohne_sperre_abgelehnt(werk, ergebnis):
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert "Sperre" in ergebnis.stderr and "FEHLER:" not in ergebnis.stdout
    assert _log(werk, "scp.log") == [] and _log(werk, "make_image.log") == []
    assert not (werk.aus / VERSION / "manifest.json.sig").exists()


def test_image_ohne_sperre_wird_im_normalen_release_abgelehnt(werk):
    _signierter_tag(werk)
    _ohne_sperre_abgelehnt(werk, _lauf(werk, umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS,
                                                       "ATTRAPPE_OHNE_SPERRE": "1"}))


def test_image_ohne_sperre_wird_im_werks_bundle_abgelehnt_bevor_das_werks_image_entsteht(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    _ohne_sperre_abgelehnt(werk, _system_lauf(werk, umgebung={"ATTRAPPE_OHNE_SPERRE": "1"}))


def test_image_ohne_sperre_wird_auch_im_labor_bau_abgelehnt(werk_system):
    werk = werk_system
    _ohne_sperre_abgelehnt(werk, _labor_lauf(werk, umgebung={"ATTRAPPE_OHNE_SPERRE": "1"}))


def test_werks_image_traegt_das_bundle_ohne_system_und_die_adressen(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    assert _system_lauf(werk).returncode == 0
    (aufruf,) = _log(werk, "make_image.log")
    *vorn, flagge, kopie = aufruf["argv"]
    assert vorn == ["--bundle", str(werk.aus.resolve() / "werk-bundle"), "--out", str(werk.aus.resolve() / "image"),
                    "--device-api-url", API_URL, "--portal-base-url", PORTAL_URL]
    assert flagge == "--release-roots" and kopie != str(werk.kette / "root.crt")
    assert aufruf["roots"] == (werk.kette / "root.crt").read_text()
    # das erste Bundle des Geraets: signiert, ohne Systemteil (sonst haengte das Manifest vom Image ab)
    assert aufruf["dateien"] == sorted([*DATEIEN]) and aufruf["system"] is False and aufruf["min"] == "0.8.0"


def test_standard_schluesselbund_geht_als_kopie_an_make_image(werk_system):
    """Auch ohne --roots (Standard-Schluesselbund) bekommt das Image die gepruefte Kopie mit gleichem Inhalt."""
    werk = werk_system
    _signierter_tag(werk)
    assert _system_lauf(werk, roots=False).returncode == 0
    (aufruf,) = _log(werk, "make_image.log")
    assert len(aufruf["argv"]) == 10 and aufruf["argv"][-2] == "--release-roots"
    standard = werk.repo / "gateway" / "host" / "release-roots.pem"
    assert aufruf["argv"][-1] != str(standard) and aufruf["roots"] == standard.read_text()


PYTHON_PROTOKOLL = f'''#!{sys.executable}
import json, os, sys
with open(os.path.join(os.environ["ATTRAPPE_LOGS"], "py.log"), "a") as protokoll:
    protokoll.write(json.dumps(sys.argv[1:]) + "\\n")
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
'''


@pytest.mark.parametrize("standard", [True, False])
def test_alle_verwender_bekommen_dieselbe_kopie_des_schluesselbunds(werk_system, standard):
    werk = werk_system
    wrapper = werk.bin / "python-protokoll"
    wrapper.write_text(PYTHON_PROTOKOLL)
    wrapper.chmod(0o755)
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, roots=not standard, umgebung={"PYTHON": str(wrapper)})
    assert ergebnis.returncode == 0, ergebnis.stderr
    original = werk.repo / "gateway" / "host" / "release-roots.pem" if standard else werk.kette / "root.crt"
    kopien = {}
    for argv in _log(werk, "py.log"):
        name = Path(argv[0]).name
        if name == "roots_pruefen.py":
            kopien.setdefault(name, []).append(argv[-1])
        elif name in ("signieren.py", "rauc_bundle.py"):
            kopien.setdefault(name, []).append(argv[argv.index("--roots") + 1])
    (aufruf,) = _log(werk, "make_image.log")
    kopien["make_image.sh"] = [aufruf["argv"][aufruf["argv"].index("--release-roots") + 1]]
    assert sorted(kopien) == ["make_image.sh", "rauc_bundle.py", "roots_pruefen.py", "signieren.py"]
    assert len(kopien["signieren.py"]) == 2  # Bundle ohne System und Bundle mit System
    (kopie,) = {pfad for pfade in kopien.values() for pfad in pfade}  # alle Verwender: derselbe Pfad
    assert kopie != str(original) and not kopie.startswith(str(werk.repo))
    assert aufruf["roots"] == original.read_text()
    assert not Path(kopie).exists() and not list(werk.bin.parent.glob("setwell-roots.*"))  # auch nach Erfolg weg
    assert (werk.aus / "image").is_dir()  # die Ergebnisse bleiben unberuehrt


def test_kopie_des_schluesselbunds_wird_auch_bei_einem_fehler_entfernt(werk_system, tmp_path):
    werk = werk_system
    _signierter_tag(werk)
    assert _system_lauf(werk, umgebung={"ATTRAPPE_DOCKER_FEHLER": "1"}).returncode != 0
    fremde = tmp_path / "fremde"
    _echte_kette_anlegen(fremde)
    ergebnis = _lauf(werk, *_system_args(werk, roots=False), "--roots", str(fremde / "root.crt"), ohne_system=False,
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 1  # Root nicht in der Liste: bricht vor dem Bau ab
    assert not list(werk.bin.parent.glob("setwell-roots.*"))


def test_system_bundle_wird_mit_dem_schluessel_des_manifests_signiert(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    assert _system_lauf(werk).returncode == 0
    signiert = [a["argv"] for a in _log(werk, "rauc.log") if a["prog"] == "openssl" and "-sign" in a["argv"]]
    assert len(signiert) == 1
    assert signiert[0][signiert[0].index("-signer") + 1] == str(werk.kette / "release.crt")
    assert signiert[0][signiert[0].index("-inkey") + 1] == str(werk.kette / "release.key")
    replace = next(a["programm"] for a in _log(werk, "rauc.log") if a["prog"] == "docker-run" and "replace-signature" in a["programm"])
    assert replace[replace.index("--signing-keyring") + 1].endswith("/roots.pem")  # die Kopie der --roots in der Buehne


def test_ablauf_der_docker_aufrufe_mit_system(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    assert _system_lauf(werk).returncode == 0
    aufrufe = _log(werk, "docker.log")
    assert aufrufe[0][:2] == ["buildx", "build"] and aufrufe[1][0] == "run" and aufrufe[1].count("--rm") == 1
    assert aufrufe[2][:2] == ["build", "--quiet"]  # das rauc-Abbild
    container = [a for a in aufrufe[3:]]
    assert all(a[0] == "run" for a in container)
    programme = [next(x for x in a[a.index(rauc_bundle.RAUC_IMAGE) + 1:])[:] for a in container]
    assert programme == ["debugfs", "debugfs", "rauc", "rauc", "rauc", "rauc", "rauc"]  # der letzte liest die Hooks nach
    # jeder rauc-Lauf sieht seine Pfade (Pruefung der Attrappe: nichts ausserhalb der gemounteten Buehne)
    assert [a["ausserhalb"] for a in _log(werk, "rauc.log") if a["prog"] == "docker-run"] == [[]] * 7


def test_ohne_system_ruft_weder_make_image_noch_rauc(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _lauf(werk, *_system_args(werk), umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})  # + --ohne-system
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _log(werk, "make_image.log") == [] and _log(werk, "rauc.log") == []
    (hochgeladen,) = _log(werk, "scp.log")
    assert hochgeladen["dateien"] == DATEIEN
    assert "system" not in json.loads((werk.aus / VERSION / "manifest.json").read_text())
    assert not (werk.aus / "image").exists() and not (werk.aus / "werk-bundle").exists()


def test_probe_bleibt_ohne_system_und_braucht_keine_adressen(werk_system):
    werk = werk_system
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"),
                     "--aus", str(werk.aus), ohne_system=False)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _log(werk, "make_image.log") == [] and _log(werk, "rauc.log") == [] and _log(werk, "scp.log") == []
    assert [a[0] for a in _log(werk, "docker.log")] == ["buildx", "run"]


def test_ohne_make_image_bricht_das_skript_vor_dem_bau_ab(werk_system):
    werk = werk_system
    werk.make_image.unlink()
    _git(werk.repo, "add", "-A")
    _git(werk.repo, "commit", "-q", "-m", "ohne make_image")
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk)
    assert ergebnis.returncode == 1 and "make_image.sh fehlt" in ergebnis.stderr and "--ohne-system" in ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "docker.log") == [] and _log(werk, "scp.log") == []


def test_ohne_arm64_oder_qemu_bricht_make_image_laut_ab_und_nichts_wird_hochgeladen(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, umgebung={"ATTRAPPE_MAKE_IMAGE_FEHLER": "1"})
    assert ergebnis.returncode == 1 and ergebnis.stdout == ""
    assert "QEMU-binfmt" in ergebnis.stderr and "make_image.sh gescheitert" in ergebnis.stderr
    assert _log(werk, "scp.log") == [] and _log(werk, "rauc.log") == []
    assert sorted(p.name for p in werk.aus.iterdir()) == []  # nichts Halbes im Arbeitsordner


@pytest.mark.parametrize("kwargs", [
    {"api": None}, {"portal": None}, {"api": None, "portal": None},
    {"api": "http://geraete.setwell.de"}, {"portal": "https://192.0.2.1"}, {"api": "https://geraete.example.org"},
    {"portal": "https://geraete.setwell.de:8443"},
], ids=["ohne-api", "ohne-portal", "ohne-beide", "http", "ip", "fremde-zone", "port"])
def test_ohne_gueltige_adressen_exit_2_vor_dem_bau(werk_system, kwargs):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, **kwargs)
    assert ergebnis.returncode == 2 and "--" in ergebnis.stderr and ergebnis.stdout == ""
    assert _log(werk, "docker.log") == [] and _log(werk, "scp.log") == [] and not werk.aus.exists()


@pytest.mark.parametrize("version, optionen, grund", [
    ("1.2.9", (), "genau eine der Angaben --hook-bestand oder --ohne-hook"),
    ("1.2.9", ("--hook-bestand", "--ohne-hook"), "genau eine der Angaben --hook-bestand oder --ohne-hook"),
    ("1.2.10", (), "genau eine der Angaben"),  # Zahlen, nicht Zeichenketten
    ("1.3.0", ("--hook-bestand",), "ab Version 1.3.0"),
    ("1.10.0", ("--hook-bestand",), "ab Version 1.3.0"),
    ("2.0.0", ("--hook-bestand",), "ab Version 1.3.0"),
])
def test_hook_angabe_wird_vor_passphrase_und_bau_verlangt(werk_system, version, optionen, grund):
    werk = werk_system
    (werk.repo / "gateway" / "VERSION").write_text(f"{version}\n")
    ergebnis = _lauf(werk, *_system_args(werk), "--labor", *optionen, version=version, ohne_system=False)
    assert ergebnis.returncode == 2 and grund in ergebnis.stderr, ergebnis.stderr
    assert not werk.aus.exists() or not any(werk.aus.iterdir())


@pytest.mark.parametrize("option, hinweis", [("--hook-bestand", "(install-check, sha256 "), ("--ohne-hook", "(ohne Hook)")])
def test_hook_angabe_erreicht_das_fertige_system_bundle(werk_system, option, hinweis):
    werk, version = werk_system, "1.2.9"
    (werk.repo / "gateway" / "VERSION").write_text(f"{version}\n")
    _git(werk.repo, "commit", "-q", "-a", "-m", version)
    _git(werk.repo, "-c", f"user.signingkey={werk.erlaubt}", "tag", "-s", "-m", "Release", f"gateway-v{version}")
    image = json.dumps({rauc_bundle.IMAGE_VERSION_PY: f'GATEWAY_VERSION = "{version}"\n',
                        rauc_bundle.IMAGE_VERSION_DATEI: f"{version}\n"})
    ergebnis = _lauf(werk, *_system_args(werk), option, version=version, ohne_system=False,
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, "ATTRAPPE_IMAGE": image})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert "system.raucb signiert und geprueft " + hinweis in ergebnis.stderr, ergebnis.stderr


@pytest.mark.parametrize("option", ["--hook-bestand", "--ohne-hook"])
def test_hook_angabe_ohne_system_bundle_ist_ein_falscher_aufruf(werk_system, option):
    ergebnis = _lauf(werk_system, *_system_args(werk_system), option)
    assert ergebnis.returncode == 2 and "nur mit System-Bundle" in ergebnis.stderr, ergebnis.stderr


def test_release_version_muss_gateway_version_sein_vor_dem_bau(werk_system):
    werk = werk_system
    _git(werk.repo, "-c", f"user.signingkey={werk.erlaubt}", "tag", "-s", "-m", "Release", "gateway-v9.9.8")
    ergebnis = _lauf(werk, *_system_args(werk), version="9.9.8", ohne_system=False,
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 1 and f"gateway/VERSION ({SYSTEM_VERSION_DATEI}) ist nicht die Release-Version 9.9.8" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "scp.log") == []


def test_system_aus_einer_anderen_version_wird_nicht_hochgeladen(werk_system):
    """Das Host-Paket im gebauten Image meldet eine andere Version als das Release: jedes Geraet fiele mit
    `start_fehlgeschlagen` zurueck. rauc_bundle.py liest die Version im Image und bricht ab."""
    werk = werk_system
    _signierter_tag(werk)
    falsch = json.dumps({rauc_bundle.IMAGE_VERSION_PY: 'GATEWAY_VERSION = "9.9.8"\n', rauc_bundle.IMAGE_VERSION_DATEI: "9.9.9\n"})
    ergebnis = _system_lauf(werk, umgebung={"ATTRAPPE_IMAGE": falsch})
    assert ergebnis.returncode == 1 and ergebnis.stdout == ""
    assert "traegt Version 9.9.8, das Release hat 9.9.9" in ergebnis.stderr and "System-Bundle nicht gebaut" in ergebnis.stderr
    assert _log(werk, "scp.log") == [] and sorted(p.name for p in werk.aus.iterdir()) == []


@pytest.mark.parametrize("schritt", ["build", "bundle", "info"])
def test_fehler_im_rauc_container_laedt_nichts_hoch_und_laesst_nichts_liegen(werk_system, schritt):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, umgebung={"ATTRAPPE_FEHLER": schritt, "ATTRAPPE_MELDUNG": f"Grund-{schritt}"})
    assert ergebnis.returncode == 1 and ergebnis.stdout == "" and f"Grund-{schritt}" in ergebnis.stderr
    assert _log(werk, "scp.log") == [] and sorted(p.name for p in werk.aus.iterdir()) == []


def test_vorhandenes_system_ergebnis_wird_nicht_ueberschrieben(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    (werk.aus / "image").mkdir(parents=True)
    ergebnis = _system_lauf(werk)
    assert ergebnis.returncode == 1 and "image existiert schon" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and (werk.aus / "image").is_dir()


# --- Gepinnte Liste der Release-Roots: nur aus origin/main, vor jedem Bau ---------------------------------------------------
def _echter_lauf(werk, roots: Path | None = None):
    return _lauf(werk, "--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                 "--roots", str(roots or werk.kette / "root.crt"), "--aus", str(werk.aus),
                 umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})


def _nichts_gebaut(werk, ergebnis):
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert ergebnis.stdout == ""
    assert _log(werk, "docker.log") == [] and _log(werk, "make_image.log") == [] and _log(werk, "scp.log") == []
    assert not werk.aus.exists()


def test_root_nur_in_der_liste_des_checkouts_bricht_vor_dem_bau_ab(werk_system):
    """Die Liste im Checkout des Tags zaehlt nicht: wer einen Tag setzt, koennte sie im Commit aendern."""
    werk = werk_system
    _liste_auf_origin_main(werk, _liste_text(werk.test_kette / "root.crt"))  # eine andere Root; die Root des Laufs fehlt
    (werk.repo / LISTE).write_text(_liste_text(werk.kette / "root.crt"))
    _git(werk.repo, "add", "-A")
    _git(werk.repo, "commit", "-q", "-m", "eigene Liste")
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk)
    _nichts_gebaut(werk, ergebnis)
    assert _abdruck(werk.kette / "root.crt") in ergebnis.stderr and "steht nicht in der Liste" in ergebnis.stderr


def test_test_root_bricht_ab_auch_wenn_sie_in_der_liste_von_origin_main_steht(werk):
    _liste_auf_origin_main(werk, _liste_text(werk.test_kette / "root.crt"))
    _signierter_tag(werk)
    ergebnis = _echter_lauf(werk, werk.test_kette / "root.crt")
    _nichts_gebaut(werk, ergebnis)
    assert "(Test)" in ergebnis.stderr


def test_platzhalter_liste_auf_origin_main_bricht_ab(werk):
    _liste_auf_origin_main(werk, PLATZHALTER_LISTE)
    _signierter_tag(werk)
    ergebnis = _echter_lauf(werk)
    _nichts_gebaut(werk, ergebnis)
    assert "Platzhalter" in ergebnis.stderr and "AP-04-Root" in ergebnis.stderr


def test_fehlende_liste_auf_origin_main_bricht_ab(werk):
    _liste_auf_origin_main(werk, None)
    _signierter_tag(werk)
    ergebnis = _echter_lauf(werk)
    _nichts_gebaut(werk, ergebnis)
    assert "release-roots.sha256 fehlt auf origin/main" in ergebnis.stderr


def test_liste_auf_origin_main_ohne_die_root_bricht_vor_dem_bau_ab(werk):
    """Gegenprobe zum Erfolgsfall (laedt_per_scp): dieselbe Kette laeuft, sobald ihre Root in der Liste steht."""
    _liste_auf_origin_main(werk, _liste_text(werk.test_kette / "root.crt"))
    _signierter_tag(werk)
    ergebnis = _echter_lauf(werk)
    _nichts_gebaut(werk, ergebnis)
    assert _abdruck(werk.kette / "root.crt") in ergebnis.stderr


def _ignorierte_datei_im_kontext(werk, name: str):
    """Das Repo ignoriert `*.log` und `__pycache__/`; danach liegt `name` unter einer COPY-Quelle des Dockerfiles."""
    (werk.repo / ".gitignore").write_text("*.log\n__pycache__/\n")
    _git(werk.repo, "add", ".gitignore")
    _git(werk.repo, "commit", "-q", "-m", "ignorieren")
    _signierter_tag(werk)
    datei = werk.repo / "heizungsbruecke/src/smartheat_device" / name
    datei.parent.mkdir(parents=True, exist_ok=True)
    datei.write_text("x\n")
    assert _git(werk.repo, "status", "--porcelain") == ""


def test_echter_lauf_bricht_bei_ignorierter_datei_im_build_kontext_vor_dem_bau_ab(werk):
    _ignorierte_datei_im_kontext(werk, "leak.log")
    ergebnis = _echter_lauf(werk)
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert "heizungsbruecke/src/smartheat_device/leak.log" in ergebnis.stderr and "clean -fdX" in ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "docker.log") == [] and _log(werk, "scp.log") == []


def test_echter_lauf_erlaubt_ausgeschlossene_ignorierte_dateien(werk):
    _ignorierte_datei_im_kontext(werk, "__pycache__/modul.cpython-312.pyc")
    ergebnis = _echter_lauf(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert len(_log(werk, "scp.log")) == 1


def test_probe_laeuft_trotz_ignorierter_datei_im_build_kontext(werk):
    _ignorierte_datei_im_kontext(werk, "leak.log")
    ergebnis = _probe(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr


def test_eigene_roots_aus_der_liste_laufen_und_gehen_an_make_image(werk_system, tmp_path):
    werk = werk_system
    zweite = tmp_path / "zweite"
    _echte_kette_anlegen(zweite)
    buendel = tmp_path / "roots.pem"
    buendel.write_text((werk.kette / "root.crt").read_text() + (zweite / "root.crt").read_text())
    _liste_auf_origin_main(werk, _liste_text(werk.kette / "root.crt", zweite / "root.crt"))
    _signierter_tag(werk)
    ergebnis = _lauf(werk, *_system_args(werk, roots=False), "--roots", str(buendel), ohne_system=False,
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 0, ergebnis.stderr
    (aufruf,) = _log(werk, "make_image.log")
    assert aufruf["argv"][-2] == "--release-roots" and aufruf["argv"][-1] != str(buendel)
    assert aufruf["roots"] == buendel.read_text()
    assert len(_log(werk, "scp.log")) == 1


def test_eigene_roots_mit_einer_fremden_root_im_buendel_gehen_nicht(werk_system, tmp_path):
    werk = werk_system
    fremde = tmp_path / "fremde"
    _echte_kette_anlegen(fremde)
    buendel = tmp_path / "roots.pem"
    buendel.write_text((werk.kette / "root.crt").read_text() + (fremde / "root.crt").read_text())
    _signierter_tag(werk)  # in der Liste auf origin/main steht nur die Root der Kette
    ergebnis = _lauf(werk, *_system_args(werk, roots=False), "--roots", str(buendel), ohne_system=False,
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    _nichts_gebaut(werk, ergebnis)
    assert _abdruck(fremde / "root.crt") in ergebnis.stderr and _abdruck(werk.kette / "root.crt") not in ergebnis.stderr


def test_probe_braucht_die_liste_nicht(werk):
    """Der Probelauf nimmt die Wegwerf-Kette, ohne dass irgendeine Liste sie kennt oder fehlt."""
    _liste_auf_origin_main(werk, None)
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(werk.test_kette / "release.key"),
                     "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt"))
    assert ergebnis.returncode == 0, ergebnis.stderr


# --- Labor-Bau (--labor): wie das echte Release, aber nur Test-Roots, ohne Upload ------------------------------------------
def _labor_args(werk, *, roots=True, schluessel=None, api=API_URL, portal=PORTAL_URL, aus=None):
    args = ["--labor", "--schluessel", schluessel or str(werk.test_kette / "release.key"),
            "--zertifikat", str(werk.test_kette / "release.crt"), "--aus", str(aus or werk.aus)]
    if roots is True:
        args += ["--roots", str(werk.test_kette / "root.crt")]
    elif roots:
        args += ["--roots", str(roots)]
    if api is not None:
        args += ["--device-api-url", api]
    if portal is not None:
        args += ["--portal-base-url", portal]
    return args


def _labor_lauf(werk, *zusatz, umgebung=None, ohne_system=False, **kwargs):
    return _lauf(werk, *_labor_args(werk, **kwargs), *zusatz, ohne_system=ohne_system, umgebung=umgebung)


def _labor_abgelehnt(werk, ergebnis):
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert ergebnis.stdout == "" and "FEHLER:" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "make_image.log") == [] and _log(werk, "scp.log") == []
    assert not werk.aus.exists()


def test_labor_baut_mit_system_und_test_roots_ohne_upload(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk)  # kein Tag, keine Ablage-Umgebung
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "scp.log") == []
    aus = werk.aus.resolve()
    (aufruf,) = _log(werk, "make_image.log")
    assert aufruf["argv"][:-1] == ["--bundle", str(aus / "werk-bundle"), "--out", str(aus / "image"),
                                   "--device-api-url", API_URL, "--portal-base-url", PORTAL_URL, "--release-roots"]
    assert aufruf["roots"] == (werk.test_kette / "root.crt").read_text()
    assert any(a["prog"] == "openssl" and "-sign" in a["argv"] for a in _log(werk, "rauc.log"))
    bundle = aus / VERSION
    assert (bundle / "system.raucb").read_bytes() == b"SYSTEM-BUNDLE" and _pruefen(werk, bundle, werk.test_kette) == 0
    assert "system" in json.loads((bundle / "manifest.json").read_text())
    assert (aus / "image").is_dir() and (aus / "werk-bundle").is_dir() and (aus / f"gateway-{VERSION}.cdx.json").is_file()
    assert str(aus) in ergebnis.stderr  # die letzte Zeile sagt, wo die Ergebnisse liegen


@pytest.mark.parametrize("name", ["0.0.3-test", "aus", "Labor-aus", "xlabor-aus"])
@pytest.mark.parametrize("schluss", ["", "/"])
def test_labor_lehnt_einen_ausgabeordner_ohne_labor_praefix_ab(werk_system, name, schluss):
    # bespielen.py erkennt Labor-Images am Ordnernamen labor-...; ein anderer Name liesse sie als Werks-Image durchgehen.
    werk = werk_system
    aus = werk.aus.parent / name
    ergebnis = _labor_lauf(werk, aus=str(aus) + schluss)
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert ergebnis.stdout == "" and "FEHLER:" in ergebnis.stderr and "labor-" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "make_image.log") == [] and _log(werk, "scp.log") == []
    assert not aus.exists()


def test_labor_verlangt_einen_ausgabeordner(werk_system):
    werk = werk_system
    args = [a for a in _labor_args(werk)]
    i = args.index("--aus")
    ergebnis = _lauf(werk, *args[:i], *args[i + 2:], ohne_system=False)
    assert ergebnis.returncode == 1 and "FEHLER:" in ergebnis.stderr and "labor-" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "make_image.log") == []


def test_labor_nimmt_einen_ausgabeordner_mit_labor_praefix_und_schraegstrich_an(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, ohne_system=True, api=None, portal=None, aus=str(werk.aus) + "/")
    assert ergebnis.returncode == 0, ergebnis.stderr


def test_labor_lehnt_eine_produktions_root_vor_dem_bau_ab(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, roots=werk.kette / "root.crt")
    _labor_abgelehnt(werk, ergebnis)
    assert "(Test)" in ergebnis.stderr and _abdruck(werk.kette / "root.crt") in ergebnis.stderr


def test_labor_lehnt_eine_test_root_aus_der_liste_des_checkouts_ab(werk_system):
    werk = werk_system
    (werk.repo / LISTE).write_text(_liste_text(werk.test_kette / "root.crt"))
    ergebnis = _labor_lauf(werk)
    _labor_abgelehnt(werk, ergebnis)
    assert "steht in der Liste" in ergebnis.stderr


@pytest.mark.parametrize("schluessel", ["pkcs11:token=echt;object=release", "pkcs11:token=echt?pin-value=GEHEIME-PIN"])
def test_labor_lehnt_einen_pkcs11_schluessel_ab(werk_system, schluessel):
    werk = werk_system
    ergebnis = _labor_lauf(werk, schluessel=schluessel)
    _labor_abgelehnt(werk, ergebnis)
    assert "pkcs11" in ergebnis.stderr and "GEHEIME-PIN" not in ergebnis.stderr


def test_labor_verlangt_roots(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, roots=False)
    _labor_abgelehnt(werk, ergebnis)
    assert "--roots" in ergebnis.stderr


def test_labor_und_probe_schliessen_sich_aus(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, "--probe")
    assert ergebnis.returncode == 2 and "Aufruf" in ergebnis.stderr and ergebnis.stdout == ""
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()


def test_labor_ohne_system_baut_nur_das_container_bundle(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, ohne_system=True, api=None, portal=None)  # ohne System keine Adressen noetig
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "make_image.log") == [] and _log(werk, "rauc.log") == []
    assert _log(werk, "scp.log") == []
    assert sorted(p.name for p in (werk.aus / VERSION).iterdir()) == DATEIEN
    assert "system" not in json.loads((werk.aus / VERSION / "manifest.json").read_text())
    assert not (werk.aus / "image").exists() and not (werk.aus / "werk-bundle").exists()


@pytest.mark.parametrize("kwargs", [{"api": None}, {"portal": "http://portal.setwell.de"}])
def test_labor_mit_system_verlangt_die_adressen(werk_system, kwargs):
    werk = werk_system
    ergebnis = _labor_lauf(werk, **kwargs)
    assert ergebnis.returncode == 2, ergebnis.stderr
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()


def test_labor_mit_system_verlangt_gateway_version_gleich_release_version(werk_system):
    werk = werk_system
    ergebnis = _lauf(werk, *_labor_args(werk), ohne_system=False, version="9.9.8")
    _labor_abgelehnt(werk, ergebnis)
    assert "gateway/VERSION" in ergebnis.stderr


def test_labor_braucht_weder_tag_noch_sauberen_baum_noch_ablage(werk_system):
    werk = werk_system
    (werk.repo / "unversioniert.txt").write_text("Labor darf einen unsauberen Baum haben\n")
    _liste_auf_origin_main(werk, None)  # auch die Liste auf origin/main wird im Labor nicht gelesen
    assert _git(werk.repo, "tag", "--list") == ""
    ergebnis = _labor_lauf(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "scp.log") == []


def test_labor_laedt_auch_mit_gueltigen_ziel_und_basis_nichts_hoch(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert ergebnis.stdout == "" and _log(werk, "scp.log") == []


def test_labor_raeumt_bei_einem_fehler_auf(werk_system):
    werk = werk_system
    ergebnis = _labor_lauf(werk, umgebung={"ATTRAPPE_DOCKER_FEHLER": "1"})
    assert ergebnis.returncode != 0 and ergebnis.stdout == ""
    assert not list(werk.aus.iterdir())  # ein vorgegebener Arbeitsordner bleibt, aber leer
    assert not list(werk.bin.parent.glob("setwell-release.*"))


# Passphrase des Schluessels: Fehler beim Tippen fallen gleich zu Beginn auf, nicht erst nach dem langen Bau.
TESTPW = "nur-fuer-den-test"


def _verschluesseln(werk) -> Path:
    """Verschluesselt den Schluessel der Wegwerf-Kette (derselbe Schluessel, passt weiter zum Zertifikat)."""
    datei = werk.test_kette / "release.key"
    key = serialization.load_pem_private_key(datei.read_bytes(), None)
    datei.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.BestAvailableEncryption(TESTPW.encode())))
    return datei


def _tty(werk, *eingaben: str) -> dict:
    """Das Terminal der Attrappe `openssl`: eine Eingabe je Zeile; die Attrappe nimmt sie der Reihe nach."""
    datei = werk.bin.parent / "tty"
    datei.write_text("".join(f"{e}\n" for e in eingaben))
    return {"ATTRAPPE_TTY": str(datei)}


def _schluessel_befehle(werk) -> list[str]:
    return [e["befehl"] for e in _log(werk, "openssl-schluessel.log")]


def _gebaut(werk) -> int:
    return sum(1 for a in _log(werk, "docker.log") if a[0] == "buildx")


def _probe_mit_kette(werk, umgebung):
    return _probe(werk, umgebung=umgebung)


def test_falsche_passphrase_dann_richtige_geht_weiter(werk):
    _verschluesseln(werk)
    ergebnis = _probe_mit_kette(werk, _tty(werk, "tippfehler-eins", TESTPW, TESTPW))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _schluessel_befehle(werk) == ["pkey", "pkey", "dgst"]
    assert _gebaut(werk) == 1 and (werk.aus / VERSION / "manifest.json.sig").is_file()
    assert "Versuch 1 von 3" in ergebnis.stderr
    assert "tippfehler-eins" not in ergebnis.stdout + ergebnis.stderr and TESTPW not in ergebnis.stdout + ergebnis.stderr


def test_dreimal_falsche_passphrase_bricht_vor_dem_bau_ab_ohne_teilergebnis(werk):
    _verschluesseln(werk)
    ergebnis = _probe_mit_kette(werk, _tty(werk, "a", "b", "c", TESTPW))
    assert ergebnis.returncode == 1 and ergebnis.stdout == ""
    assert "Passphrase" in ergebnis.stderr
    assert _schluessel_befehle(werk) == ["pkey"] * 3  # nicht die vierte Eingabe
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()
    assert not list(werk.bin.parent.glob("setwell-*"))


def test_ohne_eingabe_am_terminal_bricht_die_probe_ab(werk):
    _verschluesseln(werk)
    ergebnis = _probe_mit_kette(werk, _tty(werk))
    assert ergebnis.returncode == 1 and _log(werk, "docker.log") == []


def test_unverschluesselter_schluessel_wird_ohne_abfrage_gelesen(werk):
    ergebnis = _probe_mit_kette(werk, _tty(werk, "wird-nie-gelesen"))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _schluessel_befehle(werk) == []


def test_scheitert_das_signieren_einmal_wird_nur_dieser_schritt_wiederholt(werk):
    _verschluesseln(werk)
    # Probe ok, beim Signieren vertippt, dann richtig: der Bau (docker) laeuft nicht zweimal
    ergebnis = _probe_mit_kette(werk, _tty(werk, TESTPW, "vertippt", TESTPW))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _schluessel_befehle(werk) == ["pkey", "dgst", "dgst"]
    assert _gebaut(werk) == 1 and (werk.aus / VERSION / "manifest.json.sig").is_file()


def test_dreimal_gescheitertes_signieren_bricht_ab_und_raeumt_auf(werk):
    _verschluesseln(werk)
    ergebnis = _probe_mit_kette(werk, _tty(werk, TESTPW, "x", "y", "z"))
    assert ergebnis.returncode == 1 and ergebnis.stdout == ""
    assert _schluessel_befehle(werk) == ["pkey", "dgst", "dgst", "dgst"]
    assert _gebaut(werk) == 1 and not list(werk.aus.iterdir())  # ein vorgegebener Arbeitsordner bleibt, aber leer


def test_scheitert_das_system_bundle_einmal_wird_nur_es_wiederholt(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, umgebung={"ATTRAPPE_FEHLER": "sign", "ATTRAPPE_FEHLER_EINMAL": "1",
                                            "ATTRAPPE_MELDUNG": "Passphrase falsch"})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _gebaut(werk) == 1 and len(_log(werk, "make_image.log")) == 1
    signiert = [a for a in _log(werk, "rauc.log") if a["prog"] == "openssl" and "-sign" in a["argv"]]
    assert len(signiert) == 2  # erster Versuch gescheitert, zweiter gelungen
    assert (werk.aus / VERSION / "system.raucb").read_bytes() == b"SYSTEM-BUNDLE"
    assert not (werk.aus / "rauc-buehne").exists()


def test_pkcs11_wird_nicht_geprobt_und_nicht_wiederholt(werk):
    """Ein falscher PIN wuerde das Token sperren: ein Versuch, keine Probe mit openssl pkey."""
    _signierter_tag(werk)
    ergebnis = _lauf(werk, "--schluessel", "pkcs11:token=gibt-es-nicht;object=x",
                     "--zertifikat", str(werk.kette / "release.crt"), "--roots", str(werk.kette / "root.crt"),
                     "--aus", str(werk.aus), umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS,
                                                       **_tty(werk, "wird-nie-gelesen")})
    assert ergebnis.returncode == 1
    assert _schluessel_befehle(werk) == [] and _gebaut(werk) == 1
    # genau ein Signieraufruf, kein zweiter Versuch (und keine Meldung dazu)
    assert len(_log(werk, "openssl-signatur.log")) == 1
    assert "Versuch" not in ergebnis.stderr


def test_defekter_pem_schluessel_zeigt_die_meldung_von_openssl(werk):
    kaputt = werk.test_kette / "kaputt.key"
    kaputt.write_text("-----BEGIN " + "PRIVATE KEY-----\nxx\n-----END " + "PRIVATE KEY-----\n")  # geteilt: Geheimnis-Scan
    ergebnis = _lauf(werk, "--probe", "--schluessel", str(kaputt), "--zertifikat", str(werk.test_kette / "release.crt"),
                     "--roots", str(werk.test_kette / "root.crt"), "--aus", str(werk.aus))
    assert ergebnis.returncode == 1 and ergebnis.stdout == ""
    # die Meldung von openssl pkey, nicht verschluckt; ihr Wortlaut haengt an der openssl-Fassung (3.5: „Could not find
    # private key“, CI-Runner: „Could not read key from <datei>“)
    assert any(m in ergebnis.stderr for m in ("Could not find private key", "Could not read key from"))
    assert _log(werk, "docker.log") == []


def test_dreimal_gescheitertes_system_bundle_bricht_ab_und_raeumt_auf(werk_system):
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, umgebung={"ATTRAPPE_FEHLER": "sign", "ATTRAPPE_MELDUNG": "Passphrase falsch"})
    assert ergebnis.returncode != 0 and ergebnis.stdout == ""
    assert "Versuch 2 von 3" in ergebnis.stderr and "System-Bundle nicht gebaut" in ergebnis.stderr
    signiert = [a for a in _log(werk, "rauc.log") if a["prog"] == "openssl" and "-sign" in a["argv"]]
    assert len(signiert) == 3
    assert _gebaut(werk) == 1 and len(_log(werk, "make_image.log")) == 1
    assert _log(werk, "scp.log") == []
    for name in ("image", "werk-bundle", "system.raucb", "rauc-buehne", VERSION):
        assert not (werk.aus / name).exists(), name


def test_vorhandenes_system_bundle_vor_einem_versuch_bricht_laut_ab_ohne_zu_loeschen(werk_system):
    """Legt make_image.sh (hier die Attrappe) ein system.raucb ab, loescht das Skript es nicht, sondern bricht ab."""
    werk = werk_system
    werk.make_image.write_text(MAKE_IMAGE + 'touch "$out/../system.raucb"\n')
    _git(werk.repo, "add", "-A")
    _git(werk.repo, "commit", "-q", "-m", "Attrappe legt Ergebnis ab")
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk)
    assert ergebnis.returncode == 1 and "system.raucb" in ergebnis.stderr and "existiert" in ergebnis.stderr
    assert [a for a in _log(werk, "rauc.log") if a["prog"] == "openssl" and "-sign" in a["argv"]] == []
    assert _log(werk, "scp.log") == []


@pytest.mark.parametrize("vorbereitung", [_kein_tag, _unsauberer_baum])
def test_passphrase_wird_erst_nach_den_billigen_pruefungen_abgefragt(werk, vorbereitung):
    _verschluesseln(werk)
    vorbereitung(werk)
    ergebnis = _lauf(werk, "--schluessel", str(werk.test_kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                     "--roots", str(werk.kette / "root.crt"), "--aus", str(werk.aus),
                     umgebung={"SHG_BUNDLE_ZIEL": ZIEL, "SHG_BUNDLE_BASIS": BASIS, **_tty(werk, TESTPW)})
    assert ergebnis.returncode == 1 and "Passphrase" not in ergebnis.stderr
    assert _schluessel_befehle(werk) == [] and _log(werk, "docker.log") == []


def test_passphrase_wird_vor_den_ausgabepfaden_und_dem_bau_abgefragt(werk):
    _verschluesseln(werk)
    werk.aus.mkdir()
    (werk.aus / "image.oci.tar").write_text("alt")
    ergebnis = _probe_mit_kette(werk, _tty(werk, TESTPW))
    assert ergebnis.returncode == 1 and "existiert schon" in ergebnis.stderr
    assert _schluessel_befehle(werk) == ["pkey"] and _log(werk, "docker.log") == []


# --- Labor-Anker (--anker): die Bootstrap-Antworten des Labor-Servers pruefen gegen die Anker-Datei des Image ---------------
PAKET_ANKER = Path("heizungsbruecke/src/smartheat_device/anker.pem")
ANKER_PRUEFER = GW / "release" / "anker_pruefen.py"


def _pub_pem(key=None) -> str:
    key = key or ec.generate_private_key(ec.SECP256R1())
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def _privat() -> str:
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


@pytest.fixture
def werk_anker(werk):
    """`werk` mit einer Anker-Datei des Pakets (zwei Schluessel) und einer nicht committeten Datei im Checkout."""
    werk.paket_bloecke = [_pub_pem(), _pub_pem()]
    werk.paket_text = "".join(werk.paket_bloecke)
    datei = werk.repo / PAKET_ANKER
    datei.parent.mkdir(parents=True)
    datei.write_text(werk.paket_text)
    (werk.repo / "Nachtrag.txt").write_text("nicht committet\n")
    werk.anker = werk.aus.parent / "labor-anker.pem"
    return werk


def _anker_lauf(werk, **kwargs):
    return _labor_lauf(werk, "--anker", str(werk.anker), ohne_system=True, api=None, portal=None, **kwargs)


def _kontexte(werk) -> list:
    return _log(werk, "kontext.log")


def _kein_anker_rest(werk):
    assert not list(werk.bin.parent.glob("setwell-anker.*"))


@pytest.mark.parametrize("modus", ["probe", "release"])
def test_anker_ohne_labor_exit_2_vor_jedem_aufruf(werk_anker, modus):
    werk = werk_anker
    werk.anker.write_text(_pub_pem() + _pub_pem())
    if modus == "probe":
        args = ["--probe", "--schluessel", str(werk.test_kette / "release.key"), "--zertifikat", str(werk.test_kette / "release.crt"),
                "--roots", str(werk.test_kette / "root.crt")]
    else:
        args = ["--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                "--roots", str(werk.kette / "root.crt")]
    ergebnis = _lauf(werk, *args, "--aus", str(werk.aus), "--anker", str(werk.anker))
    assert ergebnis.returncode == 2 and "--anker" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and not werk.aus.exists()


ABLEHNUNG = {  # je Fall die eigene FEHLER:-Zeile (anker_pruefen.py bzw. das Skript selbst)
    "privat": "privaten Schluessel",
    "einer": "mindestens zwei Schluessel",
    "kurve": "kein ECDSA-P-256-Schluessel",
    "aus_paket": "Schluessel der Paketdatei",
    "fehlt": "Anker-Datei fehlt",
    "zu_gross": "groesser als",
    "fremder_text": "nur Bloecke",
    "doppelt": "derselbe Schluessel mehrfach",
}


@pytest.mark.parametrize("fall", list(ABLEHNUNG))
def test_anker_abbruch_vor_docker(werk_anker, fall):
    werk = werk_anker
    texte = {
        "privat": _pub_pem() + _pub_pem() + _privat(),
        "einer": _pub_pem(),
        "kurve": _pub_pem() + _pub_pem(ec.generate_private_key(ec.SECP384R1())),
        "aus_paket": _pub_pem() + werk.paket_bloecke[0],
        "zu_gross": _pub_pem() + _pub_pem() + "\n" * 20000,
        "fremder_text": "Notiz\n" + _pub_pem() + _pub_pem(),
        "doppelt": 2 * _pub_pem(),
    }
    if fall != "fehlt":
        werk.anker.write_text(texte[fall])
    ergebnis = _anker_lauf(werk)
    _labor_abgelehnt(werk, ergebnis)
    zeilen = [z for z in ergebnis.stderr.splitlines() if z.startswith("FEHLER:")]
    assert any(ABLEHNUNG[fall] in z for z in zeilen), ergebnis.stderr  # die eigene Zeile, nicht nur die Sammelmeldung
    _kein_anker_rest(werk)
    assert _kontexte(werk) == []


def test_anker_leer_ist_ein_aufruffehler(werk_anker):
    werk = werk_anker
    ergebnis = _labor_lauf(werk, "--anker", "", ohne_system=True, api=None, portal=None)
    assert ergebnis.returncode == 2 and "--anker" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _kontexte(werk) == [] and not werk.aus.exists()


@pytest.mark.parametrize("ziel", ["neu_im_repo", "repo_ueber_symlink"])
def test_anker_aus_im_repo_bricht_ab_ohne_selbstkopie(werk_anker, ziel):
    werk = werk_anker
    werk.anker.write_text(_pub_pem() + _pub_pem())
    if ziel == "neu_im_repo":
        aus = werk.repo / "labor-intern"
    else:
        aus = werk.aus.parent / "labor-link"
        aus.symlink_to(werk.repo)
    ergebnis = _anker_lauf(werk, aus=aus)
    assert ergebnis.returncode == 1 and "FEHLER:" in ergebnis.stderr and "Repo" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _kontexte(werk) == []
    assert not list(werk.repo.rglob("anker-kontext"))
    assert (ziel == "repo_ueber_symlink") == aus.exists()  # ein selbst angelegter Ordner verschwindet wieder
    _kein_anker_rest(werk)


def test_anker_symlink_am_ziel_schreibt_nie_in_den_checkout(werk_anker):
    werk = werk_anker
    fremd = werk.aus.parent / "ausserhalb.pem"
    fremd.write_text(werk.paket_text)
    datei = werk.repo / PAKET_ANKER
    datei.unlink()
    datei.symlink_to(fremd)
    neu = _pub_pem() + _pub_pem()
    werk.anker.write_text(neu)
    ergebnis = _anker_lauf(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    (kontext,) = _kontexte(werk)
    assert kontext["anker"] == neu and fremd.read_text() == werk.paket_text  # nichts ueber den Symlink geschrieben


def test_anker_geprueft_ist_gebaut_auch_wenn_die_datei_danach_wechselt(werk_anker):
    werk = werk_anker
    geprueft = _pub_pem() + _pub_pem()
    werk.anker.write_text(geprueft)
    wrapper = werk.bin / "python-tausch"
    wrapper.write_text(f'''#!{sys.executable}
import os, subprocess, sys
rc = subprocess.call([{sys.executable!r}, *sys.argv[1:]])
if os.path.basename(sys.argv[1]) == "anker_pruefen.py":
    with open(os.environ["ATTRAPPE_ANKER_ORIGINAL"], "w") as datei:
        datei.write(os.environ["ATTRAPPE_ANKER_TAUSCH"])
sys.exit(rc)
''')
    wrapper.chmod(0o755)
    ergebnis = _anker_lauf(werk, umgebung={"PYTHON": str(wrapper), "ATTRAPPE_ANKER_ORIGINAL": str(werk.anker),
                                           "ATTRAPPE_ANKER_TAUSCH": _pub_pem() + werk.paket_bloecke[0]})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert werk.anker.read_text() != geprueft  # der Tausch hat stattgefunden
    (kontext,) = _kontexte(werk)
    assert kontext["anker"] == geprueft


@pytest.mark.parametrize("mit_anker", [False, True])
def test_kontext_pfad_zaehlt_nur_mit_anker_als_vorhanden(werk_anker, mit_anker):
    werk = werk_anker
    (werk.aus / "anker-kontext").mkdir(parents=True)
    if mit_anker:
        werk.anker.write_text(_pub_pem() + _pub_pem())
        ergebnis = _anker_lauf(werk)
        assert ergebnis.returncode == 1 and "anker-kontext existiert schon" in ergebnis.stderr
        assert _log(werk, "docker.log") == []
    else:
        ergebnis = _labor_lauf(werk, ohne_system=True, api=None, portal=None)
        assert ergebnis.returncode == 0, ergebnis.stderr
    assert (werk.aus / "anker-kontext").is_dir()  # nie angefasst


def test_anker_pruefer_nennt_nur_anker_ids_nie_schluesselinhalt(werk_anker):
    werk = werk_anker
    neu = [_pub_pem(), _pub_pem()]
    werk.anker.write_text("".join(neu))
    ergebnis = subprocess.run([sys.executable, str(ANKER_PRUEFER), "labor", str(werk.anker), "--paket", str(werk.repo / PAKET_ANKER)],
                              capture_output=True, text=True)
    assert ergebnis.returncode == 0, ergebnis.stderr
    ids = [hashlib.sha256(serialization.load_pem_public_key(b.encode()).public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()[:16] for b in neu]
    assert all(i in ergebnis.stderr for i in ids)
    assert "BEGIN" not in ergebnis.stderr and neu[0].splitlines()[1] not in ergebnis.stderr


def test_anker_gueltig_geht_als_einzige_aenderung_in_den_build_kontext(werk_anker):
    werk = werk_anker
    text = _pub_pem() + _pub_pem()
    werk.anker.write_text(text)
    ergebnis = _anker_lauf(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    (kontext,) = _kontexte(werk)
    ordner = Path(kontext["kontext"])
    assert kontext["anker"] == text and kontext["git"] is False
    assert ordner.parent == werk.aus.resolve() and ordner != werk.repo
    assert kontext["datei"] == str(ordner / "gateway" / "Dockerfile")
    assert kontext["nachtrag"] == "nicht committet\n"  # Kopie des Arbeitsbaums, auch mit nicht Committetem
    assert not ordner.exists()
    assert (werk.repo / PAKET_ANKER).read_text() == werk.paket_text  # der Checkout bleibt unveraendert
    _kein_anker_rest(werk)


def test_anker_kontext_ist_nach_einem_docker_fehler_weg(werk_anker):
    werk = werk_anker
    werk.anker.write_text(_pub_pem() + _pub_pem())
    ergebnis = _anker_lauf(werk, umgebung={"ATTRAPPE_DOCKER_FEHLER": "1"})
    assert ergebnis.returncode != 0
    (kontext,) = _kontexte(werk)
    assert not Path(kontext["kontext"]).exists()
    assert (werk.repo / PAKET_ANKER).read_text() == werk.paket_text
    _kein_anker_rest(werk)


def test_ohne_anker_ist_der_build_kontext_der_checkout(werk_anker):
    werk = werk_anker
    ergebnis = _labor_lauf(werk, ohne_system=True, api=None, portal=None)
    assert ergebnis.returncode == 0, ergebnis.stderr
    (kontext,) = _kontexte(werk)
    assert Path(kontext["kontext"]) == werk.repo
    assert kontext["datei"] == str(werk.repo / "gateway" / "Dockerfile")
    assert kontext["anker"] == werk.paket_text


# Release-Cache: OCI-Archiv und CycloneDX-SBOM werden bei gleichem Schluessel aus dem Cache geholt; Pruefung, Signatur und
# Bundle laufen immer neu.

def _aufrufe(werk, art: str) -> int:
    """Anzahl der docker-Aufrufe: `buildx` (Bau) oder `run` (syft)."""
    return sum(1 for zeile in _log(werk, "docker.log") if zeile[0] == art)


def _probe_argumente(werk, *zusatz):
    return ("--probe", "--schluessel", str(werk.test_kette / "release.key"), "--zertifikat", str(werk.test_kette / "release.crt"),
            "--roots", str(werk.test_kette / "root.crt"), "--aus", str(werk.aus), *zusatz)


def _noch_einmal(werk, **kwargs):
    """Zweiter Lauf: der Arbeitsordner des ersten ist weg (er bleibt sonst stehen und das Skript lehnt ihn ab)."""
    shutil.rmtree(werk.aus)
    return _probe(werk, **kwargs)


def _eintraege(werk, schritt: str) -> list[Path]:
    return sorted(p for p in (werk.cache / schritt).iterdir() if not p.name.startswith("."))


def test_zweiter_lauf_holt_archiv_und_sbom_aus_dem_cache(werk):
    erster = _probe(werk)
    assert erster.returncode == 0, erster.stderr
    assert "aus Cache" not in erster.stderr
    sbom = (werk.aus / f"gateway-{VERSION}.cdx.json").read_text()
    signatur = (werk.aus / VERSION / "manifest.json.sig").read_bytes()
    zweiter = _noch_einmal(werk)
    assert zweiter.returncode == 0, zweiter.stderr
    assert (_aufrufe(werk, "buildx"), _aufrufe(werk, "run")) == (1, 1)
    assert "aus Cache: oci-archiv" in zweiter.stderr and "aus Cache: sbom" in zweiter.stderr
    assert (werk.aus / f"gateway-{VERSION}.cdx.json").read_text() == sbom
    assert (werk.aus / VERSION / "manifest.json.sig").read_bytes() != signatur  # frisch signiert, nie aus dem Cache
    assert _pruefen(werk, werk.aus / VERSION, werk.test_kette) == 0
    for schritt in ("oci-archiv", "sbom"):
        (eintrag,) = _eintraege(werk, schritt)
        assert sorted(p.name for p in eintrag.iterdir()) == ["datei", "meta.json"]
    assert sorted(p.name for p in werk.cache.iterdir()) == ["oci-archiv", "sbom"]
    assert stat.S_IMODE(werk.cache.stat().st_mode) == 0o700


def test_neuer_commit_baut_neu(werk):
    assert _probe(werk).returncode == 0
    _git(werk.repo, "commit", "-q", "--allow-empty", "-m", "Weiter")
    ergebnis = _noch_einmal(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 2  # das SBOM haengt am Archivinhalt: die Attrappe baut dasselbe Archiv
    assert "aus Cache: oci-archiv" not in ergebnis.stderr


def test_geaenderte_unversionierte_datei_baut_neu(werk):
    (werk.repo / "Nachtrag.txt").write_text("a\n")
    assert _probe(werk).returncode == 0
    (werk.repo / "Nachtrag.txt").write_text("b\n")
    assert _noch_einmal(werk).returncode == 0
    assert _aufrufe(werk, "buildx") == 2
    assert _noch_einmal(werk).returncode == 0  # unveraendert: Treffer
    assert _aufrufe(werk, "buildx") == 2


@pytest.mark.parametrize("variable", ["ATTRAPPE_BUILDX_VERSION", "ATTRAPPE_DOCKER_VERSION"])
def test_andere_werkzeug_version_baut_neu(werk, variable):
    assert _probe(werk).returncode == 0
    ergebnis = _noch_einmal(werk, umgebung={variable: "99.0.1"})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 2


def test_manipuliertes_archiv_im_cache_wird_verworfen(werk):
    assert _probe(werk).returncode == 0
    (eintrag,) = _eintraege(werk, "oci-archiv")
    with (eintrag / "datei").open("ab") as datei:
        datei.write(b"MANIPULIERT")
    ergebnis = _noch_einmal(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 2
    assert "verworfen" in ergebnis.stderr
    assert b"MANIPULIERT" not in (werk.aus / VERSION / "gateway-image.oci.tar").read_bytes()
    assert b"MANIPULIERT" not in (werk.aus / "image.oci.tar").read_bytes()


def test_manipuliertes_sbom_im_cache_wird_verworfen(werk):
    assert _probe(werk).returncode == 0
    (eintrag,) = _eintraege(werk, "sbom")
    (eintrag / "datei").write_text(json.dumps(dict(bomFormat="CycloneDX", manipuliert=True)))
    ergebnis = _noch_einmal(werk)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert (_aufrufe(werk, "buildx"), _aufrufe(werk, "run")) == (1, 2)
    assert "verworfen" in ergebnis.stderr
    assert "manipuliert" not in (werk.aus / f"gateway-{VERSION}.cdx.json").read_text()


def test_ohne_cache_liest_und_schreibt_nichts(werk):
    argumente = _probe_argumente(werk, "--ohne-cache")
    assert _lauf(werk, *argumente).returncode == 0
    shutil.rmtree(werk.aus)
    ergebnis = _lauf(werk, *argumente)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert (_aufrufe(werk, "buildx"), _aufrufe(werk, "run")) == (2, 2)
    assert not werk.cache.exists()


def test_ohne_cache_ignoriert_einen_vorhandenen_cache(werk):
    assert _probe(werk).returncode == 0
    shutil.rmtree(werk.aus)
    ergebnis = _lauf(werk, *_probe_argumente(werk, "--ohne-cache"))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 2
    assert "aus Cache" not in ergebnis.stderr


def test_cache_ort_im_repo_wird_abgelehnt(werk):
    ergebnis = _probe(werk, umgebung={"SHG_RELEASE_CACHE": str(werk.repo / "cache")})
    assert ergebnis.returncode == 1
    assert "Repo" in ergebnis.stderr
    assert _log(werk, "docker.log") == []
    assert not (werk.repo / "cache").exists()


# Was der Schluessel erfasst: ein Python-Wrapper protokolliert die `release_cache.py key`-Aufrufe (Argumente, SHA-256 der
# `--datei`-Inhalte zum Aufrufzeitpunkt) und reicht sie an den echten Interpreter weiter.
KEY_WRAPPER = f'''#!{sys.executable}
import hashlib, json, os, sys
from pathlib import Path
args = sys.argv[1:]
if len(args) > 1 and args[0].endswith("release_cache.py") and args[1] == "key":
    inhalte = [hashlib.sha256(Path(a).read_bytes()).hexdigest() for i, a in enumerate(args) if i and args[i - 1] == "--datei"]
    with (Path(os.environ["ATTRAPPE_LOGS"]) / "key.log").open("a") as protokoll:
        protokoll.write(json.dumps(dict(argv=args[2:], dateien=inhalte)) + "\\n")
os.execv({sys.executable!r}, [{sys.executable!r}, *args])
'''


def _mit_key_protokoll(werk) -> dict:
    wrapper = werk.bin / "python-key-protokoll"
    wrapper.write_text(KEY_WRAPPER)
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return {"PYTHON": str(wrapper)}


def _extras(aufruf: dict) -> list[str]:
    argv = aufruf["argv"]
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--extra"]


def _syft_image() -> str:
    (bild,) = re.findall(r'^SYFT_IMAGE="([^"]+)"', (GW / "release" / "release_lokal.sh").read_text(), flags=re.MULTILINE)
    return bild


def test_schluessel_erfasst_sbom_generator_dockerfile_und_syft(werk):
    ergebnis = _probe(werk, umgebung=_mit_key_protokoll(werk))
    assert ergebnis.returncode == 0, ergebnis.stderr
    archiv, nach_dem_bau, sbom = _log(werk, "key.log")  # der Schluessel des Archivs wird nach dem Bau noch einmal berechnet
    assert nach_dem_bau == archiv
    assert f"sbom-generator={_sbom_generator()}" in _extras(archiv)
    assert "plattform=linux/arm64" in _extras(archiv) and archiv["dateien"] == []
    argv = archiv["argv"]
    assert argv[argv.index("--dockerfile") + 1] == str(werk.repo / "gateway" / "Dockerfile")
    assert _extras(sbom) == [f"syft={_syft_image()}"] and len(sbom["dateien"]) == 1


def test_anderer_labor_anker_baut_neu_und_steht_im_schluessel(werk_anker):
    werk = werk_anker
    umgebung = _mit_key_protokoll(werk)
    werk.anker.write_text(_pub_pem() + _pub_pem())
    assert _anker_lauf(werk, umgebung=umgebung).returncode == 0
    shutil.rmtree(werk.aus)
    assert _anker_lauf(werk, umgebung=umgebung).returncode == 0  # derselbe Anker: Treffer
    assert _aufrufe(werk, "buildx") == 1
    aufrufe = _log(werk, "key.log")  # Lauf 1: Archiv, nach dem Bau, SBOM; Lauf 2 (Treffer): Archiv, SBOM
    assert len(aufrufe) == 5
    erster, zweiter = aufrufe[0], aufrufe[3]
    assert len(erster["dateien"]) == 1 and erster["dateien"] == zweiter["dateien"]
    werk.anker.write_text(_pub_pem() + _pub_pem())
    shutil.rmtree(werk.aus)
    assert _anker_lauf(werk, umgebung=umgebung).returncode == 0
    assert _aufrufe(werk, "buildx") == 2
    assert _log(werk, "key.log")[5]["dateien"] != erster["dateien"]


def test_veraendert_der_bau_den_kontext_wird_nichts_abgelegt(werk):
    datei = werk.repo / "Nachtrag.txt"
    datei.write_text("a\n")
    erster = _probe(werk, umgebung={"ATTRAPPE_BAU_SCHREIBT": str(datei)})
    assert erster.returncode == 0, erster.stderr
    assert "WARNUNG: oci-archiv nicht im Cache abgelegt" in erster.stderr and "waehrend des Baus" in erster.stderr
    assert not (werk.cache / "oci-archiv").exists() or _eintraege(werk, "oci-archiv") == []
    zweiter = _noch_einmal(werk)
    assert zweiter.returncode == 0, zweiter.stderr
    assert _aufrufe(werk, "buildx") == 2 and "aus Cache: oci-archiv" not in zweiter.stderr
    assert len(_eintraege(werk, "oci-archiv")) == 1  # der Kontext war stabil: jetzt abgelegt


BUILDER_VARIANTEN = {
    "treiber": {"ATTRAPPE_BUILDX_INSPECT": "Name:   default\nDriver: docker-container\nBuildKit version: v0.0.0"},
    "buildkit": {"ATTRAPPE_BUILDX_INSPECT": "Name:   default\nDriver: docker\nBuildKit version: v9.9.9"},
    "buildername": {"ATTRAPPE_BUILDX_INSPECT": "Name:   anderer\nDriver: docker\nBuildKit version: v0.0.0"},
    "builder-umgebung": {"BUILDX_BUILDER": "anderer"},
    "docker-host": {"DOCKER_HOST": "unix:///anderer.sock"},
    "docker-context-umgebung": {"DOCKER_CONTEXT": "anderer"},
    "docker-context-auskunft": {"ATTRAPPE_DOCKER_CONTEXT": "anderer"},
}


@pytest.mark.parametrize("variante", sorted(BUILDER_VARIANTEN))
def test_anderer_builder_oder_docker_host_baut_neu(werk, variante):
    assert _probe(werk).returncode == 0
    ergebnis = _noch_einmal(werk, umgebung=BUILDER_VARIANTEN[variante])
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 2


def test_rauschen_in_der_builder_auskunft_aendert_den_schluessel_nicht(werk):
    assert _probe(werk, umgebung={"ATTRAPPE_ZEIT": "1"}).returncode == 0
    ergebnis = _noch_einmal(werk, umgebung={"ATTRAPPE_ZEIT": "2"})
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 1 and "aus Cache: oci-archiv" in ergebnis.stderr


def test_nicht_lesbare_builder_auskunft_bricht_vor_dem_bau_ab(werk):
    ergebnis = _probe(werk, umgebung={"ATTRAPPE_BUILDX_INSPECT": "Platforms: linux/amd64"})
    assert ergebnis.returncode == 1 and "buildx inspect" in ergebnis.stderr
    assert _aufrufe(werk, "buildx") == 0


def test_mit_system_landet_nur_archiv_und_sbom_im_cache(werk_system):
    """Werks-Image, System-Bundle, Bundle und Signatur werden nie gecacht, auch nicht im Lauf mit System."""
    werk = werk_system
    _signierter_tag(werk)
    ergebnis = _system_lauf(werk, roots=False)
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert sorted(p.name for p in werk.cache.iterdir()) == ["oci-archiv", "sbom"]


def test_abbruch_nach_dem_bau_haelt_das_archiv_im_cache(werk):
    erster = _probe(werk, umgebung={"ATTRAPPE_SYFT_FEHLER": "1"})
    assert erster.returncode != 0
    assert len(_eintraege(werk, "oci-archiv")) == 1
    zweiter = _probe(werk)
    assert zweiter.returncode == 0, zweiter.stderr
    assert _aufrufe(werk, "buildx") == 1
    assert "aus Cache: oci-archiv" in zweiter.stderr


# --- Labor-Bau mit SSH-Zugang im System-Slot (--labor-ssh): das Werkzeug des Kern-Repos arbeitet die ext4-Datei nach -----
LABOR_SSH_WERKZEUG = f'''#!{sys.executable}
import hashlib, json, os, sys
logs = os.environ["ATTRAPPE_LOGS"]
argv = sys.argv[1:]
datei = argv[argv.index("--slot-datei") + 1]
with open(os.path.join(logs, "labor_ssh.log"), "a") as protokoll:
    protokoll.write(json.dumps({{"argv": argv, "sha": hashlib.sha256(open(datei, "rb").read()).hexdigest(),
                                "make_image_davor": os.path.exists(os.path.join(logs, "make_image.log")),
                                "rauc_davor": os.path.exists(os.path.join(logs, "rauc.log"))}}) + "\\n")
if os.environ.get("ATTRAPPE_LABOR_SSH_FEHLER"):
    print("FEHLER: Werkzeug gescheitert", file=sys.stderr)
    sys.exit(3)
with open(datei, "ab") as ziel:
    ziel.write(b"+SSH")
'''
SLOT_INHALT = f"Inhalt von system-{SYSTEM_VERSION_DATEI}.ext4\n".encode()


@pytest.fixture
def werk_labor_ssh(werk_system):
    werk = werk_system
    werk.werkzeug = werk.bin.parent / "labor_ssh_attrappe.py"
    werk.werkzeug.write_text(LABOR_SSH_WERKZEUG)
    werk.werkzeug.chmod(0o755)
    werk.pub = werk.bin.parent / "labor.pub"
    werk.pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest labor@test\n")
    werk.ext4 = werk.aus / "image" / f"system-{SYSTEM_VERSION_DATEI}.ext4"
    return werk


def _ssh_umgebung(werk, **zusatz):
    return {"SHG_LABOR_SSH_PY": str(werk.werkzeug), **zusatz}


def _rauc_slot_groessen(werk) -> list:
    """Groesse der Slot-Datei, wie rauc_bundle.py sie in die Buehne des `rauc bundle` legt."""
    (bundle_aufruf,) = [e for e in _log(werk, "rauc.log") if "inhalt" in e]
    return [groesse for name, (_, groesse) in bundle_aufruf["inhalt"].items() if name.endswith(".img") or name.endswith(".ext4")]


@pytest.mark.parametrize("modus", ["release", "probe"])
def test_labor_ssh_ohne_labor_exit_2_vor_jedem_aufruf(werk_labor_ssh, modus):
    werk = werk_labor_ssh
    if modus == "probe":
        args = ["--probe", "--schluessel", str(werk.test_kette / "release.key"),
                "--zertifikat", str(werk.test_kette / "release.crt"), "--roots", str(werk.test_kette / "root.crt")]
    else:
        args = ["--schluessel", str(werk.kette / "release.key"), "--zertifikat", str(werk.kette / "release.crt"),
                "--roots", str(werk.kette / "root.crt")]
    ergebnis = _lauf(werk, *args, "--aus", str(werk.aus), "--labor-ssh", str(werk.pub), umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 2 and "--labor-ssh" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "labor_ssh.log") == [] and not werk.aus.exists()


def test_labor_ssh_mit_ohne_system_exit_2_vor_jedem_aufruf(werk_labor_ssh):
    werk = werk_labor_ssh
    ergebnis = _labor_lauf(werk, "--labor-ssh", str(werk.pub), ohne_system=True, api=None, portal=None,
                           umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 2 and "--labor-ssh" in ergebnis.stderr
    assert _log(werk, "docker.log") == [] and _log(werk, "labor_ssh.log") == [] and not werk.aus.exists()


def test_labor_ssh_ohne_wert_ist_ein_aufruffehler(werk_labor_ssh):
    werk = werk_labor_ssh
    ergebnis = _labor_lauf(werk, "--labor-ssh", "", umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 2 and _log(werk, "docker.log") == []


@pytest.mark.parametrize("fall", ["werkzeug_fehlt", "schluessel_fehlt"])
def test_labor_ssh_ohne_werkzeug_oder_schluessel_bricht_vor_dem_bau_ab(werk_labor_ssh, fall):
    werk = werk_labor_ssh
    umgebung = _ssh_umgebung(werk)
    pub = werk.pub
    if fall == "werkzeug_fehlt":
        umgebung["SHG_LABOR_SSH_PY"] = str(werk.bin.parent / "gibt-es-nicht.py")
    else:
        pub = werk.bin.parent / "fehlt.pub"
    ergebnis = _labor_lauf(werk, "--labor-ssh", str(pub), umgebung=umgebung)
    _labor_abgelehnt(werk, ergebnis)
    assert _log(werk, "labor_ssh.log") == []
    assert ("Werkzeug" if fall == "werkzeug_fehlt" else "Schluesseldatei") in ergebnis.stderr


def test_labor_ssh_laeuft_zwischen_make_image_und_rauc_bundle_auf_der_ext4(werk_labor_ssh):
    werk = werk_labor_ssh
    ergebnis = _labor_lauf(werk, "--labor-ssh", str(werk.pub), umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 0, ergebnis.stderr
    (aufruf,) = _log(werk, "labor_ssh.log")
    assert aufruf["argv"] == ["--slot-datei", str(werk.ext4.resolve()), "--schluessel", str(werk.pub)]
    # vor dem Werkzeug lief make_image.sh, rauc_bundle.py noch nicht; das Werkzeug sah die Datei, wie make_image sie schrieb
    assert aufruf["make_image_davor"] is True and aufruf["rauc_davor"] is False
    assert aufruf["sha"] == _sha(SLOT_INHALT)
    # rauc_bundle.py bekam die nachgearbeitete Datei
    assert werk.ext4.read_bytes() == SLOT_INHALT + b"+SSH"
    assert _rauc_slot_groessen(werk) == [len(SLOT_INHALT) + 4]
    assert (werk.aus / VERSION / "system.raucb").is_file() and _log(werk, "scp.log") == []


@pytest.mark.parametrize("option, hinweis", [("--hook-bestand", "(install-check, sha256 "), ("--ohne-hook", "(ohne Hook)")])
def test_labor_ssh_und_hook_angabe_wirken_zusammen(werk_labor_ssh, option, hinweis):
    """Unter 1.3.0 braucht auch ein Labor-Bau mit SSH-Zugang die Hook-Angabe; der Slot im Bundle ist der nachgearbeitete."""
    werk, version = werk_labor_ssh, "1.2.9"
    (werk.repo / "gateway" / "VERSION").write_text(f"{version}\n")
    image = json.dumps({rauc_bundle.IMAGE_VERSION_PY: f'GATEWAY_VERSION = "{version}"\n',
                        rauc_bundle.IMAGE_VERSION_DATEI: f"{version}\n"})
    ergebnis = _lauf(werk, *_labor_args(werk), "--labor-ssh", str(werk.pub), option, version=version, ohne_system=False,
                     umgebung=_ssh_umgebung(werk, ATTRAPPE_IMAGE=image))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert "system.raucb signiert und geprueft " + hinweis in ergebnis.stderr, ergebnis.stderr
    (aufruf,) = _log(werk, "labor_ssh.log")
    assert aufruf["make_image_davor"] is True and aufruf["rauc_davor"] is False
    slot = (werk.aus / "image" / f"system-{version}.ext4").read_bytes()
    assert slot.endswith(b"+SSH") and _rauc_slot_groessen(werk) == [len(slot)]


def test_labor_ssh_werkzeugfehler_gibt_kein_bundle_und_keinen_upload(werk_labor_ssh):
    werk = werk_labor_ssh
    ergebnis = _labor_lauf(werk, "--labor-ssh", str(werk.pub), umgebung=_ssh_umgebung(werk, ATTRAPPE_LABOR_SSH_FEHLER="1"))
    assert ergebnis.returncode == 1, ergebnis.stderr
    assert "FEHLER:" in ergebnis.stderr and ergebnis.stdout == ""
    assert len(_log(werk, "labor_ssh.log")) == 1 and len(_log(werk, "make_image.log")) == 1
    assert _log(werk, "rauc.log") == [] and _log(werk, "scp.log") == []
    assert not list(werk.aus.iterdir())  # ein vorgegebener Arbeitsordner bleibt, aber leer: weder Bundle noch System-Bundle


def test_bau_ohne_labor_ssh_ruft_das_werkzeug_nie_auf_und_reicht_die_ext4_unveraendert_an_rauc_bundle(werk_labor_ssh):
    """Produktionsbau ohne SSH: weder Werkzeug noch Attrappe im Weg, die ext4 geht byte-gleich in das System-Bundle."""
    werk = werk_labor_ssh
    _signierter_tag(werk)
    # Echter Release-Lauf: die Umgebung kennt das Werkzeug, die Option fehlt
    ergebnis = _system_lauf(werk, umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _log(werk, "labor_ssh.log") == []
    assert werk.ext4.read_bytes() == SLOT_INHALT
    assert _rauc_slot_groessen(werk) == [len(SLOT_INHALT)]
    assert len(_log(werk, "scp.log")) == 1


def test_labor_bau_ohne_labor_ssh_ruft_das_werkzeug_nie_auf(werk_labor_ssh):
    werk = werk_labor_ssh
    ergebnis = _labor_lauf(werk, umgebung=_ssh_umgebung(werk))
    assert ergebnis.returncode == 0, ergebnis.stderr
    assert _log(werk, "labor_ssh.log") == []
    assert werk.ext4.read_bytes() == SLOT_INHALT and _rauc_slot_groessen(werk) == [len(SLOT_INHALT)]
