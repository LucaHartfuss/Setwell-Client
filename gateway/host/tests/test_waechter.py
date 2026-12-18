"""Waechter fuer `runtime` (GA-09, FR-35): drei ungesunde Pruefungen in Folge -> Neustart, hoechstens drei je Stunde, nie
waehrend eines Updater-Auftrags oder eines Systemwechsels. `pruefe` ist rein (Zeit und Zustand als
Eingabe); `schritt` verdrahtet es mit Zustandsdatei, Compose-Sperre und Neustart."""
import json
import logging
import subprocess
from datetime import UTC, datetime

import pytest

from smartheat_host import bundles, waechter

UNGESUND = {"runtime": "unhealthy", "mosquitto": "healthy"}
GESUND = {"runtime": "healthy", "mosquitto": "healthy"}
LEER: dict = {"unhealthy_folge": 0, "neustarts": [], "aufgegeben": False}


def _durchlauf(zustaende, jetzt=0.0, takt=30.0, pausiert=False):
    """Wendet `pruefe` nacheinander an; Ergebnis: Aktionen (Zustand von Aufruf zu Aufruf weitergereicht)."""
    zustand, aktionen = dict(LEER), []
    for health in zustaende:
        aktion, zustand = waechter.pruefe(health, zustand, jetzt, pausiert)
        aktionen.append(aktion)
        jetzt += takt
    return aktionen, zustand


def test_zweimal_ungesund_nichts_dann_neustart_beim_dritten_mal():
    aktionen, zustand = _durchlauf([UNGESUND] * 3)
    assert aktionen == ["nichts", "nichts", "neustart"]
    assert zustand["neustarts"] == [60.0] and zustand["unhealthy_folge"] == 0


def test_gesund_dazwischen_setzt_die_folge_zurueck():
    aktionen, zustand = _durchlauf([UNGESUND, UNGESUND, GESUND, UNGESUND, UNGESUND])
    assert aktionen == ["nichts"] * 5
    assert zustand["unhealthy_folge"] == 2 and zustand["neustarts"] == []


@pytest.mark.parametrize("health", [{}, {"runtime": "starting"}, {"runtime": ""}, {"mosquitto": "unhealthy"}])
def test_nur_ein_ungesunder_runtime_zaehlt(health):
    """Fehlende Angabe (Container fehlt, Compose antwortet nicht), `starting` und fremde Dienste sind keine Beobachtung eines
    ungesunden `runtime`: die Folge faengt von vorn an."""
    aktionen, zustand = _durchlauf([UNGESUND, UNGESUND, health, UNGESUND, UNGESUND])
    assert aktionen == ["nichts"] * 5 and zustand["unhealthy_folge"] == 2


def test_der_neustart_beginnt_eine_neue_folge():
    """Nach dem Neustart braucht es wieder drei ungesunde Pruefungen (der Container ist `starting`, nicht sofort gesund)."""
    aktionen, _ = _durchlauf([UNGESUND] * 6)
    assert aktionen == ["nichts", "nichts", "neustart", "nichts", "nichts", "neustart"]


def test_der_vierte_neustart_binnen_einer_stunde_wird_aufgegeben_mit_einem_error(caplog):
    aktionen, zustand = _durchlauf([UNGESUND] * 3 * 3)
    assert aktionen.count("neustart") == 3 and aktionen[-1] == "neustart"
    assert zustand["neustarts"] == [60.0, 150.0, 240.0]
    with caplog.at_level(logging.ERROR, logger=waechter.logger.name):
        folgen = []
        for sekunde in (270.0, 300.0, 330.0, 360.0, 390.0):  # dritte ungesunde Pruefung: statt des vierten Neustarts aufgeben
            aktion, zustand = waechter.pruefe(UNGESUND, zustand, sekunde, False)
            folgen.append(aktion)
    assert folgen == ["nichts", "nichts", "aufgegeben", "aufgegeben", "aufgegeben"]
    assert [r.levelno for r in caplog.records] == [logging.ERROR]  # einmal, nicht je Takt
    assert zustand["neustarts"] == [60.0, 150.0, 240.0] and zustand["aufgegeben"] is True  # kein vierter Zeitpunkt


def test_nach_ablauf_der_stunde_ist_ein_neustart_wieder_erlaubt():
    voll = {"unhealthy_folge": 5, "neustarts": [100.0, 200.0, 300.0], "aufgegeben": True}
    aktion, zustand = waechter.pruefe(UNGESUND, voll, 100.0 + 3599.0, False)
    assert aktion == "aufgegeben"  # der erste Zeitpunkt ist noch keine volle Stunde her
    aktion, zustand = waechter.pruefe(UNGESUND, voll, 100.0 + 3600.0, False)
    assert aktion == "neustart" and zustand["neustarts"] == [200.0, 300.0, 3700.0]
    assert zustand["aufgegeben"] is False and zustand["unhealthy_folge"] == 0


def test_ein_neuer_error_nach_erneutem_aufgeben(caplog):
    """Wird `runtime` zwischendurch gesund, beginnt eine neue Lage: ein erneutes Aufgeben meldet wieder einmal."""
    voll = {"unhealthy_folge": 2, "neustarts": [10.0, 20.0, 30.0], "aufgegeben": False}
    with caplog.at_level(logging.ERROR, logger=waechter.logger.name):
        _, zustand = waechter.pruefe(UNGESUND, voll, 40.0, False)
        assert zustand["aufgegeben"] is True
        _, zustand = waechter.pruefe(GESUND, zustand, 70.0, False)
        assert zustand["aufgegeben"] is False
        zustand["unhealthy_folge"] = 2
        waechter.pruefe(UNGESUND, zustand, 100.0, False)
    assert [r.levelno for r in caplog.records] == [logging.ERROR, logging.ERROR]


def test_pausiert_heisst_nichts_und_die_folge_beginnt_neu():
    aktionen, zustand = _durchlauf([UNGESUND] * 2)
    assert aktionen == ["nichts", "nichts"]
    aktion, zustand = waechter.pruefe(UNGESUND, zustand, 100.0, True)
    assert aktion == "nichts" and zustand["unhealthy_folge"] == 0
    aktionen = []
    for sekunde in (130.0, 160.0, 190.0):
        aktion, zustand = waechter.pruefe(UNGESUND, zustand, sekunde, False)
        aktionen.append(aktion)
    assert aktionen == ["nichts", "nichts", "neustart"]  # drei neue Pruefungen nach der Pause, nicht eine


def test_pausiert_vergisst_die_neustarts_der_letzten_stunde_nicht():
    voll = {"unhealthy_folge": 0, "neustarts": [10.0, 20.0, 30.0], "aufgegeben": False}
    _, zustand = waechter.pruefe(UNGESUND, voll, 40.0, True)
    assert zustand["neustarts"] == [10.0, 20.0, 30.0]
    aktion = "nichts"
    for sekunde in (70.0, 100.0, 130.0):
        aktion, zustand = waechter.pruefe(UNGESUND, zustand, sekunde, False)
    assert aktion == "aufgegeben"


def test_pruefe_aendert_den_uebergebenen_zustand_nicht():
    zustand = {"unhealthy_folge": 2, "neustarts": [1.0], "aufgegeben": False}
    kopie = json.loads(json.dumps(zustand))
    waechter.pruefe(UNGESUND, zustand, 5.0, False)
    assert zustand == kopie


# --- Pause aus der Zustandsdatei -------------------------------------------------------------------------------------

@pytest.fixture
def root(tmp_path):
    (tmp_path / "updater").mkdir()
    (tmp_path / "host").mkdir()
    return tmp_path


def _state(root, **felder):
    (root / "updater" / "state.json").write_text(json.dumps({"current": "0.3.0", "in_progress": None, **felder}))


def _system(phase, **mehr):
    return {"system": {"version": "0.9.0", "phase": phase, "slot_alt": "A", **mehr}}


def test_ohne_auftrag_und_ohne_systemwechsel_ist_nicht_pausiert(root):
    _state(root)
    assert waechter.pausiert(root, None, 0.0) == (False, None)


def _auftrag(since=1_800_000_000.0, version="0.3.1"):
    """Der Eintrag `in_progress`; `since` ist die Wanduhr des Updaters; ohne plausible Uhr (Standard in diesen Tests) zaehlt es nicht."""
    return {"version": version, "previous": "0.3.0", "since": since}


def _beobachten(root, beobachtet, jetzt):
    """Ein Aufruf von `pausiert`: (pausiert, neuer Beobachtungseintrag)."""
    return waechter.pausiert(root, beobachtet, jetzt)


def test_ein_offener_container_auftrag_pausiert_und_wird_ab_der_ersten_beobachtung_gemessen(root):
    _state(root, in_progress=_auftrag())
    pause, beobachtet = _beobachten(root, None, 500.0)
    assert pause is True and beobachtet["seit"] == 500.0
    pause, gleich = _beobachten(root, beobachtet, 560.0)
    assert pause is True and gleich["seit"] == 500.0  # nicht neu gemessen


def test_ein_auftrag_knapp_unter_der_altersgrenze_pausiert_noch(root):
    _state(root, in_progress=_auftrag())
    _, beobachtet = _beobachten(root, None, 100.0)
    assert _beobachten(root, beobachtet, 100.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN - 1)[0] is True


def test_ein_liegengebliebener_container_auftrag_pausiert_nicht_endlos(root):
    """Ein Eintrag, den der Updater nie abraeumt, haelt den Waechter sonst fuer immer an: ab der Altersgrenze (monoton ab der
    ersten Beobachtung) zaehlt er nicht."""
    _state(root, in_progress=_auftrag())
    _, beobachtet = _beobachten(root, None, 100.0)
    assert _beobachten(root, beobachtet, 100.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN)[0] is False


@pytest.mark.parametrize("since", [-1e12, 1e18, float("nan"), None, "gestern"])
def test_die_wanduhr_des_auftrags_zaehlt_nicht_aelter_zukunft_nan_fehlend(root, since):
    """Ohne Uhr (Standard dieser Tests) zaehlt `since` nie, auch nicht bei Zukunft, NaN, Text oder null (der Updater speichert
    null ohne plausible Uhr): gemessen wird ab der ersten Beobachtung in diesem Prozess, frisch beobachtet pausiert, nach der
    Grenze nicht mehr."""
    _state(root, in_progress=_auftrag(since))
    pause, beobachtet = _beobachten(root, None, 7.0)
    assert pause is True
    assert _beobachten(root, beobachtet, 7.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN)[0] is False


WAND = 1_800_000_000.0  # die plausible Wanduhr der folgenden Tests (Sekunden seit der Epoche)


def _beobachten_mit_uhr(root, beobachtet, jetzt, wanduhr):
    return waechter.pausiert(root, beobachtet, jetzt, wanduhr=wanduhr)


def _uhr(sekunden=WAND):
    """Wanduhr-Quelle fuer `pausiert`/`schritt`: eine plausible Uhr (datetime) oder None (nicht plausibel)."""
    zeit = None if sekunden is None else datetime.fromtimestamp(sekunden, UTC)
    return lambda root: zeit


def test_ein_liegengebliebener_auftrag_pausiert_mit_plausibler_uhr_schon_beim_ersten_takt_nicht(root):
    """Der Updater nimmt einen Auftrag nach dem Boot nicht auf (z. B. Geraet fehlt): `since` ist Stunden alt, die Uhr stimmt
    - der Waechter wartet keine 2 Stunden pro Prozessstart ab."""
    _state(root, in_progress=_auftrag(since=WAND - 3 * 3600))
    assert _beobachten_mit_uhr(root, None, 5.0, _uhr())[0] is False


def test_ein_auftrag_genau_an_der_altersgrenze_der_wanduhr_pausiert_nicht_mehr(root):
    grenze = waechter.AUFTRAG_ALTER_MAX_SEKUNDEN
    _state(root, in_progress=_auftrag(since=WAND - grenze + 1))
    assert _beobachten_mit_uhr(root, None, 5.0, _uhr())[0] is True
    _state(root, in_progress=_auftrag(since=WAND - grenze))
    assert _beobachten_mit_uhr(root, None, 5.0, _uhr())[0] is False


def test_ein_junger_auftrag_pausiert_mit_plausibler_uhr_und_endet_monoton(root):
    _state(root, in_progress=_auftrag(since=WAND - 60))
    pause, beobachtet = _beobachten_mit_uhr(root, None, 5.0, _uhr())
    assert pause is True
    # Die Wanduhr steht (Auftrag scheint jung), der monotone Zaehler laeuft ab: ODER, nicht UND.
    assert _beobachten_mit_uhr(root, beobachtet, 5.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN, _uhr())[0] is False


def test_ohne_plausible_uhr_zaehlt_nur_monoton(root):
    _state(root, in_progress=_auftrag(since=WAND - 3 * 3600))
    pause, beobachtet = _beobachten_mit_uhr(root, None, 5.0, _uhr(None))
    assert pause is True
    assert _beobachten_mit_uhr(root, beobachtet, 5.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN, _uhr(None))[0] is False


@pytest.mark.parametrize("since", [WAND + 1, WAND + 3 * 3600, 1e18, float("inf")])
def test_ein_since_in_der_zukunft_der_plausiblen_uhr_zaehlt_nur_monoton(root, since):
    _state(root, in_progress=_auftrag(since=since))
    pause, beobachtet = _beobachten_mit_uhr(root, None, 5.0, _uhr())
    assert pause is True
    assert _beobachten_mit_uhr(root, beobachtet, 5.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN, _uhr())[0] is False


@pytest.mark.parametrize("since", [float("nan"), float("-inf"), True, False, None, "gestern", [1.0]])
def test_ein_unbrauchbares_since_zaehlt_mit_plausibler_uhr_nur_monoton(root, since):
    _state(root, in_progress=_auftrag(since=since))
    pause, beobachtet = _beobachten_mit_uhr(root, None, 5.0, _uhr())
    assert pause is True
    assert _beobachten_mit_uhr(root, beobachtet, 5.0 + waechter.AUFTRAG_ALTER_MAX_SEKUNDEN, _uhr())[0] is False


def test_ein_fehlendes_since_zaehlt_nur_monoton(root):
    _state(root, in_progress={"version": "0.3.1", "previous": "0.3.0"})
    assert _beobachten_mit_uhr(root, None, 5.0, _uhr())[0] is True


def test_ein_ganzzahliges_since_zaehlt_als_zahl(root):
    _state(root, in_progress=_auftrag(since=int(WAND) - 3 * 3600))
    assert _beobachten_mit_uhr(root, None, 5.0, _uhr())[0] is False


def test_die_wanduhr_kommt_standardmaessig_aus_dem_hoststatus(root):
    """Ohne Einspritzung liest der Waechter `host/status.json` (`updater.zeit_aus_status`): synchron und frisch -> die Uhr
    gilt, sonst nur monoton."""
    jetzt = datetime.now(UTC)
    _state(root, in_progress=_auftrag(since=jetzt.timestamp() - 3 * 3600))
    assert waechter.pausiert(root, None, 5.0)[0] is True  # keine Statusdatei
    (root / "host" / "status.json").write_text(json.dumps({"zeit_synchron": False, "ts": jetzt.isoformat()}))
    assert waechter.pausiert(root, None, 5.0)[0] is True
    (root / "host" / "status.json").write_text(json.dumps({"zeit_synchron": True, "ts": jetzt.isoformat()}))
    assert waechter.pausiert(root, None, 5.0)[0] is False


def test_schritt_startet_die_laufzeit_neu_wenn_die_wanduhr_den_auftrag_alt_belegt(root):
    _state(root, in_progress=_auftrag(since=WAND - 3 * 3600))
    compose = _Compose(root)
    zustand = dict(LEER)
    for sekunde in (0.0, 30.0, 60.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde, wanduhr=_uhr())
    assert compose.neustarts == [("0.3.0", "runtime")]


def test_schritt_neustartet_nichts_bei_jungem_auftrag_und_plausibler_uhr(root):
    _state(root, in_progress=_auftrag(since=WAND - 60))
    compose = _Compose(root)
    zustand = dict(LEER)
    for sekunde in (0.0, 30.0, 60.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde, wanduhr=_uhr())
    assert compose.neustarts == [] and compose.befehle == []


def test_schritt_liest_die_wanduhr_auch_unter_der_sperre(root):
    """Unter der Sperre wird noch einmal gelesen: ein Auftrag, der erst jetzt junge Kennung traegt, haelt den Neustart auf."""
    _state(root, in_progress=_auftrag(since=WAND - 3 * 3600))
    compose = _Compose(root)
    echte_sperre = compose.sperre

    def sperre_mit_jungem_auftrag(blockieren=True):
        _state(root, in_progress=_auftrag(since=WAND - 5))  # der Updater hat den Auftrag gerade neu aufgenommen
        return echte_sperre(blockieren)

    compose.sperre = sperre_mit_jungem_auftrag
    zustand = waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 0.0,
                               wanduhr=_uhr())
    assert compose.neustarts == [] and zustand["neustarts"] == [] and zustand["unhealthy_folge"] == 0


def test_ein_ohne_plausible_uhr_wiederaufgenommener_auftrag_zaehlt_auch_nach_dem_uhrsprung_nur_monoton(root):
    """Der Updater nimmt nach einem Boot ohne plausible Uhr (keine RTC) einen Auftrag wieder auf und speichert `since` als
    null. Springt die Wanduhr danach per NTP auf die richtige Zeit, wirkt der Auftrag nicht alt: die Pause endet erst, wenn
    der Auftrag monoton 2 h beobachtet wird."""
    _state(root, in_progress=_auftrag(since=None))
    grenze = waechter.AUFTRAG_ALTER_MAX_SEKUNDEN
    pause, beobachtet = _beobachten_mit_uhr(root, None, 40.0, _uhr())
    assert pause is True
    assert _beobachten_mit_uhr(root, beobachtet, 40.0 + grenze - 1, _uhr())[0] is True
    assert _beobachten_mit_uhr(root, beobachtet, 40.0 + grenze, _uhr())[0] is False


def test_eine_neue_kennung_misst_neu(root):
    _state(root, in_progress=_auftrag(version="0.3.1"))
    _, alt = _beobachten(root, None, 0.0)
    jetzt = waechter.AUFTRAG_ALTER_MAX_SEKUNDEN - 10
    _state(root, in_progress=_auftrag(version="0.3.2"))  # ein anderer Auftrag
    pause, neu = _beobachten(root, alt, jetzt)
    assert pause is True and neu["seit"] == jetzt
    _state(root, in_progress=_auftrag(since=1.0, version="0.3.2"))  # gleiche Version, anderes `since`
    pause, neu2 = _beobachten(root, neu, jetzt + 100.0)
    assert pause is True and neu2["seit"] == jetzt + 100.0


def test_ohne_auftrag_ist_der_eintrag_weg(root):
    _state(root, in_progress=_auftrag())
    _, beobachtet = _beobachten(root, None, 0.0)
    _state(root)
    assert _beobachten(root, beobachtet, 10.0) == (False, None)


def test_ein_alter_auftrag_hebt_die_pause_eines_laufenden_systemwechsels_nicht_auf(root):
    """Die Altersgrenze betrifft nur den Container-Auftrag, nicht die Phasen des Systemwechsels."""
    _state(root, in_progress=_auftrag(), **_system("probestart"))
    _, beobachtet = _beobachten(root, None, 0.0)
    pause, _ = _beobachten(root, beobachtet, 10 * waechter.AUFTRAG_ALTER_MAX_SEKUNDEN)
    assert pause is True


def test_schritt_startet_die_laufzeit_nach_der_altersgrenze_trotz_liegengebliebenem_auftrag_neu(root):
    _state(root, in_progress=_auftrag())
    compose = _Compose(root)
    zustand = dict(LEER)
    ende = waechter.AUFTRAG_ALTER_MAX_SEKUNDEN
    for sekunde in (0.0, ende - 30.0):  # erste Beobachtung, kurz vor der Grenze: pausiert
        zustand = waechter.schritt(root, compose, zustand, sekunde)
    assert compose.neustarts == [] and compose.befehle == []
    for sekunde in (ende, ende + 30.0, ende + 60.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde)
    assert compose.neustarts == [("0.3.0", "runtime")]


def test_schritt_neustartet_nichts_waehrend_ein_junger_auftrag_laeuft(root):
    _state(root, in_progress=_auftrag())
    compose = _Compose(root)
    zustand = dict(LEER)
    for sekunde in (0.0, 30.0, 60.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde)
    assert compose.neustarts == [] and compose.befehle == []


def test_schritt_traegt_den_eintrag_im_zustand_und_loescht_ihn_ohne_auftrag(root):
    _state(root, in_progress=_auftrag())
    compose = _Compose(root)
    zustand = waechter.schritt(root, compose, dict(LEER), 12.0)
    assert zustand["auftrag"]["seit"] == 12.0
    _state(root)
    assert "auftrag" not in waechter.schritt(root, compose, zustand, 42.0)


@pytest.mark.parametrize("phase", ["installiere", "installiert", "probestart"])
def test_ein_laufender_systemwechsel_pausiert(root, phase):
    _state(root, **_system(phase))
    assert waechter.pausiert(root, None, 0.0)[0] is True


@pytest.mark.parametrize("phase,extra", [("bestaetigt", {}), ("zurueck", {"grund": "ungesund", "ablehnen": True})])
def test_nach_bestaetigt_oder_zurueck_ist_nicht_mehr_pausiert(root, phase, extra):
    _state(root, **_system(phase, **extra))
    assert waechter.pausiert(root, None, 0.0)[0] is False


def test_ohne_zustandsdatei_ist_nicht_pausiert(root):
    assert waechter.pausiert(root, None, 0.0) == (False, None)


# --- Schritt: Zustandsdatei, Sperre, Neustart ------------------------------------------------------------------------

class _Compose:
    """Attrappe des ComposeRunner: Health-Antworten nacheinander, Neustarts und Sperre wie das Original (Datei-flock)."""

    def __init__(self, root, health=UNGESUND, fehler=None):
        self.runner = bundles.ComposeRunner(root, run=self._run)
        self.health_antwort, self.fehler, self.neustarts, self.befehle = health, fehler, [], []

    def _run(self, cmd, **kw):
        self.befehle.append((cmd, kw.get("timeout")))
        if self.fehler is not None:
            raise self.fehler
        return subprocess.CompletedProcess(cmd, 0, json.dumps(
            [{"Service": s, "Health": h} for s, h in self.health_antwort.items()]), "")

    def sperre(self, blockieren=True):
        return self.runner.sperre(blockieren)

    def health(self, version):
        return self.runner.health(version)

    def restart(self, version, dienst):
        self.neustarts.append((version, dienst))
        self.runner.restart(version, dienst)


def test_schritt_startet_nach_drei_ungesunden_pruefungen_die_laufzeit_der_aktuellen_version_neu(root):
    _state(root)
    compose = _Compose(root)
    zustand = dict(LEER)
    for sekunde in (0.0, 30.0, 60.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde)
    assert compose.neustarts == [("0.3.0", "runtime")]
    restart = [b for b in compose.befehle if "restart" in b[0]]
    compose_datei = str(root / "bundles" / "0.3.0" / "docker-compose.yml")
    assert restart == [(["docker", "compose", "-p", "smartheat", "--env-file", "/opt/smartheat/gateway.env", "-f",
                         compose_datei, "restart", "runtime"], 120)]
    assert zustand["neustarts"] == [60.0]


def test_schritt_neustartet_nichts_waehrend_der_updater_die_compose_sperre_haelt(root):
    """Der Updater (`up`) und der Waechter teilen die Sperre: haelt der Updater sie, wird nicht neu gestartet und der
    Versuch nicht gezaehlt - der naechste Takt prueft von neuem."""
    _state(root)
    compose, updater_seite = _Compose(root), bundles.ComposeRunner(root, run=lambda cmd, **kw: None)
    zustand = {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}
    with updater_seite.sperre():
        danach = waechter.schritt(root, compose, zustand, 100.0)
    assert compose.neustarts == [] and danach["neustarts"] == []
    assert danach["unhealthy_folge"] == 0  # wie pausiert: nach der Sperre drei neue Beobachtungen
    danach = waechter.schritt(root, compose, {**zustand}, 130.0)  # Sperre frei: jetzt wird neu gestartet
    assert compose.neustarts == [("0.3.0", "runtime")] and danach["neustarts"] == [130.0]


def test_schritt_gibt_die_sperre_nach_dem_neustart_frei(root):
    _state(root)
    compose = _Compose(root)
    waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 0.0)
    with bundles.ComposeRunner(root, run=lambda cmd, **kw: None).sperre(blockieren=False) as frei:
        assert frei is True


def test_schritt_liest_die_pause_unter_der_sperre_nochmal(root):
    """Hat der Updater zwischen Pruefung und Sperre einen Auftrag geschrieben, startet der Waechter nicht neu."""
    _state(root)
    compose = _Compose(root)
    echte_sperre = compose.sperre

    def sperre_mit_auftrag(blockieren=True):
        _state(root, in_progress=_auftrag())  # Updater war schneller
        return echte_sperre(blockieren)

    compose.sperre = sperre_mit_auftrag
    zustand = waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 0.0)
    assert compose.neustarts == [] and zustand["neustarts"] == [] and zustand["unhealthy_folge"] == 0


def test_schritt_pausiert_fragt_docker_gar_nicht(root):
    _state(root, **_system("probestart"))
    compose = _Compose(root)
    zustand = waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 0.0)
    assert compose.befehle == [] and zustand["unhealthy_folge"] == 0


def test_schritt_ohne_aktuelle_version_prueft_nichts(root):
    _state(root, current=None)
    compose = _Compose(root)
    zustand = waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 0.0)
    assert compose.befehle == [] and zustand["unhealthy_folge"] == 0


def test_ein_gescheiterter_neustart_ist_ein_warning_und_zaehlt_trotzdem(root, caplog):
    """Ein Neustart, der scheitert oder die Frist reisst, darf den Waechter nicht beenden und nicht endlos wiederholt
    werden: er zaehlt zu den drei je Stunde."""
    _state(root)

    class Haengt(_Compose):
        def restart(self, version, dienst):
            self.neustarts.append((version, dienst))
            raise bundles.ComposeError("restart: Frist von 120 s ueberschritten")

    compose = Haengt(root)
    with caplog.at_level(logging.WARNING, logger=waechter.logger.name):
        zustand = waechter.schritt(root, compose, {"unhealthy_folge": 2, "neustarts": [], "aufgegeben": False}, 5.0)
    assert zustand["neustarts"] == [5.0] and compose.neustarts == [("0.3.0", "runtime")]
    assert any(r.levelno == logging.WARNING and "Frist von 120 s" in r.getMessage() for r in caplog.records)


def test_ein_docker_ohne_antwort_gilt_als_keine_beobachtung(root):
    """`compose ps` scheitert (Docker steht): health() liefert {} - nicht ungesund, kein Neustart eines nicht laufenden Docker."""
    _state(root)
    compose = _Compose(root, fehler=OSError("kein docker"))
    zustand = dict(LEER)
    for sekunde in (0.0, 30.0, 60.0, 90.0):
        zustand = waechter.schritt(root, compose, zustand, sekunde)
    assert zustand["neustarts"] == [] and zustand["unhealthy_folge"] == 0
