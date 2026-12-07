"""Hebel-Pipeline im Lesebetrieb ohne Abo (`nur_lesen`): zweite Barriere neben der Treiber-Huelle des Gateways. Danach
erreicht kein Schreibaufruf mehr die Bindung, gelesen wird wie sonst."""
import dataclasses

from bindung_beispiele import VIESSMANN_VICARE_BINDING, WEISHAUPT_MODBUS

from heizungsbruecke.ha_binding import HaPlantBinding
from smartheat_core import write_budget
from smartheat_core.pipeline import LeverPipeline
from smartheat_core.safety import resolve_local_safety
from smartheat_runtime.roles import ChannelManifest

MANIFEST = ChannelManifest(refs={
    "curve_current": "number.slope", "level_current": "number.shift", "shift_current": "number.normal",
})
SAFETY = resolve_local_safety("viessmann_vicare", "Heizkoerper")
VIESSMANN = dataclasses.replace(VIESSMANN_VICARE_BINDING, aux_originals=())
WEISHAUPT = dataclasses.replace(WEISHAUPT_MODBUS, aux_originals=())


class Ha:
    def __init__(self, states):
        self.states = dict(states)
        self.writes = []

    def get_state(self, entity_id):
        return self.states[entity_id]

    def get_raw_state(self, entity_id):
        return str(self.states.get(entity_id, "on"))

    def set_number_value(self, entity_id, value):
        self.states[entity_id] = value
        self.writes.append((entity_id, value))


class Treiber:
    """Ein Treiber ohne Huelle: zaehlt jeden Schreibaufruf, die Bindung der Laufzeit steht direkt darauf."""

    def __init__(self, description):
        self.description = description
        self.physical_writes = 0
        self.aufrufe = []

    def read(self, lever):
        return 1.0

    def ref(self, lever):
        return f"ref.{lever}"

    def write(self, lever, value):
        self.aufrufe.append(("write", lever))
        self.physical_writes += 1

    def write_group(self, values):
        self.aufrufe.append(("write_group", tuple(values)))
        self.physical_writes += len(values)

    def prepare(self):
        self.aufrufe.append(("prepare",))
        return True

    def restore_aux(self, values, levers=None):
        self.aufrufe.append(("restore_aux",))


def _pipeline(make_store, clock, description=VIESSMANN):
    ha = Ha({"number.slope": 1.0, "number.shift": 0.0, "number.normal": 20.0})
    pipeline = LeverPipeline(make_store(), HaPlantBinding(ha, MANIFEST, description), SAFETY, clock=clock)
    clock.advance(description.settle_seconds + 1)
    return pipeline, ha


def test_before_the_read_only_mode_the_pipeline_writes(make_store, clock):
    pipeline, ha = _pipeline(make_store, clock)
    pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    assert ha.writes


def test_in_the_read_only_mode_the_pipeline_writes_nothing(make_store, clock):
    pipeline, ha = _pipeline(make_store, clock)
    pipeline.nur_lesen()
    pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    pipeline.write_levers(("curve", "level"))
    assert ha.writes == []


def test_the_read_only_binding_swallows_every_write_call_and_passes_reads_through(make_store, clock):
    treiber = Treiber(VIESSMANN)
    pipeline = LeverPipeline(make_store(), treiber, SAFETY, clock=clock)  # type: ignore[arg-type]
    pipeline.nur_lesen()
    binding = pipeline.binding
    binding.write("curve", 1.0)
    binding.write_group({"curve": 1.0, "level": 0.0})  # type: ignore[attr-defined]
    assert binding.prepare() is False
    binding.restore_aux({"modus": "x"})
    assert treiber.aufrufe == []
    assert binding.read("curve") == 1.0 and binding.ref("curve") == "ref.curve"
    assert binding.physical_writes == 0 and binding.description is VIESSMANN


def test_the_pipeline_with_a_group_driver_makes_no_group_call_in_the_read_only_mode(make_store, clock):
    treiber = Treiber(VIESSMANN)
    pipeline = LeverPipeline(make_store(), treiber, SAFETY, clock=clock)  # type: ignore[arg-type]
    pipeline.nur_lesen()
    pipeline.write_levers(("curve", "level"))
    pipeline.ensure_prepared()
    assert treiber.aufrufe == []


def test_the_read_only_mode_leaves_the_write_budget_untouched(make_store, clock):
    pipeline, _ = _pipeline(make_store, clock, WEISHAUPT)
    pipeline.nur_lesen()
    pipeline.write_levers(("curve",))
    assert write_budget.count_today(write_budget.get(pipeline._store, write_budget.TOTAL), "2026-10-03") == 0


def test_the_read_only_mode_is_idempotent(make_store, clock):
    treiber = Treiber(VIESSMANN)
    pipeline = LeverPipeline(make_store(), treiber, SAFETY, clock=clock)  # type: ignore[arg-type]
    pipeline.nur_lesen()
    erste = pipeline.binding
    pipeline.nur_lesen()
    assert pipeline.binding is erste
