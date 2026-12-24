"""Hebel-Pipeline: Ursprungswerte aller angefassten Hebel und Hilfs-Ursprungswerte (Betriebsart,
Komfort-/Absenk-Soll) -- gemerkt vor dem ersten Schreiben, zurueckgestellt bei Abo-Ende und Abmelden."""
import dataclasses
import logging
import math

import pytest
from bindung_beispiele import WEISHAUPT_MODBUS
from fakes import FREMDTEXT, FREMDTEXT_IM_LOG, logzeilen

from heizungsbruecke.ha_binding import HaPlantBinding
from smartheat_core import write_budget
from smartheat_core.pipeline import DeviceWriteError, LeverPipeline
from smartheat_core.safety import resolve_local_safety
from smartheat_runtime.backup_store import load_backup
from smartheat_runtime.roles import ChannelManifest

MANIFEST = ChannelManifest(
    refs={"curve_current": "number.hk", "shift_current": "number.normal", "heat_limit": "number.swu"})
SAFETY = resolve_local_safety("weishaupt_wwp", "Heizkoerper")
AUX = {"mode_select": "Automatik", "setpoint_comfort": 22.0, "setpoint_setback": 18.0}


class Ha:
    def __init__(self):
        self.states = {"number.hk": 0.75, "number.normal": 20.0, "number.swu": 18.0}
        self.writes = []

    def get_state(self, entity_id):
        return self.states[entity_id]

    def get_raw_state(self, entity_id):
        return "on"

    def set_number_value(self, entity_id, value):
        self.states[entity_id] = value
        self.writes.append((entity_id, value))


class AuxBinding(HaPlantBinding):
    """HaPlantBinding mit Hilfswerten wie das Weishaupt-Binding, ohne Betriebsart-Umschaltung."""

    def __init__(self, ha):
        super().__init__(ha, MANIFEST, WEISHAUPT_MODBUS)
        self.aux = dict(AUX)
        self.aux_error: Exception | None = None
        self.restored: list[dict] = []

    def read_aux(self):
        if self.aux_error is not None:
            raise self.aux_error
        return dict(self.aux)

    def restore_aux(self, values, levers=None):
        self.restored.append(dict(values))
        self.physical_writes += 1

    def aux_zulaessig(self, name, wert):
        return name == "mode_select" and wert in ("hz_operationmode_comfort", "hz_operationmode_automatic")


def _setup(make_store, clock, backup=None, server=None):
    store = make_store(backup=backup)
    ha = Ha()
    binding = AuxBinding(ha)
    pipeline = LeverPipeline(store, binding, SAFETY, clock=clock,
                             server_originals=(lambda: server) if server is not None else None)
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    return pipeline, store, ha, binding


def test_capture_remembers_every_lever_and_the_aux_values_once(make_store, clock, tmp_path):
    pipeline, store, ha, binding = _setup(make_store, clock)
    pipeline.capture_originals()
    assert store.state.originals == {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0}
    assert store.state.aux_originals == AUX
    assert load_backup(tmp_path / "backup.json")["aux_originals"] == AUX
    binding.aux = {**AUX, "mode_select": "Normal"}
    pipeline.capture_originals()
    assert store.state.aux_originals == AUX  # nur einmal


def test_server_values_capture_before_the_first_write(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    pipeline.apply_server_values({"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert store.state.originals == {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0}
    assert store.state.aux_originals == AUX
    assert ha.writes == [("number.hk", 0.8), ("number.normal", 21.0), ("number.swu", 17.0)]


def test_unreadable_aux_values_block_every_write_until_they_are_captured(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    binding.aux_error = RuntimeError("select nicht verfuegbar")
    with pytest.raises(DeviceWriteError) as error:
        pipeline.apply_server_values({"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert error.value.lever == "room_setpoint"
    assert ha.writes == []  # die Pruefung laeuft vor dem ersten Hebel
    assert store.state.restore_point == {"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 17.0}
    binding.aux_error = None
    pipeline.apply_server_values({"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert store.state.aux_originals == AUX
    assert len(ha.writes) == 3


def test_incomplete_aux_values_stay_open(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    binding.aux = {"mode_select": "Automatik"}
    pipeline.capture_originals()
    assert store.state.aux_originals == {}


def test_restore_and_clear_returns_every_lever_and_the_aux_values(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    pipeline.capture_originals()
    pipeline.apply_server_values({"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes[-3:] == [("number.hk", 0.75), ("number.normal", 20.0), ("number.swu", 18.0)]
    assert binding.restored == [AUX]
    assert store.state.restore_point == {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0}


def test_an_original_heat_limit_below_10_degrees_is_restored_as_10(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    ha.states["number.swu"] = 8.0
    pipeline.capture_originals()
    assert store.state.originals["heat_limit"] == 8.0
    pipeline.apply_server_values({"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert [wert for entity, wert in ha.writes if entity == "number.swu"][-1] == 10.0
    assert store.state.restore_point["heat_limit"] == 10.0


def test_restore_with_unknown_originals_keeps_the_learned_values_without_crashing(make_store, clock, caplog):
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0}},
    )
    assert pipeline.restore_and_clear(always_restore=True) is True
    assert ha.writes == [("number.hk", 0.9), ("number.normal", 22.0), ("number.swu", 16.0)]
    assert binding.restored == []
    assert [record.getMessage() for record in caplog.records] == [  # Regel 6: kein Wert (0.9, 22.0, 16.0) im Log
        f"Ursprungswert von {hebel} unbekannt: bleibt auf dem gelernten Wert"
        for hebel in ("curve", "room_setpoint", "heat_limit")]


def test_restore_runs_even_when_the_aux_values_cannot_be_read(make_store, clock):
    pipeline, store, ha, binding = _setup(
        make_store, clock,
        backup={"restore_point": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0},
                "originals": {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0}, "boost_active": True},
    )
    ha.states.update({"number.hk": 1.0, "number.normal": 25.0, "number.swu": 23.0})  # Boost-Werte
    binding.aux_error = RuntimeError("weg")
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes == [("number.hk", 0.75), ("number.normal", 20.0), ("number.swu", 18.0)]
    assert store.state.boost_active is False


def test_failing_aux_restore_is_retried_on_the_return_staircase(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={"aux_originals": AUX})

    def _fail(values, levers=None):
        raise RuntimeError("Modbus weg")

    binding.restore_aux = _fail
    assert pipeline.restore_and_clear(always_restore=False) is False
    assert store.state.write_budget["restore"]["count"] == 1


def test_aux_originals_loaded_from_backup_are_restored(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={"aux_originals": AUX})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert binding.restored == [AUX]


def test_a_successful_restore_clears_the_aux_values_and_is_not_repeated(make_store, clock, tmp_path):
    pipeline, store, ha, binding = _setup(make_store, clock)
    pipeline.capture_originals()
    pipeline.apply_server_values({"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert store.state.aux_originals == {}
    assert "aux_originals" not in load_backup(tmp_path / "backup.json")
    writes = list(ha.writes)
    binding.aux = {**AUX, "mode_select": "Komfort"}  # danach vom Kunden selbst verstellt
    assert pipeline.restore_and_clear(always_restore=False) is True  # naechster Start: keine Schreibvorgaenge
    assert ha.writes == writes
    assert binding.restored == [AUX]
    pipeline.capture_originals()  # erneutes Abo: Hilfswerte werden neu gemerkt
    assert store.state.aux_originals == {**AUX, "mode_select": "Komfort"}


# --- Ursprungswerte des Servers ---------------------------------------------------------

def test_server_originals_win_for_levers(make_store, clock):
    """Nach einem Ersetzen hat das neue Geraet SmartHeat-Werte als Ursprung gemerkt; der erste Wert der Anlage
    liegt auf dem Server und gilt."""
    pipeline, store, ha, binding = _setup(
        make_store, clock,
        backup={"originals": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 18.0},
                "restore_point": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 18.0}},
        server={"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.6 and ha.states["number.normal"] == 20.0 and ha.states["number.swu"] == 16.0
    assert store.state.restore_point == {"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0}


def test_sign_off_values_are_the_values_restore_and_clear_writes(make_store, clock):
    """Die Meldung beim gescheiterten Abmelden nennt dem Kunden, was zurueckgeschrieben wird (BR-KK-2): Server vor
    lokal, auf die lokalen Grenzen gebracht, Hebel ohne bekannten Ursprungswert fehlen."""
    pipeline, store, ha, binding = _setup(
        make_store, clock,
        backup={"originals": {"curve": 0.7, "room_setpoint": 21.0}, "restore_point": {"curve": 0.9}},
        server={"curve": 0.6, "heat_limit": 1e9})
    werte = pipeline.sign_off_values()
    assert werte == {"curve": 0.6, "room_setpoint": 21.0, "heat_limit": 23.0}
    assert pipeline.restore_and_clear(always_restore=True)
    assert (ha.states["number.hk"], ha.states["number.normal"], ha.states["number.swu"]) == (0.6, 21.0, 23.0)


def test_sign_off_values_leave_out_a_lever_without_any_original(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={"originals": {"curve": 0.7}})
    assert pipeline.sign_off_values() == {"curve": 0.7}


@pytest.mark.parametrize("unsinn", ["0.6", math.nan, math.inf, True, None, [1], 10**400, -(10**400)])
def test_unusable_server_lever_value_falls_back_to_the_local_original(make_store, clock, unsinn):
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"originals": {"curve": 0.7}, "restore_point": {"curve": 0.9}},
        server={"curve": unsinn})
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.7


def test_server_lever_value_outside_the_limits_is_clamped(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={"restore_point": {"curve": 0.9}},
                                          server={"curve": 1e9})
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 1.00  # weishaupt_wwp x Heizkoerper: Maximum 1,00


def test_server_aux_values_only_without_local_and_only_checked(make_store, clock):
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9}},
        server={"mode_select": "hz_operationmode_comfort", "setpoint_comfort": 30.0, "setpoint_setback": 18.0})
    assert pipeline.restore_and_clear(always_restore=True)
    # 30,0 liegt ueber dem lokalen Bereich des Raum-Solls (25) und wird verworfen
    assert binding.restored[-1] == {"mode_select": "hz_operationmode_comfort", "setpoint_setback": 18.0}


def test_local_aux_values_win_over_the_server(make_store, clock):
    pipeline, store, ha, binding = _setup(
        make_store, clock,
        backup={"restore_point": {"curve": 0.9}, "aux_originals": {"mode_select": "hz_operationmode_automatic"}},
        server={"mode_select": "hz_operationmode_comfort"})
    assert pipeline.restore_and_clear(always_restore=True)
    assert binding.restored[-1]["mode_select"] == "hz_operationmode_automatic"


@pytest.mark.parametrize("unsinn", ["boese; rm -rf", True, math.nan, math.inf, None, [1], 14.9, 10**400, -(10**400)])
def test_unusable_server_aux_values_are_dropped(make_store, clock, unsinn):
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9}},
        server={"mode_select": unsinn, "setpoint_comfort": unsinn})
    assert pipeline.restore_and_clear(always_restore=True)
    assert binding.restored == []


def test_a_failing_or_malformed_server_snapshot_falls_back_to_the_local_values(make_store, clock, caplog):
    def kaputt():
        raise RuntimeError("Konfiguration weg")

    pipeline, store, ha, binding = _setup(make_store, clock,
                                          backup={"originals": {"curve": 0.7}, "restore_point": {"curve": 0.9}})
    pipeline._server_originals = kaputt
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.7
    assert "Ursprungswerte des Servers nicht lesbar" in caplog.text
    ha.states["number.hk"] = 0.9
    pipeline._server_originals = lambda: ["kein", "Mapping"]
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.7


def test_server_values_are_not_used_without_the_callback(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock,
                                          backup={"originals": {"curve": 0.7}, "restore_point": {"curve": 0.9}})
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.7


def test_a_huge_server_integer_does_not_break_the_restore(make_store, clock):
    """Bedrohungsmodell: ein Server (oder Angreifer) liefert 10**400; math.isfinite wirft dort OverflowError."""
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"originals": {"curve": 0.7}, "restore_point": {"curve": 0.9}},
        server={"curve": 10**400, "setpoint_comfort": 10**400, "setpoint_setback": -(10**400)})
    assert pipeline.restore_and_clear(always_restore=True)
    assert ha.states["number.hk"] == 0.7
    assert binding.restored == []


@pytest.mark.parametrize(("name", "wert"), [
    ("mode_select", 20.0),  # Zahl fuer eine Text-Rolle
    ("setpoint_comfort", "hz_operationmode_comfort"),  # Text fuer eine Sollwert-Rolle
    ("setpoint_setback", "abc"),
])
def test_server_aux_value_of_the_wrong_kind_is_dropped_and_logged_by_name(make_store, clock, caplog, name, wert):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={"restore_point": {"curve": 0.9}},
                                          server={name: wert})
    assert pipeline.restore_and_clear(always_restore=True)
    assert binding.restored == []
    assert f"Hilfs-Ursprungswert {name} vom Server verworfen" in caplog.text
    assert str(wert) not in caplog.text


SERVER_ALL = {"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0,
              "mode_select": "hz_operationmode_comfort", "setpoint_comfort": 21.0, "setpoint_setback": 17.0}


def test_server_values_do_not_retrigger_a_successful_restore(make_store, clock):
    """Schluss-Review: die gespiegelten Ursprungswerte bleiben in der Konfiguration. Ob zurueckgesetzt wird, entscheidet
    nur der lokale Zustand; die Werte des Servers gelten nur, wenn ohnehin geschrieben wird (naechster Start nach dem
    Abo-Ende oder Abmelden: nichts mehr schreiben)."""
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0}},
        server=SERVER_ALL)
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes == [("number.hk", 0.6), ("number.swu", 16.0)]  # room_setpoint steht schon auf 20,0
    assert binding.restored == [{"mode_select": "hz_operationmode_comfort", "setpoint_comfort": 21.0,
                                 "setpoint_setback": 17.0}]
    ha.states["number.hk"] = 0.8  # danach vom Kunden selbst verstellt
    binding.aux = {**AUX, "mode_select": "Komfort"}
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes == [("number.hk", 0.6), ("number.swu", 16.0)]
    assert len(binding.restored) == 1


def test_replacement_device_without_local_values_does_not_restore_the_server_aux_values(make_store, clock):
    """Heutiges Verhalten: ein Ersatzgeraet, das vor seinem ersten regulaeren Start abgemeldet
    wird (kein lokal gemerkter Wert, kein Boost, Hebel auf dem Ursprungswert), stellt die Hilfswerte des Servers nicht
    wieder her; die Anlage steht dabei auf einer anderen Betriebsart als der Server-Ursprungswert."""
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0}},
        server=SERVER_ALL)
    ha.states.update({"number.hk": 0.6, "number.swu": 16.0})
    binding.aux = {**AUX, "mode_select": "hz_operationmode_automatic"}
    assert store.state.aux_originals == {} and store.state.originals == {}

    assert pipeline.restore_and_clear(always_restore=False) is True

    assert ha.writes == []
    assert binding.restored == []


def test_server_values_do_not_retrigger_a_restore_of_local_aux_values(make_store, clock):
    """Wie oben mit lokal gemerkten Hilfswerten (die gewinnen); nach dem Leeren duerfen die Serverwerte das
    Zuruecksetzen nicht neu ausloesen."""
    pipeline, store, ha, binding = _setup(make_store, clock, server=SERVER_ALL)
    pipeline.capture_originals()
    pipeline.apply_server_values({"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert (ha.states["number.hk"], ha.states["number.normal"], ha.states["number.swu"]) == (0.6, 20.0, 16.0)
    assert binding.restored == [AUX]
    writes = list(ha.writes)
    ha.states["number.hk"] = 0.8
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes == writes
    assert binding.restored == [AUX]


def test_server_lever_values_do_not_retrigger_a_successful_restore(make_store, clock):
    """Hebelseite: nach dem Erfolg steht der Wiederherstellungspunkt auf dem Ursprungswert des Servers; ein vom Kunden
    verstellter Hebel loest beim naechsten Aufruf nichts aus."""
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 18.0}},
        server={"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert store.state.restore_point == {"curve": 0.6, "room_setpoint": 20.0, "heat_limit": 16.0}
    writes = list(ha.writes)
    ha.states.update({"number.hk": 0.8, "number.swu": 19.0})
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert ha.writes == writes
    assert binding.restored == []


# --- Mutationsprobe: halber Schritt beim Ursprungswert, Bereich der Hilfswerte, Zaehlung ---

@pytest.mark.parametrize(("learned", "after"), [
    (18.25, 18.25),  # genau ein halber Schritt (0,5 / 2) neben dem Ursprungswert: gilt als gleich, kein Zuruecksetzen
    (18.5, 18.0),  # ein ganzer Schritt: weicht ab, der Ursprungswert wird geschrieben
])
def test_a_learned_value_differs_from_the_original_only_beyond_half_a_step(make_store, clock, learned, after):
    pipeline, store, ha, binding = _setup(make_store, clock, backup={
        "restore_point": {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": learned},
        "originals": {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0},
    })
    ha.states["number.swu"] = learned
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert store.state.restore_point["heat_limit"] == after
    assert ha.writes == ([] if after == learned else [("number.swu", 18.0)])


def test_server_aux_setpoints_on_the_limits_of_the_room_setpoint_are_accepted(make_store, clock):
    pipeline, store, ha, binding = _setup(
        make_store, clock, backup={"restore_point": {"curve": 0.9}},
        server={"setpoint_comfort": 25.0, "setpoint_setback": 16.0})  # weishaupt_wwp x Heizkoerper: 16-25
    assert pipeline.restore_and_clear(always_restore=True)
    assert binding.restored[-1] == {"setpoint_comfort": 25.0, "setpoint_setback": 16.0}


def test_incomplete_aux_values_block_the_write_of_the_room_setpoint(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    binding.aux = {"mode_select": "Automatik"}
    with pytest.raises(DeviceWriteError) as error:
        pipeline.apply_server_values({"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert error.value.lever == "room_setpoint"
    assert ha.writes == [] and store.state.aux_originals == {}


def test_the_aux_restore_counts_once_after_the_lever_writes(make_store, clock):
    pipeline, store, ha, binding = _setup(make_store, clock)
    pipeline.apply_server_values({"curve": 0.9, "room_setpoint": 22.0, "heat_limit": 16.0})
    assert store.state.lifetime_writes == 3
    assert pipeline.restore_and_clear(always_restore=False) is True
    assert binding.restored == [AUX]
    assert store.state.lifetime_writes == 7  # drei Hebel hin, drei zurueck, die Hilfswerte als ein Aufruf


def test_unreadable_aux_values_log_the_foreign_error_text_only_escaped(make_store, clock, caplog):
    """Der Fehlertext beim Lesen der Hilfswerte aus HA steht nur als Escape im Log."""
    pipeline, _, _, binding = _setup(make_store, clock)
    binding.aux_error = RuntimeError(FREMDTEXT)
    with caplog.at_level(logging.WARNING, logger="smartheat_core.pipeline"):
        pipeline.capture_originals()
    assert (f"Ursprungswerte mode_select, setpoint_comfort, setpoint_setback nicht lesbar, bleiben offen: "
            f"{FREMDTEXT_IM_LOG}") in logzeilen(caplog)


# --- Neu zu merkende Ursprungswerte (Uebergang aus der Schreibsperre): der lokale Kaelteschutz bleibt frei ---

TAG = 24 * 3600


class UnlesbarHa(Ha):
    """Ha, dessen Entities in `unlesbar` beim Lesen scheitern."""

    def __init__(self, unlesbar=()):
        super().__init__()
        self.unlesbar = set(unlesbar)

    def get_state(self, entity_id):
        if entity_id in self.unlesbar:
            raise RuntimeError("nicht lesbar")
        return super().get_state(entity_id)


def _neu_merken(make_store, clock, ha, safety=SAFETY, notify=None, backup=None, beschreibung=None, aux_error=None):
    store = make_store(backup=backup)
    binding = AuxBinding(ha)
    binding.aux_error = aux_error
    if beschreibung is not None:
        binding.description = beschreibung
    pipeline = LeverPipeline(store, binding, safety, clock=clock, notify=notify)
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    erledigt = []
    pipeline.ursprung_neu_merken(lambda: erledigt.append(True))
    return pipeline, store, binding, erledigt


def test_an_unreadable_lever_outside_the_cold_protection_stays_locked_and_the_protection_still_writes(make_store, clock):
    """Die Heizgrenze ist nicht lesbar und gehoert nicht zu den Hebeln des Kaelteschutzes (hier nur die Steigung): ein
    Serverwert darauf scheitert an der Sperre dieses einen Hebels, der Kaelteschutz schreibt seine Steigung trotzdem (S-3)
    und der Marker bleibt offen, bis der Ursprung der Heizgrenze gemerkt ist."""
    nur_steigung = dataclasses.replace(SAFETY, comfort_boost={}, emergency_boost_levers=("curve",))
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha, safety=nur_steigung)
    assert store.state.originals == {"curve": 0.75, "room_setpoint": 20.0}

    with pytest.raises(DeviceWriteError) as error:  # der unlesbare Hebel selbst bleibt gesperrt
        pipeline.apply_server_values({"heat_limit": 17.0})
    assert error.value.lever == "heat_limit"
    assert ha.writes == []

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    assert ha.states["number.hk"] == pipeline.range_of("curve")[1]
    assert erledigt == [], "der Marker faellt erst, wenn auch der unlesbare Hebel gemerkt ist"


def test_a_restart_after_the_cold_protection_wrote_keeps_the_marker_until_every_original_is_taken(make_store, clock):
    """Der Kaelteschutz hat unter der Sperre geschrieben (`hat_geschrieben`): der naechste Neustart verwirft nichts, laesst
    den Marker aber nicht fallen, solange der nicht lesbare Hebel ohne gemerkten Ursprung ist (G-1)."""
    nur_steigung = dataclasses.replace(SAFETY, comfort_boost={}, emergency_boost_levers=("curve",))
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, binding, erledigt = _neu_merken(make_store, clock, ha, safety=nur_steigung)
    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert store.state.hat_geschrieben

    neustart = LeverPipeline(store, binding, nur_steigung, clock=clock)  # derselbe Stand, der Marker steht noch
    spaeter = []
    neustart.ursprung_neu_merken(lambda: spaeter.append(True))
    assert spaeter == [] and erledigt == []
    assert store.state.originals == {"curve": 0.75, "room_setpoint": 20.0}, "nichts verworfen"
    assert store.state.emergency_boost_active
    store.update(emergency_boost_active=False)  # sonst stellte der laufende Boost den Serverwert nur zurueck
    with pytest.raises(DeviceWriteError) as error:  # der unlesbare Hebel bleibt gesperrt
        neustart.apply_server_values({"heat_limit": 17.0})
    assert error.value.lever == "heat_limit"

    ha.unlesbar.clear()
    neustart.capture_originals()
    assert spaeter == [True]
    assert store.state.originals["heat_limit"] == 18.0


def test_the_lock_stops_only_the_locked_lever_of_a_server_answer(make_store, clock):
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha)
    with pytest.raises(DeviceWriteError) as error:
        pipeline.apply_server_values({"curve": 1.0, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert error.value.lever == "heat_limit"
    assert ha.states["number.hk"] == 1.0 and ha.states["number.normal"] == 21.0 and ha.states["number.swu"] == 18.0
    assert erledigt == []


def test_a_restart_after_a_write_with_all_originals_ends_the_marker_at_once(make_store, clock):
    ha = Ha()
    _, store, binding, _ = _neu_merken(make_store, clock, ha)
    store.update(hat_geschrieben=True)
    fertig = []
    LeverPipeline(store, binding, SAFETY, clock=clock).ursprung_neu_merken(lambda: fertig.append(True))
    assert fertig == [True]


def test_the_lock_does_not_use_up_the_start_quota_of_the_cold_protection(make_store, clock):
    ha = UnlesbarHa(unlesbar=("number.hk", "number.swu"))
    pipeline, store, binding, erledigt = _neu_merken(
        make_store, clock, ha, aux_error=RuntimeError("select nicht verfuegbar"))  # kein Hebel schreibbar
    assert erledigt == []
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})
    with pytest.raises(DeviceWriteError):
        pipeline.set_boosts(False, True, kaelteschutz=True)
    assert ha.writes == []
    entry = write_budget.get(store, write_budget.EMERGENCY_START)
    assert write_budget.count_today(entry, write_budget.today()) == 0
    assert write_budget.may_attempt(store, write_budget.EMERGENCY_START, write_budget.START_QUOTA, clock())

    binding.aux_error = None  # sofort der naechste Versuch, ohne Wartezeit
    ha.unlesbar.clear()
    pipeline.capture_originals()
    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert ha.states["number.hk"] == pipeline.range_of("curve")[1]


def test_cold_protection_under_the_lock_writes_the_boost_values_after_it_ends(make_store, clock):
    """Unter der Sperre stehen Flags und zurueckgestellte Hebel ohne eigenes Schreiben im Stand: nach dem Ende gilt
    nichts davon, der Kaelteschutz startet frisch und die Boost-Werte stehen an der Anlage."""
    ha = Ha()
    backup = {"restore_point": {"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0},
              "emergency_boost_active": True, "deferred_levers": ["room_setpoint"]}
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha, backup=backup)
    state = store.state
    assert not state.emergency_boost_active and state.deferred_levers == () and state.restore_point == {}
    assert erledigt == [True], "alle Hebel und Hilfswerte sind lesbar: der Marker faellt"

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    for lever, entity in (("curve", "number.hk"), ("room_setpoint", "number.normal"), ("heat_limit", "number.swu")):
        assert ha.states[entity] == pipeline.range_of(lever)[1], lever
    assert store.state.restore_point == {"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0}
    assert store.state.deferred_levers == ()


def test_a_marker_open_for_more_than_a_day_is_reported_once(make_store, clock):
    gemeldet = []
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, _, _, erledigt = _neu_merken(
        make_store, clock, ha, notify=lambda key, state, meldung: gemeldet.append((key, meldung.code)))
    clock.advance(TAG - 100)
    pipeline.capture_originals()
    assert gemeldet == []
    clock.advance(200)
    pipeline.capture_originals()
    pipeline.capture_originals()
    assert gemeldet == [("ursprung_offen", "meldung.datenfehler_schreiben")]
    assert erledigt == []


def test_an_optional_lever_does_not_hold_the_marker_open(make_store, clock):
    """`optional_restore`-Hebel duerfen im Wiederherstellungspunkt fehlen: ohne gemerkten Ursprung faellt der Marker."""
    beschreibung = dataclasses.replace(WEISHAUPT_MODBUS, optional_restore=("heat_limit",))
    ha = UnlesbarHa(unlesbar=("number.swu",))
    _, _, _, erledigt = _neu_merken(make_store, clock, ha, beschreibung=beschreibung)
    assert erledigt == [True]


def test_a_member_of_a_write_group_without_an_original_keeps_the_whole_group_locked(make_store, clock):
    """Kurve und Heizgrenze gehen als eine Gruppe hinaus (Viessmann setCurve): fehlt dem einen der Ursprung, bleibt auch
    das andere Mitglied gesperrt, und es wird nichts geschrieben; der freie Hebel ausserhalb der Gruppe schreibt."""
    beschreibung = dataclasses.replace(WEISHAUPT_MODBUS, write_groups=(("curve", "heat_limit"),))
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha, beschreibung=beschreibung)
    assert store.state.originals == {"curve": 0.75, "room_setpoint": 20.0}

    with pytest.raises(DeviceWriteError) as error:
        pipeline.apply_server_values({"curve": 1.0, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert error.value.lever == "curve"
    assert ha.writes == [("number.normal", 21.0)], "kein Mitglied der gesperrten Gruppe geschrieben"
    assert ha.states["number.hk"] == 0.75 and ha.states["number.swu"] == 18.0

    with pytest.raises(DeviceWriteError) as error:  # auch das Mitglied allein bleibt gesperrt
        pipeline.apply_server_values({"curve": 1.0})
    assert error.value.lever == "curve"
    assert ha.states["number.hk"] == 0.75
    assert erledigt == []


def test_a_locked_lever_before_a_free_lever_of_a_server_answer_does_not_stop_the_free_one(make_store, clock):
    """Der gesperrte Hebel steht in der Reihenfolge des Hebelsatzes vor dem freien: der freie schreibt trotzdem, der
    Fehler folgt erst am Ende."""
    ha = UnlesbarHa(unlesbar=("number.hk",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha)
    assert "curve" not in store.state.originals

    with pytest.raises(DeviceWriteError) as error:
        pipeline.apply_server_values({"curve": 1.0, "room_setpoint": 21.0, "heat_limit": 17.0})
    assert error.value.lever == "curve"
    assert ha.writes == [("number.normal", 21.0), ("number.swu", 17.0)]
    assert ha.states["number.hk"] == 0.75
    assert erledigt == []


def test_a_write_refused_by_the_lock_uses_up_neither_the_wait_time_nor_the_daily_count(make_store, clock):
    """Ohne prepared_lever: sind alle Hebel des Kaelteschutz-Starts gesperrt, scheitert er an der Sperre, ohne dass
    Wartezeit oder Tageszaehler des Starts laufen; nach dem Ende der Sperre geht der Start sofort."""
    beschreibung = dataclasses.replace(WEISHAUPT_MODBUS, prepared_lever=None)
    ha = UnlesbarHa(unlesbar=("number.hk", "number.normal", "number.swu"))
    pipeline, store, _, _ = _neu_merken(make_store, clock, ha, beschreibung=beschreibung)
    assert "heat_limit" not in store.state.originals
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})  # Start ohne Lesen moeglich

    with pytest.raises(DeviceWriteError) as error:
        pipeline.set_boosts(False, True, kaelteschutz=True)
    assert error.value.lever == "curve"
    assert ha.writes == []
    entry = write_budget.get(store, write_budget.EMERGENCY_START)
    assert write_budget.count_today(entry, write_budget.today()) == 0
    assert write_budget.may_attempt(store, write_budget.EMERGENCY_START, write_budget.START_QUOTA, clock())

    ha.unlesbar.clear()
    pipeline.capture_originals()
    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)
    assert ha.states["number.hk"] == pipeline.range_of("curve")[1]


def test_an_unreadable_heat_limit_does_not_stop_the_cold_protection_with_the_standard_levers(make_store, clock, caplog):
    """Standard-Hebel des Kaelteschutzes (Steigung, Raum-Soll, Heizgrenze), Marker offen, Heizgrenze unlesbar: der
    Kaelteschutz schreibt die freien Hebel, nur die gesperrte Heizgrenze bleibt stehen (S-3)."""
    assert set(SAFETY.emergency_boost_levers) >= {"curve", "room_setpoint", "heat_limit"}
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, erledigt = _neu_merken(make_store, clock, ha)
    assert "heat_limit" not in store.state.originals
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})

    with caplog.at_level("WARNING"):
        assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    assert ha.states["number.hk"] == pipeline.range_of("curve")[1]
    assert ha.states["number.normal"] == pipeline.range_of("room_setpoint")[1]
    assert ha.states["number.swu"] == 18.0
    assert "heat_limit" in caplog.text
    gesperrt = [r for r in caplog.records
                if r.levelname == "WARNING" and "Ursprungswerte noch nicht neu gemerkt" in r.getMessage()]
    assert len(gesperrt) == 1 and "Hebel heat_limit gesperrt" in gesperrt[0].getMessage(), "die Warnung der Sperre selbst"
    assert erledigt == []


def test_the_end_of_the_cold_protection_restores_the_free_levers_when_the_point_holds_a_locked_one(make_store, clock):
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, _ = _neu_merken(make_store, clock, ha)
    store.update(restore_point={"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0}, emergency_boost_active=True)

    assert pipeline.restore_and_clear(True) is True

    assert ha.states["number.hk"] == 0.75 and ha.states["number.normal"] == 20.0
    assert ha.states["number.swu"] == 18.0
    assert store.state.restore_point["heat_limit"] == 17.0, "der Eintrag des gesperrten Hebels bleibt fuer einen Versuch"
    assert not store.state.emergency_boost_active


def test_a_locked_lever_with_a_server_original_keeps_its_restore_point_entry(make_store, clock):
    """Der Server nennt einen Ursprungswert fuer den gesperrten Hebel: geschrieben wird er nicht, der Eintrag im
    Wiederherstellungspunkt darf deshalb nicht auf den Ursprungswert springen."""
    ha = UnlesbarHa(unlesbar=("number.swu",))
    store = make_store()
    binding = AuxBinding(ha)
    pipeline = LeverPipeline(store, binding, SAFETY, clock=clock, server_originals=lambda: {"heat_limit": 18.0})
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    pipeline.ursprung_neu_merken(lambda: None)
    store.update(restore_point={"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0}, emergency_boost_active=True)

    assert pipeline.restore_and_clear(True) is True

    assert ha.states["number.swu"] == 18.0 and ha.states["number.hk"] == 0.75
    assert store.state.restore_point["heat_limit"] == 17.0


def test_a_start_with_every_lever_locked_fails_and_uses_up_no_quota(make_store, clock):
    ha = UnlesbarHa(unlesbar=("number.hk", "number.swu"))
    pipeline, store, _, _ = _neu_merken(make_store, clock, ha, aux_error=RuntimeError("select nicht verfuegbar"))
    assert store.state.originals == {"room_setpoint": 20.0}, "ohne Hilfswerte ist auch das Raum-Soll gesperrt"
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})

    with pytest.raises(DeviceWriteError):
        pipeline.set_boosts(False, True, kaelteschutz=True)

    assert ha.writes == []
    entry = write_budget.get(store, write_budget.EMERGENCY_START)
    assert write_budget.count_today(entry, write_budget.today()) == 0
    assert write_budget.may_attempt(store, write_budget.EMERGENCY_START, write_budget.START_QUOTA, clock())


def test_the_aux_restore_refused_by_the_lock_does_not_use_up_the_restore_quota(make_store, clock):
    """Ohne Wiederherstellungspunkt und ohne Ursprungswert geht nur die Hilfswert-Rueckstellung hinaus; ihre Sperre
    (erster Hebel des Hebelsatzes ohne gemerkten Ursprung) lehnt vor dem Versuch ab: das Kontingent der
    Wiederherstellung bleibt leer."""
    ha = UnlesbarHa(unlesbar=("number.hk", "number.normal", "number.swu"))
    pipeline, store, binding, _ = _neu_merken(make_store, clock, ha)
    assert store.state.originals == {} and store.state.restore_point == {} and store.state.aux_originals

    assert pipeline.restore_and_clear(True) is False

    assert binding.restored == []
    assert write_budget.get(store, write_budget.RESTORE) is None
    assert write_budget.may_attempt(store, write_budget.RESTORE, write_budget.RETURN_STAIRCASE, clock())


def test_the_aux_restore_checks_the_lock_of_the_lever_it_writes_not_of_the_first_lever_of_the_set(make_store, clock):
    """Die Steigung ist gesperrt (kein gemerkter Ursprung), steht aber nicht im Wiederherstellungspunkt: die
    Rueckstellung der Hilfswerte prueft die Sperre des ersten geschriebenen Hebels (Raum-Soll), nicht die des ersten Hebels des
    Hebelsatzes; Hebel und Hilfswerte gehen hinaus."""
    ha = UnlesbarHa(unlesbar=("number.hk",))
    pipeline, store, binding, _ = _neu_merken(make_store, clock, ha)
    assert "curve" not in store.state.originals and store.state.aux_originals
    store.update(restore_point={"room_setpoint": 19.0, "heat_limit": 17.0}, emergency_boost_active=True)
    ha.states["number.normal"], ha.states["number.swu"] = 22.0, 22.0  # der Boost stand darauf

    assert pipeline.restore_and_clear(True) is True

    assert ha.states["number.normal"] == 20.0 and ha.states["number.swu"] == 18.0  # die gemerkten Ursprungswerte
    assert ha.states["number.hk"] == 0.75
    assert binding.restored, "die Hilfswerte wurden zurueckgestellt"


def _neustart_im_kaelteschutz(make_store, clock, originals, aux_error=None, ha=None, laeuft=True, live=None):
    """Der Kaelteschutz hat unter der Sperre geschrieben (Merker `hat_geschrieben`), die Anlage steht auf den Maximalwerten,
    der Wiederherstellungspunkt kennt alle drei Hebel; `originals` sind die schon gemerkten Ursprungswerte. Dann startet
    der Prozess neu und der Marker wird neu gesetzt (`laeuft=False`: der Kaelteschutz ist schon beendet, die Anlage steht
    auf den gelernten Werten; `live` setzt einzelne Hebel davon abweichend)."""
    ha = Ha() if ha is None else ha
    erster, store, binding, _ = _neu_merken(make_store, clock, ha, aux_error=aux_error)
    store.update(
        originals=originals, restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0},
        emergency_boost_active=laeuft, hat_geschrieben=True,
    )
    punkt = store.state.restore_point
    for lever, entity in (("curve", "number.hk"), ("room_setpoint", "number.normal"), ("heat_limit", "number.swu")):
        # laeuft: die Anlage steht auf dem Boost-Wert; sonst schrieb das Boost-Ende den gelernten Wert (den Punkt)
        ha.states[entity] = erster.range_of(lever)[1] if laeuft else (live or {}).get(lever, punkt[lever])
    neustart = LeverPipeline(store, binding, SAFETY, clock=clock)
    erledigt = []
    neustart.ursprung_neu_merken(lambda: erledigt.append(True))
    return neustart, store, ha, erledigt


@pytest.mark.parametrize("aux_error", [None, RuntimeError("select nicht verfuegbar")], ids=["marker_faellt", "marker_offen"])
def test_a_restart_in_the_cold_protection_never_takes_the_boost_value_as_the_original(make_store, clock, aux_error):
    """Heizgrenze ohne gemerkten Ursprung, aber mit Eintrag im Wiederherstellungspunkt und laufendem Boost: der Live-Wert
    ist der Boost-Wert. Der Hebel gilt als `Ursprung unbekannt` (nicht gesperrt, nicht aus dem Live-Wert gemerkt): das Ende
    stellt ihn auf den gelernten Wert, und auch danach wird der Boost-Wert nie zum Ursprung."""
    neustart, store, ha, _ = _neustart_im_kaelteschutz(
        make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, aux_error=aux_error)

    assert neustart.restore_and_clear(True) is True

    assert ha.states["number.swu"] == 18.0, "die Heizgrenze steht nicht dauerhaft auf dem Maximum"
    assert ha.states["number.hk"] == 0.75
    if aux_error is None:  # sonst ist das Raum-Soll (prepared_lever) ohne gemerkte Hilfswerte ohnehin gesperrt
        assert ha.states["number.normal"] == 20.0
    assert not store.state.emergency_boost_active
    neustart.capture_originals()
    assert "heat_limit" not in store.state.originals


def test_a_restart_in_the_cold_protection_with_every_boost_lever_unknown_still_ends_it(make_store, clock):
    """Kein Hebel hat einen Ursprung: ohne die Fuehrung als `unbekannt` waeren alle gesperrt und der Kaelteschutz endete nie."""
    neustart, store, ha, _ = _neustart_im_kaelteschutz(make_store, clock, {})

    assert neustart.restore_and_clear(True) is True

    assert not store.state.emergency_boost_active
    assert (ha.states["number.hk"], ha.states["number.normal"], ha.states["number.swu"]) == (0.75, 20.0, 18.0)
    assert store.state.originals == {}


def test_the_sign_off_names_the_locked_levers_it_could_not_restore(make_store, clock, caplog):
    """Abmelden: ein gesperrter Hebel mit Ursprungswert des Servers wird nicht geschrieben; das Abmelden endet trotzdem
    (True), der Hebel steht aber mit Namen im Log und in der Kundenmeldung."""
    ha = UnlesbarHa(unlesbar=("number.swu",))
    store = make_store()
    gemeldet = []
    pipeline = LeverPipeline(store, AuxBinding(ha), SAFETY, clock=clock, server_originals=lambda: {"heat_limit": 18.0},
                             notify=lambda key, state, meldung: gemeldet.append((key, meldung)))
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    pipeline.ursprung_neu_merken(lambda: None)
    store.update(restore_point={"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0}, emergency_boost_active=True)

    with caplog.at_level("WARNING"):
        assert pipeline.restore_and_clear(True) is True

    zeilen = [r for r in caplog.records if r.levelname == "WARNING" and "nicht zurueckgestellt" in r.getMessage()]
    assert len(zeilen) == 1 and "heat_limit" in zeilen[0].getMessage()
    assert len(gemeldet) == 1
    meldung = gemeldet[0][1]
    assert meldung.code == "meldung.abmeldung_wert_gelernt"
    assert WEISHAUPT_MODBUS.labels["heat_limit"] in meldung.params["werte"] and "18" in meldung.params["werte"]
    assert WEISHAUPT_MODBUS.labels["curve"] not in meldung.params["werte"], "nur der uebersprungene Hebel"


def test_the_sign_off_without_a_skipped_lever_reports_nothing(make_store, clock, caplog):
    gemeldet = []
    store = make_store()
    pipeline = LeverPipeline(store, AuxBinding(Ha()), SAFETY, clock=clock,
                             notify=lambda key, state, meldung: gemeldet.append(key))
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    pipeline.capture_originals()
    store.update(restore_point={"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0}, emergency_boost_active=True)
    with caplog.at_level("WARNING"):
        assert pipeline.restore_and_clear(True) is True
    assert gemeldet == [] and "nicht zurueckgestellt" not in caplog.text


def test_an_unreadable_heat_limit_in_a_write_group_leaves_the_room_setpoint_to_the_cold_protection(make_store, clock):
    """Kurve und Heizgrenze gehen als Gruppe hinaus: die unlesbare Heizgrenze sperrt die Gruppe, das Raum-Soll
    ausserhalb schreibt, und der Start gilt als erfolgt."""
    beschreibung = dataclasses.replace(WEISHAUPT_MODBUS, write_groups=(("curve", "heat_limit"),))
    ha = UnlesbarHa(unlesbar=("number.swu",))
    pipeline, store, _, _ = _neu_merken(make_store, clock, ha, beschreibung=beschreibung)
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})

    assert pipeline.set_boosts(False, True, kaelteschutz=True) == (False, True)

    assert ha.writes == [("number.normal", pipeline.range_of("room_setpoint")[1])]
    assert ha.states["number.hk"] == 0.75 and ha.states["number.swu"] == 18.0
    assert store.state.emergency_boost_active


def test_a_restart_in_the_cold_protection_with_an_unknown_lever_completes_the_marker(make_store, clock):
    """Der Hebel `Ursprung unbekannt` haelt den Marker nicht offen: sonst meldete er nach 24 h eine Stoerung, die nur
    das Boost-Ende loest."""
    _, store, _, erledigt = _neustart_im_kaelteschutz(make_store, clock, {"curve": 0.75, "room_setpoint": 20.0})

    assert erledigt == [True]
    assert "heat_limit" not in store.state.originals


def test_a_restart_after_the_cold_protection_ended_never_takes_the_learned_value_as_the_original(make_store, clock):
    """Das Boost-Ende hat den gelernten Wert geschrieben (der Punkt) und der Marker blieb offen: der Live-Wert ist ein
    gelernter, kein Ursprung. Der Hebel gilt als `Ursprung unbekannt`, auch ohne laufenden Boost, und das Abmelden
    meldet ihn, statt ihn still als Ursprung zu fuehren."""
    ha = Ha()
    neustart, store, _, erledigt = _neustart_im_kaelteschutz(
        make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, ha=ha, laeuft=False)

    assert ha.states["number.swu"] == store.state.restore_point["heat_limit"]
    assert "heat_limit" not in store.state.originals
    assert erledigt == [True], "der Hebel `unbekannt` haelt den Marker nicht offen"
    neustart.capture_originals()
    assert "heat_limit" not in store.state.originals


def test_a_restart_after_the_cold_protection_ended_takes_a_changed_live_value_as_the_original(make_store, clock):
    """Hat jemand den Hebel nach dem Boost-Ende von Hand verstellt, ist der Live-Wert nicht der gelernte: er wird
    Ursprung (der Kunde hat ihn gesetzt)."""
    ha = Ha()
    _, store, _, _ = _neustart_im_kaelteschutz(
        make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, ha=ha, laeuft=False,
        live={"heat_limit": 12.0})

    assert store.state.originals["heat_limit"] == 12.0


@pytest.mark.parametrize("abstand, gelernt", [
    (0.0, True), (0.25, True), (-0.25, True),  # bis genau die halbe Schrittweite (0,5): noch der gelernte Wert
    (0.375, False), (-0.375, False), (0.5, False),  # darueber hat der Kunde den Hebel verstellt: Ursprung
])
def test_a_restart_after_the_cold_protection_ended_tolerates_exactly_half_a_step(make_store, clock, abstand, gelernt):
    """Die Toleranz um den Wiederherstellungspunkt ist die halbe Schrittweite, der Rand gehoert dazu (die Werte sind
    in Binaerdarstellung exakt)."""
    _, store, _, _ = _neustart_im_kaelteschutz(
        make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, laeuft=False,
        live={"heat_limit": 18.0 + abstand})

    assert ("heat_limit" not in store.state.originals) is gelernt
    if not gelernt:
        assert store.state.originals["heat_limit"] == 18.0 + abstand


def test_a_restart_after_the_cold_protection_ended_with_an_unreadable_lever_does_not_call_it_learned(make_store, clock):
    """Nicht lesbar zaehlt nicht als gelernter Wert: der Hebel wird nicht als `Ursprung unbekannt` gefuehrt (er bleibt
    ohnehin gesperrt, weil er nicht zu lesen ist)."""
    ha = UnlesbarHa(unlesbar=("number.swu",))
    _, store, _, erledigt = _neustart_im_kaelteschutz(
        make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, ha=ha, laeuft=False)

    assert "heat_limit" not in store.state.originals
    assert erledigt == [], "der nicht lesbare Hebel haelt den Marker offen (wie vorher), er gilt nicht als unbekannt"


@pytest.mark.parametrize("lever, bekannt", [
    ("room_setpoint", {"curve": 0.75, "heat_limit": 18.0}),  # die Anlage liefert keinen Sollwert (Lesen gibt None)
    ("heat_limit", {"curve": 0.75, "room_setpoint": 20.0}),  # kein endlicher Wert
])
def test_a_restart_after_the_cold_protection_ended_with_no_usable_live_value_does_not_call_it_learned(
        make_store, clock, lever, bekannt):
    """Ohne brauchbaren Live-Wert laesst sich nicht sagen, dass der Hebel auf dem gelernten Wert steht: er gilt nicht als
    `Ursprung unbekannt` (der Marker bleibt offen, bis der Hebel lesbar ist)."""
    _, store, _, erledigt = _neustart_im_kaelteschutz(
        make_store, clock, bekannt, laeuft=False, live={lever: float("nan")})

    assert lever not in store.state.originals
    assert erledigt == []


def test_a_new_marker_without_a_boost_forgets_the_unknown_levers_of_the_old_one(make_store, clock):
    """Wer nach einem zweiten Neu-Merken (Marker ohne Schreiben davor) einen Hebel nicht lesen kann, bleibt gesperrt: die
    `Ursprung unbekannt`-Fuehrung des ersten Merkens gilt nicht weiter."""
    ha = UnlesbarHa()
    neustart, store, _, _ = _neustart_im_kaelteschutz(make_store, clock, {"curve": 0.75, "room_setpoint": 20.0}, ha=ha)
    ha.unlesbar.add("number.swu")
    store.update(hat_geschrieben=False)
    neustart.ursprung_neu_merken(lambda: None)
    store.update(restore_point={"curve": 0.75, "room_setpoint": 20.0, "heat_limit": 18.0})
    ha.writes.clear()

    neustart.set_boosts(False, True, kaelteschutz=True)

    assert "number.swu" not in [entity for entity, _ in ha.writes]
    assert ha.writes, "die uebrigen Hebel des Kaelteschutzes schreiben"


def _abmelden_mit_gesperrtem_hebel(make_store, clock, wert, abschluss):
    """Die Heizgrenze ist unlesbar und hat nur einen Ursprungswert des Servers: sie bleibt beim Zurueckstellen gesperrt."""
    ha = UnlesbarHa(unlesbar=("number.swu",))
    store = make_store()
    gemeldet = []
    pipeline = LeverPipeline(store, AuxBinding(ha), SAFETY, clock=clock, server_originals=lambda: {"heat_limit": wert},
                             notify=lambda key, state, meldung: gemeldet.append(meldung))
    clock.advance(WEISHAUPT_MODBUS.settle_seconds + 1)
    pipeline.ursprung_neu_merken(lambda: None)
    store.update(restore_point={"curve": 0.5, "room_setpoint": 19.0, "heat_limit": 17.0}, boost_active=True)
    assert abschluss(pipeline) is True
    return gemeldet


def test_the_sign_off_names_the_value_of_a_locked_lever_with_a_decimal_comma(make_store, clock):
    gemeldet = _abmelden_mit_gesperrtem_hebel(make_store, clock, 17.5, lambda p: p.restore_and_clear(True))

    assert len(gemeldet) == 1 and "17,5" in gemeldet[0].params["werte"]


def test_a_pause_reports_nothing_about_a_locked_lever(make_store, clock, caplog):
    """Eine Pause leert nichts: der Hebel behaelt seinen Ursprungswert fuer den naechsten Versuch, kein Hinweis."""
    with caplog.at_level("WARNING"):
        gemeldet = _abmelden_mit_gesperrtem_hebel(make_store, clock, 18.0, lambda p: p.restore_for_pause())

    assert gemeldet == [] and "nicht zurueckgestellt" not in caplog.text
