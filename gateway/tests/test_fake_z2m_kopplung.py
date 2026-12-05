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
