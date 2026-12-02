"""Fakes fuer den Geraetekern in den Gateway-Tests: Zugang von der Test-CA (fake_ca), Link ohne Netz, ein
Bootstrap, der nie laufen darf (der Zugang liegt schon vor), und eine Geraetesicht ohne Geraetekern fuer Host-Tests.
Gegenstuecke der Hilfen in heizungsbruecke/tests (D1), die hier nicht importierbar sind."""
import base64
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

from fake_ca import GeraeteCa

from smartheat_device import bootstrap, identity
from smartheat_gateway import anmeldung
from smartheat_gateway.geraet_host import GatewayDeviceHost
from smartheat_runtime import dokument_config


def zugang_ablegen(device_dir: Path, ca: GeraeteCa) -> bootstrap.Zugang:
    """Identitaet anlegen und einen Zugang wie nach dem Bootstrap speichern (kein register im Test)."""
    ident = identity.load_or_create(device_dir)
    zugang = bootstrap.Zugang(ca.sign_csr(identity.csr_pem(ident)),
                              bootstrap.Endpoint("mqtt.e2e.test", 8883, ca.pem))
    bootstrap.speichern(device_dir, bootstrap.Antwort("uebernommen", zugang))
    return zugang


def werk_ablegen(host_dir: Path, seriennummer: str = "SHG-0001", **felder) -> None:
    """Die Kopie von werk.json im Host-Ordner, wie der Bespieler sie ablegt (der Eintrag hat nur die Form des Passworts,
    gerechnet wird nichts); ohne sie baut das Gateway kein hello."""
    host_dir.mkdir(parents=True, exist_ok=True)
    passwort = {"verfahren": "scrypt", "n": anmeldung.SCRYPT_N, "r": anmeldung.SCRYPT_R, "p": anmeldung.SCRYPT_P,
                "salz": base64.b64encode(bytes(anmeldung.SALZ_BYTES)).decode(),
                "hash": base64.b64encode(bytes(anmeldung.HASH_BYTES)).decode()}
    werk = {"format": "smartheat-werk-3", "seriennummer": seriennummer, "hostname": "smartheat-0001",
            "passwort": passwort, "uebernahme_hash": "ec7358e72942aa5a44cc3ead62d33bddf4b1c60847a507c4dc6553b893e2787a",
            "bespielt": "2026-10-27", "hardware": "Raspberry Pi 5"} | felder
    (host_dir / anmeldung.WERK_DATEI).write_text(json.dumps(werk))


class KeinBootstrap:
    def register(self, **kwargs):
        raise AssertionError("Bootstrap darf in diesem Test nicht laufen")

    def certificate(self):
        raise AssertionError("Bootstrap darf in diesem Test nicht laufen")


_CLIENT_NUMMERN = itertools.count(1)


class FakeLink:
    def __init__(self, device_id, zugang, key_pem, ereignis) -> None:
        self.device_id, self.zugang, self.ereignis = device_id, zugang, ereignis
        self.connected = self.started = self.stopped = False
        self.sent: list[tuple[str, dict]] = []
        self.connect_failures = 0
        self.client_nr = 0

    def start(self):
        self.started = True
        self.client_nr = next(_CLIENT_NUMMERN)

    def stop(self):
        self.stopped, self.connected = True, False

    def publish(self, name, payload):
        if not self.connected:
            return None
        # allow_nan=False wie link.Link.publish: NaN/Inf gehen nie hinaus, json wirft ValueError (Device._publish faengt es)
        self.sent.append((name, json.loads(json.dumps(payload, allow_nan=False))))
        if name == "up/inventory":  # PUBACK des Brokers: das Ergebnis der Inventur wartet darauf
            self.ereignis("gesendet", len(self.sent), self.client_nr, True)
        return len(self.sent)

    def port_wechseln_falls_noetig(self):
        pass

    def verbinden(self):
        self.connected = True
        self.ereignis("verbunden")

    def trennen(self):
        self.connected = False
        self.ereignis("getrennt")

    def empfangen(self, name, body):
        self.ereignis("nachricht", name, json.dumps(body).encode())

    def of(self, name):
        return [payload for topic, payload in self.sent if topic == name]


class FakeDeviceSicht:
    """Was GatewayDeviceHost vom Geraetekern liest, ohne Geraetekern (Host-Tests)."""

    def __init__(self, konf: dict | None, bedienung: dict | None = None, dirty: bool = False) -> None:
        self.konf, self.bed, self.dirty = konf, bedienung, dirty
        self.identity = SimpleNamespace(device_id="shg-aaaaaaaaaaaaaaaa", claim_code="ABCDEFGHIJKLMNOP")
        self.uebernahme_code = "ABCDEFGHIJKLMNOP"
        self.code_fehler_grund = None
        self.documents = SimpleNamespace(
            aktuell=lambda art: SimpleNamespace(dirty=self.dirty) if self.bed is not None else None)
        self.wuensche: list = []
        self.stopped = False

    def konfiguration(self):
        return self.konf

    def bedienung(self):
        return self.bed

    def abo_status(self, kreis=None):
        return dokument_config.abo_status(self.konf)

    def update_noetig_kritisch(self):
        return False

    def wunsch(self, wert, *, herkunft, durch=None, kreis=1):
        self.wuensche.append(wert)
        return wert

    def soll_quelle_aus(self, aus, wirksam=None):
        pass

    def meldung(self, key, text, *, offen, stufe):
        pass

    def stop(self):
        self.stopped = True


def geraet_fuer(paths, mirror, konf, bedienung=None, *, dirty=False, clock=None,
                start_markierung=None) -> GatewayDeviceHost:
    geraet = GatewayDeviceHost(paths, mirror, host_dir=paths.data.parent / "host",
                               **({"clock": clock} if clock is not None else {}))
    geraet.verbinden(FakeDeviceSicht(konf, bedienung, dirty))
    geraet.start_markierung = start_markierung  # die beim Start gelesene Aufraeum-Markierung (aufraeumen.entscheiden)
    return geraet
