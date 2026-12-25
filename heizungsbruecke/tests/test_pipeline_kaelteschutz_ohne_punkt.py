"""Kaelteschutz bei offenem Ursprungs-Marker, leerem Wiederherstellungspunkt und unlesbarer Heizgrenze: der Punkt wird
nicht von Hand gesetzt, denn genau diesen Zustand stellt das Neu-Merken her, wenn der Kern nie selbst geschrieben hat."""
import pytest
from bindung_beispiele import VAILLANT_MYPYLLANT
from test_core_pipeline_originals import SAFETY, Ha, UnlesbarHa, _neu_merken

from heizungsbruecke.ha_binding import MANUAL_HVAC_MODE, HaPlantBinding
from smartheat_core.pipeline import DeviceWriteError, LeverPipeline
from smartheat_core.safety import resolve_local_safety
from smartheat_runtime.roles import ChannelManifest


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


class VaillantHa:
    """Vaillant-Anlage: Steigung, Heizgrenze und Mindestvorlauf als Zahlen, das Raum-Soll an der Zone."""

    def __init__(self, unlesbar=()):
        self.states = {"number.curve": 0.8, "climate.zone::temperature": 20.0, "number.g": 18.0, "number.mf": 25.0}
        self.unlesbar = set(unlesbar)
        self.writes = []

    def get_state(self, ref):
        if ref in self.unlesbar:
            raise RuntimeError("nicht lesbar")
        return self.states[ref]

    def get_raw_state(self, entity_id):
        return MANUAL_HVAC_MODE

    def get_attribute(self, entity_id, attribute):
        raise KeyError(attribute)

    def set_number_value(self, entity_id, value):
        self.states[entity_id] = value
        self.writes.append((entity_id, value))

    def set_climate_temperature(self, entity_id, value):
        self.states[f"{entity_id}::temperature"] = value
        self.writes.append((entity_id, value))


def test_the_cold_protection_writes_without_an_unreadable_optional_heat_limit_of_a_vaillant_plant(make_store, clock):
    """Die Heizgrenze ist bei Vaillant als Rueckstellung optional: ist sie nicht lesbar, fehlt sie im Punkt und der
    Kaelteschutz schreibt die uebrigen Hebel; am Ende stehen sie wieder auf dem Ursprung, die Heizgrenze bleibt."""
    manifest = ChannelManifest(refs={
        "curve_current": "number.curve", "shift_current": "climate.zone::temperature",
        "heat_limit": "number.g", "min_flow": "number.mf"})
    ha = VaillantHa(unlesbar=("number.g",))
    store = make_store()
    pipeline = LeverPipeline(store, HaPlantBinding(ha, manifest, VAILLANT_MYPYLLANT),
                             resolve_local_safety("vaillant_vrc720", "Heizkoerper"), clock=clock)
    clock.advance(VAILLANT_MYPYLLANT.settle_seconds + 1)
    pipeline.ursprung_neu_merken(lambda: None)
    assert store.state.restore_point == {} and "heat_limit" not in store.state.originals

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    assert ha.states["number.curve"] == pipeline.range_of("curve")[1]
    assert ha.states["climate.zone::temperature"] == pipeline.range_of("room_setpoint")[1]
    assert ha.states["number.g"] == 18.0 and "heat_limit" not in store.state.restore_point
    assert ha.states["number.mf"] == 25.0, "der Mindestvorlauf bleibt vom Kaelteschutz unberuehrt"

    _ende(pipeline, clock)
    assert ha.states["number.curve"] == 0.8 and ha.states["climate.zone::temperature"] == 20.0
    assert ha.states["number.g"] == 18.0 and ha.states["number.mf"] == 25.0
    assert all(schreib[0] not in ("number.mf", "number.g") for schreib in ha.writes), ha.writes


def test_a_boost_lever_without_a_point_value_stays_locked_while_the_boost_runs(make_store, clock):
    """Das Raum-Soll war beim Boost-Start nicht lesbar (ruhende Zone) und nur ueber die Hilfswerte gesperrt: es kommt nicht
    in den Punkt. Werden die Hilfswerte lesbar und faellt der Marker, schreibt das Durchsetzen es trotzdem nicht auf das
    Maximum, denn das Ende koennte es nicht zurueckstellen."""
    ha = Ha()
    pipeline, store, binding, erledigt = _neu_merken(
        make_store, clock, ha, aux_error=RuntimeError("select nicht verfuegbar"))
    assert store.state.originals["room_setpoint"] == 20.0
    ha.states["number.normal"] = 0.0  # ruhende Zone: kein Soll

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert "room_setpoint" not in store.state.restore_point

    binding.aux_error = None
    ha.states["number.normal"] = 19.0
    pipeline.capture_originals()
    assert erledigt == [True], "der Marker ist gefallen"
    with pytest.raises(DeviceWriteError) as error:
        pipeline.write_levers(("room_setpoint",))
    assert error.value.lever == "room_setpoint"
    assert ha.states["number.normal"] == 19.0

    _ende(pipeline, clock)
    assert ha.states["number.normal"] == 19.0


def test_a_lever_without_a_remembered_original_does_not_enter_the_point_and_stays_locked_after_a_restart(
        make_store, clock):
    """Beim Merken war die Steigung nicht lesbar, beim Boost-Start schon: sie kommt nicht in den Punkt. Sonst galt sie nach
    einem Neustart im Boost als `Ursprung unbekannt`, die Sperre fiele, und ihr Ursprung wuerde nie gemerkt."""
    class Wackelig(Ha):
        """Die ersten beiden Lesungen der Steigung scheitern (Merken beim Neu-Merken und beim Boost-Start)."""
        fehler = 2

        def get_state(self, entity_id):
            if entity_id == "number.hk" and self.fehler > 0:
                self.fehler -= 1
                raise RuntimeError("nicht lesbar")
            return super().get_state(entity_id)

    ha = Wackelig()
    pipeline, store, binding, _ = _neu_merken(make_store, clock, ha)
    assert "curve" not in store.state.originals

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert store.state.hat_geschrieben and "curve" not in store.state.restore_point

    neustart = LeverPipeline(store, binding, SAFETY, clock=clock)
    neustart.ursprung_neu_merken(lambda: None)
    with pytest.raises(DeviceWriteError) as error:
        neustart.write_levers(("curve",))
    assert error.value.lever == "curve"
    assert ha.states["number.hk"] == 0.75
