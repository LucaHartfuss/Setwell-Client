"""rauc_hook_bestand.sh: jede Regel des Hooks mit Attrappen. Das Skript wird eingelesen und in einer Kopie laufen die Befehlspfade
(systemctl, nsenter, logger) auf Attrappen, /proc auf einen Wegwerf-Baum; `mount` zeigt auf einen Pfad, den es nicht gibt, damit
nichts Echtes laeuft. Die Attrappe von nsenter fuehrt den Befehl nicht aus: sie prueft, dass der Namensraum ueber den vererbten
Deskriptor 3 betreten wird, und haengt die Einhaengung nur in den Wegwerf-Baum ein. Mutationsproben setzen $HOOK_QUELLE auf
eine veraenderte Kopie des Skripts, $HOOK_SHELL waehlt die Shell.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SKRIPT = Path(os.environ.get("HOOK_QUELLE") or Path(__file__).resolve().parents[1] / "rauc_hook_bestand.sh")
ORIGINAL = Path(__file__).resolve().parents[1] / "rauc_hook_bestand.sh"
COMPATIBLE = "smartheat-gateway-pi5"
SHELL = os.environ.get("HOOK_SHELL", "sh")  # am Geraet dash: vor einem Labor-Bau einmal mit HOOK_SHELL=dash
UNIT = "smartheat-updater.service"
PID = "4242"
NEU = "99 23 0:50 / /run/systemd rw,nosuid,nodev,noexec - tmpfs tmpfs rw,mode=755"

KOPF = f"#!{sys.executable}\nimport json, os, sys, time\nfrom pathlib import Path\nd = Path(os.environ['HOOK_ATTRAPPE'])\n"
SYSTEMCTL = KOPF + """
with (d / "aufrufe.log").open("a") as f:
    f.write(json.dumps(["systemctl", *sys.argv[1:]]) + "\\n")
prop = sys.argv[sys.argv.index("-p") + 1]
assert sys.argv[1:3] == ["show", "smartheat-updater.service"] and sys.argv[-1] == "--value", sys.argv
if (d / "systemctl.haengt").exists() and (d / "systemctl.haengt").read_text() == prop:
    time.sleep(30)
if (d / "systemctl.exit").exists() and (d / "systemctl.exit").read_text() == prop:
    sys.exit(1)
if prop == "MainPID":
    zaehler = d / "mainpid.zaehler"
    n = int(zaehler.read_text()) if zaehler.exists() else 0
    zaehler.write_text(str(n + 1))
    werte = (d / "MainPID").read_text().split("\\n")[:-1]
    print(werte[min(n, len(werte) - 1)])
else:
    print((d / prop).read_text(), end="")
"""
NSENTER = KOPF + """
ziel = os.readlink("/proc/self/fd/3")  # der vererbte Deskriptor: die Datei, die der Hook geoeffnet hat
with (d / "aufrufe.log").open("a") as f:
    f.write(json.dumps(["nsenter", *sys.argv[1:], "fd3=" + ziel]) + "\\n")
n = sum(1 for z in (d / "aufrufe.log").read_text().splitlines() if json.loads(z)[0] == "nsenter") - 1
if (d / "nsenter.haengt").exists():
    time.sleep(30)
codes = (d / "nsenter.exit").read_text().split(",") if (d / "nsenter.exit").exists() else ["0"]
if int(codes[min(n, len(codes) - 1)]):
    sys.exit(int(codes[min(n, len(codes) - 1)]))
if "remount,bind,rw,nosuid,nodev,noexec" in sys.argv[-2] and not (d / "nsenter.wirkungslos").exists():
    with Path(os.environ["HOOK_MOUNTINFO"]).open("a") as f:
        f.write(os.environ["HOOK_NEU"] + "\\n")
"""
LOGGER = KOPF + """
with (d / "journal.log").open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
"""
MOUNTINFO = """22 1 8:2 / / rw,relatime - ext4 /dev/root rw
23 22 0:21 / /run ro,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,size=403000k,mode=755
31 23 0:5 /docker.sock /run/docker.sock rw,nosuid - tmpfs tmpfs rw
32 23 0:51 / /run/systemd2 rw,nosuid,nodev - tmpfs tmpfs rw
33 23 0:52 / /run/systemd/incoming rw,nosuid,nodev - tmpfs tmpfs rw
"""
SCHREIBBAR = MOUNTINFO + "40 23 0:60 / /run/systemd rw,nosuid,nodev,noexec - tmpfs tmpfs rw,mode=755\n"


class Probe:
    def __init__(self, wurzel: Path):
        self.wurzel = wurzel
        self.d = wurzel / "attrappe"
        self.proc = wurzel / "proc"
        self.pid = PID
        self.d.mkdir()
        bin_dir = wurzel / "bin"
        bin_dir.mkdir()
        for name, text in (("systemctl", SYSTEMCTL), ("nsenter", NSENTER), ("logger", LOGGER)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        quelle = SKRIPT.read_text()
        for name, wert in (("SYSTEMCTL", bin_dir / "systemctl"), ("NSENTER", bin_dir / "nsenter"),
                           ("LOGGER", bin_dir / "logger"), ("MOUNT", wurzel / "gibt-es-nicht" / "mount"),
                           ("TIMEOUT", shutil.which("timeout")), ("PROC", self.proc), ("FRIST", "2"),
                           ("REBOOT_PARAM", wurzel / "reboot-param")):
            quelle, treffer = re.subn(rf"^{name}=.*$", f"{name}={wert}", quelle, flags=re.MULTILINE)
            assert treffer == 1, name
        assert "=/usr/bin/" not in quelle.replace("TIMEOUT=/usr/bin/timeout", "")  # jeder Befehlspfad ist ersetzt: nichts Echtes laeuft
        self.skript = wurzel / "hook.sh"
        self.skript.write_text(quelle)
        self.skript.chmod(0o755)
        self.nsdatei = wurzel / "ns" / "updater"
        (wurzel / "ns").mkdir()
        (wurzel / "ns" / "init").write_text("init")
        self.nsdatei.write_text("updater")
        (self.proc / "1" / "ns").mkdir(parents=True)
        (self.proc / "1" / "ns" / "mnt").symlink_to(wurzel / "ns" / "init")
        self.prozess()
        self.setze("ReadWritePaths", "/opt/smartheat/data /run/docker.sock")
        self.setze("MainPID", f"{PID}\n", roh=True)
        self.env = {"RAUC_MF_COMPATIBLE": COMPATIBLE, "RAUC_SYSTEM_COMPATIBLE": COMPATIBLE}

    def prozess(self, *, ns: Path | None = None, cgroup: str = f"0::/system.slice/{UNIT}\n", mountinfo: str = MOUNTINFO) -> None:
        pdir = self.proc / self.pid
        (pdir / "ns").mkdir(parents=True, exist_ok=True)
        (pdir / "ns" / "mnt").unlink(missing_ok=True)
        (pdir / "ns" / "mnt").symlink_to(ns or self.nsdatei)
        (pdir / "cgroup").write_text(cgroup)
        (pdir / "mountinfo").write_text(mountinfo)

    def setze(self, name: str, wert: str, roh: bool = False) -> None:
        (self.d / name).write_text(wert if roh else wert + "\n")

    def mountinfo(self) -> Path:
        return self.proc / self.pid / "mountinfo"

    def lauf(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        args = args if args else ("install-check",)
        umgebung = {"PATH": os.environ["PATH"], "HOOK_ATTRAPPE": str(self.d), "HOOK_MOUNTINFO": str(self.mountinfo()),
                    "HOOK_NEU": NEU, **(self.env if env is None else env)}
        return subprocess.run([SHELL, str(self.skript), *args], env=umgebung, capture_output=True, text=True, timeout=60)

    def aufrufe(self, prog: str | None = None) -> list[list[str]]:
        pfad = self.d / "aufrufe.log"
        alle = [json.loads(z) for z in pfad.read_text().splitlines()] if pfad.exists() else []
        return [a for a in alle if prog is None or a[0] == prog]

    def journal(self) -> list[list[str]]:
        pfad = self.d / "journal.log"
        return [json.loads(z) for z in pfad.read_text().splitlines()] if pfad.exists() else []


@pytest.fixture
def probe(tmp_path):
    return Probe(tmp_path)


def abgewiesen(ergebnis: subprocess.CompletedProcess, grund: str) -> None:
    assert ergebnis.returncode == 10, (ergebnis.returncode, ergebnis.stderr)
    zeilen = ergebnis.stderr.splitlines()
    assert len(zeilen) == 1 and grund in zeilen[0], ergebnis.stderr  # eine Zeile Grund fuer RAUC
    assert ergebnis.stdout == ""


def test_erfolg_haengt_im_namensraum_des_updaters_ein_und_prueft_nach(probe):
    ergebnis = probe.lauf()
    assert (ergebnis.returncode, ergebnis.stdout, ergebnis.stderr) == (0, "", "")
    nsenter = probe.aufrufe("nsenter")
    fd3 = str(probe.nsdatei)  # der Deskriptor zeigt auf den Namensraum des Updaters, nicht auf einen Pfad im Baum
    assert nsenter == [
        ["nsenter", "--mount=/proc/self/fd/3", "--", str(probe.wurzel / "gibt-es-nicht" / "mount"), "--bind", "/run/systemd",
         "/run/systemd", "fd3=" + fd3],
        ["nsenter", "--mount=/proc/self/fd/3", "--", str(probe.wurzel / "gibt-es-nicht" / "mount"), "-o",
         "remount,bind,rw,nosuid,nodev,noexec", "/run/systemd", "fd3=" + fd3]]
    assert probe.mountinfo().read_text().endswith(NEU + "\n")
    assert [a[4] for a in probe.aufrufe("systemctl")] == ["ReadWritePaths", "MainPID", "MainPID"]
    (zeile,) = probe.journal()
    assert zeile[:3] == ["-t", "smartheat-rauc-hook", "--"] and zeile[3].startswith("ok:")


@pytest.mark.parametrize("args", [(), ("post-install",), ("install-check", "x"), ("",), ("install-check ",)])
def test_falsches_argument_wird_abgewiesen(probe, args):
    abgewiesen(probe.lauf(*args) if args else subprocess.run([SHELL, str(probe.skript)], capture_output=True, text=True,
                                                           env={"PATH": os.environ["PATH"], **probe.env}), "Argument")
    assert probe.aufrufe() == []


@pytest.mark.parametrize("mf, system", [
    ("andere-anlage", COMPATIBLE), (COMPATIBLE, "andere-anlage"), ("", ""), ("", COMPATIBLE), (COMPATIBLE, ""),
    (COMPATIBLE + " ", COMPATIBLE)], ids=["mf-anders", "system-anders", "beide-leer", "mf-leer", "system-leer", "leerzeichen"])
def test_compatible_ungleich_oder_leer_wird_abgewiesen(probe, mf, system):
    abgewiesen(probe.lauf(env={"RAUC_MF_COMPATIBLE": mf, "RAUC_SYSTEM_COMPATIBLE": system}), "compatible")
    assert probe.aufrufe() == []  # vor jedem Eingriff und jeder Abfrage


@pytest.mark.parametrize("fehlt", ["RAUC_MF_COMPATIBLE", "RAUC_SYSTEM_COMPATIBLE"])
def test_fehlende_compatible_variable_wird_abgewiesen(probe, fehlt):
    abgewiesen(probe.lauf(env={k: v for k, v in probe.env.items() if k != fehlt}), "compatible")
    assert probe.aufrufe() == []


@pytest.mark.parametrize("rwp", ["/run/systemd", "/opt/smartheat/data /run/systemd /run/docker.sock", "-/run/systemd",
                                 "+/run/systemd", "-+/run/systemd", "/run/docker.sock\t/run/systemd"])
def test_recht_schon_in_der_unit_ist_exit_0_ohne_eingriff(probe, rwp):
    probe.setze("ReadWritePaths", rwp)
    probe.prozess(mountinfo=SCHREIBBAR)
    (probe.wurzel / "reboot-param").write_text("0 tryboot")  # wer das Recht hat, ist davon nicht betroffen
    ergebnis = probe.lauf()
    assert (ergebnis.returncode, ergebnis.stdout, ergebnis.stderr) == (0, "", "")
    assert probe.aufrufe("nsenter") == []
    assert probe.mountinfo().read_text() == SCHREIBBAR
    assert probe.journal()[0][3].startswith("ok:")


@pytest.mark.parametrize("rwp", ["", "/run", "/run/systemd2", "/run/systemd/incoming", "/run/systemd/", "//run/systemd",
                                 "x/run/systemd", "/run/systemdx /run/docker.sock", "/run/system", "/run/sys*"])
def test_nur_das_ganze_wort_zaehlt_als_recht_der_unit(probe, rwp):
    probe.setze("ReadWritePaths", rwp)
    assert probe.lauf().returncode == 0
    assert len(probe.aufrufe("nsenter")) == 2  # kein Recht erkannt: der Hook griff ein


def test_wildcard_im_wert_wird_nicht_gegen_dateien_aufgeloest(probe, tmp_path):
    (tmp_path / "run").mkdir()  # `/run/systemd`-Muster duerfen nie als Glob auf Dateien treffen
    probe.setze("ReadWritePaths", "*")
    assert probe.lauf().returncode == 0 and len(probe.aufrufe("nsenter")) == 2


@pytest.mark.parametrize("pid", ["0", "1", "", "abc", "-5", "12x", "4242 1"])
def test_mainpid_null_eins_oder_unbrauchbar_wird_abgewiesen(probe, pid):
    probe.setze("MainPID", pid + "\n", roh=True)
    abgewiesen(probe.lauf(), "MainPID" if pid not in ("0", "1") else "laeuft nicht")
    assert probe.aufrufe("nsenter") == []


def test_systemctl_scheitert_oder_haengt_wird_abgewiesen(probe):
    for prop in ("ReadWritePaths", "MainPID"):
        (probe.d / "systemctl.exit").write_text(prop)
        abgewiesen(probe.lauf(), "nicht lesbar")
    (probe.d / "systemctl.exit").unlink()
    for prop in ("ReadWritePaths", "MainPID"):
        (probe.d / "systemctl.haengt").write_text(prop)
        start = time.monotonic()
        abgewiesen(probe.lauf(), "nicht lesbar")
        assert time.monotonic() - start < 20
    assert probe.aufrufe("nsenter") == []


def test_pid_wechsel_waehrend_der_pruefung_wird_abgewiesen(probe):
    probe.setze("MainPID", f"{PID}\n4343\n", roh=True)
    abgewiesen(probe.lauf(), "ersetzt")
    assert probe.aufrufe("nsenter") == []


def test_pid_wechsel_nach_dem_oeffnen_auf_den_alten_wert_zurueck_ist_kein_wechsel(probe):
    probe.setze("MainPID", f"{PID}\n{PID}\n", roh=True)
    assert probe.lauf().returncode == 0


@pytest.mark.parametrize("cgroup", [
    "0::/system.slice/anderer.service\n", "0::/user.slice/user-1000.slice/session-2.scope\n", "0::/\n", "",
    f"0::/system.slice/{UNIT}.d\n", f"0::/system.slice/x{UNIT}\n", f"1:name=systemd:/system.slice/{UNIT}\n",
    f"0::/system.slice/{UNIT}x\n"],
    ids=["andere-unit", "sitzung", "wurzel", "leer", "suffix", "praefix", "v1-zeile", "anhang"])
def test_falsche_cgroup_wird_abgewiesen(probe, cgroup):
    probe.prozess(cgroup=cgroup)
    abgewiesen(probe.lauf(), "cgroup")
    assert probe.aufrufe("nsenter") == []


@pytest.mark.parametrize("cgroup", [f"0::/system.slice/{UNIT}\n", f"0::/system.slice/{UNIT}/unter\n",
                                    f"1:cpu:/\n0::/system.slice/{UNIT}\n"])
def test_cgroup_der_unit_und_ihrer_untergruppen_gilt(probe, cgroup):
    probe.prozess(cgroup=cgroup)
    assert probe.lauf().returncode == 0


def test_gleicher_namensraum_wie_pid_1_wird_abgewiesen(probe):
    probe.prozess(ns=probe.wurzel / "ns" / "init")
    abgewiesen(probe.lauf(), "Mount-Namensraum des Systems")
    assert probe.aufrufe("nsenter") == []


def test_namensraum_nicht_lesbar_wird_abgewiesen(probe):
    (probe.proc / PID / "ns" / "mnt").unlink()
    abgewiesen(probe.lauf(), "Namensraum")
    shutil.rmtree(probe.proc / "1")
    probe.prozess()
    abgewiesen(probe.lauf(), "Namensr")
    assert probe.aufrufe("nsenter") == []


@pytest.mark.parametrize("zeile", [
    "23 22 0:21 / /run rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,mode=755",
    "40 23 0:60 / /run/systemd rw,nosuid,nodev,noexec - tmpfs tmpfs rw,mode=755",
    "40 23 0:60 / /run/systemd rw,relatime shared:3 master:7 - tmpfs tmpfs rw"], ids=["run-rw", "systemd-rw", "mit-optionalen-feldern"])
def test_schon_schreibbar_ohne_recht_der_unit_wird_abgewiesen(probe, zeile):
    text = MOUNTINFO.replace("23 22 0:21 / /run ro,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,size=403000k,mode=755",
                             zeile) if "/run rw" in zeile else MOUNTINFO + zeile + "\n"
    probe.prozess(mountinfo=text)
    abgewiesen(probe.lauf(), "schon schreibbar")
    assert probe.aufrufe("nsenter") == []  # die Schleife endet nach einer Vollinstallation


def test_recht_der_unit_ohne_wirkung_im_laufenden_prozess_wird_abgewiesen(probe):
    probe.setze("ReadWritePaths", "/run/docker.sock /run/systemd")  # Drop-in nach dem Start des Updaters
    abgewiesen(probe.lauf(), "aelter")
    assert probe.aufrufe("nsenter") == []


def test_zweiter_lauf_im_selben_prozess_wird_abgewiesen(probe):
    assert probe.lauf().returncode == 0
    abgewiesen(probe.lauf(), "schon schreibbar")
    assert len(probe.aufrufe("nsenter")) == 2  # nur die des ersten Laufs


def test_liegendes_neustart_argument_wird_auch_im_neuen_prozess_abgewiesen(probe):
    assert probe.lauf().returncode == 0
    (probe.wurzel / "reboot-param").write_text("0 tryboot")  # der Neustart scheiterte, dann startete der Updater neu
    probe.prozess()
    abgewiesen(probe.lauf(), "gescheitert")
    assert len(probe.aufrufe("nsenter")) == 2


@pytest.mark.parametrize("zeile", ["40 23 0:60 / /run/systemd rw,nosuid tmpfs tmpfs rw", "40 23 0:60 / /run/systemd rw - tmpfs  rw"],
                         ids=["ohne-trenner", "leere-quelle"])
@pytest.mark.parametrize("rwp", ["/run/docker.sock", "/run/docker.sock /run/systemd"], ids=["ohne-recht", "mit-recht"])
def test_unverstandene_einhaengung_des_ziels_ist_ein_zweifel(probe, zeile, rwp):
    probe.setze("ReadWritePaths", rwp)
    probe.prozess(mountinfo=MOUNTINFO + zeile + "\n")
    abgewiesen(probe.lauf(), "nicht lesbar")
    assert probe.aufrufe("nsenter") == []


def test_echte_einhaengungen_des_updaters_am_geraet(probe):
    """Zeilen aus /proc/<MainPID>/mountinfo am Labor-Pi 5 (1.1.3, 2026-12-22): nur lesbar, der Hook greift ein."""
    probe.prozess(mountinfo="""419 192 259:5 / / ro,nosuid,relatime shared:300 master:1 - ext4 /dev/disk/by-slot/active/system ro,commit=30
484 419 0:22 / /run ro,nosuid,nodev,noexec,relatime shared:351 master:5 - tmpfs tmpfs rw,size=411648k,mode=755
485 484 0:28 / /run/lock ro,nosuid,nodev,noexec,relatime shared:352 master:15 - tmpfs tmpfs rw,size=5120k
503 502 0:27 / /proc/sys/fs/binfmt_misc rw,nosuid,relatime shared:370 master:12 - autofs systemd-1 rw,fd=37,pgrp=1,timeout=0
489 484 0:22 /systemd/propagate/smartheat-updater.service /run/systemd/incoming ro,nosuid,nodev,noexec,relatime master:5 - tmpfs tmpfs rw
""")
    assert probe.lauf().returncode == 0 and len(probe.aufrufe("nsenter")) == 2


def test_oberste_einhaengung_entscheidet_nicht_die_erste(probe):
    probe.prozess(mountinfo=MOUNTINFO + "40 23 0:60 / /run/systemd rw,nosuid - tmpfs tmpfs rw\n"
                  "41 40 0:61 / /run/systemd ro,nosuid - tmpfs tmpfs rw\n")
    assert probe.lauf().returncode == 0 and len(probe.aufrufe("nsenter")) == 2


def test_nur_lesbares_dateisystem_unter_einer_rw_einhaengung_gilt_als_nur_lesbar(probe):
    (probe.d / "nsenter.wirkungslos").write_text("")
    probe.prozess(mountinfo=MOUNTINFO + "40 23 0:60 / /run/systemd rw,nosuid - tmpfs tmpfs ro,mode=755\n")
    abgewiesen(probe.lauf(), "bleibt")  # nicht "schon schreibbar": der Hook greift ein und erkennt die fehlende Wirkung
    assert len(probe.aufrufe("nsenter")) == 2


def test_einhaengung_ohne_wirkung_wird_abgewiesen(probe):
    (probe.d / "nsenter.wirkungslos").write_text("")
    abgewiesen(probe.lauf(), "bleibt")
    assert len(probe.aufrufe("nsenter")) == 2


def test_wirkung_nur_unter_anderem_einhaengepunkt_zaehlt_nicht(probe):
    probe.prozess(mountinfo=MOUNTINFO)
    (probe.d / "nsenter.wirkungslos").write_text("")
    with probe.mountinfo().open("a") as f:
        f.write("50 23 0:70 / /run/systemd2 rw,nosuid - tmpfs tmpfs rw\n50 23 0:70 / /run/docker rw - tmpfs tmpfs rw\n")
    abgewiesen(probe.lauf(), "bleibt")


@pytest.mark.parametrize("codes, aufrufe", [("1", 1), ("0,1", 2), ("32", 1)])
def test_einhaengen_scheitert_wird_abgewiesen(probe, codes, aufrufe):
    (probe.d / "nsenter.exit").write_text(codes)
    abgewiesen(probe.lauf(), "scheiterte")
    assert len(probe.aufrufe("nsenter")) == aufrufe  # nach dem ersten Fehler kein weiterer Versuch


def test_haengender_befehl_laeuft_in_die_frist_und_wird_abgewiesen(probe):
    (probe.d / "nsenter.haengt").write_text("")
    start = time.monotonic()
    abgewiesen(probe.lauf(), "scheiterte")
    assert time.monotonic() - start < 20
    assert len(probe.aufrufe("nsenter")) == 1


def test_mountinfo_nicht_lesbar_wird_abgewiesen(probe):
    probe.mountinfo().unlink()
    abgewiesen(probe.lauf(), "nicht lesbar")
    assert probe.aufrufe("nsenter") == []


def test_mountinfo_ohne_einhaengung_die_das_ziel_enthaelt_wird_abgewiesen(probe):
    probe.prozess(mountinfo="31 23 0:5 / /run/docker.sock rw - tmpfs tmpfs rw\n")
    abgewiesen(probe.lauf(), "nicht lesbar")
    assert probe.aufrufe("nsenter") == []


def test_wurzel_einhaengung_gilt_wenn_nichts_genaueres_da_ist(probe):
    probe.prozess(mountinfo="22 1 8:2 / / ro,relatime - ext4 /dev/root rw\n")
    (probe.d / "nsenter.wirkungslos").write_text("")
    abgewiesen(probe.lauf(), "bleibt")  # weder `/` noch ein Unterpfad wird als schreibbar missdeutet
    probe.prozess(mountinfo="22 1 8:2 / / rw,relatime - ext4 /dev/root rw\n")
    abgewiesen(probe.lauf(), "schon schreibbar")


def test_journal_und_stderr_nennen_nie_die_umgebung(probe):
    geheim = "GEHEIMER-WERT-4711"
    ergebnis = probe.lauf(env={"RAUC_MF_COMPATIBLE": geheim, "RAUC_SYSTEM_COMPATIBLE": "x", "RAUC_UPDATE_SOURCE": geheim,
                               "SECRET": geheim})
    abgewiesen(ergebnis, "compatible")
    assert geheim not in ergebnis.stderr and geheim not in json.dumps(probe.journal())
    assert probe.journal()[0][3].startswith("abgelehnt:")
    erfolg = probe.lauf(env={**probe.env, "SECRET": geheim})
    assert erfolg.returncode == 0 and geheim not in json.dumps(probe.journal())


def test_ohne_logger_bleibt_das_ergebnis_gleich(probe):
    (probe.wurzel / "bin" / "logger").unlink()
    assert probe.lauf().returncode == 0


def test_kein_netz_keine_datei_ausser_dem_attrappen_baum(probe):
    vorher = sorted(p for p in probe.wurzel.rglob("*"))
    probe.lauf()
    nachher = sorted(p for p in probe.wurzel.rglob("*"))
    neu = [p.relative_to(probe.wurzel).as_posix() for p in nachher if p not in vorher]
    assert sorted(neu) == ["attrappe/aufrufe.log", "attrappe/journal.log", "attrappe/mainpid.zaehler"]


def test_form_des_skripts():
    text = ORIGINAL.read_text()
    assert text.startswith("#!/bin/sh\n") and stat.S_IMODE(ORIGINAL.stat().st_mode) & 0o111 == 0o111
    code = "\n".join(z for z in text.splitlines() if not z.lstrip().startswith("#"))
    code = code.replace("REBOOT_PARAM=/run/systemd/reboot-param\n", "")  # nur der Dateiname, kein Neustart
    assert not re.search(r"\beval\b|\bcurl\b|\bwget\b|\breboot\b|\bshutdown\b|\bmktemp\b|\btouch\b"
                         r"|>>?\s*(?!/dev/null\b)[/$]\w", code), code
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin\n" in text
    for name in ("SYSTEMCTL", "NSENTER", "MOUNT", "TIMEOUT", "LOGGER"):
        assert re.search(rf"^{name}=/usr/bin/\w+$", text, re.MULTILINE), name
    assert re.search(r"^FRIST=[1-9]\d?$", text, re.MULTILINE) and "\nREBOOT_PARAM=/run/systemd/reboot-param\n" in text
    # jeder Befehl mit Frist (timeout): systemctl, nsenter und logger laufen nur ueber ihre Variable unter $TIMEOUT
    for aufruf in ('"$SYSTEMCTL" show', '"$NSENTER" --mount=/proc/self/fd/3', '"$LOGGER" -t'):
        for zeile in code.splitlines():
            if aufruf in zeile:
                assert '"$TIMEOUT" -k 2 "$FRIST" ' + aufruf in zeile, zeile
    assert code.count("--mount=/proc/self/fd/3") == 2 and "ns/mnt\"" in code
    assert code.count("nsenter") == 1  # nur in der Zeile NSENTER=


def test_nur_install_check_wird_aufgerufen_und_nichts_von_rauc_weiter_gegeben(probe):
    # ohne Befehlsraum fuer RAUC-Variablen: der Hook liest nur die zwei compatible-Werte
    text = ORIGINAL.read_text()
    assert set(re.findall(r"RAUC_\w+", text)) == {"RAUC_MF_COMPATIBLE", "RAUC_SYSTEM_COMPATIBLE"}
