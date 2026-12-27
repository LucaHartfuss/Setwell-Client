"""Zustellung an einen Kreis, dem der Server nie antwortet (Treiber ohne Hebel): der Tick ist mit dem Senden erledigt.
Vorgabe bleibt „Antwort erwartet“; ohne ausdrueckliches Kennzeichen aendert sich nichts."""
import pytest

from smartheat_runtime import delivery as d
from smartheat_runtime.runtime import Runtime


def _offen(**felder):
    zustand, _ = d.step(d.DeliveryState(**felder), d.TickDue("s1", "daily"))
    return zustand


def test_ohne_erwartete_antwort_endet_der_tick_mit_dem_senden():
    zustand, aktionen = d.step(_offen(server_failures=1), d.Published("s1", antwort_erwartet=False))
    assert zustand == d.DeliveryState()
    assert aktionen == []  # vor allem kein ScheduleAckTimeout


def test_ohne_erwartete_antwort_enden_alter_notbetrieb_und_alter_datenfehler_mit_entwarnung():
    fehler = d.DataFault(d.SOURCE_LOCAL, ("room_actual",))
    zustand, aktionen = d.step(_offen(notbetrieb=True, server_failures=5, datenfehler=fehler),
                               d.Published("s1", antwort_erwartet=False))
    assert zustand == d.DeliveryState()
    assert aktionen == [d.EndEmergencyBoost(), d.Notify(d.NOTIFY_NOTBETRIEB_OFF), d.Notify(d.NOTIFY_DATENFEHLER_RESOLVED)]


def test_ohne_verbindung_bleibt_der_tick_offen_ohne_frist_und_geht_nach_dem_verbinden_hinaus():
    zustand, aktionen = d.step(_offen(), d.Published("s1", unsent=True, antwort_erwartet=False))
    assert zustand.pending is not None and zustand.pending.unsent and not zustand.server_failures
    assert aktionen == []
    zustand, aktionen = d.step(zustand, d.MqttConnected())
    assert aktionen == [d.Attempt("s1", "daily")]


def test_ein_fremder_tick_endet_auch_ohne_erwartete_antwort_nicht():
    offen = _offen()
    assert d.step(offen, d.Published("fremd", antwort_erwartet=False)) == (offen, [])


def test_ohne_angabe_des_hosts_erwartet_die_laufzeit_eine_antwort():
    assert Runtime.antwort_erwartet is True


@pytest.mark.parametrize("unsent", [False, True])
def test_die_vorgabe_erwartet_eine_antwort(unsent):
    _, aktionen = d.step(_offen(), d.Published("s1", unsent=unsent))
    assert aktionen == [d.ScheduleAckTimeout("s1", 1, d.ACK_TIMEOUT_SECONDS)]
