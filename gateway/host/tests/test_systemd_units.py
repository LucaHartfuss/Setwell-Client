"""Die Units des Gateways (gateway/host/systemd): eine Quelle fuer die Umgebung (gateway.env unter /opt/smartheat) und die
Reihenfolge beim Start. Der Updater darf nach einem Systemwechsel nicht hinter dem Laden der Container-Archive warten (R10):
die lokale Gesundheitsfrist laeuft ab seinem Start, der Frist-Timer schaltet 20 min nach dem Boot zurueck."""
import re
from pathlib import Path

import pytest

from smartheat_host import firstboot, wlan_dienst

SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"
UNITS = sorted(p.name for p in SYSTEMD.glob("smartheat-*.service"))
GATEWAY_ENV = "EnvironmentFile=/opt/smartheat/gateway.env"
MIT_ROOT = ("smartheat-ablage", "smartheat-werk", "smartheat-firstboot", "smartheat-updater", "smartheat-hoststatus",
            "smartheat-led", "smartheat-waechter", "smartheat-wlan", "smartheat-zigbee", "smartheat-herunterfahren")


def _eintraege(name: str) -> dict[str, list[str]]:
    """Schluessel -> alle Werte der Unit (Leerraum getrennt, ueber mehrere Zeilen), Kommentare ausgenommen."""
    return _eintraege_aus(SYSTEMD / name)


def _eintraege_aus(pfad: Path) -> dict[str, list[str]]:
    werte: dict[str, list[str]] = {}
    for zeile in pfad.read_text().splitlines():
        treffer = re.fullmatch(r"([A-Za-z]+)=(.*)", zeile.strip())
        if treffer and not zeile.lstrip().startswith("#"):
            werte.setdefault(treffer.group(1), []).extend(treffer.group(2).split())
    return werte


def _nach(name: str, gesehen: set[str] | None = None) -> set[str]:
    """Alle Units dieses Ordners, hinter denen `name` (ueber After= oder fremdes Before=) beim Start wartet, ueber alle Stufen."""
    gesehen = set() if gesehen is None else gesehen
    direkt = set(_eintraege(name).get("After", []))
    for andere in UNITS:
        if name in _eintraege(andere).get("Before", []):
            direkt.add(andere)
    for unit in direkt & set(UNITS):
        if unit not in gesehen:
            gesehen.add(unit)
            _nach(unit, gesehen)
    return gesehen | direkt


def test_der_updater_wartet_nicht_hinter_dem_laden_der_archive():
    wartet = _nach("smartheat-updater.service")
    assert "smartheat-firstboot.service" not in wartet
    assert {u for u in wartet if u in UNITS} == {"smartheat-ablage.service"}  # nur die schnelle, lokale Ablage
    assert "smartheat-ablage.service" in _eintraege("smartheat-updater.service")["Wants"]


@pytest.mark.parametrize("name", ["smartheat-updater.service", "smartheat-hoststatus.service", "smartheat-firstboot.service",
                                  "smartheat-waechter.service"])
def test_eine_gescheiterte_ablage_haelt_updater_hoststatus_und_erststart_nicht_auf(name):
    """Die Ablage ist nur Wants=+After=: scheitert sie (ein Eintrag des Containers unter bus/), laufen die Dienste trotzdem,
    sonst waere der Updater-Weg fuer immer blockiert."""
    eintraege = _eintraege(name)
    assert "smartheat-ablage.service" in eintraege["Wants"] and "smartheat-ablage.service" in eintraege["After"]
    for art in ("Requires", "BindsTo", "PartOf", "Requisite"):
        assert "smartheat-ablage.service" not in eintraege.get(art, []), (name, art)


def test_nichts_wartet_auf_den_start_der_archive():
    """smartheat-firstboot hat kein Before= und keine Unit ordnet sich dahinter (After=): sonst wartete sie auf docker load."""
    assert "Before" not in _eintraege("smartheat-firstboot.service")
    for name in UNITS:
        if name == "smartheat-zigbee.service":  # der Nachstart per udev hat mit dem Updater-Weg nichts zu tun, siehe unten
            continue
        assert "smartheat-firstboot.service" not in _eintraege(name).get("After", []), name
        assert "smartheat-firstboot.service" not in _eintraege(name).get("Requires", []), name


def test_der_zigbee_nachstart_ist_eine_oneshot_unit_hinter_docker_und_erststart_ohne_eigenen_boot_start():
    """Die udev-Regel zieht sie per SYSTEMD_WANTS; hinter dem Erststart, damit sie nicht gegen das Laden der Archive arbeitet.
    Kein [Install]: sie startet nur durch das Geraet. Nichts anderes wartet auf sie."""
    unit = _eintraege("smartheat-zigbee.service")
    assert unit["Type"] == ["oneshot"] and unit["Requires"] == ["docker.service"]
    assert set(unit["After"]) == {"docker.service", "smartheat-firstboot.service"}
    assert unit["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.firstboot", "zigbee"]
    assert "WantedBy" not in unit and "Restart" not in unit
    assert unit["NoNewPrivileges"] == ["yes"] and unit["ProtectSystem"] == ["strict"] and unit["ProtectHome"] == ["yes"]
    assert unit["ReadWritePaths"] == ["@ROOT@", "/run/docker.sock"]
    for name in UNITS:
        assert "smartheat-zigbee.service" not in _eintraege(name).get("After", []), name


def test_die_ablage_ist_schnell_und_laeuft_vor_den_anderen_in_der_kette():
    ablage = _eintraege("smartheat-ablage.service")
    assert ablage["Type"] == ["oneshot"] and ablage["RemainAfterExit"] == ["yes"]
    assert "After" not in ablage and "Before" not in ablage  # keine eigene Wartekette (Neustart nach Fehlschlag: eigener Test)
    assert ablage["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.firstboot", "ablage"]
    for name in ("smartheat-updater.service", "smartheat-hoststatus.service", "smartheat-firstboot.service",
                 "smartheat-led.service", "smartheat-werk.service"):
        assert "smartheat-ablage.service" in _eintraege(name)["After"], name


def test_der_waechter_wartet_nur_auf_docker_und_ablage_und_lebt_immer():
    """Wie der Updater nie hinter dem Laden der Archive; Restart=always, damit ein Absturz ihn nicht dauerhaft beendet."""
    waechter = _eintraege("smartheat-waechter.service")
    assert set(waechter["After"]) == {"docker.service", "smartheat-ablage.service"}
    assert "smartheat-firstboot.service" not in _nach("smartheat-waechter.service")
    assert waechter["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.waechter"]
    assert waechter["Restart"] == ["always"] and waechter["WantedBy"] == ["multi-user.target"]
    assert set(waechter["Wants"]) == {"docker.service", "smartheat-ablage.service"}
    assert "Requires" not in waechter  # Docker oder Ablage in Stoerung: der Waechter bleibt eine eigene Barriere


def test_der_waechter_schreibt_nur_die_sperrdatei_und_nutzt_den_docker_socket():
    waechter = _eintraege("smartheat-waechter.service")
    assert waechter["ReadWritePaths"] == ["@ROOT@/updater", "/run/docker.sock"]
    assert waechter["ProtectSystem"] == ["strict"] and waechter["NoNewPrivileges"] == ["yes"]


def test_der_updater_darf_den_neustart_mit_tryboot_anfordern():
    """`systemctl reboot --reboot-argument` schreibt /run/systemd/reboot-param aus dem Dienst heraus. Ohne das Recht
    scheitert jeder Systemwechsel nach der Installation (Labor-Pi 5, 2026-12-22: Read-only file system)."""
    updater = _eintraege("smartheat-updater.service")
    assert updater["ProtectSystem"] == ["strict"]
    assert set(updater["ReadWritePaths"]) == {"@ROOT@", "/run/docker.sock", "/run/systemd"}


def test_der_updater_wartet_nur_auf_docker_netz_und_ablage():
    assert set(_eintraege("smartheat-updater.service")["After"]) == {"network-online.target", "docker.service",
                                                                      "smartheat-ablage.service"}


def test_die_werk_unit_laeuft_vor_dem_netz_nach_dem_einhaengen_von_werk():
    werk = _eintraege("smartheat-werk.service")
    assert {"werk.mount", "dbus.service", "systemd-hostnamed.service"} <= set(werk["After"])
    assert werk["Before"] == ["network-pre.target"] and "network-pre.target" in werk["Wants"]
    assert werk["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.werk", "start"]
    assert werk["ReadWritePaths"] == ["@ROOT@/host"]
    assert "Requires" not in werk or "werk.mount" not in werk["Requires"]  # eine fehlende Partition haelt nichts auf
    assert "RequiresMountsFor" not in werk or "/werk" not in werk["RequiresMountsFor"]


def test_der_erststart_laedt_mit_docker_und_bleibt_bei_fehlern_im_wiederholen():
    start = _eintraege("smartheat-firstboot.service")
    assert start["Requires"] == ["docker.service"] and start["Wants"] == ["smartheat-ablage.service"]
    assert start["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.firstboot", "start"]
    assert start["Restart"] == ["on-failure"] and start["RestartSec"] == ["30"]
    # Exit 76 (Heilung noetig) wiederholt nicht im 30-s-Takt, sondern loest die Heilung aus; Exit 1 bleibt im Takt
    assert start["RestartPreventExitStatus"] == [str(firstboot.EXIT_HEILEN)] and firstboot.EXIT_HEILEN == 76
    assert start["OnFailure"] == ["smartheat-dockerheilung.service"]
    assert "ConditionDirectoryNotEmpty" not in start  # jeder Start ruft compose.up (GPC31), nicht nur der erste


@pytest.mark.parametrize("name", [f"{unit}.service" for unit in MIT_ROOT])
def test_eine_quelle_fuer_die_umgebung(name):
    text = (SYSTEMD / name).read_text()
    assert GATEWAY_ENV in text.splitlines()
    assert "Environment=SHG_ROOT" not in text and "host/gateway.env" not in text


@pytest.mark.parametrize("name", [f"{unit}.service" for unit in MIT_ROOT])
def test_der_root_ordner_muss_eingehaengt_sein(name):
    assert "@ROOT@" in _eintraege(name)["RequiresMountsFor"]


def test_keine_unit_nennt_host_gateway_env_mehr():
    for pfad in SYSTEMD.rglob("*"):  # auch die Drop-ins (emergency.service.d, rescue.service.d)
        if pfad.is_file():
            assert "host/gateway.env" not in pfad.read_text(), pfad.name


def test_der_frist_timer_hat_ein_install_und_laeuft_nach_20_minuten():
    timer = (SYSTEMD / "smartheat-probestart-frist.timer").read_text()
    assert "OnBootSec=20min" in timer and "WantedBy=timers.target" in timer


def test_der_wlan_dienst_startet_das_modul_und_lebt_immer():
    wlan = _eintraege("smartheat-wlan.service")
    assert wlan["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.wlan_dienst"]
    assert wlan["Restart"] == ["always"] and wlan["WantedBy"] == ["multi-user.target"]
    assert "smartheat-ablage.service" in wlan["Wants"] and "smartheat-ablage.service" in wlan["After"]
    assert "smartheat-ablage.service" not in wlan.get("Requires", [])
    assert "network-online.target" not in wlan["After"]  # der Hotspot oeffnet gerade, wenn kein Netz da ist
    assert "smartheat-firstboot.service" not in _nach("smartheat-wlan.service")


def test_der_wlan_dienst_ist_gehaertet_und_schreibt_nur_funk_und_uebergabe():
    wlan = _eintraege("smartheat-wlan.service")
    assert wlan["ProtectSystem"] == ["strict"] and wlan["NoNewPrivileges"] == ["yes"]
    assert wlan["ProtectHome"] == ["yes"] and wlan["PrivateTmp"] == ["yes"]
    for option in ("ProtectKernelModules", "ProtectKernelLogs", "ProtectControlGroups", "ProtectClock",
                   "RestrictSUIDSGID", "RestrictRealtime", "LockPersonality"):
        assert wlan[option] == ["yes"], option
    # Bewusst offen, bis das Labor zeigt, dass hostapd und dnsmasq (Kindprozesse des Dienstes) damit laufen:
    # ProtectKernelTunables, ProtectProc, MemoryDenyWriteExecute.
    for offen in ("ProtectKernelTunables", "ProtectProc", "MemoryDenyWriteExecute"):
        assert offen not in wlan
    # host/wlan: nur die Wechseldatei (wlan_dienst.WECHSEL_DATEI), nie host/ selbst (werk.json, status.json)
    assert set(wlan["ReadWritePaths"]) == {"-/run/systemd/network", "-/var/lib/iwd", "-@ROOT@/host/wlan"}
    assert wlan_dienst.WECHSEL_DATEI.startswith("wlan/") and wlan_dienst.WECHSEL_DATEI.count("/") == 1
    assert set(wlan["RuntimeDirectory"]) == {"smartheat-wlan", "smartheat-wlan-priv", "smartheat"}
    assert wlan["RuntimeDirectoryPreserve"] == ["yes"]
    assert wlan["Group"] == ["1000"]  # der Uebergabe-Socket gehoert dem Container-Benutzer, ohne chown


def test_der_wlan_dienst_hat_genau_die_noetigen_faehigkeiten():
    wlan = _eintraege("smartheat-wlan.service")
    erlaubt = {"CAP_NET_ADMIN", "CAP_NET_RAW", "CAP_NET_BIND_SERVICE"}
    # dnsmasq gibt nach dem Start die Rechte ab (user/group nobody): dafuer SETUID/SETGID im Bounding-Set, aber nicht
    # ambient (der Dienst laeuft als root und behaelt sie dort nur fuer diesen Wechsel nach unten).
    # CAP_KILL: der Dienst muss dnsmasq (dann uid nobody) beim Schliessen beenden koennen; ohne blieb dnsmasq im Labor
    # 2026-11-29 stehen und jeder Verbindungsversuch scheiterte.
    assert set(wlan["CapabilityBoundingSet"]) == erlaubt | {"CAP_SETUID", "CAP_SETGID", "CAP_KILL"}
    assert set(wlan["AmbientCapabilities"]) == erlaubt
    assert wlan["NoNewPrivileges"] == ["yes"]  # ein Wechsel nach unten bleibt erlaubt
    # Netlink, Paket-Sockets und /dev/rfkill braucht der Funk: diese Haertungen wuerden ihn lahmlegen.
    for gesperrt in ("PrivateUsers", "RestrictAddressFamilies", "PrivateDevices"):
        assert gesperrt not in wlan


def test_es_gibt_keinen_dienst_der_die_taste_des_pi_liest():
    assert not (SYSTEMD / "smartheat-knopf.service").exists()
    assert not any("knopf" in name for name in UNITS)


PAKET_DOCKER_UNIT = Path(__file__).resolve().parent / "fixtures" / "docker-ce-29.9.2.docker.service"


def _ohne_gateway_aenderungen(pfad: Path) -> list[str]:
    """Eine docker.service ohne Kommentare, Leerzeilen, OnFailure=, ExecStartPre= und network-online.target."""
    zeilen = []
    for zeile in pfad.read_text().splitlines():
        if not zeile.strip() or zeile.lstrip().startswith("#") or zeile.startswith(("OnFailure=", "ExecStartPre=")):
            continue
        zeilen.append(zeile.replace("=network-online.target ", "=").replace(" network-online.target", ""))
    return zeilen


def test_docker_wartet_nicht_auf_das_netz_und_heilt_den_speicher_bei_scheitern():
    docker = _eintraege("docker.service")
    for art in ("After", "Wants", "Requires"):
        assert "network-online.target" not in docker.get(art, []), art
    assert docker["OnFailure"] == ["smartheat-dockerheilung.service"]
    assert docker["ExecStartPre"] == ["/bin/rm", "-rf", "/var/lib/docker/buildkit"]  # ohne "-": ein Fehler fuehrt zur Heilung


def test_docker_unterscheidet_sich_von_der_unit_des_pakets_nur_in_den_drei_aenderungen():
    assert _ohne_gateway_aenderungen(SYSTEMD / "docker.service") == _ohne_gateway_aenderungen(PAKET_DOCKER_UNIT)
    paket = _eintraege_aus(PAKET_DOCKER_UNIT)
    assert _eintraege("docker.service")["ExecStart"] == paket["ExecStart"]


def test_die_heilung_ist_eine_oneshot_unit_ohne_boot_start_die_den_speicher_beschreiben_darf():
    heilung = _eintraege("smartheat-dockerheilung.service")
    assert heilung["Type"] == ["oneshot"] and "Install" not in heilung and "WantedBy" not in heilung
    assert heilung["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.firstboot", "heilen"]
    assert heilung["TimeoutStartSec"] == ["infinity"]
    assert {"/persistent", "/var/lib/docker", "/var/lib/containerd", "@ROOT@"} <= set(heilung["ReadWritePaths"])
    assert heilung["ProtectSystem"] == ["strict"] and heilung["NoNewPrivileges"] == ["yes"]


def test_nach_der_heilung_startet_jede_unit_die_docker_voraussetzt():
    """Requires=/BindsTo=/PartOf=docker.service: stoppt die Heilung Docker, stoppt systemd diese Units mit; ohne neuen Start
    blieben sie aus."""
    abhaengig = sorted(name for name in UNITS if any(
        "docker.service" in _eintraege(name).get(art, []) for art in ("Requires", "BindsTo", "PartOf")))
    assert abhaengig and sorted(firstboot.DOCKER_ABHAENGIGE) == abhaengig


def test_logind_ignoriert_den_einschaltknopf():
    """Die Taste des Pi bleibt ohne Wirkung: ein Druck faehrt das Geraet nicht herunter."""
    text = (SYSTEMD.parent / "logind" / "smartheat.conf").read_text().splitlines()
    assert text[0] == "[Login]"
    assert "HandlePowerKey=ignore" in text and "HandlePowerKeyLongPress=ignore" in text


@pytest.mark.parametrize("name", ["smartheat-ablage.service", "smartheat-werk.service"])
def test_ablage_und_werk_starten_nach_einem_fehlschlag_alle_zehn_sekunden_neu(name):
    """Beide Oneshot-Units hielten sonst nach dem ersten Fehlschlag bis zum naechsten Boot nichts mehr bereit; das
    Startlimit (Abschnitt [Unit]) darf die Wiederholung nie beenden."""
    eintraege = _eintraege(name)
    assert eintraege["Restart"] == ["on-failure"] and eintraege["RestartSec"] == ["10"]
    abschnitte = re.split(r"^\[(\w+)\]$", (SYSTEMD / name).read_text(), flags=re.M)
    unit = abschnitte[abschnitte.index("Unit") + 1]
    assert "StartLimitIntervalSec=0" in unit.splitlines()


def test_der_docker_neuanlauf_ist_eine_oneshot_unit_ohne_boot_start_hinter_der_heilung():
    unit = _eintraege("smartheat-dockerneuanlauf.service")
    assert unit["Type"] == ["oneshot"] and "Install" not in unit and "WantedBy" not in unit
    assert unit["ExecStart"] == ["/usr/bin/python3", "-m", "smartheat_host.dockerneuanlauf"]
    assert "smartheat-dockerheilung.service" in unit["After"]  # die Heilung stoppt und startet Docker selbst
    assert unit["RuntimeDirectory"] == ["smartheat-dockerneuanlauf"] and unit["RuntimeDirectoryPreserve"] == ["yes"]
    assert any("sleep" in wert for wert in unit["ExecStartPre"])  # Frist, damit die Heilung zuerst fertig wird
    assert unit["ProtectSystem"] == ["strict"] and unit["NoNewPrivileges"] == ["yes"]


def test_der_merker_des_herunterfahrens_ist_eine_gehaertete_unit_die_nur_beim_stoppen_etwas_tut():
    unit = _eintraege("smartheat-herunterfahren.service")
    assert unit["Type"] == ["oneshot"] and unit["RemainAfterExit"] == ["yes"]
    assert unit["ExecStart"] == ["/usr/bin/true"]
    assert unit["ExecStop"] == ["/usr/bin/python3", "-m", "smartheat_host.startgrund", "herunterfahren"]
    assert unit["TimeoutStopSec"] == ["5"] and unit["RefuseManualStop"] == ["yes"]
    assert unit["After"] == ["smartheat-ablage.service"] and unit["Wants"] == ["smartheat-ablage.service"]
    assert "Requires" not in unit and "Restart" not in unit  # ein Scheitern haelt nichts auf
    assert unit["RequiresMountsFor"] == ["@ROOT@"] and "Environment=PYTHONPATH=/opt/smartheat/host" in (
        SYSTEMD / "smartheat-herunterfahren.service").read_text().splitlines()
    assert GATEWAY_ENV in (SYSTEMD / "smartheat-herunterfahren.service").read_text().splitlines()
    assert unit["NoNewPrivileges"] == ["yes"] and unit["ProtectSystem"] == ["strict"] and unit["ProtectHome"] == ["yes"]
    assert unit["PrivateTmp"] == ["yes"] and unit["PrivateNetwork"] == ["yes"]  # kein Netz
    assert unit["ReadWritePaths"] == ["@ROOT@/host"]  # nur der eine Ordner, in dem der Merker liegt
    assert unit["WantedBy"] == ["multi-user.target"]


def test_nichts_wartet_auf_den_merker_des_herunterfahrens():
    for name in UNITS:
        assert "smartheat-herunterfahren.service" not in _eintraege(name).get("After", []), name
        assert "smartheat-herunterfahren.service" not in _eintraege(name).get("Requires", []), name


def test_docker_ruft_bei_scheitern_auch_den_neuanlauf():
    text = (SYSTEMD / "docker.service.d" / "smartheat-neuanlauf.conf").read_text().splitlines()
    assert "[Unit]" in text and "OnFailure=smartheat-dockerneuanlauf.service" in text
    assert "OnFailure=" not in text  # eine leere Zuweisung setzte die Liste samt Heilung zurueck
