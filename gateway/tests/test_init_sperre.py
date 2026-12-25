"""Init-Schritt im Sperrzustand (ACL der Laufzeit wird beim Wechsel neu geschrieben) und Passwortdatei mit doppeltem
Benutzer (alter und neuer Hash)."""
import pytest

from smartheat_gateway import betriebsart, init

_SET_RECHT = "topic write zigbee2mqtt/+/set"
_PERMIT_JOIN = "topic write zigbee2mqtt/bridge/request/permit_join"


def _run(tmp_path, token=None):
    counter = iter(range(1000))
    token = token or (lambda n=32: f"test-pw-{next(counter)}")
    return init.ensure(tmp_path / "bus", tmp_path / "zigbee2mqtt", tmp_path / "data", "ember", token=token)


def _acl_text(tmp_path) -> str:
    return (tmp_path / "bus" / "mosquitto" / "acl").read_text()


def test_locking_rewrites_the_acl_and_removes_the_set_right_of_the_runtime(tmp_path, monkeypatch):
    _run(tmp_path)
    assert _SET_RECHT in _acl_text(tmp_path)
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    assert _run(tmp_path) == ["bus/mosquitto/acl"]
    assert _SET_RECHT not in _acl_text(tmp_path)
    assert _PERMIT_JOIN in _acl_text(tmp_path)


def test_a_first_run_under_the_lock_writes_no_set_right(tmp_path, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    _run(tmp_path)
    assert _SET_RECHT not in _acl_text(tmp_path)


def test_a_locked_run_over_a_locked_acl_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    _run(tmp_path)
    assert _run(tmp_path, token=lambda n=32: "test-anderes") == []


def test_unlocking_restores_the_set_right_in_the_acl(tmp_path, monkeypatch):
    monkeypatch.setattr(betriebsart, "GESPERRT", True)
    _run(tmp_path)
    monkeypatch.setattr(betriebsart, "GESPERRT", False)
    assert _run(tmp_path) == ["bus/mosquitto/acl"]
    assert _SET_RECHT in _acl_text(tmp_path)


@pytest.mark.parametrize("stoeren", [
    pytest.param(lambda zeilen, alt: [alt, *zeilen], id="alter-hash-zuerst"),
    pytest.param(lambda zeilen, alt: [*zeilen, alt], id="alter-hash-zuletzt"),
    pytest.param(lambda zeilen, alt: [zeilen[0], *zeilen], id="gleiche-zeile-doppelt"),
    pytest.param(lambda zeilen, alt: [*zeilen, "ohne-doppelpunkt"], id="zeile-ohne-doppelpunkt"),
    pytest.param(lambda zeilen, alt: ["# von Hand", *zeilen], id="kommentar"),
    pytest.param(lambda zeilen, alt: [*zeilen, " "], id="leerzeile"),
    pytest.param(lambda zeilen, alt: [alt if z.startswith(f"{init.SERVICES[0]}:") else z for z in zeilen],
                 id="nur-ein-dienst-mit-altem-hash"),
])
def test_a_password_file_without_exactly_one_matching_line_per_service_is_rewritten(tmp_path, stoeren):
    """Genau ein passender Eintrag je Dienst, sonst schreibt der Init-Schritt neu: mit einem doppelten Benutzer startet
    Mosquitto 2.1.2 nicht ("Duplicate user"), der lokale Bus bliebe aus."""
    _run(tmp_path)
    passwd = tmp_path / "bus" / "mosquitto" / "passwd"
    zeilen = passwd.read_text().splitlines()
    alt = f"{init.SERVICES[0]}:{init.mosquitto_hash('altes-passwort')}"
    passwd.write_text("\n".join(stoeren(zeilen, alt)) + "\n")
    assert _run(tmp_path) == ["bus/mosquitto/passwd"]
    assert sorted(z.split(":", 1)[0] for z in passwd.read_text().splitlines()) == sorted(init.SERVICES)
    assert _run(tmp_path) == []  # die neuen Eintraege passen zu den gespeicherten Passwoertern beider Dienste
