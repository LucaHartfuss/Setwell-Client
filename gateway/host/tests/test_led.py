import json
import os
import signal
import threading
import time

import pytest

from smartheat_host import led


def _state(tmp_path, zustand, age=0):
    path = tmp_path / "agent_state.json"
    path.write_text(json.dumps({"zustand": zustand, "seit": "x", "ts": "x"}))
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize("zustand", ["startet", "nicht_uebernommen", "wartet_auf_einrichtung", "keine_verbindung",
                                     "regelt", "stoerung", "gesperrt", "update_noetig"])
def test_known_states_have_patterns(tmp_path, zustand):
    assert led.state_from_file(_state(tmp_path, zustand)) == zustand
    assert sum(seconds for _, seconds in led.PATTERNS[zustand]) <= 2.0


@pytest.mark.parametrize("inhalt", [pytest.param("[" * 60000, id="listen"),
                                    pytest.param('{"a":' * 12000, id="objekte")])
def test_eine_tief_geschachtelte_datei_zeigt_stoerung(tmp_path, inhalt):
    """Der Container schreibt die Zustandsdatei; der LED-Dienst darf an einer tiefen Schachtelung nicht abbrechen."""
    path = tmp_path / "agent_state.json"
    path.write_text(inhalt)
    assert led.state_from_file(path) == "stoerung"


def test_patterns_cover_exactly_the_device_states():
    from smartheat_device import wire

    assert set(led.PATTERNS) == set(wire.ZUSTAENDE)


def test_blocked_and_update_needed_are_distinct_from_each_other_and_from_stoerung():
    assert len({led.PATTERNS[z] for z in ("gesperrt", "update_noetig", "stoerung")}) == 3


def test_all_patterns_are_pairwise_distinct():
    """Der Kunde unterscheidet die Muster mit dem Auge. Jeder Zustand und `hotspot_offen` haben ihr eigenes Muster."""
    gleiche: dict[tuple, set[str]] = {}
    for name, muster in led.MUSTER.items():
        gleiche.setdefault(muster, set()).add(name)
    doppelt = [namen for namen in gleiche.values() if len(namen) > 1]
    assert doppelt == []
    # hotspot_offen ist das einzige Muster neben den Zustaenden und ueberschreibt keinen davon
    assert set(led.MUSTER) == set(led.PATTERNS) | {"hotspot_offen", "laufzeit_fehlt"}


def _signatur(muster):
    """Folge der Pulsklassen der An-Phasen: k (kurz, hoechstens 0,2 s), m (mittel), l (lang, mindestens 0,6 s)."""
    return "".join("k" if dauer <= 0.2 else "l" if dauer >= 0.6 else "m" for an, dauer in muster if an)


def test_das_muster_des_hotspots_hat_eine_eigene_signatur():
    """Der Kunde sieht Pulsklassen und Zahl der Pulse, nicht Zehntelsekunden: hotspot_offen (kurz, lang) kommt in
    keinem anderen Muster vor."""
    assert _signatur(led.MUSTER["hotspot_offen"]) == "kl"
    andere = {n for n, m in led.MUSTER.items() if n != "hotspot_offen" and _signatur(m) == "kl"}
    assert andere == set()
    assert round(sum(d for _, d in led.HOTSPOT_OFFEN), 1) == 3.0


def test_stale_unreadable_or_unknown_state_is_stoerung(tmp_path):
    assert led.state_from_file(_state(tmp_path, "regelt", age=301)) == "stoerung"
    assert led.state_from_file(tmp_path / "fehlt.json") == "stoerung"
    assert led.state_from_file(_state(tmp_path, "unbekannt")) == "stoerung"


def test_malformed_state_files_are_stoerung(tmp_path):
    path = tmp_path / "agent_state.json"
    for content in ("kaputt{", "[]", '{"zustand": ["regelt"]}', "{}"):
        path.write_text(content)
        assert led.state_from_file(path) == "stoerung", content


def test_regelt_is_steady_on_and_stoerung_has_three_pulses():
    assert all(on for on, _ in led.PATTERNS["regelt"])
    assert [on for on, _ in led.PATTERNS["stoerung"]].count(True) == 3
    assert [on for on, _ in led.PATTERNS["nicht_uebernommen"]].count(True) == 2


def test_led_takes_over_and_restores_the_trigger(tmp_path):
    base = tmp_path / "ACT"
    base.mkdir()
    (base / "trigger").write_text("none [mmc0] timer heartbeat\n")
    (base / "brightness").write_text("0\n")
    device = led.Led(base)
    device.take()
    assert (base / "trigger").read_text().strip() == "none"
    device.set(True)
    assert (base / "brightness").read_text().strip() == "1"
    device.restore()
    assert (base / "trigger").read_text().strip() == "mmc0"


def test_find_led_prefers_act(tmp_path):
    (tmp_path / "led0").mkdir()
    assert led.find_led(tmp_path) == tmp_path / "led0"
    (tmp_path / "ACT").mkdir()
    assert led.find_led(tmp_path) == tmp_path / "ACT"
    assert led.find_led(tmp_path / "nichts") is None


def test_play_follows_the_pattern(tmp_path):
    base = tmp_path / "ACT"
    base.mkdir()
    (base / "trigger").write_text("[none]\n")
    (base / "brightness").write_text("0\n")
    writes = []
    device = led.Led(base)
    device.set = lambda on: writes.append(on)  # type: ignore[method-assign]
    clock = [0.0]
    led.play(device, lambda: "stoerung", lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s),
             steps=len(led.PATTERNS["stoerung"]))
    assert writes == [on for on, _ in led.PATTERNS["stoerung"]]


def test_play_switches_pattern_when_the_state_changes(tmp_path):
    base = tmp_path / "ACT"
    base.mkdir()
    writes = []
    device = led.Led(base)
    device.set = lambda on: writes.append(on)  # type: ignore[method-assign]
    clock = [0.0]
    states = iter(["keine_verbindung", "regelt", "regelt", "regelt"])
    current = ["keine_verbindung"]

    def read_state():
        current[0] = next(states, current[0])
        return current[0]

    led.play(device, read_state, lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s), steps=4)
    assert writes == [True, True, True, True]  # keine_verbindung waere nach 0,5 s aus; nach dem Wechsel dauerhaft an


def _plant_fifo(path):
    os.mkfifo(path)


def _plant_symlink(path):
    target = path.with_name("ziel.json")
    target.write_text(json.dumps({"zustand": "regelt"}))
    path.symlink_to(target)


def _plant_huge(path):
    path.write_text(json.dumps({"zustand": "regelt", "fuell": "x" * 200_000}))


@pytest.mark.parametrize("plant", [_plant_fifo, _plant_symlink, _plant_huge])
def test_unsafe_state_files_are_stoerung_and_never_block(tmp_path, plant):
    """data/ ist fuer Container schreibbar, der Host-Dienst laeuft als root: kein Folgen von Symlinks, kein Blockieren
    an einer FIFO, kein unbegrenztes Lesen."""
    path = tmp_path / "agent_state.json"
    plant(path)
    assert led.state_from_file(path) == "stoerung"


def test_main_takes_the_led_from_find_led_and_not_from_the_environment(tmp_path, monkeypatch):
    """`SHG_LED` aus der Umgebung gilt nicht mehr; ohne LED nach `find_led` endet der Dienst mit der Meldung, ohne
    den Trigger der genannten Datei anzufassen."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0] heartbeat\n")
    monkeypatch.setenv("SHG_LED", str(led_dir))
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    monkeypatch.setattr(led, "find_led", lambda: None)
    monkeypatch.setattr(led, "play", lambda *args: pytest.fail("main hat die LED aus der Umgebung genommen"))
    with pytest.raises(SystemExit) as ende:
        led.main()
    assert "Keine LED gefunden" in str(ende.value.code)
    assert (led_dir / "trigger").read_text() == "none [mmc0] heartbeat\n"


def test_sigterm_ends_the_service_and_gives_the_trigger_back(tmp_path, monkeypatch):
    """`main` wie von systemd gestartet: die LED laeuft mit Trigger `none`; SIGTERM beendet mit Code 0, der vorherige
    Trigger (`mmc0`) steht wieder in der Datei. Das Signal geht an den eigenen Prozess; der Test setzt vorher einen
    Handler, der bei einem fehlenden Handler von `main` laut fehlschlaegt statt den Prozess zu beenden."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0] heartbeat\n")
    (led_dir / "brightness").write_text("0")
    (tmp_path / "data").mkdir()
    _state(tmp_path / "data", "startet")
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    gesehen: list[str] = []

    def sende_sigterm_sobald_die_led_laeuft() -> None:
        frist = time.monotonic() + 10
        while (led_dir / "trigger").read_text() != "none" and time.monotonic() < frist:
            time.sleep(0.01)
        gesehen.append((led_dir / "trigger").read_text())
        os.kill(os.getpid(), signal.SIGTERM)

    def ohne_handler_von_main(signum, frame):
        raise RuntimeError("main hat keinen eigenen SIGTERM-Handler gesetzt")

    alt = signal.signal(signal.SIGTERM, ohne_handler_von_main)
    sender = threading.Thread(target=sende_sigterm_sobald_die_led_laeuft)
    try:
        sender.start()
        with pytest.raises(SystemExit) as ende:
            led.main()
    finally:
        sender.join(timeout=15)
        signal.signal(signal.SIGTERM, alt)
    assert ende.value.code == 0
    assert gesehen == ["none"]  # Gegenprobe: waehrend des Betriebs war der Trigger uebernommen
    assert (led_dir / "trigger").read_text() == "mmc0"


def test_sigterm_right_after_taking_the_trigger_still_gives_it_back(tmp_path, monkeypatch):
    """Das Signal kann schon zwischen `take` und dem Eintritt in die Schleife eintreffen (systemd stoppt kurz nach dem
    Start). Der Test erzwingt das: SIGTERM geht unmittelbar nach dem echten `take` an den eigenen Prozess, ohne
    Schleife, Thread oder Wartezeit. Der Trigger muss trotzdem zurueckgegeben werden."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0] heartbeat\n")
    (led_dir / "brightness").write_text("0")
    (tmp_path / "data").mkdir()
    _state(tmp_path / "data", "startet")
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    echtes_take = led.Led.take
    gesehen: list[str] = []

    def take_dann_sigterm(self) -> None:
        echtes_take(self)
        gesehen.append((led_dir / "trigger").read_text())
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(1)  # das Signal wird hier im Hauptthread zugestellt (SystemExit), nicht erst nach dem Test

    monkeypatch.setattr(led.Led, "take", take_dann_sigterm)
    alt = signal.signal(signal.SIGTERM, lambda signum, frame: pytest.fail("main hat keinen SIGTERM-Handler gesetzt"))
    try:
        with pytest.raises(SystemExit) as ende:
            led.main()
    finally:
        signal.signal(signal.SIGTERM, alt)
    assert ende.value.code == 0
    assert gesehen == ["none"]  # Gegenprobe: der Trigger war uebernommen, als das Signal kam
    assert (led_dir / "trigger").read_text() == "mmc0"


# --- Vorrang: nur Hotspot und Zustand --------------------------------------------------------------------------------

def _state_mit_feldern(tmp_path, zustand, **felder):
    path = tmp_path / "agent_state.json"
    path.write_text(json.dumps({"zustand": zustand, "seit": "x", "ts": "x", **felder}))
    return path


def test_die_laufzeit_schreibt_genau_die_felder_die_die_led_liest(tmp_path):
    """Die LED liest `zustand` und die Zeit der Datei; Felder der frueheren Code-Anzeige aendern nichts."""
    from smartheat_device import wire

    for name in ("code_sichtbar", "uebernahme_bereit", "uebernahme_fehler"):
        assert name not in wire.ZUSTAENDE and name not in led.MUSTER
    alt = dict(code_fenster=True, code_bereit=True, code_fehler=True)
    for zustand in ("nicht_uebernommen", "regelt", "keine_verbindung"):
        assert led.state_from_file(_state_mit_feldern(tmp_path, zustand, **alt)) == zustand
    assert led.state_from_file(_state(tmp_path, "keine_verbindung")) == "keine_verbindung"


def test_ein_stempel_in_der_zukunft_ist_nicht_frisch(tmp_path):
    # Wanduhr nach einem Stromabbruch hinter st_mtime (fake-hwclock): negatives Alter zaehlt nicht als frisch
    assert led.state_from_file(_state(tmp_path, "regelt", age=-100)) == "stoerung"
    wlan = tmp_path / "led_wlan.json"
    wlan.write_text(json.dumps({"hotspot_offen": True}))
    zukunft = time.time() + 100
    os.utime(wlan, (zukunft, zukunft))
    assert led.hotspot_offen(wlan) is False


def test_ein_veralteter_oder_unbekannter_zustand_bleibt_stoerung_auch_mit_alten_feldern(tmp_path):
    veraltet = _state_mit_feldern(tmp_path, "regelt", code_fenster=True)
    alt = time.time() - 301
    os.utime(veraltet, (alt, alt))
    assert led.state_from_file(veraltet) == "stoerung"
    assert led.state_from_file(_state_mit_feldern(tmp_path, "unbekannt", code_fenster=True)) == "stoerung"


def test_soll_liest_den_zustand_unter_dem_wurzelordner_wie_die_led(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "agent_state.json").write_text(json.dumps({"zustand": "regelt"}))
    assert led.soll(tmp_path, wlan_datei=tmp_path / "led_wlan.json") == "regelt"


def test_soll_gibt_dem_hotspot_vorrang_und_nimmt_die_startphasen_des_boots(tmp_path):
    wlan = tmp_path / "led_wlan.json"
    wlan.write_text(json.dumps({"hotspot_offen": True}))
    assert led.soll(tmp_path, wlan_datei=wlan) == "hotspot_offen"
    (tmp_path / "host").mkdir()
    (tmp_path / "host" / "startphasen").write_text("boot b1\ngestartet\n")
    # ohne frischen Stand und mit beendetem Start dieses Boots bleibt es stoerung
    assert led.soll(tmp_path, wlan_datei=tmp_path / "fehlt.json", boot_id=lambda: "b1") == "stoerung"
    assert led.soll(tmp_path, wlan_datei=tmp_path / "fehlt.json", boot_id=lambda: "b2", monoton=lambda: 5.0) == "startet"


def test_play_spielt_das_muster_hotspot_offen(tmp_path):
    base = tmp_path / "ACT"
    base.mkdir()
    writes = []
    device = led.Led(base)
    device.set = lambda on: writes.append(on)  # type: ignore[method-assign]
    clock = [0.0]
    pattern = led.MUSTER["hotspot_offen"]
    led.play(device, lambda: "hotspot_offen", lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s),
             steps=len(pattern))
    assert writes == [on for on, _ in pattern]


def test_main_liest_den_zustand_aus_agent_state(tmp_path, monkeypatch):
    """`main` wertet agent_state.json aus."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0]\n")
    (tmp_path / "data").mkdir()
    _state(tmp_path / "data", "regelt")
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    gesehen = []

    def spielen(device, read_state, clock, sleep, steps=None):
        gesehen.append(read_state())

    monkeypatch.setattr(led, "play", spielen)
    led.main()
    assert gesehen == ["regelt"]


def test_wartet_auf_einrichtung_blinkt_anders_als_nicht_uebernommen():
    """Wer das Gateway uebernommen hat, soll an der LED sehen, dass es nicht mehr auf einen Code wartet."""
    assert led.PATTERNS["wartet_auf_einrichtung"] != led.PATTERNS["nicht_uebernommen"]
    assert led.MUSTER["wartet_auf_einrichtung"] not in [m for n, m in led.MUSTER.items() if n != "wartet_auf_einrichtung"]


def _wlan(tmp_path, offen, age=0, inhalt=None):
    path = tmp_path / "led_wlan.json"
    path.write_text(json.dumps({"hotspot_offen": offen} if inhalt is None else inhalt))
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_hotspot_offen_hat_ein_eigenes_muster():
    assert led.MUSTER["hotspot_offen"] == ((True, 0.2), (False, 0.4), (True, 1.2), (False, 1.2))
    assert "hotspot_offen" not in led.PATTERNS


@pytest.mark.parametrize("zustand", ["regelt", "stoerung", "update_noetig"])
def test_offener_hotspot_hat_vorrang_vor_dem_zustand(tmp_path, zustand):
    wlan = _wlan(tmp_path, True)
    assert led.state_from_file(_state(tmp_path, zustand), wlan_datei=wlan) == "hotspot_offen"


def test_offener_hotspot_zeigt_sich_auch_bei_veraltetem_oder_fehlendem_zustand(tmp_path):
    wlan = _wlan(tmp_path, True)
    assert led.state_from_file(_state(tmp_path, "regelt", age=10_000), wlan_datei=wlan) == "hotspot_offen"
    assert led.state_from_file(tmp_path / "fehlt.json", wlan_datei=wlan) == "hotspot_offen"


def test_geschlossener_hotspot_aendert_nichts(tmp_path):
    wlan = _wlan(tmp_path, False)
    assert led.state_from_file(_state(tmp_path, "regelt"), wlan_datei=wlan) == "regelt"


def test_eine_alte_wlan_datei_gilt_nicht(tmp_path):
    state = _state(tmp_path, "regelt")
    assert led.state_from_file(state, wlan_datei=_wlan(tmp_path, True, age=55)) == "hotspot_offen"
    assert led.state_from_file(state, wlan_datei=_wlan(tmp_path, True, age=65)) == "regelt"


@pytest.mark.parametrize("inhalt", [{"hotspot_offen": "ja"}, {"hotspot_offen": 1}, {}, [True], "x"])
def test_nur_ein_echtes_true_in_der_wlan_datei_zaehlt(tmp_path, inhalt):
    assert led.state_from_file(_state(tmp_path, "regelt"),
                               wlan_datei=_wlan(tmp_path, True, inhalt=inhalt)) == "regelt"


def test_eine_fehlende_oder_kaputte_wlan_datei_aendert_nichts(tmp_path):
    state = _state(tmp_path, "regelt")
    assert led.state_from_file(state, wlan_datei=tmp_path / "fehlt.json") == "regelt"
    kaputt = tmp_path / "kaputt.json"
    kaputt.write_text("{")
    assert led.state_from_file(state, wlan_datei=kaputt) == "regelt"


@pytest.mark.parametrize("name", ["code_fenster", "code_bereit", "code_fehler"])
def test_ein_feld_der_frueheren_code_anzeige_aendert_das_muster_nicht(tmp_path, name):
    assert led.state_from_file(_state_mit_feldern(tmp_path, "nicht_uebernommen", **{name: True})) == "nicht_uebernommen"


def test_vorrang_hotspot_vor_zustand(tmp_path):
    state = _state(tmp_path, "nicht_uebernommen")
    assert led.state_from_file(state, wlan_datei=_wlan(tmp_path, True)) == "hotspot_offen"
    assert led.state_from_file(state, wlan_datei=_wlan(tmp_path, False)) == "nicht_uebernommen"


def test_main_liest_die_wlan_datei_unter_run_smartheat(tmp_path, monkeypatch):
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0]\n")
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    gesehen = []

    startphasen = []

    def zustand(pfad, now=time.time, wlan_datei=None, startphasen=None, **_):
        gesehen.append(wlan_datei)
        startphasen_gesehen.append(startphasen)
        return "regelt"

    startphasen_gesehen = startphasen
    monkeypatch.setattr(led, "state_from_file", zustand)
    monkeypatch.setattr(led, "play", lambda device, read_state, *args, **kwargs: read_state())
    led.main()
    assert gesehen == [led.Path("/run/smartheat/led_wlan.json")]
    assert startphasen_gesehen == [tmp_path / "host" / "startphasen"]  # die LED liest die Phasen des Starts


# --- Sichtbar ohne Container: startet / laufzeit_fehlt ---------------------------------------------------------------

def _startphasen(tmp_path, boot="boot-1", *phasen):
    pfad = tmp_path / "startphasen"
    pfad.write_text("\n".join([f"boot {boot}", *(f"{name} {sek}" for name, sek in phasen)]) + "\n")
    return pfad


def _ohne_laufzeit(tmp_path, monoton, phasen=None, datei=None, boot="boot-1"):
    return led.state_from_file(datei if datei is not None else tmp_path / "fehlt.json", startphasen=phasen,
                               boot_id=lambda: boot, monoton=lambda: monoton)


def test_laufzeit_fehlt_hat_eine_eigene_signatur():
    """Lang, kurz, kurz: kein anderes Muster hat diese Folge der Pulsklassen."""
    assert _signatur(led.MUSTER["laufzeit_fehlt"]) == "lkk"
    andere = {n for n, m in led.MUSTER.items() if n != "laufzeit_fehlt" and _signatur(m) == "lkk"}
    assert andere == set()


def test_ohne_frischen_stand_zeigt_die_led_startet_solange_der_start_laedt_bis_15_min(tmp_path):
    phasen = _startphasen(tmp_path, "boot-1", ("docker", 20.0))  # firstboot laedt: "gestartet" fehlt
    assert _ohne_laufzeit(tmp_path, 5.0, phasen) == "startet"
    assert _ohne_laufzeit(tmp_path, 899.0, phasen) == "startet"
    assert _ohne_laufzeit(tmp_path, 900.0, phasen) == "laufzeit_fehlt"
    assert _ohne_laufzeit(tmp_path, 4000.0, phasen) == "laufzeit_fehlt"


def test_ohne_startphasen_und_ohne_docker_gilt_dasselbe(tmp_path):
    """Fall c: docker.service startet nicht, firstboot laeuft nie, es gibt keine Startphasen dieses Boots."""
    assert _ohne_laufzeit(tmp_path, 60.0, tmp_path / "startphasen") == "startet"
    assert _ohne_laufzeit(tmp_path, 901.0, tmp_path / "startphasen") == "laufzeit_fehlt"
    alt = _startphasen(tmp_path, "boot-0", ("docker", 20.0), ("gestartet", 90.0))  # Stand eines frueheren Boots
    assert _ohne_laufzeit(tmp_path, 60.0, alt) == "startet"
    assert _ohne_laufzeit(tmp_path, 901.0, alt) == "laufzeit_fehlt"


def test_ein_alter_stand_zaehlt_wie_ein_fehlender(tmp_path):
    phasen = _startphasen(tmp_path, "boot-1", ("docker", 20.0))
    alt = _state(tmp_path, "regelt", age=301)
    assert _ohne_laufzeit(tmp_path, 100.0, phasen, alt) == "startet"
    assert _ohne_laufzeit(tmp_path, 1000.0, phasen, alt) == "laufzeit_fehlt"


def test_ein_frischer_stand_zeigt_seine_normalen_muster_auch_waehrend_des_ladens(tmp_path):
    phasen = _startphasen(tmp_path, "boot-1", ("docker", 20.0))
    for zustand in ("regelt", "nicht_uebernommen", "stoerung"):
        assert _ohne_laufzeit(tmp_path, 100.0, phasen, _state(tmp_path, zustand)) == zustand
        assert _ohne_laufzeit(tmp_path, 5000.0, phasen, _state(tmp_path, zustand)) == zustand


def test_nach_dem_start_dieses_boots_ohne_frischen_stand_bleibt_es_stoerung(tmp_path):
    """Der Start ist durch (`gestartet`), die Laufzeit schreibt trotzdem nichts: wie bisher stoerung, kein startet."""
    fertig = _startphasen(tmp_path, "boot-1", ("docker", 20.0), ("geladen", 80.0), ("gestartet", 90.0))
    assert _ohne_laufzeit(tmp_path, 100.0, fertig) == "stoerung"
    assert _ohne_laufzeit(tmp_path, 5000.0, fertig) == "stoerung"


def test_ein_kaputter_frischer_stand_bleibt_stoerung_auch_waehrend_des_ladens(tmp_path):
    phasen = _startphasen(tmp_path, "boot-1", ("docker", 20.0))
    kaputt = tmp_path / "agent_state.json"
    kaputt.write_text("kaputt{")
    assert _ohne_laufzeit(tmp_path, 100.0, phasen, kaputt) == "stoerung"


def test_der_hotspot_hat_vorrang_vor_startet_und_laufzeit_fehlt(tmp_path):
    wlan = tmp_path / "led_wlan.json"
    wlan.write_text('{"hotspot_offen": true}')
    phasen = _startphasen(tmp_path, "boot-1", ("docker", 20.0))
    for monoton in (100.0, 2000.0):
        assert led.state_from_file(tmp_path / "fehlt.json", wlan_datei=wlan, startphasen=phasen, boot_id=lambda: "boot-1",
                                   monoton=lambda m=monoton: m) == "hotspot_offen"


def test_ohne_angabe_der_startphasen_bleibt_ein_fehlender_stand_stoerung(tmp_path):
    assert led.state_from_file(tmp_path / "fehlt.json") == "stoerung"
