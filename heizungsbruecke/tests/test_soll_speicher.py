import json
import os
import stat
from datetime import datetime

import pytest

from smartheat_device import wire
from smartheat_runtime.soll_speicher import (
    BEDIENBEREICH_MAX,
    BEDIENBEREICH_MIN,
    BEDIENBEREICH_STEP,
    ECHO_WINDOW_SECONDS,
    MAX_NACHSCHREIBEN,
    PENDING_SECONDS,
    SOURCE_LOKAL,
    SOURCE_PORTAL,
    SOURCE_THERMOSTAT,
    TargetStore,
    is_valid_portal_target,
)


@pytest.mark.parametrize(("value", "ok"), [
    (15.0, True), (25.0, True), (21.5, True), (14.5, False), (25.5, False), (21.3, False), (True, False),
    (float("nan"), False), ("21", False),
])
def test_portal_range_and_step(value, ok):
    assert is_valid_portal_target(value) is ok


def _store(tmp_path, clock, start=20.0, changes=None):
    return TargetStore(tmp_path / "runtime" / "room_target.json", start, clock, lambda: "2026-01-15T08:00:00+01:00",
                       on_change=(lambda: changes.append(1)) if changes is not None else None)


def test_start_value_is_written_once(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert (store.value, store.source) == (20.0, SOURCE_PORTAL)
    assert json.loads((tmp_path / "runtime" / "room_target.json").read_text())["value"] == 20.0
    assert _store(tmp_path, clock, start=22.0).value == 20.0  # vorhandener Wert gilt


@pytest.mark.parametrize("huge", [10**400, -10**400], ids=["gross-positiv", "gross-negativ"])
def test_stored_value_beyond_float_range_falls_back_to_the_start_value(tmp_path, clock, huge):
    # die Datei ist JSON: eine riesige Ganzzahl ist ein unbrauchbarer Wert, kein Absturz beim Start
    path = tmp_path / "runtime" / "room_target.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"value": huge, "source": "portal"}))

    assert _store(tmp_path, clock, start=20.0).value == 20.0


def test_last_set_value_wins(tmp_path, clock):
    changes = []
    store = _store(tmp_path, clock, changes=changes)
    assert store.apply_portal(22.0)
    clock.advance(61)
    assert store.apply_thermostat(19.0)
    assert (store.value, store.source) == (19.0, SOURCE_THERMOSTAT)
    assert store.apply_portal(21.0)
    assert len(changes) == 3


def test_portal_values_outside_the_range_are_rejected(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert not store.apply_portal(26.0)
    assert not store.apply_portal(20.3)
    assert store.value == 20.0


def test_echo_window_and_thermostat_rounding(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(21.5)
    store.note_own_write()
    clock.advance(30)
    assert not store.apply_thermostat(21.5)   # Echo
    assert not store.apply_thermostat(21.0)   # im Fenster: auch ein abweichender Wert ist Echo
    clock.advance(31)
    assert store.apply_thermostat(21.0)       # danach: Thermostat rundet anders, sein Wert gilt
    assert store.value == 21.0


def test_thermostat_report_of_the_current_value_is_a_no_op(tmp_path, clock):
    changes = []
    store = _store(tmp_path, clock, changes=changes)
    assert store.apply_portal(21.5)
    store.note_own_write()
    clock.advance(61)
    assert not store.apply_thermostat(21.5)  # Echo nach dem Fenster: kein Wechsel der Quelle, keine Meldung
    assert (store.value, store.source, len(changes)) == (21.5, SOURCE_PORTAL, 1)


def test_thermostat_plausibility_without_clamp(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.apply_thermostat(30.0)        # ausserhalb 15-25, aber plausibel: gilt (kein Clamp)
    assert not store.apply_thermostat(36.0)    # unplausibel: verworfen
    assert store.value == 30.0


def test_late_report_of_the_old_value_does_not_overwrite_the_portal_target(tmp_path, clock):
    store = _store(tmp_path, clock)            # Start 20.0
    assert store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(300)                         # weit hinter dem Echo-Fenster
    assert not store.apply_thermostat(20.0)    # verspaetete Meldung des alten Werts
    assert (store.value, store.source) == (22.0, SOURCE_PORTAL)
    assert not store.apply_thermostat(22.0)    # Bestaetigung schliesst den offenen Befehl
    assert store.apply_thermostat(20.0)        # danach ist 20 eine echte Eingabe am Thermostat
    assert (store.value, store.source) == (20.0, SOURCE_THERMOSTAT)


def test_user_turning_the_knob_while_a_write_is_pending_wins(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(120)
    assert store.apply_thermostat(19.0)        # weder alt noch geschrieben: Nutzereingabe
    assert (store.value, store.source) == (19.0, SOURCE_THERMOSTAT)
    assert store.apply_thermostat(20.0)        # offener Befehl ist erledigt, 20 ist wieder eine Eingabe


def test_unconfirmed_write_expires(tmp_path, clock, caplog):
    store = _store(tmp_path, clock)
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(PENDING_SECONDS + 1)
    assert store.apply_thermostat(19.0)        # nie bestaetigt, weder alt noch geschrieben: Thermostat gilt, mit Warnung
    assert "nicht bestaetigt" in caplog.text
    assert (store.value, store.source) == (19.0, SOURCE_THERMOSTAT)


@pytest.mark.parametrize("inhalt", ["{kaputt", "[]", '{"temp": 99.0}', '{"temp": "warm"}', '{"temp": null}'])
def test_a_broken_remembered_display_file_means_no_remembered_display(tmp_path, clock, inhalt):
    store = _store(tmp_path, clock)
    store.anzeige_merken(19.0)
    (tmp_path / "runtime" / "room_target.angezeigt.json").write_text(inhalt)
    neu = _store(tmp_path, clock)  # kein Absturz; 19 ist nun eine Eingabe, nicht die gemerkte Anzeige
    assert neu.apply_thermostat(19.0) and neu.value == 19.0


def test_the_remembered_display_survives_a_restart(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.anzeige_merken(19.0)
    assert not _store(tmp_path, clock).apply_thermostat(19.0)  # Gegenprobe: heile Datei, die Anzeige ist keine Eingabe


def test_report_of_the_written_value_after_expiry_changes_nothing(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(PENDING_SECONDS + 1)
    assert not store.apply_thermostat(22.0)    # Wiederholung des geltenden Solls: keine Aenderung, Quelle bleibt
    assert (store.value, store.source) == (22.0, SOURCE_PORTAL)


def test_confirmation_inside_the_echo_window_closes_the_open_write(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(2)
    assert not store.apply_thermostat(22.0)    # Bestaetigung als Echo verworfen, schliesst aber den Befehl
    clock.advance(600)
    assert store.apply_thermostat(20.0)        # Nutzer dreht zurueck auf den alten Wert: echte Eingabe
    assert (store.value, store.source) == (20.0, SOURCE_THERMOSTAT)


def test_two_portal_writes_before_confirmation_keep_every_stale_value(tmp_path, clock):
    store = _store(tmp_path, clock)            # Thermostat zeigt 20
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(120)
    store.apply_portal(23.0)
    store.note_own_write()
    clock.advance(300)
    assert not store.apply_thermostat(20.0)    # urspruenglicher Altwert: verspaetet
    assert not store.apply_thermostat(22.0)    # erster, nie bestaetigter Schreibwert: ebenfalls veraltet
    assert (store.value, store.source) == (23.0, SOURCE_PORTAL)
    assert store.apply_thermostat(21.0)        # alles andere ist Nutzereingabe
    assert (store.value, store.source) == (21.0, SOURCE_THERMOSTAT)


def test_a_limited_wish_keeps_the_thermostat_as_source(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.apply_thermostat(14.0)
    assert store.begrenzen(15.0) and (store.value, store.source) == (15.0, SOURCE_THERMOSTAT)
    assert not store.begrenzen(15.0)


def test_bedienbereich_gleich_dem_vertrag():
    """Der Bedienbereich der Laufzeit ist der des Vertrags (smartheat_device.wire); documents.py prueft mit
    derselben Funktion, es gibt keine zweite Kopie mehr."""
    assert (wire.RAUM_SOLL_MIN, wire.RAUM_SOLL_MAX, wire.RAUM_SOLL_STEP) == (
        BEDIENBEREICH_MIN, BEDIENBEREICH_MAX, BEDIENBEREICH_STEP)


def test_lokal_applies_at_once_without_echo_check(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.note_own_write()  # Echo-Fenster offen: eine lokale Eingabe stammt nicht von der Soll-Quelle
    assert store.apply_lokal(22.5)
    assert (store.value, store.source) == (22.5, SOURCE_LOKAL)
    assert not store.apply_lokal(22.5)  # keine Aenderung
    assert not store.apply_lokal(40.0) and not store.apply_lokal(True) and store.value == 22.5
    assert _store(tmp_path, clock, start=19.0).source == SOURCE_LOKAL  # die Quelle lokal wird wieder gelesen


def test_room_target_file_is_world_readable_and_not_a_symlink_target(tmp_path, clock):
    store = _store(tmp_path, clock)
    path = tmp_path / "runtime" / "room_target.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    (tmp_path / "runtime" / "room_target.json.tmp").symlink_to(tmp_path / "ziel")  # untergeschobener Symlink
    store.apply_portal(23.0)
    assert not (tmp_path / "ziel").exists() and json.loads(path.read_text())["value"] == 23.0
    assert not os.path.islink(path)


def test_echo_rest_counts_down_the_window_after_an_own_write(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.echo_rest() == 0.0
    store.note_own_write()
    clock.advance(20)
    assert store.echo_rest() == ECHO_WINDOW_SECONDS - 20
    clock.advance(41)
    assert store.echo_rest() == 0.0


def test_portal_confirming_the_same_value_keeps_the_source(tmp_path, clock):
    """Bestaetigt der Server mit apply_portal den geltenden Wert, bleibt die Soll-Quelle;
    nur ein anderer Wert setzt sie auf portal."""
    changes = []
    store = _store(tmp_path, clock, changes=changes)
    assert store.apply_thermostat(21.5)
    assert (store.source, len(changes)) == (SOURCE_THERMOSTAT, 1)

    assert not store.apply_portal(21.5)        # derselbe Wert: keine Aenderung, kein Rueckruf
    assert (store.value, store.source, len(changes)) == (21.5, SOURCE_THERMOSTAT, 1)
    assert json.loads((tmp_path / "runtime" / "room_target.json").read_text())["source"] == SOURCE_THERMOSTAT

    assert store.apply_portal(22.0)            # anderer Wert: die Bedienung des Servers gilt
    assert (store.value, store.source, len(changes)) == (22.0, SOURCE_PORTAL, 2)


def test_portal_confirming_a_local_wish_keeps_the_source_lokal(tmp_path, clock):
    changes = []
    store = _store(tmp_path, clock, changes=changes)
    assert store.apply_lokal(22.5)
    assert (store.source, len(changes)) == (SOURCE_LOKAL, 1)

    assert not store.apply_portal(22.5)        # derselbe Wert: keine Aenderung, kein Rueckruf
    assert (store.value, store.source, len(changes)) == (22.5, SOURCE_LOKAL, 1)
    assert json.loads((tmp_path / "runtime" / "room_target.json").read_text())["source"] == SOURCE_LOKAL

    assert store.apply_portal(23.0)            # anderer Wert: die Bedienung des Servers gilt
    assert (store.value, store.source, len(changes)) == (23.0, SOURCE_PORTAL, 2)


def _wunsch_datei(tmp_path, inhalt) -> "os.PathLike":
    pfad = tmp_path / "room_target.json"
    pfad.write_text(inhalt if isinstance(inhalt, str) else json.dumps(inhalt))
    return pfad


@pytest.mark.parametrize("quelle", [SOURCE_PORTAL, SOURCE_LOKAL, SOURCE_THERMOSTAT])
def test_gespeicherter_wunsch_liefert_den_gemerkten_wert(tmp_path, quelle):
    from smartheat_runtime.soll_speicher import gespeicherter_wunsch

    pfad = _wunsch_datei(tmp_path, {"value": 21.5, "source": quelle, "ts": "x"})
    assert gespeicherter_wunsch(pfad) == 21.5


@pytest.mark.parametrize("inhalt", [
    {"value": 3.0, "source": SOURCE_PORTAL}, {"value": 99.0, "source": SOURCE_PORTAL},
    {"value": "21", "source": SOURCE_PORTAL}, {"value": None, "source": SOURCE_PORTAL},
    {"value": 21.0, "source": "fremd"}, {"value": 21.0}, [], "{kaputt",
])
def test_gespeicherter_wunsch_verwirft_unbrauchbares(tmp_path, inhalt):
    from smartheat_runtime.soll_speicher import gespeicherter_wunsch

    assert gespeicherter_wunsch(_wunsch_datei(tmp_path, inhalt)) is None


def test_gespeicherter_wunsch_ohne_datei_legt_keine_an(tmp_path):
    from smartheat_runtime.soll_speicher import gespeicherter_wunsch

    pfad = tmp_path / "unter" / "room_target.json"
    assert gespeicherter_wunsch(pfad) is None
    assert not pfad.exists() and not pfad.parent.exists()


# --- Fristen genau an der Grenze, Rueckgaben als Wahrheitswert ---------------------------------------------------

def test_das_echo_fenster_dauert_sechzig_sekunden_und_endet_genau_dann(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(22.0)
    store.note_own_write()
    assert store.echo_rest() == 60

    clock.advance(59.9)
    assert store.apply_thermostat(19.0) is False  # noch im Echo-Fenster
    assert store.value == 22.0

    clock.advance(0.1)  # genau 60 Sekunden: das Fenster ist zu
    assert store.echo_rest() == 0.0
    assert store.apply_thermostat(19.0) is True and store.value == 19.0


def test_ein_offener_befehl_verfaellt_nach_dreissig_minuten_genau(tmp_path, clock):
    store = _store(tmp_path, clock)  # Thermostat zeigt 20
    store.apply_portal(22.0)
    store.note_own_write()

    clock.advance(1799)
    assert store.apply_thermostat(20.0) is False  # alter Wert, Befehl noch offen

    clock.advance(1)  # genau 1800 Sekunden: der Befehl ist verfallen, der alte Wert ist kein Wunsch, er wird neu geschrieben
    assert store.apply_thermostat(20.0) is False
    assert store.nachschreiben_nehmen() == (22.0, 20.0)
    assert (store.value, store.source) == (22.0, SOURCE_PORTAL)


def test_ein_zweiter_befehl_nach_genau_dreissig_minuten_erbt_die_alten_werte_nicht(tmp_path, clock):
    store = _store(tmp_path, clock)  # Thermostat zeigt 20
    store.apply_portal(22.0)
    store.note_own_write()
    clock.advance(1800)  # der erste Befehl ist verfallen
    store.apply_portal(23.0)
    store.note_own_write()
    clock.advance(300)

    assert store.apply_thermostat(20.0) is True  # kein alter Wert mehr, sondern eine Eingabe am Thermostat
    assert (store.value, store.source) == (20.0, SOURCE_THERMOSTAT)


def _leerstand_schreibung(tmp_path, clock):
    """Wunsch 22, das Thermostat zeigt 19, im Leerstand wird 16 geschrieben: der Wunsch ist ein altes Soll des Befehls,
    aber nicht das, was das Thermostat vorher zeigte."""
    store = _store(tmp_path, clock, start=22.0)
    store.anzeige_merken(19.0)
    store.note_own_write(geschrieben=16.0)
    return store


def test_nach_der_frist_ist_ein_drehen_auf_den_wunsch_eine_eingabe_nicht_der_verlorene_befehl(tmp_path, clock):
    store = _leerstand_schreibung(tmp_path, clock)
    clock.advance(PENDING_SECONDS + 1)
    assert store.thermostat_pruefen(22.0, angezeigt=16.0) == 22.0
    assert store.nachschreiben_nehmen() is None


def test_nach_der_frist_bleibt_die_alte_anzeige_ein_verlorener_befehl(tmp_path, clock):
    store = _leerstand_schreibung(tmp_path, clock)
    clock.advance(PENDING_SECONDS + 1)
    assert store.thermostat_pruefen(19.0, angezeigt=16.0) is None
    assert store.nachschreiben_nehmen() == (16.0, 19.0)


def test_eine_abweichende_meldung_in_der_frist_macht_die_alte_anzeige_danach_zur_eingabe(tmp_path, clock):
    store = _leerstand_schreibung(tmp_path, clock)
    clock.advance(120)  # Echo-Fenster vorbei
    assert store.thermostat_pruefen(22.0, angezeigt=16.0) is None  # der Wunsch in der Frist: alter Wert des Befehls
    clock.advance(PENDING_SECONDS)
    assert store.thermostat_pruefen(19.0, angezeigt=16.0) == 19.0  # das Thermostat hat sich inzwischen bewegt
    assert store.nachschreiben_nehmen() is None


def _verlorene_befehle(store, clock, wert, n):
    """n verlorene Befehle in Folge: nach der Frist meldet das Thermostat weiter 20, der Aufrufer schreibt erneut."""
    for _ in range(n):
        clock.advance(PENDING_SECONDS + 1)
        assert store.thermostat_pruefen(20.0) is None
        assert store.nachschreiben_nehmen() == (wert, 20.0)
        store.note_own_write(veraltet=20.0, geschrieben=wert, wiederholung=True)


def test_nach_der_letzten_wiederholung_gilt_die_meldung_als_eingabe(tmp_path, clock):
    store = _store(tmp_path, clock)  # Thermostat zeigt 20
    store.apply_portal(22.0)
    store.note_own_write()
    _verlorene_befehle(store, clock, 22.0, MAX_NACHSCHREIBEN)
    clock.advance(PENDING_SECONDS + 1)
    assert store.thermostat_pruefen(20.0) == 20.0
    assert store.nachschreiben_nehmen() is None


def test_ein_neuer_eigener_befehl_bekommt_alle_wiederholungen_wieder(tmp_path, clock):
    store = _store(tmp_path, clock)  # Thermostat zeigt 20
    store.apply_portal(22.0)
    store.note_own_write()
    _verlorene_befehle(store, clock, 22.0, MAX_NACHSCHREIBEN)
    clock.advance(PENDING_SECONDS + 1)
    store.apply_portal(23.0)
    store.note_own_write(veraltet=20.0)  # ein neuer Befehl, keine Wiederholung
    _verlorene_befehle(store, clock, 23.0, MAX_NACHSCHREIBEN)


def test_die_rueckgaben_der_eingaenge_sind_wahrheitswerte(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.apply_portal(21.3) is False  # nicht im Raster
    assert store.apply_portal(20.0) is False  # geltendes Soll
    assert store.apply_lokal(40.0) is False
    assert store.begrenzen(20.0) is False  # keine Aenderung

    store.apply_portal(22.0)
    store.note_own_write()
    assert store.apply_thermostat(19.0) is False  # Echo-Fenster

    clock.advance(120)
    assert store.apply_thermostat(40.0) is False  # unplausibel
    assert store.apply_thermostat(22.0) is False  # Bestaetigung des Schreibwerts
    store.apply_portal(23.0)
    store.note_own_write()
    clock.advance(120)
    assert store.apply_thermostat(22.0) is False  # veralteter Wert bei offenem Befehl
    assert store.apply_thermostat(23.0) is False  # bestaetigt
    assert store.apply_thermostat(23.0) is False  # geltendes Soll


# --- ganzzahliges Thermostat zeigt den eigenen Schreibwert gerundet zurueck ---

def test_halbes_grad_am_ganzzahligen_thermostat_ist_echo_und_keine_aenderung(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(20.5)
    store.note_own_write()
    clock.advance(5)
    assert store.apply_thermostat(21.0) is False  # gerundeter Schreibwert im Echo-Fenster
    assert (store.value, store.source) == (20.5, SOURCE_PORTAL)
    clock.advance(ECHO_WINDOW_SECONDS)
    assert store.apply_thermostat(21.0) is False  # Wiederholung desselben gerundeten Werts
    assert (store.value, store.source) == (20.5, SOURCE_PORTAL)
    assert store.apply_thermostat(22.0) is True  # eine echte Drehung gilt
    assert (store.value, store.source) == (22.0, SOURCE_THERMOSTAT)


def test_ein_voller_grad_nach_dem_halben_ist_eine_aenderung_ohne_vorheriges_echo(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(20.5)  # nie geschrieben: das Thermostat ist nicht als ganzzahlig bekannt
    assert store.apply_thermostat(21.0) is True
    assert store.value == 21.0


def test_thermostat_pruefen_gibt_den_wert_ohne_den_speicher_zu_aendern(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.thermostat_pruefen(22.0) == 22.0
    assert (store.value, store.source) == (20.0, SOURCE_PORTAL)
    assert store.thermostat_pruefen(20.0) is None  # geltendes Soll
    assert store.thermostat_pruefen(40.0) is None  # unplausibel
    store.apply_portal(22.0)
    store.note_own_write()
    assert store.thermostat_pruefen(19.0) is None  # Echo-Fenster


# --- Uebersteuerung der kuehlen Phase: lokal, ueberlebt den Neustart ---

BIS = "2026-01-15T22:00:00Z"


def test_uebersteuerung_uebersteht_den_neustart_und_laesst_den_wunsch_stehen(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.uebersteuerung() is None
    store.uebersteuerung_setzen(18.5, BIS)
    assert store.uebersteuerung() == {"temp": 18.5, "bis": BIS}
    assert (store.value, store.source) == (20.0, SOURCE_PORTAL)
    neu = _store(tmp_path, clock)
    assert neu.uebersteuerung() == {"temp": 18.5, "bis": BIS}
    assert (neu.value, neu.source) == (20.0, SOURCE_PORTAL)


def test_die_uebersteuerung_merkt_ihren_setzzeitpunkt_ueber_den_neustart(tmp_path, clock):
    store = _store(tmp_path, clock)  # jetzt: 2026-01-15T08:00:00+01:00 = 07:00 UTC
    assert store.uebersteuerung_gesetzt() is None
    store.uebersteuerung_setzen(18.5, BIS)
    assert store.uebersteuerung_gesetzt() == "2026-01-15T07:00:00Z"
    assert store.uebersteuerung() == {"temp": 18.5, "bis": BIS}  # nur Temperatur und Ende, wie am Draht
    assert _store(tmp_path, clock).uebersteuerung_gesetzt() == "2026-01-15T07:00:00Z"
    store.uebersteuerung_wiederherstellen({"temp": 19.0, "bis": BIS, "gesetzt": "2026-01-15T05:30:00Z"})
    assert _store(tmp_path, clock).uebersteuerung_gesetzt() == "2026-01-15T05:30:00Z"  # ein alter Zeitpunkt bleibt
    store.uebersteuerung_wiederherstellen({"temp": 19.0, "bis": BIS})  # ohne Zeitpunkt entsteht keiner
    assert store.uebersteuerung_gesetzt() is None and store.uebersteuerung() == {"temp": 19.0, "bis": BIS}
    assert _store(tmp_path, clock).uebersteuerung_gesetzt() is None
    store.uebersteuerung_aufheben()
    assert store.uebersteuerung_gesetzt() is None
    assert _store(tmp_path, clock).uebersteuerung_gesetzt() is None


@pytest.mark.parametrize("gesetzt", [None, "", "gestern", 7, "2026-01-15T05:30:00"],
                         ids=["fehlt", "leer", "text", "zahl", "ohne-zone"])
def test_eine_gespeicherte_uebersteuerung_ohne_brauchbaren_setzzeitpunkt_hat_keinen(tmp_path, clock, gesetzt):
    datei = tmp_path / "runtime" / "room_target.uebersteuerung.json"
    datei.parent.mkdir(parents=True, exist_ok=True)
    datei.write_text(json.dumps({"temp": 18.5, "bis": BIS, "gesetzt": gesetzt}))
    store = _store(tmp_path, clock)
    assert store.uebersteuerung() == {"temp": 18.5, "bis": BIS}
    assert store.uebersteuerung_gesetzt() is None


def test_abgelaufene_oder_kaputte_uebersteuerung_gilt_nicht(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.uebersteuerung_setzen(18.5, "2026-01-15T06:00:00Z")  # jetzt (07:00 UTC) schon vorbei
    assert store.uebersteuerung() is None
    store.uebersteuerung_setzen(18.5, BIS)
    (tmp_path / "runtime" / "room_target.uebersteuerung.json").write_text("{kaputt")
    assert _store(tmp_path, clock).uebersteuerung() is None


def test_uebersteuerung_mit_ende_genau_jetzt_gilt_als_abgelaufen(tmp_path, clock):
    store = _store(tmp_path, clock)  # jetzt: 2026-01-15T08:00:00+01:00 = 07:00 UTC
    store.uebersteuerung_setzen(18.5, "2026-01-15T07:00:00Z")
    assert store.uebersteuerung() is None
    assert _store(tmp_path, clock).uebersteuerung() is None  # auch aus der Datei entfernt
    store.uebersteuerung_setzen(18.5, "2026-01-15T07:00:01Z")  # eine Sekunde spaeter noch nicht
    assert store.uebersteuerung() == {"temp": 18.5, "bis": "2026-01-15T07:00:01Z"}


@pytest.mark.parametrize("bis", ["unlesbar", ""], ids=["text", "leer"])
def test_uebersteuerung_mit_unlesbarem_ende_gilt_als_abgelaufen(tmp_path, clock, bis):
    """Aus der Datei liest `_ueb_lesen` so etwas gar nicht erst ein; ueber `uebersteuerung_setzen` (ungeprueft) bleibt
    nur die Abfrage des Endes."""
    store = _store(tmp_path, clock)
    store.uebersteuerung_setzen(18.5, bis)
    assert store.uebersteuerung() is None
    assert _store(tmp_path, clock).uebersteuerung() is None


# --- _bestaetigt: exakt, gerundet am ganzzahligen Thermostat, sonst nicht ---

def test_ohne_offenen_befehl_ist_keine_rueckmeldung_eine_bestaetigung(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store._bestaetigt(20.0) is False
    assert store._bestaetigt(21.0) is False
    assert store._gerundet is None


def test_exakter_rueckwert_eines_ganzzahligen_schreibwerts_bestaetigt(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store._bestaetigt(21.0, written=21.0) is True
    assert store._gerundet is None  # exakt, nichts gerundet


def test_rundung_um_hoechstens_ein_halbes_kelvin_bestaetigt_und_merkt_die_anzeige(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store._bestaetigt(21.0, written=20.5) is True  # genau 0,5 K daneben
    assert store._gerundet == 21.0
    assert store._bestaetigt(20.0, written=20.5) is True
    assert store._gerundet == 20.0


@pytest.mark.parametrize(("value", "written"), [(21.0, 20.4), (21.0, 20.0), (22.0, 20.5), (21.5, 21.0)],
                         ids=["0,6 K daneben", "ganzzahliger Schreibwert", "1,5 K daneben", "ganzzahliger Schreibwert, halbe Anzeige"])
def test_mehr_als_ein_halbes_kelvin_daneben_bestaetigt_nicht(tmp_path, clock, value, written):
    store = _store(tmp_path, clock)
    assert store._bestaetigt(value, written=written) is False
    assert store._gerundet is None


def test_bestaetigung_im_echo_fenster_schliesst_den_befehl_auch_bei_gerundeter_anzeige(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(20.5)
    store.note_own_write()  # veraltet: 20.0
    clock.advance(5)
    assert store.thermostat_pruefen(21.0) is None  # gerundeter Schreibwert im Echo-Fenster: bestaetigt
    clock.advance(ECHO_WINDOW_SECONDS)
    # der Befehl ist geschlossen: 20.0 ist kein "veralteter Wert bei offenem Befehl" mehr, sondern eine Eingabe
    assert store.thermostat_pruefen(20.0) == 20.0
    assert store.thermostat_pruefen(21.0) is None  # die gemerkte gerundete Anzeige bleibt keine Eingabe


def test_gerundete_anzeige_wiederholt_ist_keine_eingabe(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.apply_portal(20.5)
    store.note_own_write()
    clock.advance(5)
    assert store.thermostat_pruefen(21.0) is None
    clock.advance(ECHO_WINDOW_SECONDS)
    assert store.thermostat_pruefen(21.0) is None  # Wiederholung der gerundeten Anzeige
    assert store.thermostat_pruefen(22.0) == 22.0  # eine echte Drehung gilt


def test_uebersteuerung_aufheben_loescht_auch_die_gespeicherte(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.uebersteuerung_setzen(18.5, BIS)
    store.uebersteuerung_aufheben()
    assert store.uebersteuerung() is None
    assert _store(tmp_path, clock).uebersteuerung() is None
    store.uebersteuerung_aufheben()  # ohne Uebersteuerung: nichts zu tun


def test_eine_neue_bedienung_vom_portal_beendet_die_lokale_uebersteuerung(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.uebersteuerung_setzen(18.5, BIS)
    assert store.apply_portal(21.0) is True
    assert store.uebersteuerung() is None


def test_die_uebersteuerung_liegt_wie_der_wunsch_lesbar_und_atomar(tmp_path, clock):
    store = _store(tmp_path, clock)
    store.uebersteuerung_setzen(18.5, BIS)
    datei = tmp_path / "runtime" / "room_target.uebersteuerung.json"
    assert stat.S_IMODE(os.stat(datei).st_mode) == 0o644
    assert not (tmp_path / "runtime" / "room_target.uebersteuerung.json.tmp").exists()


def test_ein_ende_ohne_zeitzone_gilt_als_abgelaufen_statt_abzustuerzen(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store._abgelaufen("2099-01-01T00:00:00") is True
    assert store._abgelaufen("2099-01-01T00:00:00Z") is False
    assert store._abgelaufen("gestern") is True


def test_der_speicher_haelt_den_zaehler_der_leerstand_aenderungen_neben_dem_wunsch(tmp_path, clock):
    store = _store(tmp_path, clock)
    assert store.leerstand_zaehler.eintragen() == 1
    assert _store(tmp_path, clock).leerstand_zaehler.anzahl() == 1  # dieselbe Datei nach dem Neustart
    assert (tmp_path / "runtime" / "room_target.leerstand.json").exists()
    assert store.jetzt() == datetime.fromisoformat("2026-01-15T08:00:00+01:00")
