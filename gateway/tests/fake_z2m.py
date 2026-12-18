"""Fake-Zigbee2MQTT: bridge/state, bridge/devices, Messwerte, Thermostat-set, permit_join, Interview
(bridge/event). Laeuft in Unit-Tests auf FakeBus und in compose.dev bzw. E2E als eigener Prozess auf dem lokalen Bus
(main())."""
import os
import threading
import time
from datetime import UTC, datetime

from smartheat_gateway.bus import decode

BASE = "zigbee2mqtt"
_TEMPERATURE = {"type": "numeric", "name": "temperature", "property": "temperature", "access": 1, "unit": "°C"}
_BATTERY = {"type": "numeric", "name": "battery", "property": "battery", "access": 1, "unit": "%"}
_BATTERY_LOW = {"type": "binary", "name": "battery_low", "property": "battery_low", "access": 1}
#: Aqara W100 wie Zigbee2MQTT 2.14 (Konverter lumi.ts, Auszug: die Felder, die das Gateway liest oder schreibt)
_W100 = [
    {"type": "binary", "name": "thermostat_mode", "property": "thermostat_mode", "access": 7,
     "value_on": "ON", "value_off": "OFF"},
    {"type": "climate", "features": [
        {"name": "system_mode", "property": "system_mode", "access": 7, "values": ["off", "heat", "cool", "auto"]},
        {"name": "occupied_heating_setpoint", "property": "occupied_heating_setpoint", "access": 7},
        {"name": "local_temperature", "property": "local_temperature", "access": 5},
    ]},
    {"type": "binary", "name": "auto_hide_middle_line", "property": "auto_hide_middle_line", "access": 7},
    _TEMPERATURE, _BATTERY,
]
#: Sonoff-Zwischenstecker S60ZBTPF wie Zigbee2MQTT (Auszug): Schalter, Leistungsmessung, Verhalten nach Stromausfall;
#: weder Temperatur noch Soll
_PLUG = [
    {"type": "switch", "features": [{"type": "binary", "name": "state", "property": "state", "access": 7,
                                      "value_on": "ON", "value_off": "OFF", "value_toggle": "TOGGLE"}]},
    {"type": "numeric", "name": "power", "property": "power", "access": 5, "unit": "W"},
    {"type": "numeric", "name": "voltage", "property": "voltage", "access": 5, "unit": "V"},
    {"type": "numeric", "name": "current", "property": "current", "access": 5, "unit": "A"},
    {"type": "numeric", "name": "energy", "property": "energy", "access": 5, "unit": "kWh"},
    {"type": "enum", "name": "power_on_behavior", "property": "power_on_behavior", "access": 7,
     "values": ["off", "on", "toggle", "previous"]},
]
#: Was der Konverter lumi (2.14.2) verwirft, solange der zwischengespeicherte thermostat_mode nicht ON ist
#: ("Ignoring ... command - thermostat_mode is not ON"); der Modus selbst und die Anzeige gehen immer durch
_NUR_MIT_MODUS_ON = ("occupied_heating_setpoint", "system_mode")


class FakeZigbee2Mqtt:
    def __init__(self, bus, wall=None, log=None, beitritt_abstand: float = 0.0) -> None:
        """`wall`: Wanduhr (Sekunden); gesetzt, tragen alle Meldungen last_seen (E2E-Prozess: time.time), damit das
        retained Replay nach einem Neustart der Laufzeit als frisch gilt. `log`: nimmt je erhaltenem permit_join, je
        Beitritt und je set-Nachricht eine Zeile (E2E-Prozess: Standardausgabe, die der Treiber aus den Compose-Logs
        liest). `beitritt_abstand`: Sekunden zwischen den Stufen der Beitritte nach permit_join (Stecker, Fuehler,
        W100); 0 laesst alle sofort beitreten."""
        self._bus = bus
        self._wall = wall
        self._log = log or (lambda zeile: None)
        self._beitritt_abstand = beitritt_abstand
        #: (Stufe, IEEE, Art, Meldung) der Geraete, die erst nach permit_join beitreten
        self._wartend: list[tuple[int, str, str, dict]] = []
        self._beigetreten: set[str] = set()
        #: Anfragen an permit_join, die Zigbee2MQTT 2.x ablehnt (altes Format mit `value`, kein ganzzahliges `time`)
        self.permit_join_abgelehnt: list[dict] = []
        self._devices: list[dict] = []
        self._sleepy: set[str] = set()
        self._held: dict[str, float] = {}
        #: Zwischengespeicherter Zustand je W100 (Zigbee2MQTT-Konverter lumi): er waechst nur durch Meldungen des
        #: Geraets, nie durch set-Nachrichten
        self._zustand: dict[str, dict] = {}
        #: (IEEE, Schluessel) der set-Nachrichten, die der Konverter verwarf (_NUR_MIT_MODUS_ON)
        self.verworfen: list[tuple[str, str]] = []
        self.permit_join_requests: list[int] = []
        self.set_requests: list[tuple[str, dict]] = []  # jede set-Nachricht (IEEE, Inhalt) in Reihenfolge
        bus.subscribe(f"{BASE}/bridge/request/permit_join", self._on_permit_join)
        bus.subscribe(f"{BASE}/+/set", self._on_set)

    def bridge(self, online: bool = True) -> None:
        self._bus.publish(f"{BASE}/bridge/state", {"state": "online" if online else "offline"}, retain=True)

    def add_sensor(self, ieee: str, battery: str | None = "prozent") -> None:
        exposes = [_TEMPERATURE] + ([_BATTERY] if battery == "prozent" else [_BATTERY_LOW] if battery == "flag" else [])
        self._add(ieee, "SNZB-02D", "SONOFF", exposes)

    def add_thermostat(self, ieee: str) -> None:
        climate = {"type": "climate", "features": [
            {"name": "occupied_heating_setpoint", "property": "occupied_heating_setpoint", "access": 7},
            {"name": "local_temperature", "property": "local_temperature", "access": 5},
        ]}
        self._add(ieee, "TRV-Test", "Test", [climate, _BATTERY_LOW])

    def add_w100(self, ieee: str) -> None:
        self._zustand[ieee] = {}
        self._add(ieee, "TH-S04D", "Aqara", _W100)

    def add_ohne_definition(self, ieee: str, interview_completed: bool = False) -> None:
        """Geraet, das Zigbee2MQTT schon kennt, dessen Interview aber noch laeuft oder scheiterte: keine Definition."""
        self._devices.append({
            "ieee_address": ieee, "friendly_name": ieee, "type": "EndDevice", "definition": None,
            "interview_completed": interview_completed,
        })
        self._bus.publish(f"{BASE}/bridge/devices", self._devices, retain=True)

    def interview(self, ieee: str, status: str = "successful") -> None:
        """bridge/event device_interview wie Zigbee2MQTT nach dem Koppeln (die Definition nur bei successful)."""
        data = {"friendly_name": ieee, "ieee_address": ieee, "status": status}
        if status == "successful":
            device = next(item for item in self._devices if item["ieee_address"] == ieee)
            data.update(supported=True, definition=device["definition"])
        self._bus.publish(f"{BASE}/bridge/event", {"type": "device_interview", "data": data})

    def make_sleepy(self, ieee: str) -> None:
        """Das Geraet schlaeft: Schreibbefehle bleiben bis wake() liegen (batteriebetriebenes Thermostat)."""
        self._sleepy.add(ieee)

    def wake(self, ieee: str, stale_setpoint: float | None = None) -> None:
        """Aufwachen: zuerst optional der alte Stand (verspaetete Meldung), dann der liegengebliebene Schreibwert.
        Danach schlaeft das Geraet wieder (weitere Schreibbefehle bleiben liegen, bis wake() erneut gerufen wird)."""
        if stale_setpoint is not None:
            self.report(ieee, occupied_heating_setpoint=stale_setpoint, local_temperature=20.0)
        if ieee in self._held:
            self.report(ieee, occupied_heating_setpoint=self._held.pop(ieee), local_temperature=20.0)

    def report(self, ieee: str, *, wall: float | None = None, **values) -> None:
        """Messwerte melden (retained wie Zigbee2MQTT mit device_options.retain); mit `wall` (Wanduhr der Testwelt in
        Sekunden) traegt die Meldung last_seen als ISO 8601 mit Zeitzone wie advanced.last_seen: ISO_8601."""
        if wall is None and self._wall is not None:
            wall = self._wall()
        if wall is not None:
            values["last_seen"] = datetime.fromtimestamp(wall, UTC).isoformat()
        if ieee in self._zustand:  # Zigbee2MQTT veroeffentlicht den ganzen Zustand, nicht nur das Gemeldete
            self._zustand[ieee].update(values)
            values = dict(self._zustand[ieee])
        self._bus.publish(f"{BASE}/{ieee}", values, retain=True)

    def add_plug(self, ieee: str) -> None:
        """Sonoff-Zwischenstecker S60ZBTPF wie Zigbee2MQTT: Router, schaltbar, misst Leistung; keine Temperatur."""
        self._add(ieee, "S60ZBTPF", "SONOFF", _PLUG, typ="Router")

    def kennt(self, ieee: str) -> bool:
        return any(device["ieee_address"] == ieee for device in self._devices)

    def geraeteliste(self) -> None:
        """bridge/devices (retained) mit dem heutigen Stand, auch leer."""
        self._bus.publish(f"{BASE}/bridge/devices", self._devices, retain=True)

    def _add(self, ieee: str, model: str, vendor: str, exposes: list, typ: str = "EndDevice") -> None:
        self._devices.append({
            "ieee_address": ieee, "friendly_name": ieee, "type": typ, "interview_completed": True,
            "definition": {"model": model, "vendor": vendor, "exposes": exposes},
        })
        self.geraeteliste()

    def add_stecker_nach_kopplung(self, ieee: str, **meldung) -> None:
        """Ein Zwischenstecker, der als erstes Geraet beitritt (Stufe 0 der Beitritte nach permit_join)."""
        self._wartend.append((0, ieee, "stecker", meldung))

    def add_sensor_nach_kopplung(self, ieee: str, **meldung) -> None:
        """Ein Temperaturfuehler, der nach dem Stecker beitritt (Stufe 1); meldet `meldung`."""
        self._wartend.append((1, ieee, "fuehler", meldung))

    def add_thermostat_nach_kopplung(self, ieee: str, **meldung) -> None:
        """Ein W100, das erst beitritt, wenn ein gueltiges permit_join eintrifft: erst dann steht es in bridge/devices
        (interview_completed, Definition wie Zigbee2MQTT 2.14) und meldet `meldung`. Es tritt zuletzt bei (Stufe 2)."""
        self._wartend.append((2, ieee, "w100", meldung))

    def _beitreten(self, ieee: str, art: str, meldung: dict) -> None:
        if art == "stecker":
            self.add_plug(ieee)
        elif art == "fuehler":
            self.add_sensor(ieee)
        else:
            self.add_w100(ieee)
        self._beigetreten.add(ieee)
        self.report(ieee, **meldung)
        self._log(f"Geraet {ieee} ist beigetreten")

    def _spaeter(self, sekunden: float, aufgabe) -> None:
        timer = threading.Timer(sekunden, aufgabe)
        timer.daemon = True
        timer.start()

    def _on_permit_join(self, topic, payload, retain) -> None:
        body = decode(payload)
        if not isinstance(body, dict):
            return
        # Zigbee2MQTT 2.x: {"time": <Sekunden>} ohne `value` (das alte Format {"value": true} gibt es nicht mehr)
        zeit = body.get("time")
        if "value" in body or not isinstance(zeit, int) or isinstance(zeit, bool):
            self.permit_join_abgelehnt.append(body)
            self._log(f"permit_join abgelehnt: {body}")
            self._bus.publish(f"{BASE}/bridge/response/permit_join", {
                "status": "error", "error": 'permit_join erwartet {"time": <Sekunden>} ohne "value"', "data": body})
            return
        self.permit_join_requests.append(zeit)
        self._log(f"permit_join erhalten: {body}")
        self._bus.publish(f"{BASE}/bridge/response/permit_join", {"status": "ok", "data": body})
        wartend, self._wartend = self._wartend, []
        for stufe, ieee, art, meldung in sorted(wartend, key=lambda eintrag: eintrag[0]):
            sekunden = stufe * self._beitritt_abstand
            if sekunden > 0:
                self._spaeter(sekunden, lambda ieee=ieee, art=art, meldung=meldung: self._beitreten(ieee, art, meldung))
            else:
                self._beitreten(ieee, art, meldung)

    def _on_set(self, topic, payload, retain) -> None:
        ieee = topic.split("/")[1]
        body = decode(payload)
        self._log(f"set an {ieee}: {body}")
        if isinstance(body, dict):
            self.set_requests.append((ieee, body))
            if ieee in self._zustand and self._zustand[ieee].get("thermostat_mode") != "ON":
                # Konverter lumi: Soll und system_mode nur bei gemeldetem ON
                self.verworfen += [(ieee, key) for key in body if key in _NUR_MIT_MODUS_ON]
                body = {key: value for key, value in body.items() if key not in _NUR_MIT_MODUS_ON}
        if not (isinstance(body, dict) and "occupied_heating_setpoint" in body):
            return
        if ieee in self._sleepy:
            self._held[ieee] = body["occupied_heating_setpoint"]
            return
        self.report(ieee, occupied_heating_setpoint=body["occupied_heating_setpoint"], local_temperature=20.0)


def main() -> None:  # laeuft im Container (E2E gateway2), getestet in test_fake_z2m_main
    from smartheat_gateway.bus import BUS_PORT, LocalBus, credentials_from_env
    bus = LocalBus(
        os.environ.get("SHG_BUS_HOST", "mosquitto"), BUS_PORT, "fake-z2m",
        credentials=credentials_from_env(),
    )
    bus.start()
    bus.wait_connected()
    # last_seen wie Zigbee2MQTT: der retained-Pfad kommt in die E2E
    stecker = os.environ.get("FAKE_Z2M_STECKER", "")
    erst_bei_kopplung = bool(os.environ.get("FAKE_Z2M_THERMOSTAT_ERST_BEI_KOPPLUNG"))
    # E2E Zwischenstecker: Stecker, Fuehler und W100 treten nacheinander bei, in Abstand von mehr als dem 10-s-Abruf des Portals
    abstand = float(os.environ.get("FAKE_Z2M_BEITRITT_ABSTAND", "15")) if stecker and erst_bei_kopplung else 0.0
    z2m = FakeZigbee2Mqtt(bus, wall=time.time, log=lambda zeile: print(f"fake-z2m: {zeile}", flush=True),
                          beitritt_abstand=abstand)
    z2m.bridge(online=True)
    sensor = os.environ.get("FAKE_Z2M_SENSOR", "0x00124b0000000001")
    temperature = float(os.environ.get("FAKE_Z2M_TEMPERATURE", "20.0"))
    if stecker and erst_bei_kopplung:
        z2m.add_stecker_nach_kopplung(stecker, state="OFF", power=0.0, voltage=230.0, current=0.0, energy=0.0)
        z2m.add_sensor_nach_kopplung(sensor, temperature=temperature, battery=90, linkquality=120)
        z2m.geraeteliste()
    else:
        z2m.add_sensor(sensor)
    # E2E gateway2: Bedienwunsch am Thermostat; kommagetrennt auch mehrere (zweiter Heizkreis)
    thermostate = [t for t in os.environ.get("FAKE_Z2M_THERMOSTAT", "").split(",") if t]
    if erst_bei_kopplung:
        # E2E Kopplung ueber das Portal: die Thermostate sind Aqara W100 und treten erst nach permit_join bei
        for thermostat in thermostate:
            z2m.add_thermostat_nach_kopplung(
                thermostat, thermostat_mode="ON", system_mode="heat", occupied_heating_setpoint=20.0,
                local_temperature=temperature, temperature=temperature, battery=90)
        thermostate = []
    for thermostat in thermostate:
        z2m.add_thermostat(thermostat)
        z2m.report(thermostat, occupied_heating_setpoint=20.0, local_temperature=temperature, battery_low=False)
    sensoren = [sensor] + [s for s in os.environ.get("FAKE_Z2M_WEITERE_SENSOREN", "").split(",") if s]
    for weiterer in sensoren[1:]:
        z2m.add_sensor(weiterer)
    while True:
        for gemeldet in sensoren:
            if stecker and erst_bei_kopplung and not z2m.kennt(gemeldet):
                continue  # der Fuehler meldet erst, nachdem er beigetreten ist
            z2m.report(gemeldet, temperature=temperature, battery=90, linkquality=120)
        time.sleep(10)


if __name__ == "__main__":
    main()
