"""fake_z2m: permit_join im Format von Zigbee2MQTT 2.x, Geraete, die erst nach dem Oeffnen beitreten (E2E Kopplung ueber das Portal)."""
import fake_z2m
import pytest
from fakes import FakeBus

THERMOSTAT = "0x00124b0000000002"
ANFRAGE = "zigbee2mqtt/bridge/request/permit_join"
ANTWORT = "zigbee2mqtt/bridge/response/permit_join"


def _geraete(bus: FakeBus) -> list[str]:
    liste = [body for topic, body in bus.decoded() if topic == "zigbee2mqtt/bridge/devices"]
    return [d["ieee_address"] for d in liste[-1]] if liste else []


def test_permit_join_mit_time_wird_gezaehlt_und_bestaetigt():
    bus = FakeBus()
    z2m = fake_z2m.FakeZigbee2Mqtt(bus)
    bus.publish(ANFRAGE, {"time": 120})
    assert z2m.permit_join_requests == [120]
    assert [body for topic, body in bus.decoded() if topic == ANTWORT][-1]["status"] == "ok"


@pytest.mark.parametrize("anfrage", [{"value": True, "time": 120}, {"value": False}, {}, {"time": "120"}, {"time": True}])
def test_permit_join_im_alten_format_oder_ohne_time_ist_ein_fehler(anfrage):
    """Zigbee2MQTT 2.x kennt nur {"time": <s>}; ein Payload mit `value` (altes Format) oder ohne ganzzahliges `time` lehnt die
    Attrappe ab, damit ein falsches Format des Gateways auffaellt."""
    bus = FakeBus()
    z2m = fake_z2m.FakeZigbee2Mqtt(bus)
    z2m.add_thermostat_nach_kopplung(THERMOSTAT)
    bus.publish(ANFRAGE, anfrage)
    assert z2m.permit_join_requests == []
    assert len(z2m.permit_join_abgelehnt) == 1
    antwort = [body for topic, body in bus.decoded() if topic == ANTWORT][-1]
    assert antwort["status"] == "error"
    assert THERMOSTAT not in _geraete(bus)


def test_thermostat_tritt_erst_nach_dem_oeffnen_bei():
    bus = FakeBus()
    z2m = fake_z2m.FakeZigbee2Mqtt(bus)
    z2m.add_sensor("0x00124b0000000001")
    z2m.add_thermostat_nach_kopplung(THERMOSTAT, occupied_heating_setpoint=20.0, local_temperature=19.5, battery_low=False)
    assert _geraete(bus) == ["0x00124b0000000001"]
    assert "zigbee2mqtt/" + THERMOSTAT not in {topic for topic, _ in bus.decoded()}
    bus.publish(ANFRAGE, {"time": 120})
    assert _geraete(bus) == ["0x00124b0000000001", THERMOSTAT]
    eintrag = [d for d in [body for topic, body in bus.decoded() if topic == "zigbee2mqtt/bridge/devices"][-1]
               if d["ieee_address"] == THERMOSTAT][0]
    assert eintrag["interview_completed"] is True
    assert (eintrag["definition"]["model"], eintrag["definition"]["vendor"]) == ("TH-S04D", "Aqara")
    namen = {e.get("name") for e in eintrag["definition"]["exposes"]}
    assert "thermostat_mode" in namen and "temperature" in namen
    assert eintrag["definition"]["exposes"] == fake_z2m._W100
    meldung = [body for topic, body in bus.decoded() if topic == "zigbee2mqtt/" + THERMOSTAT][-1]
    assert meldung["local_temperature"] == 19.5


def test_zweites_oeffnen_fuegt_das_geraet_nicht_doppelt_ein():
    bus = FakeBus()
    z2m = fake_z2m.FakeZigbee2Mqtt(bus)
    z2m.add_thermostat_nach_kopplung(THERMOSTAT)
    bus.publish(ANFRAGE, {"time": 120})
    bus.publish(ANFRAGE, {"time": 120})
    assert _geraete(bus) == [THERMOSTAT]
    assert z2m.permit_join_requests == [120, 120]


STECKER = "0x00124b00000000a1"
FUEHLER = "0x00124b0000000001"


def _stecker_kopplung(abstand: float = 0.0):
    bus = FakeBus()
    zeilen: list[str] = []
    z2m = fake_z2m.FakeZigbee2Mqtt(bus, log=zeilen.append, beitritt_abstand=abstand)
    z2m.add_stecker_nach_kopplung(STECKER)
    z2m.add_sensor_nach_kopplung(FUEHLER, temperature=20.0, battery=90)
    z2m.add_thermostat_nach_kopplung(THERMOSTAT, occupied_heating_setpoint=20.0)
    return bus, z2m, zeilen


def test_stecker_tritt_als_erstes_geraet_bei_dann_fuehler_dann_w100():
    bus, z2m, zeilen = _stecker_kopplung()
    assert _geraete(bus) == []
    bus.publish(ANFRAGE, {"time": 120})
    assert _geraete(bus) == [STECKER, FUEHLER, THERMOSTAT]
    assert [z for z in zeilen if "beigetreten" in z] == [
        f"Geraet {ieee} ist beigetreten" for ieee in (STECKER, FUEHLER, THERMOSTAT)]
    assert z2m.kennt(STECKER) and z2m.kennt(FUEHLER)


def test_beitritte_mit_abstand_werden_nach_stufen_verzoegert(monkeypatch):
    bus, z2m, _ = _stecker_kopplung(abstand=15.0)
    geplant: list[float] = []
    monkeypatch.setattr(z2m, "_spaeter", lambda sekunden, aufgabe: geplant.append(sekunden))
    bus.publish(ANFRAGE, {"time": 120})
    assert geplant == [15.0, 30.0]
    assert _geraete(bus) == [STECKER]  # sofort nur der Stecker; Fuehler und W100 sind geplant


def test_stecker_ist_ein_router_ohne_temperatur_und_mit_schaltfunktion():
    from smartheat_gateway.zigbee import ZigbeeMirror
    bus, _, _ = _stecker_kopplung()
    bus.publish(ANFRAGE, {"time": 120})
    eintrag = [d for d in [b for t, b in bus.decoded() if t == "zigbee2mqtt/bridge/devices"][-1]
               if d["ieee_address"] == STECKER][0]
    assert eintrag["type"] == "Router"
    assert (eintrag["definition"]["model"], eintrag["definition"]["vendor"]) == ("S60ZBTPF", "SONOFF")
    namen = {e.get("name") for e in eintrag["definition"]["exposes"]}
    assert {"power", "voltage", "current", "energy", "power_on_behavior"} <= namen
    assert not namen & {"temperature", "local_temperature", "occupied_heating_setpoint"}
    schalter = [e for e in eintrag["definition"]["exposes"] if e["type"] == "switch"][0]
    assert schalter["features"][0]["name"] == "state" and schalter["features"][0]["access"] == 7
    spiegel = ZigbeeMirror(bus, lambda: 0.0)
    spiegel.start()
    assert {d.ieee: d.art for d in spiegel.devices()}[STECKER] == "sonstig"


def test_jede_set_nachricht_steht_im_log():
    bus = FakeBus()
    zeilen: list[str] = []
    fake_z2m.FakeZigbee2Mqtt(bus, log=zeilen.append)
    bus.publish(f"zigbee2mqtt/{STECKER}/set", {"state": "ON"})
    assert zeilen == [f"set an {STECKER}: {{'state': 'ON'}}"]
