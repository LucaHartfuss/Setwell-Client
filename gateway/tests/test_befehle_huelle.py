"""Waechter: Gerätebefehle des Gateways, die einen Treiber ohne Schreibsperr-Huelle bauen.

Die Befehle (`befehle.HANDLERS`) bauen ihre Treiber ueber `registry.create(...)` und lassen sie heute ungehuellt
(`betriebsart.huelle` umschliesst nur die Treiber der Laufzeit). Das ist nur vertretbar, solange diese Befehle
ausschliesslich lesen (Anmeldung, Erkennung, Messreihe, Anmeldedaten vergessen): ein Schreibaufruf dort wuerde erst an
der letzten Schranke (`betriebsart.pruefen`) laut abbrechen. Dieser Test haelt fest, welche Stellen und welche Befehle
einen Treiber ohne Huelle bauen. Jeder weitere Befehl und jede weitere Baustelle ohne Huelle macht ihn rot: dann den
Treiber mit `betriebsart.huelle(...)` bauen oder, nur wenn der Befehl nachweislich nur liest, die Erlaubnisliste hier
bewusst um ihn erweitern.

Der Geraetekern (`smartheat_device`, Befehle hinweis, zertifikat_erneuern u. a.) kennt keine Treiber und braucht keine
Huelle; sein Befehlsregister ist hier nicht Gegenstand."""
import ast
from pathlib import Path

import pytest

from smartheat_gateway import befehle

QUELLE = Path(befehle.__file__).parent

#: Stellen, an denen ein Treiber ohne Huelle gebaut wird, heute alle nur lesend (Datei::Funktion).
ERLAUBTE_BAUSTELLEN = frozenset({
    "befehle.py::_driver",  # Anmeldung, Erkennung, Messreihe der Befehle
    "config.py::treiber_pruefen",  # nimmt die Parameter an, ohne Netz und ohne Schreiben
    "geraet_host.py::vergessen",  # forget_credentials beim Abmelden und Aufraeumen
})

#: Befehle, die ueber diese Baustellen einen ungehuellten Treiber erreichen, heute alle nur lesend.
ERLAUBTE_BEFEHLE_OHNE_HUELLE = frozenset({
    "driver_login",  # Anmeldung des Treibers (Cloud-Login)
    "inventory",  # Erkennung und Messreihe des Treibers
})


def _ist_aufruf(knoten: ast.AST, objekt: str, name: str) -> bool:
    return (isinstance(knoten, ast.Call) and isinstance(knoten.func, ast.Attribute) and knoten.func.attr == name
            and isinstance(knoten.func.value, ast.Name) and knoten.func.value.id == objekt)


def _baum(datei: Path) -> ast.Module:
    return ast.parse(datei.read_text())


def _funktionen(baum: ast.Module) -> dict[str, ast.FunctionDef]:
    return {k.name: k for k in baum.body if isinstance(k, ast.FunctionDef)}


def _treiber_bauten(funktion: ast.AST) -> list[ast.Call]:
    """Aufrufe `registry.create(...)` oder `registry.DRIVERS[...](...)` ausserhalb einer Huelle."""
    gehuellt = {id(arg) for k in ast.walk(funktion) if _ist_aufruf(k, "betriebsart", "huelle") for arg in k.args}  # type: ignore[attr-defined]
    bauten = []
    for knoten in ast.walk(funktion):
        direkt = (isinstance(knoten, ast.Call) and isinstance(knoten.func, ast.Subscript)
                  and isinstance(knoten.func.value, ast.Attribute) and knoten.func.value.attr == "DRIVERS")
        if (_ist_aufruf(knoten, "registry", "create") or direkt) and id(knoten) not in gehuellt:
            bauten.append(knoten)
    return bauten  # type: ignore[return-value]


def test_every_driver_built_without_shell_is_on_the_allowlist():
    """Quelltext des Gateways (ohne Treiber-Pakete): jede Stelle, die einen Treiber ohne Huelle baut, ist erlaubt."""
    gefunden = set()
    for datei in sorted(QUELLE.glob("*.py")):
        for name, funktion in _funktionen(_baum(datei)).items():
            if _treiber_bauten(funktion):
                gefunden.add(f"{datei.name}::{name}")
        # Klassenmethoden und Verschachteltes zaehlen zur umschliessenden Stelle ihrer obersten Funktion bzw. Klasse
        for klasse in (k for k in _baum(datei).body if isinstance(k, ast.ClassDef)):
            if _treiber_bauten(klasse):
                gefunden.add(f"{datei.name}::{klasse.name}")
        for k in _baum(datei).body:  # Treiberbau auf Modulebene
            if not isinstance(k, (ast.FunctionDef, ast.ClassDef)) and _treiber_bauten(k):
                gefunden.add(f"{datei.name}::<modul>")
    assert gefunden == ERLAUBTE_BAUSTELLEN, (
        "Treiber ohne Schreibsperr-Huelle gebaut: mit betriebsart.huelle(...) umschliessen oder, nur wenn die Stelle "
        f"nachweislich nur liest, in ERLAUBTE_BAUSTELLEN aufnehmen. neu: {sorted(gefunden - ERLAUBTE_BAUSTELLEN)}, "
        f"entfallen: {sorted(ERLAUBTE_BAUSTELLEN - gefunden)}")


def _erreichen_ungehuellten_treiber() -> set[str]:
    """Befehle, deren Handler (ueber Aufrufe in befehle.py und gateway_config.*) eine erlaubte Baustelle erreicht."""
    module = {"befehle": _funktionen(_baum(QUELLE / "befehle.py")), "config": _funktionen(_baum(QUELLE / "config.py"))}
    baustellen = {(s.split("::")[0][:-3], s.split("::")[1]) for s in ERLAUBTE_BAUSTELLEN}

    def erreicht(modul: str, name: str, besucht: set) -> bool:
        if (modul, name) in baustellen:
            return True
        if (modul, name) in besucht or name not in module[modul]:
            return False
        besucht.add((modul, name))
        for k in ast.walk(module[modul][name]):
            if not isinstance(k, ast.Call):
                continue
            if isinstance(k.func, ast.Name) and erreicht("befehle", k.func.id, besucht):
                return True
            if (isinstance(k.func, ast.Attribute) and isinstance(k.func.value, ast.Name)
                    and k.func.value.id == "gateway_config" and erreicht("config", k.func.attr, besucht)):
                return True
        return False

    return {kind for kind, handler in befehle.HANDLERS.items() if erreicht("befehle", handler.__name__, set())}


def test_every_command_without_shell_is_on_the_allowlist():
    gefunden = _erreichen_ungehuellten_treiber()
    assert gefunden == ERLAUBTE_BEFEHLE_OHNE_HUELLE, (
        "Befehl mit Treiber ohne Schreibsperr-Huelle: den Treiber mit betriebsart.huelle(...) bauen oder, nur wenn der "
        f"Befehl nachweislich nur liest, in ERLAUBTE_BEFEHLE_OHNE_HUELLE aufnehmen. neu: "
        f"{sorted(gefunden - ERLAUBTE_BEFEHLE_OHNE_HUELLE)}, entfallen: {sorted(ERLAUBTE_BEFEHLE_OHNE_HUELLE - gefunden)}")


def test_the_walker_sees_a_driver_built_without_shell():
    """Selbstprobe des Suchers: ein Bau ohne Huelle wird gefunden, einer mit Huelle nicht."""
    ohne = ast.parse("def f():\n    return registry.create('x', {}, p)\n").body[0]
    mit = ast.parse("def f():\n    return betriebsart.huelle(registry.create('x', {}, p))\n").body[0]
    assert len(_treiber_bauten(ohne)) == 1
    assert _treiber_bauten(mit) == []


@pytest.mark.parametrize("kind", sorted(befehle.HANDLERS))
def test_every_registered_command_is_decided(kind):
    """Jeder Befehl ist entweder ohne Huelle erlaubt oder baut keinen ungehuellten Treiber."""
    assert (kind in ERLAUBTE_BEFEHLE_OHNE_HUELLE) == (kind in _erreichen_ungehuellten_treiber())
