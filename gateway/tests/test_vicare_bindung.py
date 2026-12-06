"""Bindung der Token-Datei an die Anlage: ein fremdes Konto ersetzt sie nie; die Bindung entsteht lokal, nie aus der
Konfiguration des Servers."""
import json

import pytest
from conftest import EIN_KONTO
from fake_vicare.server import GATEWAY, GOOD_CODE, INSTALLATION, FakeVicare
from test_vicare_driver import BEGIN, FINISH, PARAMETER

from smartheat_gateway.drivers.base import DriverError
from smartheat_gateway.drivers.vicare_cloud import api as vicare
from smartheat_gateway.drivers.vicare_cloud import oauth
from smartheat_gateway.drivers.vicare_cloud.driver import ViCareCloudDriver
from smartheat_gateway.paths import Paths
from smartheat_gateway.quota import QuotaExhausted

PORTAL_REDIRECT = "https://portal.setwell.de/oauth/callback"
GUTE_PARAMS = {"client_id": "0123456789abcdef0123456789abcdef", "redirect_uri": PORTAL_REDIRECT,
               "scope": "IoT User offline_access"}
ANLAGE_A = {"installation_id": 2012345, "gateway_serial": "7637415000000001"}
ANLAGE_B = {"installation_id": 2099999, "gateway_serial": "7637415000009999"}


@pytest.fixture(autouse=True)
def _portal_des_baus(monkeypatch):
    monkeypatch.setenv("SHG_PORTAL_BASE_URL", "https://portal.setwell.de")


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class _Konto:
    """Ersatz fuer `sichten`: die Anlagen eines Kontos (je zwei Geraete); merkt sich Token und den Inhalt der
    Token-Datei im Moment der Pruefung (er muss dann noch der alte sein)."""

    def __init__(self, pfad, *anlagen, fehler=None):
        self.pfad, self.anlagen, self.fehler = pfad, anlagen, fehler
        self.token, self.datei_bei_pruefung = [], []

    def __call__(self, access_token):
        self.token.append(access_token)
        self.datei_bei_pruefung.append(self.pfad.read_bytes() if self.pfad.exists() else None)
        if self.fehler is not None:
            raise self.fehler
        return [{**a, "device_id": str(n), "device_type": "heating", "model_id": "x"}
                for a in self.anlagen for n in (0, 1)]


def _kennung(anlage) -> tuple[int, str]:
    return anlage["installation_id"], anlage["gateway_serial"]


def _nie(access_token):
    """Das alte Konto wird nur ohne Bindung und mit gespeichertem Token befragt: sonst ist ein Aufruf ein Fehler."""
    raise AssertionError("sichten_alt darf hier nicht aufgerufen werden")


def _gebunden(tmp_path, wall=None):
    """TokenStore mit angemeldetem, an ANLAGE_A gebundenem Konto (Zugang `zugang1`)."""
    zaehler = iter(range(1, 100))

    def post(url, data, timeout):
        n = next(zaehler)
        return _Resp(200, {"access_token": f"zugang{n}", "refresh_token": f"erneuern{n}", "expires_in": 3600})

    pfad = tmp_path / "vicare.json"
    tokens = oauth.TokenStore(pfad, wall=wall or (lambda: 5000.0), iam="https://iam.test", post=post)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("c1", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    return tokens


def _ohne_offene_anmeldung(pfad) -> bytes:
    """Erwartete Bytes nach einem abgelehnten Abschluss: wie vorher, nur die verbrauchte offene Anmeldung fehlt."""
    daten = json.loads(pfad.read_text())
    daten.pop("pending", None)
    ziel = pfad.with_name("erwartet.json")
    oauth.dateien.schreiben_json(ziel, daten, modus=oauth.dateien.PRIVAT)
    return ziel.read_bytes()


def test_the_first_finish_with_a_seen_configured_installation_binds_it_locally(tmp_path):
    tokens = _gebunden(tmp_path)
    datei = json.loads((tmp_path / "vicare.json").read_text())
    assert datei["bindung"] == ANLAGE_A and tokens.access_token() == "zugang1"
    assert "pending" not in datei


def _ungebunden(tmp_path, post=None):
    """TokenStore ohne Datei; jede Token-Antwort ist `zugangN`/`erneuernN` (oder `post`)."""
    zaehler = iter(range(1, 100))

    def standard(url, data, timeout):
        n = next(zaehler)
        return _Resp(200, {"access_token": f"zugang{n}", "refresh_token": f"erneuern{n}", "expires_in": 3600})

    pfad = tmp_path / "vicare.json"
    return pfad, oauth.TokenStore(pfad, wall=lambda: 5000.0, iam="https://iam.test", post=post or standard)


KANDIDAT_A = _kennung(ANLAGE_A)


def _anmelden_ungebunden(tokens, pfad, neu, alt=_nie, kandidat=KANDIDAT_A):
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("c", sichten=_Konto(pfad, *neu), sichten_alt=alt, kandidat=kandidat)


def test_without_a_binding_and_without_an_old_token_replacing_is_free_and_nothing_unseen_is_bound(tmp_path):
    pfad, tokens = _ungebunden(tmp_path)
    for kandidat, neu in ((None, ANLAGE_B), (_kennung(ANLAGE_A), ANLAGE_B)):
        _anmelden_ungebunden(tokens, pfad, (neu,), kandidat=kandidat)
        assert "bindung" not in json.loads(pfad.read_text())  # nichts genannt oder nichts gesehen: keine Bindung
        tokens.forget()  # kein alter Token mehr
    _anmelden_ungebunden(tokens, pfad, (ANLAGE_A,))
    assert json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_without_the_checks_the_call_is_refused_by_the_signature(tmp_path):
    pfad, tokens = _ungebunden(tmp_path)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(TypeError):
        tokens.anmeldung_abschliessen("c")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        tokens.anmeldung_abschliessen("c", sichten=_Konto(pfad, ANLAGE_A))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        tokens.anmeldung_abschliessen("c", sichten_alt=_nie)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        tokens.anmeldung_abschliessen("c", None, None)  # type: ignore[misc]  # nur per Schluesselwort
    assert not tokens.logged_in()


# --- ungebunden, aber mit altem Token: die Konfiguration des Servers muss beide Konten treffen ---

def _mit_altem_token(tmp_path, anlagen_alt=(ANLAGE_A,)):
    """Angemeldet ohne Bindung (wie nach einem Update); liefert pfad, tokens und die Datei vor der neuen Anmeldung."""
    pfad, tokens = _ungebunden(tmp_path)
    _anmelden_ungebunden(tokens, pfad, (ANLAGE_B,))  # das Konto sieht A nicht: kein Binden
    assert tokens.logged_in() and "bindung" not in json.loads(pfad.read_text())
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    return pfad, tokens, _ohne_offene_anmeldung(pfad)


def test_an_unbound_old_token_and_a_configuration_on_a_foreign_installation_is_refused(tmp_path):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    alt = _Konto(pfad, ANLAGE_A)  # das bisherige Konto sieht nur die eigene Anlage
    with pytest.raises(oauth.ForeignAccount):
        # kompromittierter Server: Konfiguration auf eine Anlage, die nur das neue (fremde) Konto sieht
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B), sichten_alt=alt, kandidat=_kennung(ANLAGE_B))
    assert pfad.read_bytes() == erwartet and tokens.access_token() == "zugang1"
    assert alt.token == ["zugang1"]


def test_an_unbound_old_token_is_replaced_and_bound_when_both_accounts_see_the_candidate(tmp_path):
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    alt = _Konto(pfad, ANLAGE_A, ANLAGE_B)
    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=alt, kandidat=_kennung(ANLAGE_A))
    assert tokens.access_token() == "zugang2" and json.loads(pfad.read_text())["bindung"] == ANLAGE_A
    assert alt.token == ["zugang1"]


def test_an_unbound_old_token_is_refused_when_only_the_new_account_sees_the_candidate(tmp_path):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_Konto(pfad, ANLAGE_B),
                                      kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet


def test_an_unbound_old_token_is_refused_when_only_the_old_account_sees_the_candidate(tmp_path):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B), sichten_alt=_Konto(pfad, ANLAGE_A),
                                      kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet


def test_an_unbound_old_token_without_a_candidate_is_refused_for_an_account_that_sees_only_another_installation(tmp_path):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B), sichten_alt=_Konto(pfad, ANLAGE_A))
    assert pfad.read_bytes() == erwartet


def test_an_unbound_old_token_without_a_candidate_is_refused_when_the_new_account_sees_only_part_of_the_old_ones(tmp_path):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_Konto(pfad, ANLAGE_A, ANLAGE_B))
    assert pfad.read_bytes() == erwartet


def test_an_unbound_old_token_without_a_candidate_is_replaced_freely_by_an_account_seeing_all_the_old_installations(tmp_path):
    # Einrichtung abgebrochen, der Kunde meldet sich mit demselben Konto neu an (das neue darf mehr sehen)
    for neu in ((ANLAGE_A,), (ANLAGE_A, ANLAGE_B)):
        pfad, tokens, _ = _mit_altem_token(tmp_path / str(len(neu)))
        alt = _Konto(pfad, ANLAGE_A)
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, *neu), sichten_alt=alt)
        assert tokens.access_token() == "zugang2" and alt.token == ["zugang1"]
        assert "bindung" not in json.loads(pfad.read_text())  # ohne Kandidat entsteht keine Bindung


def test_an_unbound_old_token_without_a_candidate_is_replaced_when_the_old_account_sees_no_installation(tmp_path):
    # erst das falsche Konto angemeldet, die Erkennung findet keine Anlage, der Kunde meldet sich mit dem richtigen neu an
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    alt = _Konto(pfad)  # das bisherige Konto sieht keine Anlage: es gibt nichts zu schuetzen
    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=alt)
    assert tokens.access_token() == "zugang2" and alt.token == ["zugang1"]
    assert "bindung" not in json.loads(pfad.read_text())  # ohne Kandidat entsteht keine Bindung


def test_an_unbound_old_token_without_a_candidate_stays_when_the_old_account_cannot_be_read(tmp_path):
    # nicht erreichbar heisst nicht "keine Anlage": nichts wird ersetzt
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A),
                                      sichten_alt=_Konto(pfad, fehler=oauth.TokenUnavailable()))
    assert pfad.read_bytes() == erwartet and tokens.access_token() == "zugang1"


def test_an_unbound_old_token_that_is_provably_dead_is_replaced_freely(tmp_path):
    # Zugang abgelaufen und das Erneuern lehnt der Hersteller ab (invalid_grant): wie ohne alten Token
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    tokens._wall = lambda: 9000.0
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    antworten = iter([_Resp(200, {"access_token": "neu", "refresh_token": "r", "expires_in": 3600}),  # Code-Tausch
                      _Resp(400, {"error": "invalid_grant"})])  # Erneuern des alten Tokens
    tokens._post = lambda url, data, timeout: next(antworten)
    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    assert tokens.access_token() == "neu" and json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_an_unbound_old_token_rejected_once_is_renewed_and_checked_again(tmp_path):
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    gesehen = []

    def abgelehnt_dann_ok(access_token):
        gesehen.append(access_token)
        if access_token == "zugang1":
            raise oauth.NotLoggedIn("abgelehnt")  # so meldet der Treiber ein 401 des alten Tokens
        return _Konto(pfad, ANLAGE_A)(access_token)

    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=abgelehnt_dann_ok,
                                  kandidat=_kennung(ANLAGE_A))
    assert gesehen == ["zugang1", "zugang3"]  # zugang2 ist das neue Konto
    assert tokens.access_token() == "zugang2" and json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_an_unbound_old_token_rejected_once_with_a_foreign_renewed_account_is_refused(tmp_path):
    pfad, tokens, _ = _mit_altem_token(tmp_path)

    def abgelehnt_dann_fremd(access_token):
        if access_token == "zugang1":
            raise oauth.NotLoggedIn("abgelehnt")
        return _Konto(pfad, ANLAGE_B)(access_token)

    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=abgelehnt_dann_fremd,
                                      kandidat=_kennung(ANLAGE_A))
    assert tokens.access_token() == "zugang3" and "bindung" not in json.loads(pfad.read_text())


def test_an_unbound_old_token_rejected_and_revoked_on_renewal_is_replaced_freely(tmp_path):
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    antworten = iter([_Resp(200, {"access_token": "neu", "refresh_token": "r", "expires_in": 3600}),  # Code-Tausch
                      _Resp(400, {"error": "invalid_grant"})])  # Erneuern des abgelehnten Tokens
    tokens._post = lambda url, data, timeout: next(antworten)

    def abgelehnt(access_token):
        raise oauth.NotLoggedIn("abgelehnt")

    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=abgelehnt, kandidat=_kennung(ANLAGE_A))
    assert tokens.access_token() == "neu" and json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_an_unbound_old_token_rejected_again_after_renewal_stays_and_nothing_is_bound(tmp_path):
    pfad, tokens, _ = _mit_altem_token(tmp_path)
    aufrufe = []

    def immer_abgelehnt(access_token):
        aufrufe.append(access_token)
        raise oauth.NotLoggedIn("abgelehnt")

    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=immer_abgelehnt,
                                      kandidat=_kennung(ANLAGE_A))
    assert aufrufe == ["zugang1", "zugang3"]  # genau eine Erneuerung, dann Schluss
    assert tokens.access_token() == "zugang3" and "bindung" not in json.loads(pfad.read_text())


@pytest.mark.parametrize("fehler_bei", ["alt", "neu"])
def test_an_unbound_old_token_with_an_unreachable_api_stays(tmp_path, fehler_bei):
    pfad, tokens, erwartet = _mit_altem_token(tmp_path)
    ok, kaputt = _Konto(pfad, ANLAGE_A), _Konto(pfad, fehler=oauth.TokenUnavailable())
    neu, alt = (ok, kaputt) if fehler_bei == "alt" else (kaputt, ok)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("c2", sichten=neu, sichten_alt=alt, kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet and tokens.access_token() == "zugang1"


def test_an_old_token_file_without_a_binding_loads_renews_and_binds_cleanly_at_the_next_finish(tmp_path):
    pfad = tmp_path / "vicare.json"
    pfad.write_text(json.dumps({"client_id": "0123456789abcdef", "access_token": "alt", "refresh_token": "r0",
                                "expires_at": 100.0}))
    tokens = oauth.TokenStore(pfad, wall=lambda: 5000.0, iam="https://iam.test",
                              post=lambda url, data, timeout: _Resp(200, {"access_token": "neu", "expires_in": 3600}))
    assert tokens.logged_in() and tokens.access_token() == "neu"
    assert "bindung" not in json.loads(pfad.read_text())
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("c", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_Konto(pfad, ANLAGE_A),
                                  kandidat=_kennung(ANLAGE_A))
    assert json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_a_foreign_account_is_discarded_and_the_file_stays_byte_identical(tmp_path, caplog):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    erwartet = _ohne_offene_anmeldung(pfad)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B), sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet
    assert tokens.access_token() == "zugang1"
    assert str(ANLAGE_A["installation_id"]) not in caplog.text and ANLAGE_A["gateway_serial"] not in caplog.text


@pytest.mark.parametrize("fremd", [
    {**ANLAGE_A, "gateway_serial": "7637415000000002"},
    {**ANLAGE_A, "installation_id": 1},
], ids=["gleiche-installation-andere-seriennummer", "andere-installation-gleiche-seriennummer"])
def test_both_the_installation_id_and_the_serial_must_match(tmp_path, fremd):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    erwartet = _ohne_offene_anmeldung(pfad)
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, fremd), sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet


def test_the_same_account_replaces_the_tokens_also_with_the_bound_installation_not_first(tmp_path):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B, ANLAGE_A), sichten_alt=_nie,
                                  kandidat=_kennung(ANLAGE_A))
    assert tokens.access_token() == "zugang2"
    assert json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_the_check_runs_with_the_new_token_before_the_file_is_written(tmp_path):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    vorher = _ohne_offene_anmeldung(pfad)
    konto = _Konto(pfad, ANLAGE_A)
    tokens.anmeldung_abschliessen("c2", sichten=konto, sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    assert konto.token == ["zugang2"]
    assert konto.datei_bei_pruefung == [vorher]  # beim Pruefen steht noch das alte Konto in der Datei
    assert tokens.access_token() == "zugang2"


def test_a_configuration_with_another_identifier_does_not_change_the_binding(tmp_path):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    erwartet = _ohne_offene_anmeldung(pfad)
    # ein Server stellt die Kennung auf die Anlage eines fremden Kontos um; dieses Konto sieht nur sie
    with pytest.raises(oauth.ForeignAccount):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_B), sichten_alt=_nie, kandidat=_kennung(ANLAGE_B))
    assert pfad.read_bytes() == erwartet
    # das eigene Konto bleibt gebunden, auch wenn die Konfiguration eine andere Kennung nennt
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("c3", sichten=_Konto(pfad, ANLAGE_A, ANLAGE_B), sichten_alt=_nie,
                                  kandidat=_kennung(ANLAGE_B))
    assert json.loads(pfad.read_text())["bindung"] == ANLAGE_A


def test_an_unreachable_api_keeps_the_old_token_and_the_file(tmp_path):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    erwartet = _ohne_offene_anmeldung(pfad)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, fehler=oauth.TokenUnavailable()), sichten_alt=_nie,
                                      kandidat=_kennung(ANLAGE_A))
    assert pfad.read_bytes() == erwartet and tokens.access_token() == "zugang1"


def test_a_bound_store_with_a_damaged_binding_refuses(tmp_path):
    tokens = _gebunden(tmp_path)
    pfad = tmp_path / "vicare.json"
    for kaputt in ("A", {"installation_id": "x"}, {"gateway_serial": "S"}, None):
        daten = json.loads(pfad.read_text())
        daten["bindung"] = kaputt
        pfad.write_text(json.dumps(daten))
        tokens.anmeldung_beginnen(GUTE_PARAMS)
        with pytest.raises(oauth.ForeignAccount):
            tokens.anmeldung_abschliessen("c2", sichten=_Konto(pfad, ANLAGE_A), sichten_alt=_nie,
                                          kandidat=_kennung(ANLAGE_A))


def test_a_rejected_code_never_reaches_the_check(tmp_path):
    pfad = tmp_path / "vicare.json"
    tokens = _gebunden(tmp_path)
    tokens._post = lambda url, data, timeout: _Resp(400, {"error": "invalid_grant"})
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    konto = _Konto(pfad, ANLAGE_A)
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_abschliessen("falsch", sichten=konto, sichten_alt=_nie, kandidat=_kennung(ANLAGE_A))
    assert konto.token == []


def test_the_binding_survives_renewal_and_a_revoked_refresh_token(tmp_path):
    zeit = [5000.0]
    tokens = _gebunden(tmp_path, wall=lambda: zeit[0])
    pfad = tmp_path / "vicare.json"
    zeit[0] += 4000.0  # abgelaufen: Erneuern
    tokens._post = lambda url, data, timeout: _Resp(200, {"access_token": "frisch", "expires_in": 3600})
    assert tokens.access_token() == "frisch"
    assert json.loads(pfad.read_text())["bindung"] == ANLAGE_A
    zeit[0] += 4000.0
    tokens._post = lambda url, data, timeout: _Resp(400, {"error": "invalid_grant"})
    with pytest.raises(oauth.NotLoggedIn):
        tokens.access_token()
    daten = json.loads(pfad.read_text())
    assert daten["abgelaufen"] is True and daten["bindung"] == ANLAGE_A  # ein abgelaufenes Konto bleibt gebunden


# --- Treiber: `finish` prueft vor dem Schreiben und meldet die Vertragsgruende ---

class _Konten:
    """ViCareApi-Ersatz fuer die Pruefung im Abschluss: die Anlagen des neuen Kontos oder ein Fehler."""

    def __init__(self, *anlagen, fehler=None):
        self.anlagen, self.fehler, self.token = anlagen, fehler, []

    def installations_fuer(self, access_token):
        self.token.append(access_token)
        if self.fehler is not None:
            raise self.fehler
        return [{**a, "device_id": "0", "device_type": "heating", "model_id": "x"} for a in self.anlagen]


@pytest.fixture
def iam(monkeypatch):
    server = FakeVicare()
    base = server.start()
    monkeypatch.setenv("SHG_TEST_ENDPOINTS", "1")
    monkeypatch.setenv("SHG_VICARE_IAM_BASE", base)
    monkeypatch.setenv("SHG_VICARE_API_BASE", base)
    yield server
    server.stop()


def _anmelden(tmp_path, clock, parameter, api=None):
    treiber = ViCareCloudDriver(parameter, Paths(tmp_path), clock=clock, api=api)  # type: ignore[arg-type]
    treiber.login_begin(BEGIN)
    treiber.login_finish(FINISH)
    return treiber


def _datei(tmp_path):
    return Paths(tmp_path).driver_secrets_dir / "vicare.json"


def test_the_driver_binds_the_configured_installation_at_the_first_finish_that_sees_it(tmp_path, clock, iam):
    treiber = _anmelden(tmp_path, clock, PARAMETER)  # mit dem Fake (echte Pruefung ueber die API)
    assert json.loads(_datei(tmp_path).read_text())["bindung"] == {
        "installation_id": INSTALLATION, "gateway_serial": GATEWAY}
    assert treiber._tokens.logged_in()


def test_an_old_login_without_a_binding_binds_at_the_first_finish_after_the_update(tmp_path, clock, iam):
    _anmelden(tmp_path, clock, {})  # wie vor dem Update: angemeldet, ohne Bindung
    assert "bindung" not in json.loads(_datei(tmp_path).read_text())
    _anmelden(tmp_path, clock, PARAMETER)
    assert json.loads(_datei(tmp_path).read_text())["bindung"]["installation_id"] == INSTALLATION


def test_an_old_login_without_a_binding_refuses_a_configuration_on_another_installation(tmp_path, clock, iam):
    treiber = _anmelden(tmp_path, clock, {})  # angemeldet, ohne Bindung
    alt = treiber._tokens.access_token()
    treiber.login_begin(BEGIN)
    erwartet = _ohne_offene_anmeldung(_datei(tmp_path))
    umgestellt = {**PARAMETER, "installation_id": ANLAGE_B["installation_id"],
                  "gateway_serial": ANLAGE_B["gateway_serial"]}
    fremd = ViCareCloudDriver(umgestellt, Paths(tmp_path), clock=clock)
    with pytest.raises(DriverError) as fehler:
        fremd.login_finish(FINISH)
    assert fehler.value.grund == "fremdes_konto"
    assert _datei(tmp_path).read_bytes() == erwartet and treiber._tokens.access_token() == alt


def test_a_foreign_account_is_refused_with_its_own_reason_and_the_file_stays(tmp_path, clock, iam):
    treiber = _anmelden(tmp_path, clock, PARAMETER)
    alt = treiber._tokens.access_token()
    treiber.login_begin(BEGIN)
    erwartet = _ohne_offene_anmeldung(_datei(tmp_path))
    fremd = ViCareCloudDriver(PARAMETER, Paths(tmp_path), clock=clock, api=_Konten(ANLAGE_B))  # type: ignore[arg-type]
    with pytest.raises(DriverError) as fehler:
        fremd.login_finish(FINISH)
    assert fehler.value.grund == "fremdes_konto" and isinstance(fehler.value.__cause__, oauth.ForeignAccount)
    assert _datei(tmp_path).read_bytes() == erwartet and treiber._tokens.access_token() == alt


def test_a_server_configuration_with_another_installation_does_not_open_the_binding(tmp_path, clock, iam):
    _anmelden(tmp_path, clock, PARAMETER)
    umgestellt = {**PARAMETER, "installation_id": ANLAGE_B["installation_id"],
                  "gateway_serial": ANLAGE_B["gateway_serial"]}
    fremd = ViCareCloudDriver(umgestellt, Paths(tmp_path), clock=clock, api=_Konten(ANLAGE_B))  # type: ignore[arg-type]
    fremd.login_begin(BEGIN)
    with pytest.raises(DriverError) as fehler:
        fremd.login_finish(FINISH)
    assert fehler.value.grund == "fremdes_konto"
    assert json.loads(_datei(tmp_path).read_text())["bindung"]["installation_id"] == INSTALLATION


@pytest.mark.parametrize("ausfall", [vicare.Unreachable("x"), vicare.RateLimited(60.0), vicare.NotAuthenticated("x"),
                                     vicare.ReadFailed(), QuotaExhausted("x")],
                         ids=["unerreichbar", "gedrosselt", "nicht-angemeldet", "lesen", "kontingent"])
def test_an_unreachable_api_during_the_check_keeps_the_old_token(tmp_path, clock, iam, ausfall):
    treiber = _anmelden(tmp_path, clock, PARAMETER)
    alt = treiber._tokens.access_token()
    treiber.login_begin(BEGIN)
    erwartet = _ohne_offene_anmeldung(_datei(tmp_path))
    gestoert = ViCareCloudDriver(PARAMETER, Paths(tmp_path), clock=clock,
                                 api=_Konten(fehler=ausfall))  # type: ignore[arg-type]
    with pytest.raises(DriverError) as fehler:
        gestoert.login_finish(FINISH)
    assert fehler.value.grund == "anlage_nicht_erreichbar"
    assert _datei(tmp_path).read_bytes() == erwartet and treiber._tokens.access_token() == alt


def test_the_api_check_uses_the_given_token_and_not_the_stored_one(tmp_path, iam, monkeypatch):
    monkeypatch.setenv("SHG_PORTAL_BASE_URL", "https://portal.setwell.de")
    tokens = oauth.TokenStore(tmp_path / "vicare.json", iam=oauth.iam_base())
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    client = vicare.ViCareApi(tokens, None, base=oauth.api_base())
    with pytest.raises(vicare.NotAuthenticated):
        client.installations_fuer("unbekannt")  # ein anderes Token als das gespeicherte
    zugang = tokens.access_token()
    assert [a["installation_id"] for a in client.installations_fuer(zugang)] == [INSTALLATION]
