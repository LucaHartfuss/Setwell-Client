"""Die eine MQTT-Verbindung - MQTT 5 mit persistenter Session (AN-9), Abo down/# (AN-6), Anmeldefehler
fuer den Rettungsweg (AN-1), Rueckfall auf 443 mit ALPN (AN-3)."""
import ssl
from types import SimpleNamespace

import pytest
from tls_helpers import ca_pem, issue, make_ca

from smartheat_device import link as link_module
from smartheat_device import wire
from smartheat_device.bootstrap import Endpoint, Zugang
from smartheat_device.tls import TransportConfigError

DEVICE = "shg-aaaaaaaaaaaaaaaa"


class FakePaho:
    """Gleiche Oberflaeche wie paho.mqtt.client.Client (soweit der Link sie nutzt); Rueckrufe loest der Test aus."""

    def __init__(self, client_id):
        self.client_id = client_id
        self.context = None
        self.connect_args = None
        self.started = self.stopped = self.connected = False
        self.published, self.subscribed = [], []
        self.rc = 0
        self._mid = 0

    def tls_set_context(self, context):
        self.context = context

    def username_pw_set(self, username, password):
        raise AssertionError("Geraete melden sich nur mit Zertifikat an")

    def reconnect_delay_set(self, min_delay, max_delay):
        self.delays = (min_delay, max_delay)

    def connect_async(self, host, port, keepalive=60, clean_start=True, properties=None):
        self.connect_args = {"host": host, "port": port, "keepalive": keepalive, "clean_start": clean_start,
                             "properties": properties}

    def loop_start(self):
        self.started = True

    def loop_stop(self):
        self.stopped = True

    def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    def subscribe(self, topic, qos=0):
        self.subscribed.append((topic, qos))

    def publish(self, topic, payload=None, qos=0, retain=False):
        self._mid += 1
        self.published.append((topic, payload, qos, retain))
        return SimpleNamespace(rc=self.rc, mid=self._mid)

    # --- Rueckrufe wie paho ---

    def connack(self, failure=False):
        self.connected = not failure
        self.on_connect(self, None, {}, SimpleNamespace(is_failure=failure, value=135 if failure else 0), None)

    def drop(self):
        self.connected = False
        self.on_disconnect(self, None, {}, SimpleNamespace(is_failure=True, value=0), None)

    def fail(self, error):
        try:
            raise error
        except Exception:
            self.on_connect_fail(self, None)  # paho ruft es im except-Block (sys.exception())

    def message(self, topic, payload=b"{}", retain=False):
        self.on_message(self, None, SimpleNamespace(topic=topic, payload=payload, retain=retain))


@pytest.fixture(scope="module")
def tls():
    ca = make_ca()
    key, cert = issue(ca, DEVICE)
    return ca_pem(ca), cert, key


class Uhr:
    """Attrappe der monotonen Uhr des Links; die Zeit steht, bis der Test sie vorstellt."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class _WartetAb(link_module.Link):
    """Link, dessen Portwechsel die Wartefrist schon hinter sich hat (fuer Tests, die nur den Wechsel selbst pruefen)."""

    def __init__(self, *args, **kwargs):
        self.uhr = Uhr()
        super().__init__(*args, clock=self.uhr, **kwargs)

    def port_wechseln_falls_noetig(self):
        self.uhr.t += 10 * link_module.RECONNECT_MAX_DELAY_SECONDS
        super().port_wechseln_falls_noetig()


def _link(tls, *, port=8883, alpn=None, zustand_dir=None, uhr=None):
    """Mit `uhr` laeuft die Wartefrist nach dieser Uhr; ohne ist sie bei jedem Wechsel schon abgelaufen."""
    ca, cert, key = tls
    events, clients = [], []

    def factory(client_id):
        clients.append(FakePaho(client_id))
        return clients[-1]

    zusatz = {"clock": uhr} if uhr is not None else {}
    link = (link_module.Link if uhr is not None else _WartetAb)(
        DEVICE, Zugang(cert, Endpoint("mosquitto", port, ca, alpn)), key, lambda *event: events.append(event),
        client_factory=factory, zustand_dir=zustand_dir, **zusatz)
    link.start()
    return link, clients, events


def test_connects_persistently_with_the_device_certificate(tls):
    link, clients, _ = _link(tls)
    client = clients[-1]
    args = client.connect_args
    assert (client.client_id, args["host"], args["port"], args["clean_start"]) == (DEVICE, "mosquitto", 8883, False)
    assert args["properties"].SessionExpiryInterval == 3600 and args["keepalive"] == link_module.KEEPALIVE_SECONDS
    assert client.started and isinstance(client.context, ssl.SSLContext)
    assert client.delays == (1, link_module.RECONNECT_MAX_DELAY_SECONDS)


def test_subscribes_the_down_filter_after_each_connect_and_reports(tls):
    _, clients, events = _link(tls)
    clients[-1].connack()
    clients[-1].drop()
    clients[-1].connack()
    assert clients[-1].subscribed == [(wire.topic(DEVICE, wire.DEVICE_SUBSCRIPTION), wire.QOS)] * 2
    assert wire.topic(DEVICE, wire.DEVICE_SUBSCRIPTION) == f"smartheat/{DEVICE}/down/#"
    assert events == [("verbunden",), ("getrennt",), ("verbunden",)]


def test_messages_on_own_down_topics_only(tls):
    _, clients, events = _link(tls)
    client = clients[-1]
    client.connack()
    events.clear()
    client.message(f"smartheat/{DEVICE}/down/config", b'{"version": 1}')
    client.message(f"smartheat/{DEVICE}/down/zukunft", b"{}")
    client.message("smartheat/shg-bbbbbbbbbbbbbbbb/down/config", b"{}")
    client.message(f"smartheat/{DEVICE}/down/config", b"{}", retain=True)
    client.message(f"smartheat/{DEVICE}/up/hello", b"{}")
    client.message("anderes/topic", b"{}")
    assert events == [("nachricht", "down/config", b'{"version": 1}'), ("nachricht", "down/zukunft", b"{}")]


def test_publish_only_while_connected(tls):
    link, clients, _ = _link(tls)
    assert link.publish("up/hello", {"a": 1}) is None and clients[-1].published == []
    clients[-1].connack()
    assert link.publish("up/hello", {"a": "ä"}) == 1
    assert clients[-1].published == [(f"smartheat/{DEVICE}/up/hello", '{"a":"ä"}'.encode(), 1, False)]
    clients[-1].rc = 4  # MQTT_ERR_NO_CONN
    assert link.publish("up/status", {}) is None


def test_publish_refuses_foreign_topics_and_oversized_messages(tls):
    link, clients, _ = _link(tls)
    clients[-1].connack()
    with pytest.raises(ValueError):
        link.publish("down/config", {})
    with pytest.raises(ValueError):
        link.publish("up/inventory", {"x": "y" * 130_000})


@pytest.mark.parametrize("wert", [float("nan"), float("inf"), float("-inf")])
def test_publish_sendet_nie_eine_nicht_endliche_zahl(tls, wert):
    """allow_nan=False ist der letzte Riegel; der Aufrufer (Device._publish) faengt ValueError."""
    link, clients, _ = _link(tls)
    clients[-1].connack()
    with pytest.raises(ValueError):
        link.publish("up/status", {"x": wert})
    with pytest.raises(ValueError):
        link.publish("up/status", {"verschachtelt": {"x": [1.0, wert]}})
    assert clients[-1].published == []    # an der MQTT-Grenze kam nichts an
    assert link.publish("up/status", {"x": 1.5}) == 1    # Gegenprobe: ein endlicher Wert geht hinaus


def test_three_auth_failures_ask_for_rescue_once(tls):
    link, clients, events = _link(tls)
    client = clients[-1]
    client.connack(failure=True)
    client.fail(ssl.SSLError("bad certificate"))
    client.drop()  # Trennung ohne CONNACK (IoT Core bei gesperrtem Zertifikat, AN-1)
    assert events == [("anmeldung_scheitert",)] and link.connect_failures == 3
    client.connack(failure=True)
    assert events == [("anmeldung_scheitert",)]


def test_network_errors_do_not_count_and_success_resets(tls):
    link, clients, events = _link(tls)
    client = clients[-1]
    for _ in range(5):
        client.fail(ConnectionRefusedError())
    client.connack(failure=True)
    client.connack(failure=True)
    assert events == [] and link.connect_failures == 7
    client.connack()
    assert link.connect_failures == 0 and events == [("verbunden",)]
    client.drop()
    client.connack(failure=True)
    assert ("anmeldung_scheitert",) not in events


def test_port_falls_back_to_443_with_alpn_and_back(tls):
    link, clients, _ = _link(tls, alpn="x-amzn-mqtt-ca")
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    assert clients[0].stopped and len(clients) == 2
    assert clients[1].connect_args["port"] == 443 and link.port == 443
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    assert clients[-1].connect_args["port"] == 8883


def test_every_new_paho_client_counts_up_client_nr(tls):
    """Daran erkennt das Geraet, dass mids (je Client ab 1) und unbestaetigte Nachrichten des alten Clients weg sind."""
    link, clients, _ = _link(tls, alpn="x-amzn-mqtt-ca")
    nummer = link.client_nr
    assert nummer >= 1
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    assert link.client_nr == nummer + 1


def _link_mit_startfehlern(tls, fehler):
    """Link mit ALPN; die Fabrik wirft beim n-ten Aufbau (ab 0) TransportConfigError, wenn fehler[n] wahr ist."""
    ca, cert, key = tls
    events, clients, aufrufe = [], [], []

    def factory(client_id):
        aufrufe.append(client_id)
        if fehler[len(aufrufe) - 1]:
            raise TransportConfigError("Port passt nicht")
        clients.append(FakePaho(client_id))
        return clients[-1]

    link = _WartetAb(DEVICE, Zugang(cert, Endpoint("mosquitto", 8883, ca, "x-amzn-mqtt-ca")), key,
                     lambda *event: events.append(event), client_factory=factory)
    link.start()
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    return link, clients, events


def test_a_port_switch_that_cannot_start_stays_on_the_previous_port(tls):
    link, clients, events = _link_mit_startfehlern(tls, [False, True, False])
    link.port_wechseln_falls_noetig()
    assert link.port == 8883 and len(clients) == 2 and clients[0].stopped
    assert clients[1].connect_args["port"] == 8883 and clients[1].started and events == []


def test_a_link_that_cannot_start_on_either_port_asks_for_rescue(tls):
    link, clients, events = _link_mit_startfehlern(tls, [False, True, True])
    link.port_wechseln_falls_noetig()
    assert len(clients) == 1 and clients[0].stopped and not link.connected
    assert events == [("anmeldung_scheitert",)] and link.port == 8883


def test_no_fallback_without_alpn(tls):
    link, clients, _ = _link(tls)
    for _ in range(5):
        clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    assert len(clients) == 1


def test_puback_is_reported(tls):
    link, clients, events = _link(tls)
    clients[-1].on_publish(clients[-1], None, 7, SimpleNamespace(is_failure=False), None)
    assert events == [("gesendet", 7, link.client_nr, True)]  # die Nummer des sendenden Clients, Erfolg


def test_puback_with_an_error_code_is_not_a_confirmation(tls):
    """MQTT 5: der Broker kann ein PUBACK mit Fehlercode schicken (z. B. 0x97 Quota exceeded)."""
    link, clients, events = _link(tls)
    clients[-1].on_publish(clients[-1], None, 7, SimpleNamespace(is_failure=True), None)
    assert events == [("gesendet", 7, link.client_nr, False)]


def test_puback_of_an_old_client_carries_the_number_of_that_client(tls):
    link, clients, events = _link(tls, alpn="x-amzn-mqtt-ca")
    alt, alte_nr = clients[0], link.client_nr
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    alt.on_publish(alt, None, 3, SimpleNamespace(is_failure=False), None)
    assert events[-1] == ("gesendet", 3, alte_nr, True) and link.client_nr != alte_nr


def test_stop_disconnects(tls):
    link, clients, _ = _link(tls)
    clients[-1].connack()
    link.stop()
    assert clients[-1].stopped and not link.connected


def test_a_key_that_does_not_match_the_certificate_is_a_config_error(tls):
    ca, cert, _ = tls
    other_key, _ = issue(make_ca(), DEVICE)
    link = link_module.Link(DEVICE, Zugang(cert, Endpoint("mosquitto", 8883, ca)), other_key, lambda *event: None,
                            client_factory=FakePaho)
    with pytest.raises(TransportConfigError):
        link.start()


def test_a_rejected_connack_followed_by_disconnect_counts_once(tls):
    """Echtes paho: auf ein abgelehntes CONNACK folgt on_disconnect."""
    link, clients, events = _link(tls)
    client = clients[-1]
    client.connack(failure=True)
    client.drop()
    assert link.connect_failures == 1 and events == []
    for _ in range(2):
        client.connack(failure=True)
        client.drop()
    assert events == [("anmeldung_scheitert",)] and link.connect_failures == 3


def test_a_pending_port_switch_is_void_after_a_successful_connect(tls):
    link, clients, _ = _link(tls, alpn="x-amzn-mqtt-ca")
    for _ in range(link_module.PORT_FALLBACK_FAILURES):
        clients[-1].fail(OSError("Netz"))
    clients[-1].connack()
    link.port_wechseln_falls_noetig()
    assert len(clients) == 1 and link.port == 8883 and not clients[0].stopped


def test_a_failing_event_sink_does_not_escape_the_paho_callbacks(tls):
    def sink(*event):
        raise RuntimeError("Geraet kaputt")

    ca, cert, key = tls
    clients = []

    def factory(client_id):
        clients.append(FakePaho(client_id))
        return clients[-1]

    link = link_module.Link(DEVICE, Zugang(cert, Endpoint("mosquitto", 8883, ca)), key, sink, client_factory=factory)
    link.start()
    client = clients[-1]
    client.connack()
    client.message(f"smartheat/{DEVICE}/down/config")
    client.on_publish(client, None, 1, SimpleNamespace(is_failure=False), None)
    client.drop()


ALPN = "x-amzn-mqtt-ca"


def test_the_first_network_error_switches_the_port(tls):
    assert link_module.PORT_FALLBACK_FAILURES == 1
    link, clients, _ = _link(tls, alpn=ALPN)
    clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    assert link.port == 443 and clients[-1].connect_args["port"] == 443 and len(clients) == 2


def test_a_tls_error_does_not_switch_the_port(tls):
    link, clients, _ = _link(tls, alpn=ALPN)
    clients[-1].fail(ssl.SSLError("bad certificate"))
    link.port_wechseln_falls_noetig()
    assert link.port == 8883 and len(clients) == 1


def test_a_network_with_only_443_open_connects_and_remembers_the_port(tls, tmp_path):
    link, clients, events = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    clients[-1].fail(OSError("8883 gesperrt"))
    link.port_wechseln_falls_noetig()
    clients[-1].connack()
    assert events == [("verbunden",)] and link.port == 443
    # Neustart der Laufzeit: ein neuer Link beginnt auf 443, ohne erst auf 8883 zu scheitern
    neu, neue_clients, _ = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    assert neu.port == 443 and neue_clients[-1].connect_args["port"] == 443


def test_without_a_stored_port_the_link_starts_on_the_bootstrap_port(tls, tmp_path):
    link, clients, _ = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    assert link.port == 8883
    clients[-1].connack()
    assert not (tmp_path / link_module.PORT_DATEI).exists()  # der Standardport ist kein Merkwert


@pytest.mark.parametrize("inhalt", ["{kaputt", '{"port": 1883}', '{"port": "443"}', "[443]", '{"port": true}'])
def test_an_unusable_stored_port_is_dropped(tls, tmp_path, inhalt):
    (tmp_path / link_module.PORT_DATEI).write_text(inhalt)
    link, clients, _ = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    assert link.port == 8883 and clients[-1].connect_args["port"] == 8883


def test_a_stored_443_is_dropped_when_the_broker_offers_no_alpn(tls, tmp_path):
    (tmp_path / link_module.PORT_DATEI).write_text('{"port": 443}')
    link, clients, _ = _link(tls, alpn=None, zustand_dir=tmp_path)
    assert link.port == 8883 and clients[-1].connect_args["port"] == 8883


def test_the_port_is_written_only_when_it_changes(tls, tmp_path, monkeypatch):
    schreibungen = []
    echt = link_module.dateien.schreiben_json
    monkeypatch.setattr(link_module.dateien, "schreiben_json",
                        lambda pfad, wert, *, modus: (schreibungen.append(wert), echt(pfad, wert, modus=modus)))
    link, clients, _ = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    clients[-1].connack()
    clients[-1].drop()
    clients[-1].connack()
    assert schreibungen == []  # Standardport, nie geaendert
    clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    for _ in range(3):  # Verbindungsabbrueche auf 443: jeder Reconnect meldet wieder "verbunden"
        clients[-1].connack()
        clients[-1].drop()
    assert schreibungen == [{"port": 443}]
    clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    clients[-1].connack()
    assert link.port == 8883 and schreibungen == [{"port": 443}, {"port": 8883}]
    assert link_module.dateien.lesen_json(tmp_path / link_module.PORT_DATEI) == {"port": 8883}


def test_a_failing_state_write_does_not_escape_the_paho_callback_and_is_retried(tls, tmp_path, monkeypatch):
    echt = link_module.dateien.schreiben_json
    zaehler = []

    def schreiben(pfad, wert, *, modus):
        zaehler.append(wert)
        if len(zaehler) == 1:
            raise OSError("Platte voll")
        echt(pfad, wert, modus=modus)

    monkeypatch.setattr(link_module.dateien, "schreiben_json", schreiben)
    link, clients, events = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    clients[-1].fail(OSError("Netz"))
    link.port_wechseln_falls_noetig()
    clients[-1].connack()
    assert events == [("verbunden",)] and not (tmp_path / link_module.PORT_DATEI).exists()
    clients[-1].drop()
    clients[-1].connack()
    assert link_module.dateien.lesen_json(tmp_path / link_module.PORT_DATEI) == {"port": 443}


def test_a_router_restart_does_not_leave_the_link_on_443(tls, tmp_path):
    link, clients, events = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    clients[-1].connack()
    clients[-1].drop()
    clients[-1].fail(OSError("Router startet neu"))   # Aussetzer: Wechsel auf 443 ...
    link.port_wechseln_falls_noetig()
    clients[-1].fail(OSError("Router startet neu"))   # ... dort auch nichts, naechster Fehler: zurueck
    link.port_wechseln_falls_noetig()
    assert link.port == 8883
    clients[-1].connack()
    assert link.port == 8883 and not (tmp_path / link_module.PORT_DATEI).exists()
    neu, _, _ = _link(tls, alpn=ALPN, zustand_dir=tmp_path)
    assert neu.port == 8883


def test_the_port_switch_waits_for_the_growing_delay_since_the_first_failure(tls):
    uhr = Uhr()
    link, clients, _ = _link(tls, alpn=ALPN, uhr=uhr)
    clients[-1].fail(OSError("Netz"))
    uhr.t = 0.5
    link.port_wechseln_falls_noetig()
    assert len(clients) == 1 and link.port == 8883 and not clients[0].stopped  # Frist (1 s) noch nicht um
    clients[-1].fail(OSError("Netz"))  # weitere Fehler des selben Clients verschieben die Frist nicht
    uhr.t = 1.0
    link.port_wechseln_falls_noetig()
    assert len(clients) == 2 and link.port == 443
    clients[-1].fail(OSError("Netz"))
    uhr.t = 2.9
    link.port_wechseln_falls_noetig()
    assert len(clients) == 2  # nach einem Wechsel ohne Verbindung doppelt so lang: 2 s ab dem Fehler bei t=1
    uhr.t = 3.0
    link.port_wechseln_falls_noetig()
    assert len(clients) == 3 and link.port == 8883
    clients[-1].connack()
    clients[-1].fail(OSError("Netz"))
    uhr.t = 3.0 + 1.0
    link.port_wechseln_falls_noetig()
    assert len(clients) == 4  # nach einer Verbindung wieder von 1 s an


def test_a_permanent_outage_switches_ports_rarely_with_one_switch_line_each(tls, caplog):
    """Das Geraet ruft den Wechsel jede Sekunde; Kabel oder DNS fehlen eine Stunde lang."""
    uhr = Uhr()
    link, clients, _ = _link(tls, alpn=ALPN, uhr=uhr)
    with caplog.at_level("WARNING", logger=link_module.logger.name):
        for _ in range(3600):
            clients[-1].fail(OSError("Netz"))
            uhr.t += 1
            link.port_wechseln_falls_noetig()
    wechsel = len(clients) - 1
    # 1, 2, 4 ... 64 s Wartezeit (7 Wechsel), dann im 120-s-Raster
    assert 7 <= wechsel <= 7 + 3600 // link_module.RECONNECT_MAX_DELAY_SECONDS + 1
    assert sum("Wechsel auf Port" in zeile.getMessage() for zeile in caplog.records) == wechsel
    assert [client.delays[0] for client in clients[:5]] == [1, 2, 4, 8, 16]
    assert all(client.delays[1] == link_module.RECONNECT_MAX_DELAY_SECONDS for client in clients)


def test_a_pending_wait_is_void_when_the_connection_stands(tls):
    uhr = Uhr()
    link, clients, _ = _link(tls, alpn=ALPN, uhr=uhr)
    clients[-1].fail(OSError("Netz"))
    clients[-1].connack()
    uhr.t = 100
    link.port_wechseln_falls_noetig()
    assert len(clients) == 1


def test_the_device_gives_its_real_link_the_device_folder_for_the_port(tls, tmp_path):
    from device_helpers import FakeHost

    from smartheat_device import device
    ca, cert, key = tls
    geraet = device.Device(FakeHost(), tmp_path, "https://accounts.example.test")
    link = geraet._link_factory(DEVICE, Zugang(cert, Endpoint("mosquitto", 8883, ca, ALPN)), key, lambda *event: None)
    assert isinstance(link, link_module.Link)
    (tmp_path / device.DEVICE_DIR / link_module.PORT_DATEI).write_text('{"port": 443}')
    assert geraet._link_factory(DEVICE, Zugang(cert, Endpoint("mosquitto", 8883, ca, ALPN)), key,
                                lambda *event: None).port == 443
