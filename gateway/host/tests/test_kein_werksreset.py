"""Das Gateway hat keinen Knopf und keinen Werksreset mehr: kein Leser und kein Schreiber von `werksreset.json`, kein
Aufrufer eines Loeschwegs und keine Unit des Knopf-Dienstes. Eine Quelltext-Suche ueber alles unter `gateway/` ausser den
Tests und dem Changelog; sie faellt auf, wenn ein Rest oder ein neuer Weg dorthin auftaucht (das Zuruecksetzen laeuft nur
noch ueber die Abmeldung durch den Server)."""
import re
from pathlib import Path

GATEWAY = Path(__file__).resolve().parents[2]
ENDUNGEN = {".py", ".sh", ".service", ".timer", ".conf", ".json", ".yml", ".yaml", ".env", ".toml", ".cfg"}
# Bezeichner und Dateinamen (klein geschrieben); ein Wort in einem Satz ("nach einem Werksreset") ist kein Weg dorthin.
VERBOTEN = re.compile(r"werksreset|werks_reset|knopf\.json|led_knopf|smartheat_host\.knopf|smartheat-knopf|KNOPF_")


def _quellen() -> list[Path]:
    eigene = Path(__file__).resolve()
    return sorted(p for p in GATEWAY.rglob("*")
                  if p.is_file() and p.suffix in ENDUNGEN and p != eigene and "tests" not in p.relative_to(GATEWAY).parts
                  and "__pycache__" not in p.parts and "node_modules" not in p.parts)


def test_es_gibt_quellen_zum_durchsuchen():
    namen = {p.name for p in _quellen()}
    assert {"geraet_host.py", "led.py", "firstboot.py"} <= namen


def test_kein_modul_fuer_knopf_oder_werksreset_und_keine_knopf_unit():
    gefunden = [p.relative_to(GATEWAY).as_posix() for p in GATEWAY.rglob("*")
                if p.is_file() and p.stem in ("knopf", "werksreset", "smartheat-knopf") and "tests" not in p.relative_to(GATEWAY).parts]
    assert gefunden == []


def test_kein_leser_kein_schreiber_und_kein_loeschweg_im_quelltext():
    treffer = {p.relative_to(GATEWAY).as_posix(): sorted(set(m.group(0) for m in VERBOTEN.finditer(p.read_text())))
               for p in _quellen() if VERBOTEN.search(p.read_text())}
    assert treffer == {}
