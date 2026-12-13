"""Start des Geraets: dauerhafter Zaehler `neustarts`, Merker des geordneten Herunterfahrens und `start_grund`
(host/diag-start.json). Alles Beobachtung: ein Fehler beim Schreiben oder Lesen darf den Start nie aufhalten."""
import errno
import json
import logging
import os
import stat
from pathlib import Path

import pytest
from smartheat_core import dateien

from smartheat_host import firstboot, startgrund, updater

BOOT = "11111111-1111-4111-8111-111111111111"
VORIGER = "22222222-2222-4222-8222-222222222222"
DRITTER = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def root(tmp_path):
    wurzel = tmp_path / "daten"
    (wurzel / "host").mkdir(parents=True)
    return wurzel


def _diag(root: Path) -> dict:
    return json.loads((root / "host" / "diag-start.json").read_text())


def _system(root: Path, phase: str) -> None:
    system = {"version": "0.3.1", "phase": phase, "slot_alt": "A", "seit": None, "grund": None, "ablehnen": None}
    if phase == "zurueck":
        system.update(grund=updater.SYSTEM_UNGESUND, ablehnen=True)
    updater.State(current="0.3.0", system=system).save(root / "updater" / "state.json")


def test_der_erste_start_zaehlt_eins_und_ist_ungeordnet_ohne_merker(root):
    ergebnis = startgrund.erfassen(root, boot=BOOT)
    assert ergebnis == {"start_grund": "ungeordnet", "neustarts": 1, "boot": BOOT}
    assert _diag(root) == ergebnis
    assert stat.S_IMODE((root / "host" / "diag-start.json").stat().st_mode) == dateien.LESBAR


def test_jeder_neue_boot_zaehlt_einmal_weiter_und_haelt_die_letzte_gute_fassung_daneben(root):
    startgrund.erfassen(root, boot=VORIGER)
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 2
    assert (root / "host" / "neustarts").read_text() == f"2 {BOOT}\n"
    assert (root / "host" / "neustarts.vorher").read_text() == f"1 {VORIGER}\n"


def _gezaehlt(root: Path, boot: str, n: int = 1) -> None:
    """Der Zaehler steht auf `n` mit `boot` als zuletzt gezaehltem Boot."""
    (root / "host" / "neustarts").write_text(f"{n} {boot}\n")


def _merker(root: Path, boot: str) -> Path:
    pfad = root / "host" / "herunterfahren"
    pfad.write_text(f"{boot}\n")
    return pfad


def test_derselbe_boot_zaehlt_nicht_noch_einmal_und_laesst_die_diagnose_stehen(root):
    """Die Ablage wiederholt sich nach einem Fehlschlag alle 10 s: ein Start ist ein Boot, nicht ein Lauf."""
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)
    erste = startgrund.erfassen(root, boot=BOOT)
    assert erste == {"start_grund": "geordnet", "neustarts": 2, "boot": BOOT}
    assert startgrund.erfassen(root, boot=BOOT) is None
    assert _diag(root) == erste  # der verbrauchte Merker macht den zweiten Lauf nicht zu `ungeordnet`
    assert (root / "host" / "neustarts").read_text() == f"2 {BOOT}\n"


def test_ein_merker_des_zuletzt_gezaehlten_boots_ergibt_geordnet_und_wird_verbraucht(root):
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "geordnet"
    assert not (root / "host" / "herunterfahren").exists()
    assert startgrund.erfassen(root, boot=DRITTER)["start_grund"] == "ungeordnet"  # ein Merker gilt nur fuer einen Start


@pytest.mark.parametrize("inhalt", ["", "\n", "kaputt\n", f"{BOOT}\n", f"{VORIGER} {VORIGER}\n", "\x00\x01"])
def test_ein_leerer_defekter_oder_vom_selben_boot_stammender_merker_gilt_nie_als_geordnet(root, inhalt):
    _gezaehlt(root, VORIGER)
    (root / "host" / "herunterfahren").write_text(inhalt)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "ungeordnet"
    assert not (root / "host" / "herunterfahren").exists()


def test_ein_merker_eines_aelteren_boots_als_des_zuletzt_gezaehlten_ist_ungeordnet(root):
    """N geordnet, der Merker N-1 bleibt liegen (Loeschen scheitert), N+1 endet vor der Ablage (Stromschnitt): N+2 sieht
    einen veralteten Merker."""
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)

    def nie(self, *args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "unlink", nie)
        assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "geordnet"
    assert (root / "host" / "herunterfahren").exists()
    assert startgrund.erfassen(root, boot=DRITTER)["start_grund"] == "ungeordnet"  # Merker VORIGER, gezaehlt zuletzt BOOT


@pytest.mark.parametrize("zaehler", [None, "Muell"])
def test_fehlt_oder_ist_der_zaehler_defekt_gilt_auch_ein_frischer_merker_als_ungeordnet(root, zaehler):
    if zaehler:
        (root / "host" / "neustarts").write_text(zaehler)
    _merker(root, VORIGER)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "ungeordnet"


@pytest.mark.parametrize("art", ["fifo", "gross"])
def test_ein_unsicherer_merker_oder_zaehler_gilt_wie_defekt_und_blockiert_nicht(root, art):
    for name in ("herunterfahren", "neustarts"):
        pfad = root / "host" / name
        if art == "fifo":
            os.mkfifo(pfad)
        else:
            pfad.write_text(f"{VORIGER}\n" + "x" * 100_000)
    ergebnis = startgrund.erfassen(root, boot=BOOT)
    assert ergebnis["start_grund"] == "ungeordnet" and ergebnis["neustarts"] == startgrund.GRENZE_NEUSTARTS


@pytest.mark.parametrize("phase", ["installiert", "zurueck"])
@pytest.mark.parametrize("merker", [False, True])
def test_die_phase_vor_dem_updater_neustart_ergibt_update_auch_mit_merker(root, phase, merker):
    """Der Updater speichert diese Phasen unmittelbar vor seinem Neustart; er faehrt geordnet herunter, `update` geht
    vor `geordnet` (Reihenfolge der Auswertung)."""
    _system(root, phase)
    if merker:
        (root / "host" / "herunterfahren").write_text(f"{VORIGER}\n")
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "update"
    assert not (root / "host" / "herunterfahren").exists()


@pytest.mark.parametrize("phase", ["installiere", "probestart", "bestaetigt"])
def test_eine_phase_eines_laufenden_updaters_belegt_keinen_neustart_von_ihm(root, phase):
    """Findet ein Start diese Phase noch vor, endete der Updater mittendrin (Stromschnitt, Absturz): kein `update`,
    ohne Merker `ungeordnet`, mit Merker `geordnet`."""
    _system(root, phase)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "ungeordnet"
    _merker(root, BOOT)
    assert startgrund.erfassen(root, boot=DRITTER)["start_grund"] == "geordnet"


def test_der_updater_zustand_wird_nur_gelesen(root):
    _system(root, "installiert")
    pfad = root / "updater" / "state.json"
    vorher = (pfad.read_bytes(), pfad.stat().st_mtime_ns)
    startgrund.erfassen(root, boot=BOOT)
    assert (pfad.read_bytes(), pfad.stat().st_mtime_ns) == vorher


def test_ein_kaputter_updater_zustand_ist_kein_update(root):
    (root / "updater").mkdir()
    (root / "updater" / "state.json").write_text("{kaputt")
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "ungeordnet"


def test_ohne_merker_wird_nie_geordnet_geraten(root):
    for boot in (VORIGER, BOOT, DRITTER):
        assert startgrund.erfassen(root, boot=boot)["start_grund"] == "ungeordnet"


# --- Zaehler: defekt, fehlend, gesaettigt ---------------------------------------------------------------------------


def test_ein_defekter_zaehler_faellt_auf_die_letzte_gute_fassung_zurueck(root):
    (root / "host" / "neustarts").write_text("Muell")
    (root / "host" / "neustarts.vorher").write_text(f"5 {VORIGER}\n")
    # die letzte gute Fassung ist mindestens einen Start alt: der Lauf zaehlt den verlorenen und den eigenen
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 7


def test_fehlt_der_zaehler_aber_nicht_die_letzte_gute_fassung_gilt_diese(root):
    (root / "host" / "neustarts.vorher").write_text(f"5 {VORIGER}\n")
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 7


@pytest.mark.parametrize("haupt", ["", "Muell", "-3 x", f"-1 {VORIGER}", f"1000001 {VORIGER}", f"4 {VORIGER} x"])
def test_ein_defekter_zaehler_ohne_gute_fassung_gilt_als_obergrenze_erreicht(root, haupt):
    (root / "host" / "neustarts").write_text(haupt)
    ergebnis = startgrund.erfassen(root, boot=BOOT)
    assert ergebnis["neustarts"] == startgrund.GRENZE_NEUSTARTS == 1_000_000
    assert ergebnis["start_grund"] == "ungeordnet"  # der Grund haengt nicht am Zaehler


def test_der_zaehler_saettigt_an_der_obergrenze_des_servers(root):
    (root / "host" / "neustarts").write_text(f"1000000 {VORIGER}\n")
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 1_000_000


def test_der_zaehler_ist_ein_symlink_wird_nicht_gefolgt(root, tmp_path):
    ziel = tmp_path / "fremd"
    ziel.write_text(f"9 {VORIGER}\n")
    (root / "host" / "neustarts").symlink_to(ziel)
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 1_000_000  # defekt: kein Lesen ueber einen Symlink


# --- Schreibfehler: der Start laeuft weiter --------------------------------------------------------------------------


def _voll(monkeypatch):
    def voll(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(dateien, "schreiben", voll)


def test_ein_voller_datentraeger_ergibt_unbekannt_ohne_den_start_zu_stoeren(root, monkeypatch, caplog):
    (root / "host" / "herunterfahren").write_text(f"{VORIGER}\n")
    _voll(monkeypatch)
    with caplog.at_level(logging.WARNING):
        ergebnis = startgrund.erfassen(root, boot=BOOT)
    assert ergebnis == {"start_grund": "unbekannt"}  # kein `neustarts`: ein nicht gezaehlter Start wird nicht behauptet
    assert not (root / "host" / "diag-start.json").exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_ein_voller_datentraeger_laesst_keine_alte_diagnose_stehen(root, monkeypatch):
    (root / "host" / "diag-start.json").write_text(json.dumps({"start_grund": "geordnet", "neustarts": 7, "boot": VORIGER}))
    _voll(monkeypatch)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "unbekannt"}
    assert not (root / "host" / "diag-start.json").exists()


def test_scheitert_nur_die_diagnose_holt_der_wiederholungslauf_sie_ohne_doppelzaehlung_nach(root, monkeypatch):
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)
    with monkeypatch.context() as mp:
        def kaputt(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")
        mp.setattr(dateien, "schreiben_json", kaputt)
        assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "unbekannt"}
    assert (root / "host" / "neustarts").read_text() == f"2 {BOOT}\n"  # gezaehlt, die Diagnose fehlt
    nachgeholt = startgrund.erfassen(root, boot=BOOT)
    assert nachgeholt == {"start_grund": "geordnet", "neustarts": 2, "boot": BOOT}
    assert _diag(root) == nachgeholt
    assert (root / "host" / "neustarts").read_text() == f"2 {BOOT}\n"
    assert (root / "host" / "neustarts.vorher").read_text() == f"1 {VORIGER}\n"
    assert not (root / "host" / "herunterfahren").exists()
    assert startgrund.erfassen(root, boot=BOOT) is None


def test_der_wiederholungslauf_mit_defekter_vorher_datei_ist_ungeordnet_und_zaehlt_nicht_doppelt(root):
    """Ohne belegbaren Boot davor wird nie `geordnet` geraten, auch nicht mit frischem Merker."""
    _gezaehlt(root, BOOT, 2)
    (root / "host" / "neustarts.vorher").write_text("kaputt\n")
    _merker(root, VORIGER)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "ungeordnet", "neustarts": 2, "boot": BOOT}
    assert (root / "host" / "neustarts").read_text() == f"2 {BOOT}\n"
    assert (root / "host" / "neustarts.vorher").read_text() == "kaputt\n"


@pytest.mark.parametrize("vorher_stand, erwartet", [(1, "ungeordnet"), (3, "ungeordnet"), (5, "ungeordnet"), (2, "geordnet")])
def test_der_wiederholungslauf_traut_nur_einem_vorher_zaehler_von_hauptzaehler_minus_eins(root, vorher_stand, erwartet):
    _gezaehlt(root, BOOT, 3)
    (root / "host" / "neustarts.vorher").write_text(f"{vorher_stand} {VORIGER}\n")
    _merker(root, VORIGER)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": erwartet, "neustarts": 3, "boot": BOOT}
    assert (root / "host" / "neustarts").read_text() == f"3 {BOOT}\n"


def test_der_wiederholungslauf_an_der_obergrenze_bleibt_ungeordnet_und_der_zaehler_an_der_grenze(root):
    """Gesaettigt ist haupt == vorher: der Boot davor ist nicht mehr belegbar, der Zaehler wandert nicht."""
    grenze = startgrund.GRENZE_NEUSTARTS
    _gezaehlt(root, BOOT, grenze)
    (root / "host" / "neustarts.vorher").write_text(f"{grenze} {VORIGER}\n")
    _merker(root, VORIGER)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "ungeordnet", "neustarts": grenze, "boot": BOOT}
    assert (root / "host" / "neustarts").read_text() == f"{grenze} {BOOT}\n"
    assert (root / "host" / "neustarts.vorher").read_text() == f"{grenze} {VORIGER}\n"


def test_eine_fifo_als_diagnose_blockiert_den_start_nicht_und_wird_ersetzt(root):
    import threading
    diag = root / "host" / "diag-start.json"
    os.mkfifo(diag)
    ergebnis: list = []
    lauf = threading.Thread(target=lambda: ergebnis.append(startgrund.erfassen(root, boot=BOOT)), daemon=True)
    lauf.start()
    lauf.join(5)
    if lauf.is_alive():  # Leser freigeben, damit der Faden nicht haengen bleibt
        with open(diag, "wb", buffering=0):
            pass
        lauf.join(5)
        pytest.fail("erfassen blockiert an einer FIFO als diag-start.json")
    assert ergebnis == [{"start_grund": "ungeordnet", "neustarts": 1, "boot": BOOT}]
    assert stat.S_ISREG(diag.stat().st_mode) and _diag(root) == ergebnis[0]


def test_eine_uebergrosse_diagnose_gilt_als_fremd_und_wird_ersetzt(root):
    diag = root / "host" / "diag-start.json"
    diag.write_text(json.dumps({"start_grund": "geordnet", "neustarts": 7, "boot": BOOT, "x": "y" * 100_000}))
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "ungeordnet", "neustarts": 1, "boot": BOOT}
    assert _diag(root)["neustarts"] == 1


def test_bekannte_grenze_stromschnitt_vor_der_ablage_zaehlt_den_boot_nicht_und_der_folgestart_meldet_geordnet(root):
    """Dokumentierte Grenze, keine gewuenschte Eigenschaft: Endet Boot N+1 vor der Ablage (kein `erfassen`), fehlt er im
    Zaehler, und der Merker von Boot N gilt dem Folgestart N+2 noch als der des zuletzt gezaehlten Boots."""
    erster, zweiter, dritter = BOOT, VORIGER, DRITTER
    assert startgrund.erfassen(root, boot=erster)["neustarts"] == 1  # Boot N wird gezaehlt
    assert startgrund.merker_schreiben(root, boot=erster)  # geordnetes Herunterfahren von Boot N
    # Boot N+1 (zweiter) laeuft ohne `erfassen`: Stromschnitt in den ersten Sekunden
    assert (root / "host" / "herunterfahren").read_text() == f"{erster}\n"
    ergebnis = startgrund.erfassen(root, boot=dritter)  # Boot N+2
    assert ergebnis["start_grund"] == "geordnet"  # Grenze: war in Wahrheit ein Stromschnitt nach dem Start von N+1
    assert ergebnis["neustarts"] == 2  # N+1 fehlt im Zaehler
    assert zweiter not in (root / "host" / "neustarts").read_text()


def test_eine_diagnose_eines_fremden_boots_wird_ersetzt(root):
    (root / "host" / "diag-start.json").write_text(json.dumps({"start_grund": "geordnet", "neustarts": 7, "boot": VORIGER}))
    assert startgrund.erfassen(root, boot=BOOT)["neustarts"] == 1
    assert _diag(root)["boot"] == BOOT


def test_ein_schreibgeschuetzter_datentraeger_ergibt_unbekannt(root, monkeypatch):
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)

    def nur_lesen(self, *args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")
    monkeypatch.setattr(Path, "unlink", nur_lesen)
    _voll(monkeypatch)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "unbekannt"}


def test_ein_merker_der_sich_nicht_loeschen_laesst_aendert_den_grund_nicht(root, monkeypatch):
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)

    def nur_lesen(self, *args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")
    monkeypatch.setattr(Path, "unlink", nur_lesen)
    assert startgrund.erfassen(root, boot=BOOT) == {"start_grund": "geordnet", "neustarts": 2, "boot": BOOT}
    assert (root / "host" / "herunterfahren").exists()


def test_ein_nicht_lesbarer_merker_ist_ungeordnet(root, monkeypatch):
    _gezaehlt(root, VORIGER)
    _merker(root, VORIGER)
    echt = startgrund.lesen.read_bytes

    def lesen(pfad, *args, **kwargs):
        if pfad.name == "herunterfahren":
            raise OSError(errno.EIO, "Input/output error")
        return echt(pfad, *args, **kwargs)
    monkeypatch.setattr(startgrund.lesen, "read_bytes", lesen)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "ungeordnet"


def test_ohne_boot_id_ist_der_start_unbekannt_ohne_zaehler_und_der_merker_scheitert(root, monkeypatch):
    monkeypatch.setattr(startgrund, "_BOOT_ID_DATEI", root / "gibtsnicht")
    assert startgrund.erfassen(root) == {"start_grund": "unbekannt"}
    assert not (root / "host" / "neustarts").exists() and not (root / "host" / "diag-start.json").exists()
    assert startgrund.merker_schreiben(root) is False
    assert not (root / "host" / "herunterfahren").exists()


def test_ohne_host_ordner_scheitert_nichts(tmp_path):
    ergebnis = startgrund.erfassen(tmp_path / "gibtsnicht", boot=BOOT)
    assert ergebnis["start_grund"] in startgrund.START_GRUENDE


def test_die_diagnose_nennt_nur_feste_codes_und_zahlen(root):
    ergebnis = startgrund.erfassen(root, boot=BOOT)
    assert set(ergebnis) == {"start_grund", "neustarts", "boot"}
    assert ergebnis["start_grund"] in startgrund.START_GRUENDE and isinstance(ergebnis["neustarts"], int)
    zugelassen = {"strom", "ungeordnet", "geordnet", "update", "waechter_hw", "absturz", "laufzeit", "unbekannt"}
    assert zugelassen == startgrund.START_GRUENDE


# --- Merker schreiben (Unit beim Herunterfahren) --------------------------------------------------------------------


def test_der_merker_traegt_die_kennung_dieses_boots_und_ist_lesbar(root):
    assert startgrund.merker_schreiben(root, boot=BOOT) is True
    datei = root / "host" / "herunterfahren"
    assert datei.read_text() == f"{BOOT}\n"
    assert stat.S_IMODE(datei.stat().st_mode) == dateien.LESBAR


def test_der_merker_beim_naechsten_start_ergibt_geordnet(root):
    startgrund.erfassen(root, boot=VORIGER)
    startgrund.merker_schreiben(root, boot=VORIGER)
    assert startgrund.erfassen(root, boot=BOOT)["start_grund"] == "geordnet"


def test_scheitert_das_merker_schreiben_ist_das_nur_eine_rueckgabe(root, monkeypatch):
    _voll(monkeypatch)
    assert startgrund.merker_schreiben(root, boot=BOOT) is False
    assert not (root / "host" / "herunterfahren").exists()


def test_main_herunterfahren_schreibt_den_merker_und_meldet_scheitern_mit_exit_1(root, monkeypatch):
    monkeypatch.setenv("SHG_ROOT", str(root))
    monkeypatch.setattr(startgrund, "_boot_id", lambda: BOOT)
    with pytest.raises(SystemExit) as stop:
        startgrund.main(["herunterfahren"])
    assert stop.value.code == 0 and (root / "host" / "herunterfahren").read_text() == f"{BOOT}\n"
    _voll(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        startgrund.main(["herunterfahren"])
    assert stop.value.code == 1


@pytest.mark.parametrize("argv", [[], ["start"], ["herunterfahren", "x"]])
def test_main_kennt_nur_herunterfahren(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        startgrund.main(argv)
    assert stop.value.code == 2 and "herunterfahren" in capsys.readouterr().err


# --- Einbindung in die Ablage ---------------------------------------------------------------------------------------


def test_die_ablage_erfasst_den_start_nach_den_ordnern(root, monkeypatch):
    aufrufe = []
    monkeypatch.setattr(firstboot, "ordner_angleichen", lambda wurzel: aufrufe.append("ordner"))
    monkeypatch.setattr(firstboot, "anlegen", lambda wurzel: aufrufe.append("anlegen") or True)
    monkeypatch.setattr(startgrund, "erfassen", lambda wurzel: aufrufe.append("erfassen"))
    assert firstboot._ablage(root) == 0
    assert aufrufe == ["ordner", "erfassen", "anlegen"]


def test_scheitert_die_ordnerablage_wird_der_start_nicht_erfasst(root, monkeypatch):
    def kaputt(wurzel):
        raise firstboot.AblageFehler("host ist ein Symlink")
    monkeypatch.setattr(firstboot, "ordner_angleichen", kaputt)
    monkeypatch.setattr(startgrund, "erfassen", lambda wurzel: pytest.fail("erfasst trotz Ablagefehler"))
    assert firstboot._ablage(root) == 1


def test_ein_unerwarteter_fehler_der_erfassung_bricht_die_ablage_nicht_ab(root, monkeypatch, caplog):
    monkeypatch.setattr(firstboot, "ordner_angleichen", lambda wurzel: None)
    monkeypatch.setattr(firstboot, "anlegen", lambda wurzel: True)

    def kaputt(wurzel):
        raise RuntimeError("unerwartet")
    monkeypatch.setattr(startgrund, "erfassen", kaputt)
    with caplog.at_level(logging.WARNING):
        assert firstboot._ablage(root) == 0
    assert any("Start" in r.getMessage() for r in caplog.records)
