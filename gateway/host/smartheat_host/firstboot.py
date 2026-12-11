"""Ablage und Start des Gateways aus dem Image (GPC31). Das Image legt unter /opt/smartheat/werkseinstellung/ nur ab, was
das Geraet braucht (erstes Bundle `bundle/`, Vorlage `state.json`, Container-Archive `images/<SHA-256>.tar`); unter
SHG_ROOT (= `daten`, ueberdeckt alles, was das Image dort haette) steht beim ersten Start nichts.

Zwei Schritte, zwei Units (R10: der Updater darf nicht hinter dem Laden der Archive warten):
- `ablage` (smartheat-ablage.service, jeder Start, nur lokale Dateien, Sekunden): `ordner_angleichen` setzt Ordner,
  Besitzer und Modi unter SHG_ROOT, `anlegen` legt beim allerersten Start das erste Bundle und `updater/state.json` aus der
  Werkseinstellung an (nur ohne `updater/state.json`; danach gehoert der Zustand dem Updater).
- `start` (smartheat-firstboot.service, jeder Start): laedt die Archive, die dieses Geraet noch nicht geladen hat (Merker
  `host/geladen/<SHA-256>`, je Archiv einmal; Archive werden nie geloescht), und startet das laufende Bundle
  (`updater/state.json` "current") mit `compose.up`. Vor dem Laden gilt: kennt Docker ein Image der Compose-Datei nicht
  (Merker stehen, Speicher ist leer oder zurueckgesetzt), werden die Merker verworfen und alle Archive neu geladen; nach
  dem Laden muss jedes Image da sein, sonst loescht der Lauf seine neuen Merker, meldet im Journal "FEHLER:
  Container-Images fehlen nach dem Laden der Archive" und endet mit Exit 1 (systemd wiederholt nach 30 s), ohne `up`. Fehlt ein Geraet aus devices: (Zigbee-Stick),
  startet der Schritt alle Dienste ausser zigbee2mqtt und endet mit Exit 0 (ein fehlender Stick ist eine Meldung, kein
  Fehler); erkennt er dabei keinen Dienst, startet er nichts und endet mit Exit 1 (`up` ohne Liste startete alles). Die
  Phase `gestartet` steht nur nach einem tatsaechlichen `up` (voll oder Teilstart), nicht wenn der Updater uebernimmt;
  mit Geraet schreibt er vorher `host/zigbee_adapter` (Eigenschaft der udev-Regel) und startet alles. Ein offener
  Merker `host/laden-offen` (Boot-Kennung) steht ab vor dem ersten `load` bis nach dem sync des letzten; findet ihn ein
  spaeterer Boot, endet der Schritt vor jedem load und up mit Exit 76 (`host/heilgrund`), ausser bei offenem Updater-Auftrag
  oder ausgeschoepfter Heilung (`host/speicherheilungen` >= 2, Heilmerker dieses Boots: Meldung FEHLER, Lauf wie sonst). Ein
  offener
  Updater-Auftrag (in_progress oder ein Systemwechsel `system`, auch erst waehrend des Ladens eroeffnet) oder ein
  Bundle-Wechsel gehoert dem Updater: dann nur laden, nicht starten.
- `zigbee` (smartheat-zigbee.service, von der udev-Regel beim Einstecken des Sticks gezogen, auch beim Kaltstart): unter
  der Compose-Sperre startet es `init` und `zigbee2mqtt` des laufenden Bundles, nachdem es `host/zigbee_adapter`
  geschrieben hat; fehlen Bundle, Images oder das Geraet (etwa nach der Docker-Heilung ohne Stick) oder gehoert der Stack
  dem Updater, tut es nichts (Exit 0).
- `heilen` (smartheat-dockerheilung.service; zwei Ausloeser: docker.service scheitert, oder `start` endet mit Exit 76 und die
  Unit smartheat-firstboot ruft sie per OnFailure): setzt einen Docker-Speicher zurueck, den ein Stromausfall mitten im Laden
  zerschossen hat (beschaedigte Datenbank von Docker oder containerd, oder Schichten ohne Daten). Der Speicher wird nur
  beiseite geschoben, wenn alle Images des laufenden Bundles aus den Archiven der Werkseinstellung wiederkommen; je Start
  hoechstens einmal (`host/heilung`) und hoechstens zweimal ohne dazwischen erreichte Phase `gestartet`
  (`host/speicherheilungen`); die erste Journalzeile nennt den Inhalt von `host/heilgrund` (nur wenn er von diesem Boot ist),
  sonst das Ergebnis von docker.service. Ohne Anstoss (kein Heilgrund dieses Boots und docker.service meldet `success`)
  heilt sie nicht. Nur bei Heilgrund dieses Boots UND docker.service mit Ergebnis `success` wird unter der Compose-Sperre
  der Updater-State erneut geprueft: ein offener Auftrag verweigert die Heilung (der Updater hat den Stack, Docker laeuft);
  scheitert dagegen docker.service, heilt sie auch bei offenem Auftrag (und auch nach einer frueheren Verweigerung im selben
  Boot), weil ihn nur der Updater abraeumt und der Docker braucht. Reihenfolge: Heilmerker und Zaehler schreiben, sync, Docker stoppen, Lade-Merker
  (`host/geladen/*`, `host/dockerbereit`, `host/laden-offen`, `host/heilgrund`) loeschen, verschieben (Ordner
  `defekt/<Stempel>-<Boot-Kennung>`), Docker und Abhaengige starten, erst danach aeltere `defekt/`-Ordner loeschen (nur bei
  Erfolg). Nutzdaten (`data`, `zigbee2mqtt`, `bus`), Updater und Bundles bleiben unberuehrt. Verweigert die Heilung
  (Zaehler, Heilmerker, Archive decken das Bundle nicht, Auftrag), bleibt Docker unberuehrt; `host/laden-offen` faellt
  (ausser bei offenem Auftrag) und smartheat-firstboot wird hoechstens einmal je Boot neu gestartet (`host/heilung-neustart`).

Je Start haelt `host/startphasen` fest, wie weit der Start kam (Kopfzeile `boot <Kennung>`, dann `<Phase> <Sekunden seit Boot>`)."""
import contextlib
import errno
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from pathlib import Path

from smartheat_core import dateien

from smartheat_host import bundles, startgrund, updater
from smartheat_host.dockerunits import DOCKER_ABHAENGIGE

logger = logging.getLogger(__name__)
EXIT_HEILEN = 76  # `start` verlangt die Heilung des Docker-Speichers: Unit-Anstoss (OnFailure), kein Wiederholen im 30-s-Takt
MAX_SPEICHERHEILUNGEN = 2  # Heilungen des Docker-Speichers ohne dazwischen erreichte Phase `gestartet`
WERKSEINSTELLUNG = Path("/opt/smartheat/werkseinstellung")
CONTAINER_UID = 1000  # die Laufzeit und Mosquitto/Zigbee2MQTT schreiben als uid 1000
#: (Ordner unter SHG_ROOT, Modus, Besitzer-uid, Besitzer-gid); die Reihenfolge legt Eltern vor Kindern an. Bind-Quellen der
#: Container muessen vor dem ersten Start mit uid 1000 bestehen: fehlende Quellen legte Docker als root an, der Init-Schritt
#: (uid 1000) koennte dort nichts schreiben.
ORDNER: tuple[tuple[str, int, int, int], ...] = (
    ("", 0o755, 0, 0),
    ("data", 0o755, CONTAINER_UID, CONTAINER_UID),
    ("zigbee2mqtt", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus/mosquitto", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus/mosquitto-daten", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus/credentials", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus/credentials/runtime", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("bus/credentials/zigbee2mqtt", 0o700, CONTAINER_UID, CONTAINER_UID),
    ("host", 0o755, 0, 0),
    ("host/geladen", 0o755, 0, 0),
    ("host/wlan", 0o755, 0, 0),  # nur hier schreibt der WLAN-Dienst (wlan_wechsel.json, im Container lesend)
    ("bundles", 0o755, 0, 0),
    ("updater", 0o755, 0, 0),
)
_ARCHIV_NAME = re.compile(r"[0-9a-f]{64}\.tar")
#: Docker- und containerd-Speicher; beide sind Bind-Mounts von /persistent/shared/... (Mountpunkte, nicht umbenennbar).
DOCKER_SPEICHER = (Path("/var/lib/docker"), Path("/var/lib/containerd"))
ZIGBEE_GERAET = "/dev/zigbee"
ZIGBEE_DIENST = "zigbee2mqtt"
_ADAPTER_NAME = re.compile(r"[a-z0-9_]+")  # wie im Init-Schritt: kein anderer Text gelangt in die Datei


class AblageFehler(Exception):
    pass


def _unterordner(eltern_fd: int, name: str) -> int:
    """Oeffnet den Unterordner `name` von `eltern_fd` (legt ihn an, wenn er fehlt), ohne einem Symlink zu folgen."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=eltern_fd)
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=eltern_fd)
    except OSError as fehler:
        if fehler.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        if stat.S_ISLNK(os.lstat(name, dir_fd=eltern_fd).st_mode):
            raise AblageFehler(f"{name} ist ein Symlink") from None
        raise AblageFehler(f"{name} ist kein Ordner") from None


def _wurzel_oeffnen(root: Path) -> int:
    root.mkdir(parents=True, exist_ok=True)
    try:
        return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as fehler:
        if fehler.errno in (errno.ELOOP, errno.ENOTDIR):
            raise AblageFehler(f"{root} ist ein Symlink oder kein Ordner") from None
        raise


def ordner_angleichen(root: Path, *, fchown: Callable[[int, int, int], None] = os.fchown) -> None:
    """Setzt jeden Ordner aus ORDNER unter `root` auf Modus und Besitzer (legt fehlende an); bei jedem Start, idempotent.
    Die Ordner unter `root` gehoeren zum Teil uid 1000 (Container): ein dort untergeschobener Symlink duerfte den Dienst
    (root) nie auf einen Systempfad umlenken, darum geht jeder Schritt per Dateideskriptor mit O_NOFOLLOW. Ein Ordner mit
    Symlink oder Datei statt Ordner wird nicht angefasst und die uebrigen werden trotzdem angeglichen. Liegt der
    Verstoss in einem Ordner des Containers (uid 1000: `data`, `zigbee2mqtt`, `bus/...`, die der Container beschreiben
    kann), bleibt es bei einer ERROR-Zeile (nur der Pfad): sonst koennte der Container Updater und Hoststatus fuer immer
    blockieren. Ein Verstoss in einem root-eigenen Ordner (`updater`, `bundles`, `host`, die Wurzel) kann nur von root
    selbst kommen und gilt dem Zustand des Geraets: danach meldet AblageFehler alle diese Verstoesse."""
    verstoesse = []
    wurzel_fd = _wurzel_oeffnen(root)
    try:
        for rel, modus, uid, gid in ORDNER:
            offen = []
            try:
                fd = wurzel_fd
                for teil in (rel.split("/") if rel else []):
                    fd = _unterordner(fd, teil)
                    offen.append(fd)
                os.fchmod(fd, modus)
                fchown(fd, uid, gid)
            except AblageFehler as fehler:
                if uid == 0:
                    verstoesse.append(f"{rel or '.'}: {fehler}")
                else:
                    logger.error("Ablage: %s uebergangen, nicht angefasst: %s", rel, fehler)
            finally:
                for fd in offen:
                    os.close(fd)
    finally:
        os.close(wurzel_fd)
    if verstoesse:
        raise AblageFehler("; ".join(verstoesse))


def anlegen(root: Path, werkseinstellung: Path = WERKSEINSTELLUNG) -> bool:
    """Legt beim ersten Start das erste Bundle (`bundles/<Version>/`) und `updater/state.json` aus der Werkseinstellung an.
    Nur ohne `root/updater/state.json`: ein bestehender Zustand bleibt unberuehrt (True: angelegt). Erst das Bundle
    (atomar), zuletzt der Zustand: bricht der Strom dazwischen ab, holt der naechste Start beides nach."""
    ziel = root / "updater" / "state.json"
    if os.path.lexists(ziel):
        return False
    bundle, vorlage = werkseinstellung / "bundle", werkseinstellung / "state.json"
    if not bundle.is_dir() or not vorlage.is_file():
        logger.warning("Keine Werkseinstellung unter %s, kein erstes Bundle angelegt", werkseinstellung)
        return False
    manifest = bundles.parse_manifest((bundle / bundles.MANIFEST_NAME).read_bytes())
    if updater.State.load(vorlage).current != manifest.version:
        raise AblageFehler(f"{vorlage.name}: current nennt nicht die Version {manifest.version} des ersten Bundles")
    namen = [*bundles.MANIFEST_FILES, bundles.MANIFEST_NAME]
    if (bundle / bundles.SIGNATURE_NAME).is_file():  # ein Release-Bundle hat sie, Test-Fixtures nicht
        namen.append(bundles.SIGNATURE_NAME)
    bundles.BundleStore(root).install(manifest.version, {name: (bundle / name).read_bytes() for name in namen})
    dateien.schreiben(ziel, vorlage.read_bytes(), modus=dateien.LESBAR)
    logger.info("Erstes Bundle %s angelegt", manifest.version)
    return True


def _archive(ordner: Path) -> list[Path]:
    """Die Container-Archive der Werkseinstellung, nach Namen sortiert; der Name ist die SHA-256 des Inhalts (der Bau
    prueft das), so braucht der Start kein Hashen. Andere Dateien werden uebergangen."""
    if not ordner.is_dir():
        return []
    gefunden = []
    for pfad in sorted(ordner.iterdir()):
        if _ARCHIV_NAME.fullmatch(pfad.name) and pfad.is_file():
            gefunden.append(pfad)
        else:
            logger.warning("Archiv-Ordner: %s uebergangen (erwartet <SHA-256>.tar)", pfad.name)
    return gefunden


def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _phase(root: Path, boot: str, name: str) -> None:
    """Haelt die Phase mit der Zeit seit Boot fest; ein neuer Boot beginnt die Datei neu, dieselbe Phase wird ersetzt. Ein
    Schreibfehler wird nur gemeldet: die Phasen sind Beobachtung, kein Bestandteil des Starts."""
    datei = root / "host" / "startphasen"
    try:
        try:
            zeilen = datei.read_text().splitlines()
        except OSError:
            zeilen = []
        kopf = f"boot {boot}"
        phasen = [z for z in zeilen[1:] if z.split()[:1] != [name]] if zeilen[:1] == [kopf] else []
        phasen.append(f"{name} {time.monotonic():.1f}")
        dateien.schreiben_text(datei, "\n".join([kopf, *phasen]) + "\n", modus=dateien.LESBAR)
    except OSError as error:
        logger.warning("Startphase %s nicht festgehalten: %s", name, error)


def _lesen(datei: Path) -> str | None:
    """Erste Zeile einer Merkerdatei; None, wenn sie fehlt, nicht lesbar oder leer ist."""
    try:
        zeilen = datei.read_text().split()
    except OSError:
        return None
    return zeilen[0] if zeilen else None


def _heilung_ausgeschoepft(root: Path, boot: str) -> bool:
    """Die Heilung ist ausgeschoepft: `host/speicherheilungen` >= 2 (ein unlesbarer Zaehler gilt vorsorglich als erreicht) oder
    ein Heilmerker (`heilung`, `heilung-neustart`) traegt die Kennung dieses Boots."""
    zaehler = _lesen(root / "host" / "speicherheilungen")
    if zaehler is not None:
        try:
            if not 0 <= int(zaehler) < MAX_SPEICHERHEILUNGEN:  # auch ein negativer Zaehler gilt als erreicht
                return True
        except ValueError:
            return True
    return any(_lesen(root / "host" / name) == boot for name in ("heilung", "heilung-neustart"))


def run(root: Path, compose, werkseinstellung: Path = WERKSEINSTELLUNG, load: Callable[[Path], None] = bundles.docker_load,
        path_exists: Callable[[str], bool] = os.path.exists, sync: Callable[[], None] = os.sync,
        boot_id: Callable[[], str] = _boot_id, adapter: Callable[[], str | None] | None = None) -> int:
    adapter = zigbee_adapter if adapter is None else adapter
    boot = boot_id()
    _phase(root, boot, "docker")
    archives = _archive(werkseinstellung / "images")
    state = updater.State.load(root / "updater" / "state.json")
    version = None if state.in_progress or state.system else state.current
    text = (bundles.BundleStore(root).dir(version) / "docker-compose.yml").read_text() if version is not None else ""
    offen = root / "host" / "laden-offen"
    fremder_merker = False
    alter_boot = _lesen(offen)
    if alter_boot and alter_boot != boot:
        # Ein voriger Boot brach waehrend des Ladens ab: der Docker-Speicher kann Schichten ohne Daten halten (Z10), die ein
        # erneutes Laden nicht ersetzt. Vor jedem load und up: die Heilung setzt den Speicher zurueck.
        if state.in_progress or state.system:
            fremder_merker = True  # der Updater hat den Stack, eine Heilung stoerte seinen Auftrag; der Merker bleibt
            logger.warning("laden-offen eines vorigen Boots, aber ein Updater-Auftrag ist offen: keine Heilung, Merker bleibt")
        elif _heilung_ausgeschoepft(root, boot):
            logger.error("FEHLER: Docker-Speicher verdaechtig, Heilung ausgeschoepft")
            # sonst heilte jeder Folgeboot neu: `gestartet` setzt den Zaehler zurueck. Unter der Lade-Sperre und nur, wenn der Merker
            # noch der gelesene ist: ein Updater, der inzwischen seinen eigenen geschrieben hat, behaelt ihn
            with bundles.laden_sperre(root):
                if _lesen(offen) == alter_boot:
                    offen.unlink(missing_ok=True)
        else:
            dateien.schreiben_text(root / "host" / "heilgrund", f"{boot} laden-offen {alter_boot}\n", modus=dateien.LESBAR)
            logger.error("laden-offen aus Boot %s: Docker-Speicher wird zurueckgesetzt (Exit %d)", alter_boot, EXIT_HEILEN)
            return EXIT_HEILEN
    bereit = root / "host" / "dockerbereit"
    if not bereit.exists():
        # Docker hat seinen Speicher frisch angelegt: auf den Datentraeger, bevor ein Stromausfall ihn halb geschrieben laesst
        sync()
        dateien.schreiben_text(bereit, "bereit\n", modus=dateien.LESBAR)
    images = bundles.compose_images(text) if version is not None else []
    if any(not compose.has_image(ref) for ref in images):
        # Die Merker sagen "geladen", Docker kennt das Image aber nicht (Speicher leer oder zurueckgesetzt): neu laden
        logger.warning("Ein Image des Bundles fehlt im Docker-Speicher, alle Archive werden neu geladen")
        for alter_merker in (root / "host" / "geladen").glob("*"):
            alter_merker.unlink(missing_ok=True)
    neue_merker = []
    zu_laden = [archive for archive in archives if not (root / "host" / "geladen" / archive.stem).exists()]
    # Lade-Sperre vom Merker bis zu seinem Loeschen (der Updater laedt ausserhalb der Compose-Sperre und teilt den Merker);
    # nie unter der Compose-Sperre: die nimmt erst `up` weiter unten. Die Sperre gilt immer, wenn etwas zu laden ist; bei einem
    # fremden Merker (Updater-Auftrag offen) schreibt und loescht dieser Schritt ihn nicht.
    merker_gesetzt = bool(zu_laden) and not fremder_merker
    with bundles.laden_sperre(root) if zu_laden else contextlib.nullcontext():
        if merker_gesetzt:
            # Vor dem ersten load gesichert: ein Schnitt mitten im Laden hinterlaesst ihn dem naechsten Boot als Befund
            dateien.schreiben_text(offen, boot + "\n", modus=dateien.LESBAR)
            sync()
        for archive in zu_laden:
            merker = root / "host" / "geladen" / archive.stem
            load(archive)
            sync()  # Docker-Speicher auf den Datentraeger, erst dann gilt das Archiv als geladen
            dateien.schreiben_text(merker, "geladen\n", modus=dateien.LESBAR)
            neue_merker.append(merker)
            logger.info("Image geladen: %s", archive.name)
        if merker_gesetzt:
            offen.unlink(missing_ok=True)  # erst nach dem sync des letzten load und nach allen Lade-Merkern
    fehlen = [ref for ref in images if not compose.has_image(ref)]
    if fehlen:
        # Ein Archiv traegt kein Image unter seinem Namen: die Merker dieses Laufs gelten erst, wenn die Images da sind
        for merker in neue_merker:
            merker.unlink(missing_ok=True)
        logger.error("FEHLER: Container-Images fehlen nach dem Laden der Archive: %s", ", ".join(fehlen))
        return 1
    _phase(root, boot, "geladen")
    if version is not None:
        # Ein fehlendes Geraet (Zigbee-Stick) haelt den Start nicht auf: alles ausser den Diensten, die es brauchen, startet,
        # der Rest folgt, sobald udev das Geraet meldet (`zigbee`). Exit 0, kein Wiederholen im 30-s-Takt.
        fehlt = [path for path in bundles.compose_devices(text) if not path_exists(path)]
        if fehlt:
            logger.warning("Zigbee-Stick fehlt (%s): das Gateway startet ohne %s", ", ".join(fehlt), ZIGBEE_DIENST)
            dienste = tuple(name for name in bundles.compose_services(text) if name != ZIGBEE_DIENST)
            if not dienste:  # `up` ohne Dienstliste startete alles, auch den Dienst, der das Geraet braucht
                logger.error("FEHLER: Teilstart: keine Dienste erkannt, es wird nichts gestartet")
                return 1
        else:
            dienste = None
        # Der Updater (startet parallel, nicht hinter diesem Schritt) kann waehrend des Ladens einen Auftrag eroeffnet oder
        # das Bundle gewechselt haben: dann gehoert ihm der Stack, dieser Schritt startet nichts mehr.
        # Unter der Compose-Sperre, die auch der Updater um "Auftrag schreiben + up" haelt: entweder sieht dieser Schritt den
        # Auftrag oder der Updater wartet, bis `up` der alten Version fertig ist. Das Laden oben liegt ausserhalb.
        with compose.sperre():
            latest = updater.State.load(root / "updater" / "state.json")
            if latest.in_progress or latest.system or latest.current != version:
                logger.info("Updater hat uebernommen (Auftrag oder Bundle-Wechsel), Start startet nichts")
            else:
                if dienste is None:
                    _adapter_schreiben(root, adapter())  # vor `init`, das die Adapterart angleicht
                    compose.up(version)
                else:
                    compose.up(version, dienste)
                logger.info("Bundle %s gestartet", version)
                _phase(root, boot, "gestartet")  # nur nach einem tatsaechlichen `up`
                (root / "host" / "speicherheilungen").unlink(missing_ok=True)  # ein gesunder Start loest die Obergrenze
    return 0


def zigbee_adapter(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """Adapterart des eingesteckten Sticks: die Eigenschaft SMARTHEAT_ZIGBEE_ADAPTER, die die udev-Regel am Geraet setzt
    (`udevadm info`). None ohne Geraet, ohne Eigenschaft oder bei einem Wert, der kein Adaptername ist."""
    try:
        ergebnis = run(["udevadm", "info", "-q", "property", "-n", ZIGBEE_GERAET], capture_output=True, text=True,
                       check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if ergebnis.returncode != 0:
        return None
    for zeile in (ergebnis.stdout or "").splitlines():
        name, _, wert = zeile.partition("=")
        if name == "SMARTHEAT_ZIGBEE_ADAPTER":
            return wert if _ADAPTER_NAME.fullmatch(wert) else None
    return None


def _adapter_schreiben(root: Path, adapter: str | None) -> None:
    """Haelt die Adapterart fuer den Init-Schritt fest (`host/zigbee_adapter`); ohne Wert bleibt die Datei, wie sie ist."""
    if adapter is not None:
        dateien.schreiben_text(root / "host" / "zigbee_adapter", adapter + "\n", modus=dateien.LESBAR)


def zigbee(root: Path, compose, adapter: Callable[[], str | None] = zigbee_adapter,
           path_exists: Callable[[str], bool] = os.path.exists) -> int:
    """Nachstart nach dem Einstecken des Sticks (smartheat-zigbee.service, von udev gezogen): `init` und `zigbee2mqtt` des
    laufenden Bundles. Fehlen Bundle, Images oder das Geraet oder gehoert der Stack dem Updater, geschieht nichts (Exit 0):
    der volle Start (`run`) startet dann alles selbst."""
    with compose.sperre():
        state = updater.State.load(root / "updater" / "state.json")
        if state.in_progress or state.system or state.current is None:
            logger.info("Zigbee-Nachstart: Updater-Auftrag oder kein Bundle, nichts zu tun")
            return 0
        datei = bundles.BundleStore(root).dir(state.current) / "docker-compose.yml"
        if not datei.is_file():
            logger.info("Zigbee-Nachstart: Bundle %s fehlt, der volle Start uebernimmt", state.current)
            return 0
        text = datei.read_text()
        if any(not compose.has_image(ref) for ref in bundles.compose_images(text)):
            logger.info("Zigbee-Nachstart: Images fehlen noch, der volle Start uebernimmt")
            return 0
        fehlt = [pfad for pfad in bundles.compose_devices(text) if not path_exists(pfad)]
        if fehlt:  # etwa nach der Docker-Heilung ohne Stick: das Einstecken zieht den Nachstart erneut
            logger.info("Zigbee-Nachstart: Geraet fehlt (%s), nichts zu starten", ", ".join(fehlt))
            return 0
        _adapter_schreiben(root, adapter())
        compose.up(state.current, ("init", ZIGBEE_DIENST))
    logger.info("Zigbee-Stick erkannt, init und %s gestartet", ZIGBEE_DIENST)
    return 0


def _systemctl(*args: str) -> None:
    ergebnis = subprocess.run(["systemctl", *args], check=False)
    if ergebnis.returncode != 0:
        logger.warning("systemctl %s endete mit %d", " ".join(args), ergebnis.returncode)


def _docker_ergebnis(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """Ergebnis von docker.service (`systemctl show -p Result`: etwa exit-code, timeout, signal), der Grund der Heilung für das
    Journal; jeder Lesefehler ist "unbekannt"."""
    try:
        ergebnis = run(["systemctl", "show", "docker.service", "-p", "Result", "--value"], capture_output=True, text=True,
                       check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unbekannt"
    wert = (ergebnis.stdout or "").strip()
    return wert if ergebnis.returncode == 0 and wert else "unbekannt"


def _stempel() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _archiv_digests(archiv: Path) -> set[str]:
    """Die Manifest-Digests aus `index.json` eines OCI-Archivs; ein unlesbares Archiv gilt als leer."""
    try:
        with tarfile.open(archiv) as tar:
            datei = tar.extractfile("index.json")
            daten = json.loads(datei.read()) if datei is not None else {}
        return {m["digest"] for m in daten.get("manifests", []) if isinstance(m, dict) and isinstance(m.get("digest"), str)}
    except (OSError, tarfile.TarError, KeyError, ValueError, AttributeError):
        return set()


def _archive_decken_bundle(root: Path, werkseinstellung: Path) -> bool | None:
    """None: kein laufendes Bundle mit Images (nichts zu heilen); sonst ob jedes Image der Compose-Datei als Manifest-Digest
    in einem Archiv der Werkseinstellung steht."""
    current = updater.State.load(root / "updater" / "state.json").current
    if current is None:
        return None
    try:
        text = (bundles.BundleStore(root).dir(current) / "docker-compose.yml").read_text()
    except OSError:
        return None
    images = bundles.compose_images(text)
    if not images:
        return None
    vorhanden: set[str] = set()
    for archiv in _archive(werkseinstellung / "images"):
        vorhanden |= _archiv_digests(archiv)
    return all("@" in image and image.split("@", 1)[1] in vorhanden for image in images)


def _beiseite(speicher: tuple[Path, ...], fs_wurzel: Path, ziel_wurzel: Path) -> bool:
    """Verschiebt den INHALT der Speicher nach `ziel_wurzel/<Name>` (Mountpunkte lassen sich nicht umbenennen). Quelle ist
    der Pfad auf dem Datentraeger (`fs_wurzel/shared/...`), sonst der Pfad selbst: rename ueber Mountpunkte scheitert."""
    ok = True
    for pfad in speicher:
        echt = fs_wurzel / "shared" / pfad.relative_to("/")
        quelle = echt if echt.is_dir() else pfad
        ziel = ziel_wurzel / pfad.name
        try:
            ziel.mkdir(parents=True, exist_ok=True)
            for eintrag in sorted(quelle.iterdir()):
                os.rename(eintrag, ziel / eintrag.name)
        except OSError as error:
            logger.error("Heilung: %s nicht verschoben: %s", pfad, error)
            ok = False
    return ok


def heilen(root: Path, werkseinstellung: Path = WERKSEINSTELLUNG, *, systemctl: Callable[..., None] = _systemctl,
           speicher: tuple[Path, ...] = DOCKER_SPEICHER, fs_wurzel: Path = Path("/persistent"),
           boot_id: Callable[[], str] = _boot_id, stempel: Callable[[], str] = _stempel,
           docker_ergebnis: Callable[[], str] = _docker_ergebnis, compose=None,
           sync: Callable[[], None] = os.sync) -> int:
    """Setzt den Docker-Speicher zurueck (Modul-Kopf). 0: nichts getan oder geheilt; 1: Verschieben gescheitert (Docker wird
    trotzdem gestartet). Die erste Journalzeile der Heilung nennt als Grund den Inhalt von `host/heilgrund` (Anstoss durch
    `start`), sonst das Ergebnis von docker.service. Heilt nur bei Anstoss: Heilgrund dieses Boots oder docker.service ohne
    Ergebnis `success`, sonst Exit 0 ohne Eingriff. Die Auftragspruefung unter der Sperre gilt nur beim Weg ueber den
    Heilgrund. Verweigerung: siehe `_verweigert`."""
    boot = boot_id()
    weg_laden_offen = _lesen(root / "host" / "heilgrund") == boot
    if not weg_laden_offen and docker_ergebnis() == "success":
        logger.error("Keine Heilung: kein Anstoss (weder Heilgrund dieses Boots noch gescheitertes docker.service), "
                     "Docker bleibt unberuehrt")
        return 0
    # Ein ladender Updater (Merker `laden-offen`, Docker mitten im `docker load`) geht vor: die Heilung loescht den Merker und
    # setzt den Speicher zurueck, also erst nach seiner Lade-Sperre; Reihenfolge Lade-Sperre, dann Compose-Sperre. Das Warten
    # ist durch die Frist des Ladens begrenzt (`bundles.LOAD_TIMEOUT_SECONDS` je Archiv).
    with bundles.laden_sperre(root):
        return _heilen_gesperrt(root, boot, weg_laden_offen, werkseinstellung, systemctl, speicher, fs_wurzel, stempel,
                                docker_ergebnis, compose, sync)


def _heilen_gesperrt(root: Path, boot: str, weg_laden_offen: bool, werkseinstellung: Path,
                     systemctl: Callable[..., None], speicher: tuple[Path, ...], fs_wurzel: Path,
                     stempel: Callable[[], str], docker_ergebnis: Callable[[], str], compose, sync: Callable[[], None]) -> int:
    """Rest von `heilen` unter der Lade-Sperre."""
    if _lesen(root / "host" / "heilung") == boot:
        logger.error("Heilversuch in diesem Start schon unternommen, keine zweite Heilung")
        return _verweigert(root, boot, systemctl, auftrag=False)
    deckt = _archive_decken_bundle(root, werkseinstellung)
    if deckt is None:
        logger.error("Keine Heilung: kein laufendes Bundle mit Images")
        return _verweigert(root, boot, systemctl, auftrag=False)
    if not deckt:
        logger.error("Keine Heilung: nicht alle Images des Bundles stehen als Archiv in der Werkseinstellung, der Speicher "
                     "bliebe ohne Ersatz")
        return _verweigert(root, boot, systemctl, auftrag=False)
    zaehler = _lesen(root / "host" / "speicherheilungen")
    try:
        bisher = 0 if zaehler is None else int(zaehler)
    except ValueError:
        bisher = MAX_SPEICHERHEILUNGEN  # unlesbar: vorsorglich erreicht
    if not 0 <= bisher < MAX_SPEICHERHEILUNGEN:  # auch ein negativer Zaehler gilt als erreicht
        logger.error("Keine Heilung: Obergrenze von %d Heilungen ohne gesunden Start erreicht", MAX_SPEICHERHEILUNGEN)
        return _verweigert(root, boot, systemctl, auftrag=False)
    with (compose if compose is not None else bundles.ComposeRunner(root)).sperre():
        # Der Updater kann den Stack zwischen der ersten Pruefung und der Sperre uebernommen haben: unter der Sperre erneut.
        # Der Auftrag haelt die Heilung nur an, wenn der Heilgrund von diesem Boot stammt UND docker.service gesund ist
        # (Docker laeuft, der Updater hat den Stack). Scheitert docker.service, raeumt niemand den Auftrag ab (der Updater
        # braucht Docker): dann heilt die Heilung trotz Auftrag, auch wenn ein Heilgrund dieses Boots schon einmal verweigert hat.
        state = updater.State.load(root / "updater" / "state.json")
        if weg_laden_offen and docker_ergebnis() == "success" and (state.in_progress or state.system):
            logger.error("Keine Heilung: ein Updater-Auftrag ist offen, Docker bleibt unberuehrt")
            auftrag = True
        else:
            return _heilen_unter_sperre(root, boot, bisher, systemctl, speicher, fs_wurzel, stempel, docker_ergebnis, sync)
    return _verweigert(root, boot, systemctl, auftrag=auftrag)


def _verweigert(root: Path, boot: str, systemctl: Callable[..., None], auftrag: bool) -> int:
    """Docker bleibt unberuehrt. Der Lade-Merker faellt (sonst fuehrte er jeden Folgeboot in die Heilung), ausser ein
    Updater-Auftrag ist offen. Ein von `start` mit Exit 76 beendeter Erststart laeuft nicht von selbst weiter: hoechstens
    einmal je Boot (Merker `host/heilung-neustart`) stoesst die Heilung ihn an, damit kein Kreis heilen <-> firstboot entsteht."""
    if not auftrag:
        (root / "host" / "laden-offen").unlink(missing_ok=True)
    if _lesen(root / "host" / "heilung-neustart") != boot:
        dateien.schreiben_text(root / "host" / "heilung-neustart", boot + "\n", modus=dateien.LESBAR)
        systemctl("--no-block", "start", "smartheat-firstboot.service")
    return 0


def _heilen_unter_sperre(root: Path, boot: str, bisher: int, systemctl: Callable[..., None], speicher: tuple[Path, ...],
                         fs_wurzel: Path, stempel: Callable[[], str], docker_ergebnis: Callable[[], str],
                         sync: Callable[[], None]) -> int:
    grund = None  # `heilgrund` (<Boot> laden-offen <alter Boot>) zaehlt nur, wenn er von diesem Boot stammt
    if _lesen(root / "host" / "heilgrund") == boot:
        grund = " ".join((root / "host" / "heilgrund").read_text().split())
    logger.warning("Heilung beginnt: %s", grund or f"docker.service endete mit Ergebnis {docker_ergebnis()}")
    # Heilmerker und Zaehler stehen gesichert, bevor Docker stoppt: ein Abbruch heilt im selben Boot nicht noch einmal und
    # die Obergrenze zaehlt auch ueber Stromausfaelle hinweg
    dateien.schreiben_text(root / "host" / "heilung", boot + "\n", modus=dateien.LESBAR)
    dateien.schreiben_text(root / "host" / "speicherheilungen", f"{bisher + 1}\n", modus=dateien.LESBAR)
    sync()
    _phase(root, boot, "heilung")
    defekt = fs_wurzel / "defekt"
    name = f"{stempel()}-{boot[:8]}"  # ohne RTC/NTP kann der Stempel wiederkehren: die Boot-Kennung macht ihn je Start eindeutig
    systemctl("stop", "docker.socket", "docker.service", "containerd.service")
    # Merker vor dem Verschieben weg, gleich ob es gelingt: bei Teilfehler oder Abbruch startet Docker auf halb geleertem
    # Speicher, und der naechste Start muss die Archive neu laden statt sie fuer geladen zu halten
    for archiv_merker in (root / "host" / "geladen").glob("*"):
        archiv_merker.unlink(missing_ok=True)
    for name_merker in ("dockerbereit", "laden-offen", "heilgrund"):
        (root / "host" / name_merker).unlink(missing_ok=True)
    ok = _beiseite(speicher, fs_wurzel, defekt / name)
    systemctl("reset-failed", "docker.service", "containerd.service", *DOCKER_ABHAENGIGE)
    systemctl("start", "containerd.service")
    systemctl("start", "docker.service")
    systemctl("--no-block", "start", *DOCKER_ABHAENGIGE)
    if ok:  # erst nach dem Start: die Wiederherstellung wartet nicht auf das Loeschen von Gigabytes
        for aelter in defekt.iterdir():
            if aelter.name != name:
                shutil.rmtree(aelter, ignore_errors=True)
    return 0 if ok else 1


def _ablage(root: Path) -> int:
    try:
        ordner_angleichen(root)
    except (AblageFehler, bundles.ManifestError, OSError) as error:
        logger.error("FEHLER: Ablage gescheitert: %s", error)
        return 1
    try:  # Beobachtung: ein Fehler hier darf die Ablage nie aufhalten
        startgrund.erfassen(root)
    except Exception as fehler:
        logger.warning("Start nicht erfasst (%s)", type(fehler).__name__)
    try:
        anlegen(root)
    except (AblageFehler, bundles.ManifestError, OSError) as error:
        logger.error("FEHLER: Ablage gescheitert: %s", error)
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    args = sys.argv[1:] if argv is None else argv
    root = Path(os.environ.get("SHG_ROOT", "/var/lib/smartheat"))
    if args == ["ablage"]:
        sys.exit(_ablage(root))
    if args == ["heilen"]:
        sys.exit(heilen(root))
    if args not in (["start"], ["zigbee"]):
        print("Aufruf: python3 -m smartheat_host.firstboot ablage|start|zigbee|heilen", file=sys.stderr)
        sys.exit(2)
    compose = bundles.ComposeRunner(root)
    try:
        code = run(root, compose) if args == ["start"] else zigbee(root, compose)
    except (bundles.LoadError, bundles.ComposeError, OSError) as error:
        logger.error("Start gescheitert: %s", error)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
