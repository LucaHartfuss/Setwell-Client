"""Beleg, dass ein mit der Labor-Kette (ca.test_kette_anlegen) signiertes Bundle auf einem Kundengeraet abgelehnt wird:
Der Updater prueft Manifeste mit kette.verify gegen die eingecheckte release-roots.pem, und diese vertraut der
Test-Root nicht. Ist die Datei noch ein Platzhalter ohne Zertifikat, entfaellt die Probe."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from kette_helper import signiere

from smartheat_host import kette

GW = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(GW / "release")]
import ca  # noqa: E402

ROOTS_PEM = Path(__file__).resolve().parents[1] / "release-roots.pem"
DATA = b'{"version": "0.2.0"}'


def _eingecheckte_roots() -> list[x509.Certificate]:
    text = ROOTS_PEM.read_text()
    if kette.PLACEHOLDER_MARKER in text or "BEGIN CERTIFICATE" not in text:
        pytest.skip("release-roots.pem ist ein Platzhalter ohne Zertifikat")
    return kette.load_roots(text)


@pytest.fixture
def labor_kette(tmp_path):
    ca.test_kette_anlegen(tmp_path)
    root = x509.load_pem_x509_certificate((tmp_path / "root.crt").read_bytes())
    release = x509.load_pem_x509_certificate((tmp_path / "release.crt").read_bytes())
    key = serialization.load_pem_private_key((tmp_path / "release.key").read_bytes(), password=None)
    return root, release, key


def test_labor_kette_wird_gegen_die_eingecheckte_root_abgelehnt(labor_kette):
    _, release, key = labor_kette
    jetzt = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(kette.SignatureError, match="keiner vertrauten Root"):
        kette.verify(_eingecheckte_roots(), DATA, signiere(key, release, DATA), jetzt)


def test_labor_kette_wird_mit_der_test_root_als_vertraut_angenommen(labor_kette):
    # Gegenprobe: dieselbe Signatur gilt, sobald die Test-Root vertraut ist; der Test unterscheidet also die Roots.
    root, release, key = labor_kette
    jetzt = datetime.now(UTC) + timedelta(hours=1)
    assert kette.verify([root], DATA, signiere(key, release, DATA), jetzt) == release


def test_eingecheckte_root_traegt_kein_test_subject():
    for root in _eingecheckte_roots():
        assert "(Test)" not in root.subject.rfc4514_string()
        assert "(Test)" not in root.issuer.rfc4514_string()
