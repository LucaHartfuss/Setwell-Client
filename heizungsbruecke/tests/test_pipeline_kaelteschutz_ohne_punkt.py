"""Kaelteschutz bei offenem Ursprungs-Marker, leerem Wiederherstellungspunkt und unlesbarer Heizgrenze: der Punkt wird
nicht von Hand gesetzt, denn genau diesen Zustand stellt das Neu-Merken her, wenn der Kern nie selbst geschrieben hat."""
import pytest
from test_core_pipeline_originals import SAFETY, UnlesbarHa, _neu_merken


@pytest.mark.xfail(
    strict=True,
    reason="N-14 M1: Kaelteschutz ohne Wiederherstellungspunkt bei unlesbarer Heizgrenze "
           "(Fix in pipeline.py braucht Regel-4-Freigabe)",
)
def test_the_cold_protection_writes_the_free_levers_without_a_restore_point_when_the_heat_limit_is_unreadable(
        make_store, clock):
    assert set(SAFETY.emergency_boost_levers) >= {"curve", "room_setpoint", "heat_limit"}
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha)
    assert not store.state.hat_geschrieben
    assert store.state.restore_point == {}, "das Neu-Merken hat den Wiederherstellungspunkt geleert"
    assert "heat_limit" not in store.state.originals and erledigt == []

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    assert ha.states["number.hk"] == pipeline.range_of("curve")[1], "die Steigung wird gesetzt"
    assert ha.states["number.normal"] == pipeline.range_of("room_setpoint")[1]
    assert ha.states["number.swu"] == 18.0, "die gesperrte Heizgrenze bleibt stehen"
