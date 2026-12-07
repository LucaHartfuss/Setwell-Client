"""PKCE-Anmeldung und Token-Erneuerung."""
import base64
import hashlib
import json
import logging
import os
import re
import stat
import threading
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
from conftest import EIN_KONTO
from fake_vicare.server import GOOD_CODE, FakeVicare

from smartheat_device import wire
from smartheat_gateway.drivers.vicare_cloud import oauth


@pytest.fixture
def fake():
    server = FakeVicare()
    base = server.start()
    yield server, base
    server.stop()


def store(tmp_path, base, wall=None, **extra):
    return oauth.TokenStore(tmp_path / "vicare.json", iam=base, **({"wall": wall} if wall else {}), **extra)


def test_the_challenge_is_the_s256_hash_of_a_valid_verifier():
    verifier, challenge = oauth.new_pair()
    assert 43 <= len(verifier) <= 128
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def test_login_roundtrip_stores_tokens_privately_and_never_returns_them(fake, tmp_path):
    server, base = fake
    tokens = store(tmp_path, base)
    assert set(tokens.anmeldung_beginnen(GUTE_PARAMS)) == {"state_hash", "authorize_url"}
    assert tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO) is None
    assert tokens.logged_in() and tokens.access_token()
    assert stat.S_IMODE(os.stat(tmp_path / "vicare.json").st_mode) == 0o600
    assert "pending" not in json.loads((tmp_path / "vicare.json").read_text())  # Verifier nach dem Tausch weg


def test_the_code_exchange_sends_the_matching_verifier_client_and_redirect(fake, tmp_path):
    """Der Fake prueft PKCE nicht: der Vertrag wird an der gesendeten Anfrage geprueft."""
    server, base = fake
    sent = []

    def spy(url, data, timeout):
        sent.append((url, dict(data)))
        return requests.post(url, data=data, timeout=timeout)

    tokens = store(tmp_path, base, post=spy)
    challenge = _abfrage(tokens.anmeldung_beginnen(GUTE_PARAMS)["authorize_url"])["code_challenge"]
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    url, form = sent[0]
    assert url == base + "/idp/v3/token"
    assert form["grant_type"] == "authorization_code" and form["code"] == GOOD_CODE
    assert form["client_id"] == GUTE_PARAMS["client_id"] and form["redirect_uri"] == PORTAL_REDIRECT
    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge


def test_a_bad_code_is_a_login_rejection_with_a_customer_text(fake, tmp_path):
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.LoginRejected) as error:
        tokens.anmeldung_abschliessen("falsch", **EIN_KONTO)
    assert "Anmeld" in error.value.text and "falsch" not in error.value.text


def test_the_pending_login_expires_after_ten_minutes(fake, tmp_path):
    server, base = fake
    now = [1000.0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    now[0] += 601
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)


def test_the_access_token_is_renewed_shortly_before_it_expires(fake, tmp_path):
    server, base = fake
    now = [1_000_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    first = tokens.access_token()
    now[0] += 3600 - 30
    assert tokens.access_token() != first and server.tokens_issued == 2


def test_two_processes_renewing_at_once_share_one_refresh(fake, tmp_path):
    """Das Refresh-Token rotiert, der zweite Erneuerer muss das neue lesen."""
    server, base = fake
    now = [2_000_000.0]
    server._clock = lambda: now[0]
    first = store(tmp_path, base, wall=lambda: now[0])
    first.anmeldung_beginnen(GUTE_PARAMS)
    first.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    now[0] += 3600 + 1
    second = store(tmp_path, base, wall=lambda: now[0])  # zweite Instanz = zweiter Prozess, gleiche Datei
    results, errors = [], []

    def renew(instance):
        try:
            results.append(instance.access_token())
        except Exception as error:  # pragma: no cover - der Test schlaegt dann ueber errors fehl
            errors.append(error)

    threads = [threading.Thread(target=renew, args=(s,)) for s in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and len(set(results)) == 1 and server.tokens_issued == 2


def test_invalid_grant_clears_the_tokens_and_marks_the_login_expired(fake, tmp_path):
    server, base = fake
    now = [3_000_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    server.control({"invalid_grant": True})
    now[0] += 3601
    with pytest.raises(oauth.NotLoggedIn):
        tokens.access_token()
    assert not tokens.logged_in() and tokens.expired()
    data = json.loads((tmp_path / "vicare.json").read_text())  # bleibt gueltiges JSON
    assert "access_token" not in data and "refresh_token" not in data
    assert stat.S_IMODE(os.stat(tmp_path / "vicare.json").st_mode) == 0o600
    assert not (tmp_path / "vicare.json.tmp").exists()


def test_an_unreachable_iam_is_not_a_logout(fake, tmp_path):
    server, base = fake
    now = [4_000_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    server.stop()
    now[0] += 3601
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert tokens.logged_in() and not tokens.expired()


def test_a_rate_limited_or_failing_iam_is_not_a_logout(fake, tmp_path):
    """429/408 und 5xx sind voruebergehend: nur ein echtes Ablehnen (invalid_grant) meldet 'abgelaufen'."""
    server, base = fake
    now = [5_000_000.0]
    server._clock = lambda: now[0]
    status = [429]

    class Response:
        def __init__(self, code):
            self.status_code = code

        def json(self):
            return {}

    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    tokens._post = lambda *a, **k: Response(status[0])
    now[0] += 3601
    for code in (429, 408, 500, 503):
        status[0] = code
        with pytest.raises(oauth.TokenUnavailable):
            tokens.access_token()
        assert tokens.logged_in() and not tokens.expired()


@pytest.mark.parametrize("status, body", [(403, {}), (404, {}), (401, {"error": "invalid_client"}),
                                          (400, {"error": "invalid_request"}), (400, {})])
def test_other_client_errors_on_refresh_are_not_a_logout(fake, tmp_path, status, body):
    """Nur 400/401 mit error=invalid_grant widerruft; WAF-403, falsche Basis-404, invalid_client nicht."""
    server, base = fake
    now = [5_500_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    before = (tmp_path / "vicare.json").read_bytes()

    class Response:
        status_code = status

        def json(self):
            return body

    tokens._post = lambda *a, **k: Response()
    now[0] += 3601
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert (tmp_path / "vicare.json").read_bytes() == before  # Datei unveraendert, gueltiges JSON
    assert json.loads(before) and tokens.logged_in() and not tokens.expired()


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_grant_with_400_or_401_is_a_logout(fake, tmp_path, status):
    server, base = fake
    now = [5_600_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)

    class Response:
        status_code = status

        def json(self):
            return {"error": "invalid_grant"}

    tokens._post = lambda *a, **k: Response()
    now[0] += 3601
    with pytest.raises(oauth.NotLoggedIn):
        tokens.access_token()
    assert not tokens.logged_in() and tokens.expired()


def test_a_malformed_token_response_is_not_a_logout(fake, tmp_path):
    server, base = fake
    now = [6_000_000.0]
    server._clock = lambda: now[0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)

    class Garbage:
        status_code = 200

        def json(self):
            raise ValueError("kein JSON")

    tokens._post = lambda *a, **k: Garbage()
    now[0] += 3601
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert tokens.logged_in() and not tokens.expired()


def test_force_refresh_renews_a_fresh_token(fake, tmp_path):
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    first = tokens.access_token()
    assert tokens.access_token() == first and server.tokens_issued == 1
    assert tokens.access_token(force_refresh=True) != first and server.tokens_issued == 2


def test_a_refresh_during_a_new_login_keeps_the_pending_login_alive(fake, tmp_path):
    """Meldet sich der Kunde neu an, waehrend die Laufzeit mit dem noch gueltigen Token erneuert, darf die Erneuerung den
    vorbereiteten PKCE-Zustand nicht loeschen; nur der erfolgreiche Tausch entfernt ihn."""
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    tokens.anmeldung_beginnen(GUTE_PARAMS)  # erneute Anmeldung, das alte Token ist noch gueltig
    before = tokens.access_token()
    assert tokens.access_token(force_refresh=True) != before  # die Erneuerung laeuft dazwischen
    assert "pending" in json.loads((tmp_path / "vicare.json").read_text())
    assert tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO) is None
    assert tokens.logged_in() and "pending" not in json.loads((tmp_path / "vicare.json").read_text())


def test_a_pending_login_survives_a_revoked_refresh_token(tmp_path):
    """Bemerkt die Laufzeit das widerrufene Refresh-Token (invalid_grant), waehrend der Kunde im Portal
    die erneute Anmeldung vorbereitet hat, darf 'abgelaufen' den PKCE-Zustand nicht loeschen; finish gelingt."""
    class Resp:
        def __init__(self, status, body):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    def post(url, data, timeout):
        if data["grant_type"] == "refresh_token":
            return Resp(400, {"error": "invalid_grant"})
        return Resp(200, {"access_token": "a2", "refresh_token": "r2", "expires_in": 3600})

    tokens = oauth.TokenStore(tmp_path / "vicare.json", wall=lambda: 5000.0, iam="https://iam.test", post=post)
    tokens._save({"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": 9e9})
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.NotLoggedIn):
        tokens.access_token(force_refresh=True)
    assert tokens.expired() and "pending" in json.loads((tmp_path / "vicare.json").read_text())
    assert tokens.anmeldung_abschliessen("code-vom-portal", **EIN_KONTO) is None
    assert tokens.logged_in() and not tokens.expired()


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _tokens_with_stub(tmp_path, body, grants=None):
    """TokenStore mit einem IAM-Ersatz, der immer `body` (200) liefert und die Grant-Arten mitschreibt."""
    def post(url, data, timeout):
        if grants is not None:
            grants.append(data["grant_type"])
        return _Resp(200, body)

    return oauth.TokenStore(tmp_path / "vicare.json", wall=lambda: 5000.0, iam="https://iam.test", post=post)


@pytest.mark.parametrize("huge", [10**400, -10**400], ids=["gross-positiv", "gross-negativ"])
def test_a_token_lifetime_beyond_float_range_is_an_unusable_response_not_a_logout(tmp_path, huge):
    tokens = _tokens_with_stub(tmp_path, {"access_token": "a2", "refresh_token": "r2", "expires_in": huge})
    tokens._save({"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": 0})
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert tokens.logged_in() and not tokens.expired()
    assert json.loads((tmp_path / "vicare.json").read_text())["access_token"] == "a1"  # nichts uebernommen


@pytest.mark.parametrize("huge", [10**400, -10**400], ids=["gross-positiv", "gross-negativ"])
def test_a_login_with_a_token_lifetime_beyond_float_range_is_not_stored(tmp_path, huge):
    tokens = _tokens_with_stub(tmp_path, {"access_token": "a2", "refresh_token": "r2", "expires_in": huge})
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("code", **EIN_KONTO)
    assert not tokens.logged_in()


@pytest.mark.parametrize("huge", [10**400, -10**400], ids=["gross-positiv", "gross-negativ"])
def test_an_expiry_beyond_float_range_in_the_token_file_means_renew(tmp_path, huge):
    grants = []
    tokens = _tokens_with_stub(tmp_path, {"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}, grants)
    tokens._save({"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": huge})
    assert tokens.access_token() == "a2" and grants == ["refresh_token"]


@pytest.mark.parametrize("huge", [10**400, -10**400], ids=["gross-positiv", "gross-negativ"])
def test_a_pending_login_with_a_creation_time_beyond_float_range_is_refused(tmp_path, huge):
    tokens = _tokens_with_stub(tmp_path, {"access_token": "a2", "refresh_token": "r2", "expires_in": 3600})
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    data = json.loads((tmp_path / "vicare.json").read_text())
    data["pending"]["created"] = huge
    tokens._save(data)
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen("code", **EIN_KONTO)


def _antwort_text(expires_in: str) -> str:
    return '{"access_token": "a2", "refresh_token": "r2", "expires_in": ' + expires_in + "}"


def _tokens_mit_antwort(tmp_path, body_text: str):
    """TokenStore, dessen IAM-Antwort der JSON-Text `body_text` ist (so kommen NaN und Infinity ins Gateway)."""
    antwort = mock.create_autospec(requests.Response, instance=True)
    antwort.status_code = 200
    antwort.json.side_effect = lambda: json.loads(body_text)
    post = mock.create_autospec(requests.post, return_value=antwort)
    return oauth.TokenStore(tmp_path / "vicare.json", wall=lambda: 5000.0, iam="https://iam.test", post=post), post


# Entscheidung 22: expires_in <= 0 ist eine unbrauchbare Antwort (nicht "sofort abgelaufen")
@pytest.mark.parametrize("lebensdauer", ["0", "0.0", "-1", "-0.5"])
def test_a_token_lifetime_of_zero_or_less_is_an_unusable_response(tmp_path, caplog, lebensdauer):
    tokens, post = _tokens_mit_antwort(tmp_path, _antwort_text(lebensdauer))
    tokens._save({"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": 0})
    vorher = (tmp_path / "vicare.json").read_bytes()
    caplog.set_level(logging.WARNING)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert "unbrauchbare Antwort" in caplog.text
    assert tokens.logged_in() and not tokens.expired()
    assert (tmp_path / "vicare.json").read_bytes() == vorher  # die Datei ist Byte fuer Byte unveraendert
    assert post.call_count == 1


def test_a_login_with_a_token_lifetime_of_zero_or_less_is_not_stored(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    for lebensdauer in ("0", "-1", "-0.5"):
        tokens, _ = _tokens_mit_antwort(tmp_path, _antwort_text(lebensdauer))
        tokens.anmeldung_beginnen(GUTE_PARAMS)
        with pytest.raises(oauth.TokenUnavailable):
            tokens.anmeldung_abschliessen("code", **EIN_KONTO)
        assert not tokens.logged_in(), lebensdauer
    assert "unbrauchbare Antwort" in caplog.text


def test_a_token_lifetime_of_one_second_is_taken_and_a_missing_one_means_an_hour(tmp_path):
    tokens, _ = _tokens_mit_antwort(tmp_path, '{"access_token": "a2", "refresh_token": "r2", "expires_in": 1}')
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("code", **EIN_KONTO)
    assert json.loads((tmp_path / "vicare.json").read_text())["expires_at"] == 5001.0
    tokens, _ = _tokens_mit_antwort(tmp_path, '{"access_token": "a3", "refresh_token": "r3"}')
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen("code", **EIN_KONTO)
    assert json.loads((tmp_path / "vicare.json").read_text())["expires_at"] == 8600.0


@pytest.mark.parametrize("nicht_endlich", ["NaN", "Infinity", "-Infinity"])
def test_expires_in_as_nan_or_infinity_in_the_json_text_is_an_unusable_response(tmp_path, caplog, nicht_endlich):
    tokens, post = _tokens_mit_antwort(tmp_path, _antwort_text(nicht_endlich))
    tokens._save({"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": 0})
    vorher = (tmp_path / "vicare.json").read_bytes()
    caplog.set_level(logging.WARNING)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.access_token()
    assert "unbrauchbare Antwort" in caplog.text
    assert post.call_count == 1
    assert (tmp_path / "vicare.json").read_bytes() == vorher  # die Datei ist Byte fuer Byte unveraendert


@pytest.mark.parametrize("nicht_endlich", ["NaN", "Infinity", "-Infinity"])
def test_a_login_with_expires_in_as_nan_or_infinity_is_not_stored(tmp_path, caplog, nicht_endlich):
    tokens, post = _tokens_mit_antwort(tmp_path, _antwort_text(nicht_endlich))
    assert not tokens.logged_in()  # frischer Store: vorher kein Token
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    caplog.set_level(logging.WARNING)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen("code", **EIN_KONTO)
    assert "unbrauchbare Antwort" in caplog.text and post.call_count == 1
    assert not tokens.logged_in()
    assert "access_token" not in json.loads((tmp_path / "vicare.json").read_text())  # nur der vorbereitete Zustand


@pytest.mark.parametrize("nicht_endlich", ["NaN", "Infinity", "-Infinity"])
def test_expires_at_as_nan_or_infinity_in_the_token_file_means_renew(tmp_path, nicht_endlich):
    tokens, post = _tokens_mit_antwort(tmp_path, '{"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}')
    (tmp_path / "vicare.json").write_text(
        '{"client_id": "c", "access_token": "a1", "refresh_token": "r1", "expires_at": ' + nicht_endlich + "}")
    assert tokens.access_token() == "a2"
    assert post.call_count == 1 and post.call_args.kwargs["data"]["grant_type"] == "refresh_token"


@pytest.mark.parametrize("nicht_endlich", ["NaN", "Infinity", "-Infinity"])
def test_created_as_nan_or_infinity_in_the_token_file_makes_the_pending_login_void(tmp_path, nicht_endlich):
    tokens, post = _tokens_mit_antwort(tmp_path, '{"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}')
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    daten = json.loads((tmp_path / "vicare.json").read_text())
    daten["pending"]["created"] = 0
    (tmp_path / "vicare.json").write_text(
        json.dumps(daten).replace('"created": 0', '"created": ' + nicht_endlich))
    assert '"created": ' + nicht_endlich in (tmp_path / "vicare.json").read_text()
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen("code", **EIN_KONTO)
    assert post.call_count == 0 and not tokens.logged_in()


def test_not_logged_in_without_a_file(tmp_path):
    tokens = oauth.TokenStore(tmp_path / "vicare.json", iam="http://127.0.0.1:1")
    assert not tokens.logged_in() and not tokens.expired()
    with pytest.raises(oauth.NotLoggedIn):
        tokens.access_token()


def test_no_secret_reaches_logs_or_exception_texts(fake, tmp_path, caplog):
    server, base = fake
    now = [7_000_000.0]
    server._clock = lambda: now[0]
    caplog.set_level(logging.DEBUG)
    tokens = store(tmp_path, base, wall=lambda: now[0])
    ergebnis = tokens.anmeldung_beginnen(GUTE_PARAMS)
    verifier = json.loads((tmp_path / "vicare.json").read_text())["pending"]["verifier"]
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    stored = json.loads((tmp_path / "vicare.json").read_text())
    secrets_seen = [verifier, stored["access_token"], stored["refresh_token"]]
    server.control({"invalid_grant": True})
    now[0] += 3601
    with pytest.raises(oauth.NotLoggedIn) as error:
        tokens.access_token()
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.LoginRejected) as rejected:
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    texts = [caplog.text, str(error.value), rejected.value.text, str(ergebnis)]
    for secret in secrets_seen:
        assert all(secret not in text for text in texts)
    assert GOOD_CODE not in caplog.text


def test_forget_removes_everything_and_the_test_endpoints_need_the_flag(fake, tmp_path, monkeypatch):
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    tokens.forget()
    assert not tokens.logged_in() and not (tmp_path / "vicare.json").exists()
    monkeypatch.setenv("SHG_VICARE_IAM_BASE", "http://evil.test")
    monkeypatch.delenv("SHG_TEST_ENDPOINTS", raising=False)
    assert oauth.iam_base() == "https://iam.viessmann-climatesolutions.com"
    monkeypatch.setenv("SHG_TEST_ENDPOINTS", "1")
    assert oauth.iam_base() == "http://evil.test"


# --- Anmeldung im Geraet: Gerät erzeugt Challenge und state, der Server liefert nur die Parameter ---

PORTAL_REDIRECT = "https://portal.setwell.de/oauth/callback"
GUTE_PARAMS = {"client_id": "0123456789abcdef0123456789abcdef", "redirect_uri": PORTAL_REDIRECT,
               "scope": "IoT User offline_access"}


@pytest.fixture(autouse=True)
def _portal_des_baus(monkeypatch):
    """Der Portal-Host kommt aus dem signierten Bau (`install.sh` -> gateway.env -> Compose), nicht vom Server."""
    monkeypatch.setenv("SHG_PORTAL_BASE_URL", "https://portal.setwell.de")


@pytest.mark.parametrize("wert", [None, "", "http://portal.setwell.de", "portal.setwell.de"])
def test_without_an_https_portal_of_the_build_every_begin_is_refused(tmp_path, monkeypatch, wert):
    if wert is None:
        monkeypatch.delenv("SHG_PORTAL_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("SHG_PORTAL_BASE_URL", wert)
    tokens = store(tmp_path, "http://iam.test")
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_beginnen(GUTE_PARAMS)
    assert not (tmp_path / "vicare.json").exists()


def test_the_redirect_follows_the_portal_of_the_build_not_a_fixed_host(tmp_path, monkeypatch):
    monkeypatch.setenv("SHG_PORTAL_BASE_URL", "https://portal.labor.setwell.de/")
    tokens = store(tmp_path, "http://iam.test")
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_beginnen(GUTE_PARAMS)
    labor = {**GUTE_PARAMS, "redirect_uri": "https://portal.labor.setwell.de/oauth/callback"}
    assert set(tokens.anmeldung_beginnen(labor)) == {"state_hash", "authorize_url"}


def _abfrage(url: str) -> dict:
    from urllib.parse import parse_qs, urlsplit
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


@pytest.mark.parametrize("aenderung", [
    {"redirect_uri": "https://evil.test/oauth/callback"},
    {"redirect_uri": "https://portal.setwell.de/anderer/pfad"},
    {"redirect_uri": "https://portal.setwell.de.evil.test/oauth/callback"},
    {"redirect_uri": "http://portal.setwell.de/oauth/callback"},
    {"redirect_uri": PORTAL_REDIRECT + "?x=1"},
    {"scope": "IoT User offline_access admin"},
    {"scope": "admin"},
    {"client_id": "kurz"},
    {"client_id": "a b c d e f g h i j"},
    {"client_id": "x" * 200},
    {"client_id": 7},
    {"scope": None},
])
def test_foreign_host_scope_or_bad_client_id_is_refused_and_nothing_is_stored(tmp_path, aenderung):
    tokens = store(tmp_path, "http://iam.test")
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_beginnen({**GUTE_PARAMS, **aenderung})
    assert not (tmp_path / "vicare.json").exists()


def test_missing_parameters_are_refused(tmp_path):
    tokens = store(tmp_path, "http://iam.test")
    for fehlt in GUTE_PARAMS:
        with pytest.raises(oauth.LoginRejected):
            tokens.anmeldung_beginnen({k: v for k, v in GUTE_PARAMS.items() if k != fehlt})


def test_begin_returns_the_hash_of_the_state_and_the_url_carries_challenge_and_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SHG_TEST_ENDPOINTS", "1")
    monkeypatch.setenv("SHG_VICARE_IAM_BASE", "http://iam.test")
    tokens = store(tmp_path, "http://iam.test")
    ergebnis = tokens.anmeldung_beginnen(GUTE_PARAMS)
    assert set(ergebnis) == {"state_hash", "authorize_url"} and re.fullmatch(wire.STATE_HASH_MUSTER, ergebnis["state_hash"])
    url = ergebnis["authorize_url"]
    assert url.startswith("http://iam.test/idp/v3/authorize?") and len(url) <= 2048
    namen = [k for k, _ in parse_qsl(urlsplit(url).query, strict_parsing=True)]
    assert sorted(namen) == sorted(["response_type", "client_id", "redirect_uri", "scope", "state", "code_challenge",
                                    "code_challenge_method"])
    abfrage = _abfrage(url)
    assert abfrage["client_id"] == GUTE_PARAMS["client_id"] and abfrage["redirect_uri"] == PORTAL_REDIRECT
    assert abfrage["scope"] == GUTE_PARAMS["scope"] and abfrage["response_type"] == "code"
    assert abfrage["code_challenge_method"] == "S256" and re.fullmatch(r"[A-Za-z0-9_-]{43}", abfrage["code_challenge"])
    assert hashlib.sha256(abfrage["state"].encode()).hexdigest() == ergebnis["state_hash"]
    pending = json.loads((tmp_path / "vicare.json").read_text())["pending"]
    assert abfrage["code_challenge"] == base64.urlsafe_b64encode(
        hashlib.sha256(pending["verifier"].encode()).digest()).rstrip(b"=").decode()
    assert pending["verifier"] not in url and pending["verifier"] not in ergebnis["state_hash"]


def test_the_open_login_keeps_its_file_format_and_never_stores_the_url(tmp_path):
    tokens = store(tmp_path, "http://iam.test")
    url = tokens.anmeldung_beginnen(GUTE_PARAMS)["authorize_url"]
    inhalt = (tmp_path / "vicare.json").read_text()
    assert set(json.loads(inhalt)) == {"pending"}
    assert set(json.loads(inhalt)["pending"]) == {"verifier", "state", "client_id", "redirect_uri", "scope", "created"}
    assert url not in inhalt and not hasattr(tokens, "offene_anmeldung")


def test_the_authorize_address_follows_the_test_endpoint_only_with_the_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("SHG_VICARE_IAM_BASE", "http://iam.test")
    monkeypatch.setenv("SHG_TEST_ENDPOINTS", "1")
    tokens = oauth.TokenStore(tmp_path / "vicare.json")
    assert tokens.anmeldung_beginnen(GUTE_PARAMS)["authorize_url"].startswith("http://iam.test/idp/v3/authorize?")
    monkeypatch.delenv("SHG_TEST_ENDPOINTS")
    assert tokens.anmeldung_beginnen(GUTE_PARAMS)["authorize_url"].startswith(
        "https://iam.viessmann-climatesolutions.com/idp/v3/authorize?")


def test_every_begin_makes_a_fresh_state_and_verifier(tmp_path):
    tokens = store(tmp_path, "http://iam.test")
    erster = tokens.anmeldung_beginnen(GUTE_PARAMS)
    zweiter = tokens.anmeldung_beginnen(GUTE_PARAMS)
    assert erster["state_hash"] != zweiter["state_hash"]
    assert _abfrage(erster["authorize_url"])["state"] != _abfrage(zweiter["authorize_url"])["state"]
    assert _abfrage(erster["authorize_url"])["code_challenge"] != _abfrage(zweiter["authorize_url"])["code_challenge"]


def test_finish_takes_redirect_and_client_from_the_open_login_and_exchanges_the_code(fake, tmp_path):
    server, base = fake
    sent = []
    real = requests.post

    def post(url, **kw):
        sent.append(kw["data"])
        return real(url, **kw)

    tokens = store(tmp_path, base, post=post)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    verifier = json.loads((tmp_path / "vicare.json").read_text())["pending"]["verifier"]
    assert tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO) is None
    assert tokens.logged_in() and tokens.access_token()
    assert sent[0]["redirect_uri"] == PORTAL_REDIRECT and sent[0]["client_id"] == GUTE_PARAMS["client_id"]
    assert sent[0]["code_verifier"] == verifier and sent[0]["code"] == GOOD_CODE
    assert "pending" not in json.loads((tmp_path / "vicare.json").read_text())


def test_finish_without_an_open_login_or_after_the_deadline_is_refused(fake, tmp_path):
    server, base = fake
    now = [1000.0]
    tokens = store(tmp_path, base, wall=lambda: now[0])
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    now[0] += oauth.PENDING_SECONDS + 1
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    assert not tokens.logged_in()


def test_the_open_login_is_used_once_even_when_the_exchange_fails(fake, tmp_path):
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_abschliessen("falscher-code", **EIN_KONTO)
    with pytest.raises(oauth.NotLoggedIn):
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)


def test_the_open_login_is_gone_also_when_the_iam_is_unreachable(tmp_path):
    def post(*args, **kw):
        raise requests.ConnectionError("weg")

    tokens = store(tmp_path, "http://iam.test", post=post)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.TokenUnavailable):
        tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    assert "pending" not in json.loads((tmp_path / "vicare.json").read_text())


def test_a_failed_new_login_keeps_an_existing_one(fake, tmp_path):
    server, base = fake
    tokens = store(tmp_path, base)
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    tokens.anmeldung_abschliessen(GOOD_CODE, **EIN_KONTO)
    alt = tokens.access_token()
    tokens.anmeldung_beginnen(GUTE_PARAMS)
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_abschliessen("falscher-code", **EIN_KONTO)
    assert tokens.logged_in() and tokens.access_token() == alt


def test_state_verifier_and_url_never_reach_the_log(fake, tmp_path, caplog):
    server, base = fake
    caplog.set_level(logging.DEBUG)
    tokens = store(tmp_path, base)
    url = tokens.anmeldung_beginnen(GUTE_PARAMS)["authorize_url"]
    verifier = json.loads((tmp_path / "vicare.json").read_text())["pending"]["verifier"]
    with pytest.raises(oauth.LoginRejected):
        tokens.anmeldung_abschliessen("falscher-code", **EIN_KONTO)
    assert _abfrage(url)["state"] not in caplog.text and verifier not in caplog.text and url not in caplog.text
