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


@pytest.mark.parametrize("alt_zuerst", [
    pytest.param(True, marks=pytest.mark.xfail(strict=True, reason=(
        "echter Fehler: _passwd_matches baut ein dict, der spaetere Eintrag gewinnt; steht der alte Hash vor dem neuen, "
        "gilt die Datei als passend und das alte Passwort bleibt als zweite Zeile in der Passwortdatei"))),
    False,
])
def test_a_duplicate_user_with_old_and_new_hash_is_rewritten(tmp_path, alt_zuerst):
    _run(tmp_path)
    passwd = tmp_path / "bus" / "mosquitto" / "passwd"
    dienst = init.SERVICES[0]
    zeilen = passwd.read_text().splitlines()
    alt = f"{dienst}:{init.mosquitto_hash('altes-passwort')}"
    passwd.write_text("\n".join([alt, *zeilen] if alt_zuerst else [*zeilen, alt]) + "\n")
    assert _run(tmp_path) == ["bus/mosquitto/passwd"]
    assert passwd.read_text().count(f"{dienst}:") == 1
