from datetime import UTC, datetime

import pytest
from fake_z2m import FakeZigbee2Mqtt
from fakes import FakeBus

from smartheat_gateway.zigbee import (
    CAP_BATTERY,
    CAP_BATTERY_LOW,
    CAP_SETPOINT_WRITABLE,
    CAP_TEMPERATURE,
    ZigbeeMirror,
    capabilities,
)

SENSOR, THERMOSTAT = "0x00124b0000000001", "0x00124b0000000002"


@pytest.fixture
def world(clock):
    bus = FakeBus()
    z2m = FakeZigbee2Mqtt(bus)
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    z2m.bridge(online=True)
    z2m.add_sensor(SENSOR, battery="prozent")
    z2m.add_thermostat(THERMOSTAT)
    return bus, z2m, mirror


def test_capabilities_from_exposes(world):
    _, _, mirror = world
    sensor, thermostat = mirror.device(SENSOR), mirror.device(THERMOSTAT)
    assert {CAP_TEMPERATURE, CAP_BATTERY} <= sensor.faehigkeiten and sensor.art == "fuehler"
    assert CAP_SETPOINT_WRITABLE in thermostat.faehigkeiten and thermostat.art == "thermostat"
    assert CAP_BATTERY_LOW in thermostat.faehigkeiten


def test_nested_climate_features_and_read_only_setpoint():
    exposes = [{"type": "climate", "features": [
        {"name": "occupied_heating_setpoint", "property": "occupied_heating_setpoint", "access": 1},
        {"name": "local_temperature", "property": "local_temperature", "access": 1},
    ]}]
    caps = capabilities(exposes)
    assert CAP_SETPOINT_WRITABLE not in caps and "local_temperature" in caps


def test_values_age_with_the_monotonic_clock(world, clock):
    _, z2m, mirror = world
    z2m.report(SENSOR, temperature=20.5, battery=80)
    assert mirror.value(SENSOR, "temperature") == 20.5
    clock.advance(7199)
    assert mirror.value(SENSOR, "temperature") == 20.5
    clock.advance(2)
    with pytest.raises(ValueError, match="veraltet"):
        mirror.value(SENSOR, "temperature")


def test_bridge_offline_invalidates_all_values(world):
    _, z2m, mirror = world
    z2m.report(SENSOR, temperature=20.5)
    z2m.bridge(online=False)
    with pytest.raises(ValueError, match="offline"):
        mirror.value(SENSOR, "temperature")


def test_unknown_device_or_field(world):
    _, z2m, mirror = world
    with pytest.raises(ValueError):
        mirror.value("0x00124b00000000ff", "temperature")
    z2m.report(SENSOR, temperature=20.5)
    with pytest.raises(ValueError):
        mirror.value(SENSOR, "humidity")


def test_write_setpoint_and_permit_join(world):
    bus, z2m, mirror = world
    mirror.write_setpoint(THERMOSTAT, 21.5)
    assert ("zigbee2mqtt/0x00124b0000000002/set", {"occupied_heating_setpoint": 21.5}) in bus.decoded()
    mirror.permit_join(120)
    assert z2m.permit_join_requests == [120]


def test_device_message_hook_ignores_bridge_and_subtopics(world):
    bus, z2m, mirror = world
    seen = []
    mirror.on_device_message(lambda ieee, payload: seen.append((ieee, payload)))
    z2m.report(SENSOR, temperature=21.0)
    bus.publish(f"zigbee2mqtt/{SENSOR}/availability", {"state": "online"})
    assert seen == [(SENSOR, {"temperature": 21.0})]


def test_retained_device_payload_is_kept_but_not_fresh(clock):
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    seen = []
    mirror.on_device_message(lambda ieee, payload: seen.append(ieee))
    bus.deliver("zigbee2mqtt/0xabc", {"temperature": 21.5}, retain=True)
    assert mirror.payload("0xabc") == {"temperature": 21.5}
    assert mirror.last_seen("0xabc") is None
    with pytest.raises(ValueError, match="noch nicht live"):
        mirror.value("0xabc", "temperature")
    assert seen == []  # ein replaytes Thermostat-Soll ist keine Eingabe


def test_live_message_after_retained_counts(clock):
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    bus.deliver("zigbee2mqtt/0xabc", {"temperature": 21.5}, retain=True)
    bus.deliver("zigbee2mqtt/0xabc", {"temperature": 21.7})
    assert mirror.value("0xabc", "temperature") == 21.7
    assert mirror.last_seen("0xabc") == clock()


WALL0 = 1_800_000_000.0  # Wanduhr der Testwelt bei clock() == 1000 (die Test-Uhr startet dort)


def _replayed(clock, *, alter=None, last_seen=None):
    """Neustart der Laufzeit: Zigbee2MQTT hat retained gemeldet (mit last_seen = alter Sekunden vor der Wanduhr, oder
    dem rohen Wert `last_seen`), der Broker spielt beim Abonnieren des neuen Spiegels wieder."""
    bus = FakeBus()
    z2m = FakeZigbee2Mqtt(bus)
    wall = WALL0
    if alter is not None:
        z2m.report(SENSOR, wall=wall - alter, temperature=21.5)
    elif last_seen is not None:
        z2m.report(SENSOR, last_seen=last_seen, temperature=21.5)
    else:
        z2m.report(SENSOR, temperature=21.5)
    assert bus.retained[f"zigbee2mqtt/{SENSOR}"]  # retained gespeichert: der Spiegel bekommt es als Replay
    mirror = ZigbeeMirror(bus, clock, wall=lambda: WALL0 + (clock() - 1000.0))
    seen = []
    mirror.on_device_message(lambda ieee, payload: seen.append(ieee))
    mirror.start()
    return mirror, seen


def test_a_retained_value_with_a_recent_last_seen_counts_after_a_restart(clock):
    mirror, seen = _replayed(clock, alter=600)
    assert mirror.value(SENSOR, "temperature") == 21.5
    assert mirror.last_seen(SENSOR) == clock() - 600  # Alter der Meldung, nicht der Empfang
    assert seen == []  # keine Eingabe aus der Vergangenheit, kein Geraete-Hook
    clock.advance(110 * 60)  # genau die 2 h Frist
    assert mirror.value(SENSOR, "temperature") == 21.5
    clock.advance(1)
    with pytest.raises(ValueError, match="veraltet"):
        mirror.value(SENSOR, "temperature")


def test_a_retained_value_older_than_the_limit_is_not_fresh(clock):
    mirror, seen = _replayed(clock, alter=3 * 3600)
    assert mirror.payload(SENSOR)["temperature"] == 21.5  # gespeichert, nur nicht frisch
    assert mirror.last_seen(SENSOR) is None
    with pytest.raises(ValueError, match="noch nicht live"):
        mirror.value(SENSOR, "temperature")
    assert seen == []


def test_the_limit_itself_is_fresh_and_one_second_more_is_not(clock):
    assert _replayed(clock, alter=7200)[0].value(SENSOR, "temperature") == 21.5
    with pytest.raises(ValueError, match="noch nicht live"):
        _replayed(clock, alter=7201)[0].value(SENSOR, "temperature")


@pytest.mark.parametrize("zukunft", [1, 3600, 10 * 86400])
def test_a_last_seen_in_the_future_is_not_fresh(clock, zukunft):
    # Uhr nach dem Boot noch nicht gestellt: die Wanduhr liegt hinter dem last_seen, nie ein negatives Alter
    mirror, _ = _replayed(clock, alter=-zukunft)
    assert mirror.last_seen(SENSOR) is None
    with pytest.raises(ValueError, match="noch nicht live"):
        mirror.value(SENSOR, "temperature")


@pytest.mark.parametrize("roh", [
    "kaputt", "", "2026-13-45T99:00:00+00:00", 1_799_999_000, True, ["x"],
    "2027-01-15T08:00:00",  # ohne Zeitzone: nicht zu deuten
])
def test_a_missing_or_broken_last_seen_keeps_the_retained_value_not_fresh(clock, roh):
    mirror, seen = _replayed(clock, last_seen=roh)
    assert mirror.payload(SENSOR)["temperature"] == 21.5
    assert mirror.last_seen(SENSOR) is None
    with pytest.raises(ValueError, match="noch nicht live"):
        mirror.value(SENSOR, "temperature")
    assert seen == []


def test_a_retained_value_without_last_seen_is_not_fresh(clock):
    mirror, _ = _replayed(clock)
    assert mirror.last_seen(SENSOR) is None
    with pytest.raises(ValueError, match="noch nicht live"):
        mirror.value(SENSOR, "temperature")


def test_last_seen_with_another_utc_offset_is_converted(clock):
    bus = FakeBus()
    ts = "2027-01-15T09:50:00+01:00"  # = 08:50 UTC
    bus.publish(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.5, "last_seen": ts}, retain=True)
    wall = datetime.fromisoformat("2027-01-15T09:00:00+00:00").timestamp()  # 10 min nach dem last_seen
    mirror = ZigbeeMirror(bus, clock, wall=lambda: wall)
    mirror.start()
    assert mirror.last_seen(SENSOR) == clock() - 600


def test_a_live_message_after_a_fresh_retained_one_replaces_the_stamp(clock):
    mirror, seen = _replayed(clock, alter=600)
    clock.advance(30)
    mirror._bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 22.0})
    assert mirror.last_seen(SENSOR) == clock() and mirror.value(SENSOR, "temperature") == 22.0
    assert seen == [SENSOR]



def _live_mirror(clock):
    """Laufender Spiegel mit der Wanduhr der Testwelt; Replays kommen wie nach einem MQTT-Reconnect per retain=True."""
    bus = FakeBus()
    mirror = ZigbeeMirror(bus, clock, wall=lambda: WALL0 + (clock() - 1000.0))
    mirror.start()
    return bus, mirror


def _iso(clock, alter):
    """last_seen von Zigbee2MQTT fuer eine Meldung, die `alter` Sekunden vor der Wanduhr der Testwelt entstand."""
    return datetime.fromtimestamp(WALL0 + (clock() - 1000.0) - alter, UTC).isoformat()


def test_a_reconnect_replay_older_than_the_live_value_does_not_replace_it(clock):
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.0, "last_seen": _iso(clock, 0)})
    clock.advance(300)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 22.5, "last_seen": _iso(clock, 0)})
    live = clock()
    clock.advance(60)
    # Reconnect: der Broker spielt eine aeltere retained Meldung (vor der letzten Live-Meldung entstanden) neu ein
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.0, "last_seen": _iso(clock, 360)}, retain=True)
    assert mirror.value(SENSOR, "temperature") == 22.5
    assert mirror.last_seen(SENSOR) == live


def test_a_replay_older_than_an_entry_exactly_at_the_wall_clock_is_dropped(clock):
    """Rand: der Eintrag liegt genau auf der Wanduhr, also nicht in der Zukunft; das aeltere Replay wird verworfen."""
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "heat", "last_seen": _iso(clock, 0)})
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "off", "last_seen": _iso(clock, 360)}, retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "heat"


def test_a_replay_older_than_an_entry_one_second_ahead_of_the_wall_clock_is_taken(clock):
    """Gegenseite des Rands: liegt der Eintrag auch nur eine Sekunde in der Zukunft, gilt die Uhr als zurueckgesprungen."""
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "heat", "last_seen": _iso(clock, -1)})
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "off", "last_seen": _iso(clock, 360)}, retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off"


def test_a_reconnect_replay_with_the_same_last_seen_is_taken(clock):
    """Gleiches last_seen ist nicht aelter: der Broker haelt die letzte Meldung, ihr Zustand gilt, ihr Alter zaehlt."""
    bus, mirror = _live_mirror(clock)
    gesehen = _iso(clock, 0)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "heat", "temperature": 22.5, "last_seen": gesehen})
    clock.advance(60)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "off", "temperature": 22.5, "last_seen": gesehen}, retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off" and mirror.last_seen(SENSOR) == clock() - 60


@pytest.mark.parametrize("alter", [3 * 3600, -600], ids=["aelter-als-die-frist", "in-der-zukunft"])
def test_a_newer_replay_that_is_not_fresh_still_brings_its_off(clock, alter):
    """Der Kunde schaltet aus, waehrend die Laufzeit den Bus verloren hat: das "aus" sperrt jedes Schreiben (triggers.py,
    `_ZigbeeQuelle.aus`) und darf nicht am Alter scheitern; der Wert selbst gilt nicht als frisch."""
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "heat", "temperature": 21.0, "last_seen": _iso(clock, 0)})
    clock.advance(5 * 3600)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "off", "temperature": 19.0, "last_seen": _iso(clock, alter)},
                retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off"
    assert mirror.last_seen(SENSOR) is None


def test_after_a_clock_jump_back_a_replay_still_brings_its_off(clock):
    """Live "heat" bei vorgehender Uhr, die Uhr springt eine Stunde zurueck, der Kunde schaltet aus, Reconnect: das "aus"
    traegt ein kleineres last_seen und gilt trotzdem."""
    bus, wand = FakeBus(), [WALL0]
    mirror = ZigbeeMirror(bus, clock, wall=lambda: wand[0])
    mirror.start()

    def iso(sekunden):
        return datetime.fromtimestamp(WALL0 + sekunden, UTC).isoformat()

    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "heat", "last_seen": iso(0)})
    wand[0] = WALL0 - 2400  # 1 h zurueck, 20 min spaeter
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": "off", "last_seen": iso(-3000)}, retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off"


def test_known_gap_after_the_clock_passed_the_entry_again_the_off_is_lost_until_the_next_live_message(clock):
    """BEKANNTE GRENZE (GW-Zigbee-Uhrsprung), kein Wunschverhalten: Uhr zurueck, der Kunde schaltet aus, die Uhr ueberholt den
    Stempel des Eintrags noch vor dem Reconnect. Das "aus" gilt dann als aelter, erst die naechste Live-Meldung bringt es."""
    bus, wand = FakeBus(), [WALL0]
    mirror = ZigbeeMirror(bus, clock, wall=lambda: wand[0])
    mirror.start()

    def melde(sekunden, modus, retain):
        gesehen = datetime.fromtimestamp(WALL0 + sekunden, UTC).isoformat()
        bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": modus, "last_seen": gesehen}, retain=retain)

    melde(0, "heat", False)
    wand[0] = WALL0 + 60  # dazwischen stand die Uhr eine Stunde zurueck, dabei entstand das "aus" mit Stempel -3000
    melde(-3000, "off", True)
    assert mirror.payload(SENSOR)["system_mode"] == "heat"
    melde(90, "off", False)
    assert mirror.payload(SENSOR)["system_mode"] == "off"


def test_of_two_replays_that_are_not_fresh_the_newer_one_stays(clock):
    bus, mirror = _live_mirror(clock)
    for modus, alter in (("heat", 5 * 3600), ("off", 3 * 3600), ("auto", 4 * 3600)):
        bus.deliver(f"zigbee2mqtt/{SENSOR}", {"system_mode": modus, "last_seen": _iso(clock, alter)}, retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off"


def test_a_fresh_replay_replaces_an_entry_that_never_was_fresh(clock):
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 19.0, "last_seen": _iso(clock, 3 * 3600)}, retain=True)
    assert mirror.last_seen(SENSOR) is None
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 22.0, "last_seen": _iso(clock, 60)}, retain=True)
    assert mirror.value(SENSOR, "temperature") == 22.0 and mirror.last_seen(SENSOR) == clock() - 60


def test_a_reconnect_replay_newer_than_the_live_value_replaces_it(clock):
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.0, "last_seen": _iso(clock, 0)})
    clock.advance(600)
    # die Verbindung war weg, Zigbee2MQTT hat inzwischen einen neueren Wert retained gemeldet
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 22.0, "last_seen": _iso(clock, 120)}, retain=True)
    assert mirror.value(SENSOR, "temperature") == 22.0
    assert mirror.last_seen(SENSOR) == clock() - 120


@pytest.mark.parametrize("live, replay", [(None, 60), (0, None), (0, "gestern"), ("gestern", 60)])
def test_a_replay_that_cannot_be_compared_is_taken_as_the_last_known_state(clock, live, replay):
    """Fehlt auf einer Seite ein lesbares last_seen, gilt der Zustand des Brokers (ein "aus" geht nie verloren)."""
    def body(modus, gesehen):
        wert = _iso(clock, gesehen) if isinstance(gesehen, int) else gesehen
        return {"system_mode": modus, **({} if wert is None else {"last_seen": wert})}

    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", body("heat", live))
    clock.advance(60)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", body("off", replay), retain=True)
    assert mirror.payload(SENSOR)["system_mode"] == "off"
    assert mirror.last_seen(SENSOR) == (clock() - 60 if replay == 60 else None)


def test_a_live_message_always_counts_even_with_an_older_last_seen(clock):
    """Die Wanduhr ist zurueckgesprungen: live bleibt live."""
    bus, mirror = _live_mirror(clock)
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.0, "last_seen": _iso(clock, 0)})
    bus.deliver(f"zigbee2mqtt/{SENSOR}", {"temperature": 22.0, "last_seen": _iso(clock, 3600)})
    assert mirror.value(SENSOR, "temperature") == 22.0 and mirror.last_seen(SENSOR) == clock()


def test_the_default_wall_clock_is_the_system_time(clock):
    bus = FakeBus()
    jetzt = datetime.now(UTC)
    bus.publish(f"zigbee2mqtt/{SENSOR}", {"temperature": 21.5, "last_seen": jetzt.isoformat()}, retain=True)
    mirror = ZigbeeMirror(bus, clock)
    mirror.start()
    assert mirror.value(SENSOR, "temperature") == 21.5


def _state_of(mirror):
    return (mirror.online, mirror.devices(), mirror.payload(SENSOR), mirror.payload(THERMOSTAT),
            mirror.last_seen(SENSOR))


JUNK_ON_A_DEVICE_TOPIC = [
    ("kein JSON", "kein json{"), ("Zahl", "42"), ("Text als JSON", '"online"'), ("Liste", "[1, 2]"), ("null", "null"),
    ("leer", ""),
]


@pytest.mark.parametrize("junk", [roh for _, roh in JUNK_ON_A_DEVICE_TOPIC], ids=[n for n, _ in JUNK_ON_A_DEVICE_TOPIC])
def test_junk_on_a_device_topic_changes_nothing_and_raises_nothing(world, junk):
    bus, z2m, mirror = world
    z2m.report(SENSOR, temperature=20.5, battery=80)
    seen = []
    mirror.on_device_message(lambda ieee, payload: seen.append(ieee))
    before = _state_of(mirror)
    bus.publish(f"zigbee2mqtt/{SENSOR}", junk)  # roher Text; FakeBus ruft den Rueckruf des Spiegels ohne Fangnetz
    bus.publish(f"zigbee2mqtt/{THERMOSTAT}", junk)
    assert _state_of(mirror) == before and seen == []
    assert mirror.value(SENSOR, "temperature") == 20.5
    # Gegenprobe: eine gueltige Meldung auf demselben Topic aendert den Zustand und ruft den Hook
    z2m.report(SENSOR, temperature=19.0, battery=80)
    assert _state_of(mirror) != before and mirror.value(SENSOR, "temperature") == 19.0 and seen == [SENSOR]


def test_bytes_that_are_no_utf8_on_a_device_topic_change_nothing(world):
    bus, z2m, mirror = world
    z2m.report(SENSOR, temperature=20.5)
    seen = []
    mirror.on_device_message(lambda ieee, payload: seen.append(ieee))
    before = _state_of(mirror)
    [(_, callback)] = [(topic, cb) for topic, cb in bus.subscriptions if topic == "zigbee2mqtt/#"]
    callback(f"zigbee2mqtt/{SENSOR}", b"\xff\xfe", False)
    assert _state_of(mirror) == before and seen == []
    # Gegenprobe: eine gueltige Meldung auf demselben Topic aendert den Zustand und ruft den Hook
    z2m.report(SENSOR, temperature=19.0)
    assert _state_of(mirror) != before and seen == [SENSOR]


def test_bridge_devices_skips_what_is_no_object_and_the_coordinator(world):
    bus, _, mirror = world
    sensor = {"ieee_address": SENSOR, "type": "EndDevice", "definition": {
        "model": "S", "vendor": "V", "exposes": [{"name": "temperature", "property": "temperature", "access": 1}]}}
    coordinator = {"ieee_address": "0x00124b00000000aa", "type": "Coordinator", "definition": None}
    bus.publish("zigbee2mqtt/bridge/devices", [5, "text", None, [sensor], coordinator, sensor, 1.5])
    assert [device.ieee for device in mirror.devices()] == [SENSOR]
    assert mirror.device("0x00124b00000000aa") is None
    # Gegenprobe: ohne den Koordinator-Eintrag zaehlt der Eintrag mit anderem Typ als Geraet
    bus.publish("zigbee2mqtt/bridge/devices", [{**coordinator, "type": "Router"}, 5])
    assert [device.ieee for device in mirror.devices()] == ["0x00124b00000000aa"]


@pytest.mark.parametrize("body", ["kein json{", "{}", '{"ieee_address": "x"}', "42", '"liste"', "null"],
                         ids=["kein JSON", "leeres Objekt", "Objekt", "Zahl", "Text", "null"])
def test_a_bridge_devices_message_that_is_no_list_leaves_the_device_list_alone(world, body):
    bus, _, mirror = world
    before = mirror.devices()
    assert [device.ieee for device in before] == [SENSOR, THERMOSTAT]
    bus.publish("zigbee2mqtt/bridge/devices", body)
    assert mirror.devices() == before


@pytest.mark.parametrize(("roh", "online"), [
    ('{"state": "online"}', True), ('{"state": "offline"}', False), ("online", True), ("offline", False),
    ("kaputt{", False), ("[1]", False), ('{"x": 1}', None), ("null", None), ("", None)])
def test_what_the_bridge_state_makes_of_a_message(world, roh, online):
    """Festgehalten: anders als auf Geraetetopics zaehlt Muell auf bridge/state als offline (nur ein fehlender Zustand
    laesst `online` unbekannt); offline macht alle Werte ungueltig, bis die naechste Meldung online sagt."""
    bus, z2m, mirror = world
    z2m.report(SENSOR, temperature=20.5)
    assert mirror.online is True and mirror.value(SENSOR, "temperature") == 20.5
    bus.publish("zigbee2mqtt/bridge/state", roh)
    assert mirror.online is online
    if online is False:
        with pytest.raises(ValueError, match="offline"):
            mirror.value(SENSOR, "temperature")
    z2m.bridge(online=True)  # Gegenprobe: ein gueltiges online stellt den Spiegel wieder her
    assert mirror.online is True and mirror.value(SENSOR, "temperature") == 20.5


def test_a_device_is_defined_only_with_exposes_and_a_completed_interview(world):
    bus, z2m, mirror = world
    assert mirror.device(SENSOR).definiert and mirror.device(THERMOSTAT).definiert
    z2m.add_ohne_definition("0x00124b00000000a1")  # Interview laeuft (interview_completed false, keine Definition)
    z2m.add_ohne_definition("0x00124b00000000a2", interview_completed=True)  # fertig, aber nicht unterstuetzt
    for ieee in ("0x00124b00000000a1", "0x00124b00000000a2"):
        geraet = mirror.device(ieee)
        assert geraet is not None and not geraet.definiert and geraet.art == "sonstig" and geraet.model == ""


def _eintrag(ieee, **changes):
    exposes = [{"name": "temperature", "property": "temperature", "access": 1}]
    return {"ieee_address": ieee, "type": "EndDevice", "definition": {"model": "S", "vendor": "V", "exposes": exposes},
            **changes}


def test_an_unfinished_interview_with_a_definition_is_not_defined(world):
    bus, _, mirror = world
    bus.publish("zigbee2mqtt/bridge/devices", [
        _eintrag("0x00124b00000000b1", interview_completed=False),  # Definition da, Interview offen
        _eintrag("0x00124b00000000b2", interview_completed=True),
        _eintrag("0x00124b00000000b3"),  # Schluessel fehlt: Definition vorhanden gilt als fertig
        {**_eintrag("0x00124b00000000b4"), "definition": {"model": "S", "vendor": "V"}},  # ohne exposes
        {**_eintrag("0x00124b00000000b5"), "definition": {"model": "S", "vendor": "V", "exposes": "kaputt"}},
    ])
    gefunden = {device.ieee[-2:]: device.definiert for device in mirror.devices()}
    assert gefunden == {"b1": False, "b2": True, "b3": True, "b4": False, "b5": False}
    assert mirror.device("0x00124b00000000b1").art == "fuehler"  # die Faehigkeiten gelten wie bisher


def _interview(ieee):
    return {"type": "device_interview",
            "data": {"ieee_address": ieee, "status": "successful", "definition": {"model": "TS0601_thermostat"}}}


def test_a_retained_interview_event_from_a_reconnect_sets_nothing_up(clock):
    bus, mirror = _live_mirror(clock)
    seen = []
    mirror.on_interview(lambda ieee, model: seen.append((ieee, model)))
    bus.deliver("zigbee2mqtt/bridge/event", _interview(THERMOSTAT), retain=True)
    assert seen == []  # ein Broker-Replay ist kein neues Koppeln: kein Einrichten, kein Schreiben an Zigbee
    bus.deliver("zigbee2mqtt/bridge/event", _interview(THERMOSTAT))
    assert seen == [(THERMOSTAT, "TS0601_thermostat")]  # Gegenprobe: das Live-Ereignis kommt an
