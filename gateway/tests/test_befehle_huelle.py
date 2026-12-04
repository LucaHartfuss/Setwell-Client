"""Waechter: Geraetebefehle des Gateways, die einen Treiber ohne Schreibsperr-Huelle bauen.

Die Befehle (`befehle.HANDLERS`) bauen ihre Treiber ueber die Registry und lassen sie heute ungehuellt
(`betriebsart.huelle` umschliesst nur die Treiber der Laufzeit). Das ist nur vertretbar, solange diese Befehle
ausschliesslich lesen (Anmeldung, Erkennung, Messreihe, Anmeldedaten vergessen): ein Schreibaufruf dort wuerde erst an
der letzten Schranke (`betriebsart.pruefen`) laut abbrechen. Dieser Test haelt statisch fest, welche Stellen und welche
Befehle einen Treiber ohne Huelle bauen. Jeder weitere Befehl und jede weitere Baustelle ohne Huelle macht ihn rot: dann
den Treiber mit `betriebsart.huelle(...)` bauen oder, nur wenn der Befehl nachweislich nur liest, die Erlaubnislisten hier
bewusst erweitern.

Was als Bau gilt (ausserhalb von `drivers/`, ausser innerhalb von `betriebsart.huelle(...)`): `create` der Registry (auch
per `from ... import create`, Alias oder `getattr`), jede Nutzung von `DRIVERS` ausser Pruefung auf Enthaltensein,
Schluesselliste und Schleifen ueber `items()`/`values()`, deren Schleifenvariable nicht aufgerufen wird, sowie die direkte
Instanz einer in `drivers/` definierten Klasse. Die Befehle ergeben sich aus dem Aufrufgraphen: jede Namens- und
Modulverwendung (auch als Argument, etwa `submit(_driver, ...)`) zaehlt, aufgeloest je Modul ueber dessen Importe.
Grenzen: rein statisch; Methoden (`self.x`), dynamische Importe und weitergereichte Klassen sieht er nicht. Die letzte
Schranke bleibt `betriebsart.pruefen()`. Der Geraetekern (`smartheat_device`) kennt keine Treiber."""
import ast
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

from smartheat_gateway import befehle

QUELLE = Path(befehle.__file__).parent
REGISTRY_PUNKTNAME = "smartheat_gateway.drivers.registry"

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

_FUNKTION = (ast.FunctionDef, ast.AsyncFunctionDef)
SCHREIB_METHODEN = frozenset({"write", "write_group", "execute", "_execute"})


def _punkt(knoten: ast.AST) -> str | None:
    """`a.b.c` fuer eine Kette aus Namen und Attributen, sonst None."""
    if isinstance(knoten, ast.Name):
        return knoten.id
    if isinstance(knoten, ast.Attribute) and (vorn := _punkt(knoten.value)) is not None:
        return f"{vorn}.{knoten.attr}"
    return None


def _registry_namen(baum: ast.Module) -> tuple[set[str], set[str], set[str]]:
    """Namen im Modul fuer: die Registry, `create` und `DRIVERS` (nach Import, auch mit Alias)."""
    registry, create, drivers = set(), set(), set()
    for k in ast.walk(baum):
        if isinstance(k, ast.Import):
            registry.update(a.asname for a in k.names if a.name == REGISTRY_PUNKTNAME and a.asname)
        elif isinstance(k, ast.ImportFrom):
            modul = k.module or ""
            for a in k.names:
                lokal = a.asname or a.name
                if a.name == "registry" and (modul.endswith("drivers") or (k.level and not modul)):
                    registry.add(lokal)
                elif modul.endswith("registry") and a.name in ("create", "*"):
                    create.add(lokal if a.name != "*" else "create")
                if modul.endswith("registry") and a.name in ("DRIVERS", "*"):
                    drivers.add(lokal if a.name != "*" else "DRIVERS")
    return registry, create, drivers


def _eltern(baum: ast.AST) -> dict[int, ast.AST]:
    return {id(kind): knoten for knoten in ast.walk(baum) for kind in ast.iter_child_nodes(knoten)}


def _schleifenvariablen(ziel: ast.AST) -> set[str]:
    return {k.id for k in ast.walk(ziel) if isinstance(k, ast.Name)}


def _baukandidaten(baum: ast.Module, treiberklassen: frozenset[str]) -> list[ast.AST]:
    """Alle Knoten, die einen Treiber bauen oder die Treiberklassen herausgeben, ohne die Huelle zu beachten."""
    registry, create, drivers = _registry_namen(baum)
    eltern = _eltern(baum)

    def ist_registry(knoten: ast.AST) -> bool:
        return _punkt(knoten) in registry or _punkt(knoten) == REGISTRY_PUNKTNAME

    def ist_drivers(knoten: ast.AST) -> bool:
        return ((isinstance(knoten, ast.Attribute) and knoten.attr == "DRIVERS" and ist_registry(knoten.value))
                or (isinstance(knoten, ast.Name) and knoten.id in drivers))

    def drivers_harmlos(knoten: ast.AST) -> bool:
        eltern_knoten = eltern.get(id(knoten))
        if isinstance(eltern_knoten, ast.Compare):
            return all(isinstance(o, (ast.In, ast.NotIn)) for o in eltern_knoten.ops) and knoten is not eltern_knoten.left
        if isinstance(eltern_knoten, ast.For | ast.comprehension):
            return eltern_knoten.iter is knoten  # Schleife ueber die Schluessel
        if isinstance(eltern_knoten, ast.Call):
            return (isinstance(eltern_knoten.func, ast.Name)
                    and eltern_knoten.func.id in ("sorted", "len", "tuple", "list", "set", "frozenset"))
        if isinstance(eltern_knoten, ast.Attribute) and isinstance(eltern.get(id(eltern_knoten)), ast.Call):
            aufruf = eltern[id(eltern_knoten)]
            if eltern_knoten.attr == "keys":
                return True
            if eltern_knoten.attr in ("items", "values"):
                # die Klassen selbst werden nur gelesen (kind), solange die Schleifenvariable nie aufgerufen wird
                schleife = eltern.get(id(aufruf))
                if not isinstance(schleife, ast.For | ast.comprehension) or schleife.iter is not aufruf:
                    return False
                namen = _schleifenvariablen(schleife.target)
                rumpf = schleife if isinstance(schleife, ast.For) else eltern.get(id(schleife), schleife)
                return not any(isinstance(k, ast.Call) and isinstance(k.func, ast.Name) and k.func.id in namen
                               for k in ast.walk(rumpf))
        return False

    gehuellt: set[int] = set()
    for k in ast.walk(baum):
        if isinstance(k, ast.Call) and (_punkt(k.func) or "").split(".")[-1] == "huelle":
            gehuellt.update(id(d) for arg in k.args for d in ast.walk(arg))

    kandidaten = []
    for k in ast.walk(baum):
        if id(k) in gehuellt:
            continue
        if isinstance(k, ast.Call):
            f = k.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            if (isinstance(f, ast.Attribute) and f.attr == "create" and ist_registry(f.value)) \
                    or (isinstance(f, ast.Name) and f.id in create) \
                    or (isinstance(f, ast.Name) and f.id == "getattr" and k.args and ist_registry(k.args[0])) \
                    or name in treiberklassen:
                kandidaten.append(k)
        elif ist_drivers(k) and not drivers_harmlos(k):
            kandidaten.append(k)
    return kandidaten


def _einheiten(baum: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Oberste Einheiten eines Moduls: Funktion, Klasse oder der Rest auf Modulebene."""
    for k in baum.body:
        yield (k.name, k) if isinstance(k, (*_FUNKTION, ast.ClassDef)) else ("<modul>", k)


def _bau_einheiten(baum: ast.Module, treiberklassen: frozenset[str]) -> set[str]:
    kandidaten = {id(k) for k in _baukandidaten(baum, treiberklassen)}
    return {name for name, einheit in _einheiten(baum) if any(id(k) in kandidaten for k in ast.walk(einheit))}


@cache
def _quellen() -> dict[str, str]:
    """Modulname (`befehle`, `pfad.modul`) -> Quelltext aller Dateien des Gateways ausser `drivers/`."""
    return {".".join(p.relative_to(QUELLE).with_suffix("").parts): p.read_text(encoding="utf-8")
            for p in sorted(QUELLE.rglob("*.py")) if "drivers" not in p.relative_to(QUELLE).parts}


@cache
def _treiberklassen() -> frozenset[str]:
    """Klassen aus `drivers/` mit einer schreibenden Methode (Treiber und die API-Klasse): ihre Instanz ausserhalb von
    `drivers/` waere ein Treiberbau am Register vorbei. Bausteine ohne Schreibweg (Token-Ablage) zaehlen nicht."""
    namen = set()
    for p in (QUELLE / "drivers").rglob("*.py"):
        for k in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(k, ast.ClassDef) and any(
                    isinstance(m, _FUNKTION) and m.name in SCHREIB_METHODEN for m in k.body):
                namen.add(k.name)
    return frozenset(namen)


@cache
def _baeume() -> dict[str, ast.Module]:
    return {modul: ast.parse(text) for modul, text in _quellen().items()}


def _baustellen(baeume: dict[str, ast.Module], treiberklassen: frozenset[str]) -> set[str]:
    return {f"{modul.replace('.', '/')}.py::{name}" for modul, baum in baeume.items()
            for name in _bau_einheiten(baum, treiberklassen)}


def _importe(baum: ast.Module, module: set[str]) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """Alias -> Modul und Name -> (Modul, Funktion) aus den Importen eines Moduls (nur Module des Gateways)."""
    alias: dict[str, str] = {}
    namen: dict[str, tuple[str, str]] = {}
    for k in ast.walk(baum):
        if isinstance(k, ast.Import):
            for a in k.names:
                if a.name.startswith("smartheat_gateway.") and a.name.removeprefix("smartheat_gateway.") in module and a.asname:
                    alias[a.asname] = a.name.removeprefix("smartheat_gateway.")
        elif isinstance(k, ast.ImportFrom):
            vorn = (k.module or "").removeprefix("smartheat_gateway").removeprefix(".")
            if k.module == "smartheat_gateway" or (k.level and not k.module):
                for a in k.names:
                    if a.name in module:
                        alias[a.asname or a.name] = a.name
            elif vorn in module and (k.level or (k.module or "").startswith("smartheat_gateway.")):
                for a in k.names:
                    namen[a.asname or a.name] = (vorn, a.name)
    return alias, namen


def _erreichte_befehle(baeume: dict[str, ast.Module], handler: dict[str, tuple[str, str]],
                       treiberklassen: frozenset[str]) -> set[str]:
    """Befehle, deren Handler ueber Verwendungen von Namen (je Modul aufgeloest) eine Baustelle ohne Huelle erreicht."""
    funktionen = {m: {k.name: k for k in b.body if isinstance(k, _FUNKTION)} for m, b in baeume.items()}
    importe = {m: _importe(b, set(baeume)) for m, b in baeume.items()}
    baustellen = {(m, n) for m, b in baeume.items() for n in _bau_einheiten(b, treiberklassen) if n in funktionen[m]}

    def verwendet(modul: str, name: str) -> Iterator[tuple[str, str]]:
        alias, namen = importe[modul]
        for k in ast.walk(funktionen[modul][name]):
            if isinstance(k, ast.Name) and isinstance(k.ctx, ast.Load):
                if k.id in funktionen[modul]:
                    yield modul, k.id
                elif k.id in namen:
                    yield namen[k.id]
            elif isinstance(k, ast.Attribute) and isinstance(k.value, ast.Name) and k.value.id in alias:
                yield alias[k.value.id], k.attr

    def erreicht(stelle: tuple[str, str], besucht: set[tuple[str, str]]) -> bool:
        if stelle in baustellen:
            return True
        if stelle in besucht or stelle[1] not in funktionen.get(stelle[0], {}):
            return False
        besucht.add(stelle)
        return any(erreicht(weiter, besucht) for weiter in verwendet(*stelle))

    return {kind for kind, stelle in handler.items() if erreicht(stelle, set())}


def _handler_stellen() -> dict[str, tuple[str, str]]:
    return {kind: ("befehle", funktion.__name__) for kind, funktion in befehle.HANDLERS.items()}


def test_the_driver_classes_of_the_registry_are_known_to_the_scanner():
    from smartheat_gateway.drivers import registry
    assert {t.__name__ for t in registry.DRIVERS.values()} <= _treiberklassen()


def test_every_driver_built_without_shell_is_on_the_allowlist():
    gefunden = _baustellen(_baeume(), _treiberklassen())
    assert gefunden == ERLAUBTE_BAUSTELLEN, (
        "Treiber ohne Schreibsperr-Huelle gebaut: mit betriebsart.huelle(...) umschliessen oder, nur wenn die Stelle "
        f"nachweislich nur liest, in ERLAUBTE_BAUSTELLEN aufnehmen. neu: {sorted(gefunden - ERLAUBTE_BAUSTELLEN)}. "
        f"Entfallen ({sorted(ERLAUBTE_BAUSTELLEN - gefunden)}): den Eintrag in ERLAUBTE_BAUSTELLEN und die betroffenen "
        "Befehle in ERLAUBTE_BEFEHLE_OHNE_HUELLE streichen.")


def test_every_command_without_shell_is_on_the_allowlist():
    gefunden = _erreichte_befehle(_baeume(), _handler_stellen(), _treiberklassen())
    assert gefunden == ERLAUBTE_BEFEHLE_OHNE_HUELLE, (
        "Befehl mit Treiber ohne Schreibsperr-Huelle: den Treiber mit betriebsart.huelle(...) bauen oder, nur wenn der "
        f"Befehl nachweislich nur liest, in ERLAUBTE_BEFEHLE_OHNE_HUELLE aufnehmen. neu: "
        f"{sorted(gefunden - ERLAUBTE_BEFEHLE_OHNE_HUELLE)}. Entfallen ({sorted(ERLAUBTE_BEFEHLE_OHNE_HUELLE - gefunden)}): "
        "den Eintrag in ERLAUBTE_BEFEHLE_OHNE_HUELLE und gegebenenfalls ERLAUBTE_BAUSTELLEN streichen.")


# --- Selbstproben: jeder Zweig des Suchers muss anschlagen, die harmlosen Formen nicht ---

KLASSEN = frozenset({"MeinTreiber"})
IMPORT = "from smartheat_gateway.drivers import registry\n"

BAUT = {
    "create": IMPORT + "def f(p):\n    return registry.create('x', {}, p)\n",
    "create_importiert": "from smartheat_gateway.drivers.registry import create\ndef f(p):\n    return create('x', {}, p)\n",
    "create_umbenannt": "from smartheat_gateway.drivers.registry import create as bauen\ndef f(p):\n    return bauen('x', {}, p)\n",
    "registry_alias": "from smartheat_gateway.drivers import registry as r\ndef f(p):\n    return r.create('x', {}, p)\n",
    "registry_modul_alias": "import smartheat_gateway.drivers.registry as r\ndef f(p):\n    return r.create('x', {}, p)\n",
    "registry_voller_name": "import smartheat_gateway.drivers.registry\n"
                            "def f(p):\n    return smartheat_gateway.drivers.registry.create('x', {}, p)\n",
    "drivers_subscript": IMPORT + "def f(x):\n    return registry.DRIVERS[x]({})\n",
    "drivers_zugewiesen": IMPORT + "def f(x):\n    klasse = registry.DRIVERS[x]\n    return klasse({})\n",
    "drivers_importiert": "from smartheat_gateway.drivers.registry import DRIVERS\ndef f(x):\n    return DRIVERS[x]({})\n",
    "drivers_get": IMPORT + "def f(x):\n    return registry.DRIVERS.get(x)\n",
    "drivers_schleife_ruft_auf": IMPORT + "def f():\n    for _, klasse in registry.DRIVERS.items():\n        klasse({})\n",
    "drivers_values_ruft_auf": IMPORT + "def f():\n    return [k({}) for k in registry.DRIVERS.values()]\n",
    "getattr": IMPORT + "def f(p):\n    return getattr(registry, 'create')('x', {}, p)\n",
    "direkte_instanz": "from x import MeinTreiber\ndef f(p):\n    return MeinTreiber({}, p)\n",
    "direkte_instanz_attribut": "import x\ndef f(p):\n    return x.MeinTreiber({}, p)\n",
    "methode_in_klasse": IMPORT + "class K:\n    def m(self, p):\n        return registry.create('x', {}, p)\n",
    "modulebene": IMPORT + "TREIBER = registry.create('x', {}, None)\n",
}

HARMLOS = {
    "mit_huelle": "from smartheat_gateway import betriebsart\n" + IMPORT
                  + "def f(p):\n    return betriebsart.huelle(registry.create('x', {}, p))\n",
    "mit_huelle_subscript": "from smartheat_gateway import betriebsart\n" + IMPORT
                            + "def f(x):\n    return betriebsart.huelle(registry.DRIVERS[x]({}))\n",
    "enthalten": IMPORT + "def f(x):\n    return x in registry.DRIVERS and x not in registry.DRIVERS\n",
    "schluessel": IMPORT + "def f():\n    return sorted(registry.DRIVERS), list(registry.DRIVERS.keys()), len(registry.DRIVERS)\n",
    "schluesselschleife": IMPORT + "def f():\n    for kennung in registry.DRIVERS:\n        print(kennung)\n",
    "items_nur_lesen": IMPORT + "def f():\n    for kennung, klasse in registry.DRIVERS.items():\n        print(kennung, klasse.kind)\n",
    "ausnahme_gleichen_namens": "def f():\n    raise DriverError('x')\n",
}


@pytest.mark.parametrize("fall", sorted(BAUT))
def test_the_scanner_finds_a_driver_built_without_shell(fall):
    assert _bau_einheiten(ast.parse(BAUT[fall]), KLASSEN), fall


@pytest.mark.parametrize("fall", sorted(HARMLOS))
def test_the_scanner_ignores_harmless_forms(fall):
    assert _bau_einheiten(ast.parse(HARMLOS[fall]), KLASSEN) == set(), fall


def _graph(quellen: dict[str, str], handler: dict[str, tuple[str, str]]) -> set[str]:
    return _erreichte_befehle({m: ast.parse(q) for m, q in quellen.items()}, handler, KLASSEN)


BAUSTELLE = IMPORT + "def treiber_pruefen(p):\n    return registry.create('x', {}, p)\n"
IMPORTE_BEFEHLE = "from smartheat_gateway import config as gateway_config\nfrom smartheat_gateway.config import treiber_pruefen\n"


def test_the_graph_resolves_plain_names_in_the_module_they_belong_to():
    """`config.neu` ruft `treiber_pruefen()` im eigenen Modul auf; `befehle` hat keine Funktion dieses Namens."""
    quellen = {
        "config": BAUSTELLE + "def neu(p):\n    return treiber_pruefen(p)\n",
        "befehle": "from smartheat_gateway import config as gateway_config\n"
                   "def h(ctx, p):\n    return gateway_config.neu(p)\n",
    }
    assert _graph(quellen, {"h": ("befehle", "h")}) == {"h"}


def test_the_graph_does_not_mix_up_equally_named_functions_of_two_modules():
    quellen = {
        "config": BAUSTELLE + "def neu(p):\n    return 1\n",
        "befehle": "from smartheat_gateway import config as gateway_config\n"
                   "def neu(p):\n    return 1\n"
                   "def h(ctx, p):\n    return neu(p)\n",
    }
    assert _graph(quellen, {"h": ("befehle", "h")}) == set()


@pytest.mark.parametrize("verweis", [
    "ctx.hintergrund.submit(_baue, p)",
    "functools.partial(_baue, p)",
    "register(_baue)",
])
def test_the_graph_counts_references_as_reaching(verweis):
    quellen = {"befehle": BAUSTELLE.replace("treiber_pruefen", "_baue") + f"def h(ctx, p):\n    return {verweis}\n"}
    assert _graph(quellen, {"h": ("befehle", "h")}) == {"h"}


def test_the_graph_follows_from_imported_names_and_ignores_unreachable_builders():
    quellen = {
        "config": BAUSTELLE,
        "befehle": IMPORTE_BEFEHLE + "def h(ctx, p):\n    return treiber_pruefen(p)\ndef g(ctx, p):\n    return 1\n",
    }
    assert _graph(quellen, {"h": ("befehle", "h"), "g": ("befehle", "g")}) == {"h"}
