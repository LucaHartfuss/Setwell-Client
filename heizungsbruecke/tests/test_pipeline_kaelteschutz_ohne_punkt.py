"""Kaelteschutz bei offenem Ursprungs-Marker, leerem Wiederherstellungspunkt und unlesbarer Heizgrenze: der Punkt wird
nicht von Hand gesetzt, denn genau diesen Zustand stellt das Neu-Merken her, wenn der Kern nie selbst geschrieben hat."""
from test_core_pipeline_originals import SAFETY, Ha, UnlesbarHa, _neu_merken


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


def _ende(pipeline, clock):
    clock.advance(3600)
    assert pipeline.set_boosts(False, False) == (False, False)


def test_a_lever_unlocked_during_the_cold_protection_is_part_of_the_restore_point(make_store, clock):
    """Das Raum-Soll ist gesperrt, solange die Hilfswerte unlesbar sind, aber lesbar: es kommt in den Wiederherstellungspunkt.
    Wird es im Kaelteschutz entsperrt und vom Durchsetzen auf das Maximum gestellt, steht es am Ende wieder auf dem Ursprung.
    Die Heizgrenze ist zugleich gesperrt und unlesbar: ihr Lesefehler hindert den Punkt der anderen Hebel nicht."""
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, binding, erledigt = _neu_merken(
        make_store, clock, ha, aux_error=RuntimeError("select nicht verfuegbar"))
    assert not store.state.aux_originals and erledigt == []

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert store.state.restore_point["room_setpoint"] == 20.0
    assert ha.states["number.normal"] == 20.0, "gesperrt: noch nicht geschrieben"

    binding.aux_error = None
    pipeline.capture_originals()
    assert store.state.aux_originals and erledigt == [], "die Heizgrenze haelt den Marker offen, das Raum-Soll ist frei"
    pipeline.write_levers(("room_setpoint",))
    assert ha.states["number.normal"] == pipeline.range_of("room_setpoint")[1]

    _ende(pipeline, clock)
    assert ha.states["number.normal"] == 20.0
    assert ha.states["number.hk"] == 0.75 and ha.states["number.swu"] == 18.0


def test_the_end_of_the_cold_protection_leaves_the_unreadable_locked_heat_limit_alone(make_store, clock):
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, _ = _neu_merken(make_store, clock, ha)
    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert "heat_limit" not in store.state.restore_point
    writes_vor_ende = len(ha.writes)

    _ende(pipeline, clock)

    assert ha.states["number.hk"] == 0.75 and ha.states["number.normal"] == 20.0
    assert ha.states["number.swu"] == 18.0
    assert all(schreib[0] != "number.swu" for schreib in ha.writes[writes_vor_ende:]), "die Heizgrenze bleibt unberuehrt"


def test_the_comfort_boost_restores_a_lever_unlocked_during_the_boost(make_store, clock):
    ha = Ha()
    pipeline, store, binding, erledigt = _neu_merken(
        make_store, clock, ha, aux_error=RuntimeError("select nicht verfuegbar"))
    assert "room_setpoint" in SAFETY.comfort_boost, "der Comfort-Boost fasst das Raum-Soll an"

    assert pipeline.set_boosts(True, False) == (True, False)
    assert store.state.restore_point["room_setpoint"] == 20.0

    binding.aux_error = None
    pipeline.capture_originals()
    assert erledigt == [True]
    pipeline.write_levers(("room_setpoint",))
    assert ha.states["number.normal"] == SAFETY.comfort_boost["room_setpoint"]

    _ende(pipeline, clock)
    assert ha.states["number.normal"] == 20.0
