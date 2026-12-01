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
    """Der Kunde unterscheidet die Muster mit dem Auge. Jeder Zustand und `code_sichtbar` haben ihr eigenes Muster."""
    gleiche: dict[tuple, set[str]] = {}
    for name, muster in led.MUSTER.items():
        gleiche.setdefault(muster, set()).add(name)
    doppelt = [namen for namen in gleiche.values() if len(namen) > 1]
    assert doppelt == []
    # code_sichtbar, hotspot_offen, uebernahme_bereit und uebernahme_fehler ueberschreiben keinen Zustand
    assert len(led.MUSTER) == len(led.PATTERNS) + 4


def _signatur(muster):
    """Folge der Pulsklassen der An-Phasen: k (kurz, hoechstens 0,2 s), m (mittel), l (lang, mindestens 0,6 s)."""
    return "".join("k" if dauer <= 0.2 else "l" if dauer >= 0.6 else "m" for an, dauer in muster if an)


def test_die_muster_der_uebernahme_und_des_hotspots_haben_eine_eigene_signatur():
    """Der Kunde sieht Pulsklassen und Zahl der Pulse, nicht Zehntelsekunden: hotspot_offen (kurz, lang),
    uebernahme_bereit (dreimal lang) und uebernahme_fehler (fuenfmal kurz) kommen in keinem anderen Muster vor."""
    eigene = {"hotspot_offen": "kl", "uebernahme_bereit": "lll", "uebernahme_fehler": "kkkkk"}
    for name, signatur in eigene.items():
        assert _signatur(led.MUSTER[name]) == signatur, name
        andere = {n for n, m in led.MUSTER.items() if n != name and _signatur(m) == signatur}
        assert andere == set(), (name, andere)


def test_uebernahme_bereit_hat_nach_dem_dritten_puls_eine_lange_pause():
    muster = led.UEBERNAHME_BEREIT
    assert muster[-1] == (False, 1.6) and [on for on, _ in muster].count(True) == 3
    assert round(sum(d for _, d in muster), 1) == 4.8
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


# --- Code-Fenster: Muster und Vorrang --------------------------------------------------------------------------------

def _state_mit_fenster(tmp_path, zustand, fenster):
    path = tmp_path / "agent_state.json"
    path.write_text(json.dumps({"zustand": zustand, "seit": "x", "ts": "x", "code_fenster": fenster}))
    return path


def test_code_sichtbar_ist_nur_fuer_den_host_und_nicht_im_geraetekern():
    from smartheat_device import wire

    assert "code_sichtbar" not in wire.ZUSTAENDE
    assert led.MUSTER["code_sichtbar"] == ((True, 0.2), (False, 0.8))


def test_led_vorrang(tmp_path):
    """code_fenster in agent_state.json > Zustand."""
    assert led.state_from_file(_state_mit_fenster(tmp_path, "regelt", True)) == "code_sichtbar"
    assert led.state_from_file(_state_mit_fenster(tmp_path, "regelt", False)) == "regelt"
    assert led.state_from_file(_state(tmp_path, "keine_verbindung")) == "keine_verbindung"


def test_nur_ein_echtes_true_oeffnet_das_code_fenster(tmp_path):
    for wert in ("true", 1, "ja", None, [True]):
        assert led.state_from_file(_state_mit_fenster(tmp_path, "regelt", wert)) == "regelt", wert
    assert led.state_from_file(_state_mit_fenster(tmp_path, "regelt", True)) == "code_sichtbar"


def test_ein_veralteter_oder_unbekannter_zustand_bleibt_stoerung_auch_mit_fenster(tmp_path):
    veraltet = _state_mit_fenster(tmp_path, "regelt", True)
    alt = time.time() - 301
    os.utime(veraltet, (alt, alt))
    assert led.state_from_file(veraltet) == "stoerung"
    assert led.state_from_file(_state_mit_fenster(tmp_path, "unbekannt", True)) == "stoerung"


def test_play_spielt_das_muster_code_sichtbar(tmp_path):
    base = tmp_path / "ACT"
    base.mkdir()
    writes = []
    device = led.Led(base)
    device.set = lambda on: writes.append(on)  # type: ignore[method-assign]
    clock = [0.0]
    pattern = led.MUSTER["code_sichtbar"]
    led.play(device, lambda: "code_sichtbar", lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s),
             steps=len(pattern))
    assert writes == [on for on, _ in pattern]


def test_main_liest_den_zustand_aus_agent_state(tmp_path, monkeypatch):
    """`main` wertet agent_state.json einschliesslich code_fenster aus."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0]\n")
    (tmp_path / "data").mkdir()
    _state_mit_fenster(tmp_path / "data", "regelt", True)
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    gesehen = []

    def spielen(device, read_state, clock, sleep, steps=None):
        gesehen.append(read_state())

    monkeypatch.setattr(led, "play", spielen)
    led.main()
    assert gesehen == ["code_sichtbar"]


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
def test_offener_hotspot_hat_vorrang_vor_dem_zustand_und_dem_code_fenster(tmp_path, zustand):
    wlan = _wlan(tmp_path, True)
    assert led.state_from_file(_state_mit_fenster(tmp_path, zustand, True), wlan_datei=wlan) == "hotspot_offen"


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


def _state_uebernahme(tmp_path, zustand="nicht_uebernommen", age=0, **felder):
    path = tmp_path / "agent_state.json"
    path.write_text(json.dumps({"zustand": zustand, "seit": "x", "ts": "x", **felder}))
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_die_uebernahme_muster_sind_nur_am_host_und_liegen_in_den_vorgegebenen_zeiten():
    from smartheat_device import wire

    assert "uebernahme_bereit" not in wire.ZUSTAENDE and "uebernahme_fehler" not in wire.ZUSTAENDE
    # bereit: dreimal lang (0,8 s), dann 1,6 s dunkel; fehler: fuenf schnelle Pulse (0,1 s), dann eine Sekunde dunkel.
    assert led.MUSTER["uebernahme_bereit"] == ((True, 0.8), (False, 0.4)) * 2 + ((True, 0.8), (False, 1.6))
    assert led.MUSTER["uebernahme_fehler"] == ((True, 0.1), (False, 0.1)) * 4 + ((True, 0.1), (False, 1.1))
    for name in ("uebernahme_bereit", "uebernahme_fehler"):
        assert sum(sekunden for _, sekunden in led.MUSTER[name]) == pytest.approx(
            4.8 if name == "uebernahme_bereit" else 2.0)


def test_bereit_zur_uebernahme_zeigt_sich_nur_im_zustand_nicht_uebernommen(tmp_path):
    assert led.state_from_file(_state_uebernahme(tmp_path, code_bereit=True)) == "uebernahme_bereit"
    for zustand in ("regelt", "startet", "wartet_auf_einrichtung", "keine_verbindung", "gesperrt", "stoerung"):
        assert led.state_from_file(_state_uebernahme(tmp_path, zustand, code_bereit=True)) == zustand


def test_uebernahme_fehler_zeigt_sich_nur_im_zustand_nicht_uebernommen(tmp_path):
    assert led.state_from_file(_state_uebernahme(tmp_path, code_fehler=True)) == "uebernahme_fehler"
    for zustand in ("regelt", "startet", "wartet_auf_einrichtung", "keine_verbindung", "gesperrt", "stoerung"):
        assert led.state_from_file(_state_uebernahme(tmp_path, zustand, code_fehler=True)) == zustand


def test_vorrang_hotspot_vor_fehler_vor_bereit_vor_code_sichtbar_vor_zustand(tmp_path):
    felder = dict(code_fehler=True, code_bereit=True, code_fenster=True)
    assert led.state_from_file(_state_uebernahme(tmp_path, **felder), wlan_datei=_wlan(tmp_path, True)) == "hotspot_offen"
    assert led.state_from_file(_state_uebernahme(tmp_path, **felder), wlan_datei=_wlan(tmp_path, False)) \
        == "uebernahme_fehler"
    assert led.state_from_file(_state_uebernahme(tmp_path, code_bereit=True, code_fenster=True)) == "uebernahme_bereit"
    assert led.state_from_file(_state_uebernahme(tmp_path, code_fenster=True)) == "code_sichtbar"
    assert led.state_from_file(_state_uebernahme(tmp_path, code_bereit=False, code_fehler=False)) == "nicht_uebernommen"


@pytest.mark.parametrize("name", ["code_bereit", "code_fehler"])
@pytest.mark.parametrize("wert", ["ja", 1, None, [True], "true"])
def test_nur_ein_echtes_true_zeigt_ein_uebernahme_muster(tmp_path, name, wert):
    assert led.state_from_file(_state_uebernahme(tmp_path, **{name: wert})) == "nicht_uebernommen"


def test_ohne_die_felder_zeigt_nicht_uebernommen_wie_bisher(tmp_path):
    assert led.state_from_file(_state_uebernahme(tmp_path)) == "nicht_uebernommen"


@pytest.mark.parametrize("name", ["code_bereit", "code_fehler"])
def test_eine_veraltete_datei_bleibt_stoerung_auch_mit_uebernahme_feld(tmp_path, name):
    assert led.state_from_file(_state_uebernahme(tmp_path, age=301, **{name: True})) == "stoerung"
    assert led.state_from_file(_state_uebernahme(tmp_path, "unbekannt", **{name: True})) == "stoerung"


def test_main_liest_die_wlan_datei_unter_run_smartheat(tmp_path, monkeypatch):
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none [mmc0]\n")
    monkeypatch.setattr(led, "find_led", lambda: led_dir)
    monkeypatch.setenv("SHG_ROOT", str(tmp_path))
    gesehen = []

    def zustand(pfad, now=time.time, wlan_datei=None):
        gesehen.append(wlan_datei)
        return "regelt"

    monkeypatch.setattr(led, "state_from_file", zustand)
    monkeypatch.setattr(led, "play", lambda device, read_state, *args, **kwargs: read_state())
    led.main()
    assert gesehen == [led.Path("/run/smartheat/led_wlan.json")]
