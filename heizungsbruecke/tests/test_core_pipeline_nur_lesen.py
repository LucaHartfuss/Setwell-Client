"""Hebel-Pipeline im Lesebetrieb ohne Abo (`nur_lesen`): zweite Barriere neben der Treiber-Huelle des Gateways. Danach
erreicht kein Schreibaufruf mehr die Bindung, gelesen wird wie sonst."""
import dataclasses
import json
import logging

from bindung_beispiele import VIESSMANN_VICARE_BINDING, WEISHAUPT_MODBUS

from heizungsbruecke.ha_binding import HaPlantBinding
from smartheat_core import write_budget
from smartheat_core.pipeline import LeverPipeline
from smartheat_core.safety import resolve_local_safety
from smartheat_runtime.roles import ChannelManifest
from smartheat_runtime.state import StorageError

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


class HaMitMerker(Ha):
    """Haelt fest, was backup.json im Augenblick des physischen Schreibens ueber `hat_geschrieben` sagt."""

    def __init__(self, states, pfad):
        super().__init__(states)
        self.pfad = pfad
        self.merker_beim_schreiben = []

    def set_number_value(self, entity_id, value):
        gespeichert = json.loads(self.pfad.read_text()).get("hat_geschrieben") if self.pfad.exists() else None
        self.merker_beim_schreiben.append(gespeichert)
        super().set_number_value(entity_id, value)


def test_the_written_marker_is_saved_before_the_first_physical_write(make_store, clock, tmp_path):
    """Stirbt der Prozess mitten im ersten Schreiben, darf der Merker nicht fehlen: ein spaeter Lesebetrieb gaebe sonst
    die Werte nicht zurueck (lieber unnoetig zurueckschreiben als einen Hebel stehen lassen)."""
    ha = HaMitMerker({"number.slope": 1.0, "number.shift": 0.0, "number.normal": 20.0}, tmp_path / "backup.json")
    pipeline = LeverPipeline(make_store(), HaPlantBinding(ha, MANIFEST, VIESSMANN), SAFETY, clock=clock)
    clock.advance(VIESSMANN.settle_seconds + 1)
    pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    assert ha.merker_beim_schreiben and all(wert is True for wert in ha.merker_beim_schreiben)


def test_a_failing_save_of_the_written_marker_warns_and_the_write_still_happens(make_store, clock, monkeypatch, caplog):
    store = make_store()
    echte_update = store.update

    def update(**aenderungen):
        echte_update(**aenderungen)
        if "hat_geschrieben" in aenderungen:
            raise StorageError("Datentraeger kaputt")

    monkeypatch.setattr(store, "update", update)
    ha = Ha({"number.slope": 1.0, "number.shift": 0.0, "number.normal": 20.0})
    pipeline = LeverPipeline(store, HaPlantBinding(ha, MANIFEST, VIESSMANN), SAFETY, clock=clock)
    clock.advance(VIESSMANN.settle_seconds + 1)
    with caplog.at_level(logging.WARNING):
        pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    assert ha.writes and store.state.hat_geschrieben
    assert any(r.levelno == logging.WARNING and "hat_geschrieben" in r.getMessage() for r in caplog.records)


def test_a_pipeline_whose_writes_are_swallowed_does_not_set_the_written_marker(make_store, clock):
    """Verschluckt der Host jeden Schreibaufruf (gehuellter Treiber unter der Schreibsperre), ging nichts hinaus: der
    Merker bleibt aus, sonst gaebe ein spaeterer Start ohne Sperre alte Ursprungswerte ueber Einstellungen des Kunden."""
    ha = Ha({"number.slope": 1.0, "number.shift": 0.0, "number.normal": 20.0})
    store = make_store()
    pipeline = LeverPipeline(store, HaPlantBinding(ha, MANIFEST, VIESSMANN), SAFETY, clock=clock,
                             schreibt_physisch=False)
    clock.advance(VIESSMANN.settle_seconds + 1)
    pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    assert ha.writes  # der Schreibversuch ging bis zur Bindung (im Gateway: der gehuellte Treiber)
    assert not store.state.hat_geschrieben


def test_a_pipeline_that_really_writes_sets_the_written_marker(make_store, clock):
    ha = Ha({"number.slope": 1.0, "number.shift": 0.0, "number.normal": 20.0})
    store = make_store()
    pipeline = LeverPipeline(store, HaPlantBinding(ha, MANIFEST, VIESSMANN), SAFETY, clock=clock)
    clock.advance(VIESSMANN.settle_seconds + 1)
    pipeline.apply_server_values({"curve": 1.2, "level": -2.0, "room_setpoint": 20.0})
    assert ha.writes and store.state.hat_geschrieben
