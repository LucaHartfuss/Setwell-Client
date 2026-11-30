"""Erzeugt kleine OCI-Archive im Layout, das `docker buildx build --output type=oci` schreibt: oci-layout, index.json mit
genau einem Eintrag (dem Image-Index) und die Blobs unter blobs/sha256/. Der Inhalt der Schichten ist beliebig; wichtig
sind Index, Digest und die Annotation, die build_bundle.py setzt."""
import hashlib
import io
import json
import tarfile
from pathlib import Path

ANNOTATION = "io.containerd.image.name"


def _blob(tar: tarfile.TarFile, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    info = tarfile.TarInfo(f"blobs/sha256/{digest}")
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))
    return f"sha256:{digest}"


def _datei(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


BETRIEBSART = "app/src/smartheat_gateway/betriebsart.py"


def betriebsart_quelle(gesperrt: bool) -> bytes:
    return f'"""Betriebsart."""\nGESPERRT = {gesperrt}\n'.encode()


def schicht(dateien: dict[str, bytes], *, gzip_komprimiert: bool = False) -> bytes:
    """Eine Image-Schicht (tar, wahlweise gzip) aus Name -> Bytes."""
    puffer = io.BytesIO()
    with tarfile.open(fileobj=puffer, mode="w:gz" if gzip_komprimiert else "w") as tar:
        for name, daten in dateien.items():
            _datei(tar, name, daten)
    return puffer.getvalue()


def make_oci_archive(path: Path, *, inhalt: bytes = b"schicht", annotations: dict | None = None,
                     eintraege: int = 1, blob_fehlt: bool = False, blob_verfaelscht: bool = False,
                     index_json: bytes | None = None, gesperrt: bool | None = True,
                     schichten: list[bytes] | None = None, attestierung: bool = False) -> str:
    """Schreibt ein OCI-Archiv nach `path` und gibt den Index-Digest zurueck (`sha256:<64 Hex>`). `annotations` landen am
    Eintrag in index.json; `eintraege` > 1 schreibt weitere Eintraege; `blob_fehlt`/`blob_verfaelscht` stoeren den Blob des
    Index; `index_json` ersetzt die ganze index.json. Die Schicht traegt `inhalt` als eigene Datei und die Betriebsart des
    Gateways (`gesperrt` True/False, None = ohne diese Datei); `schichten` ersetzt sie durch fertige Schichten;
    `attestierung` haengt dem Index ein zweites Manifest ohne Schichten an (wie buildx es fuer Herkunftsnachweise tut)."""
    with tarfile.open(path, "w") as tar:
        _datei(tar, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        if schichten is None:
            dateien = {"app/inhalt.bin": inhalt}
            if gesperrt is not None:
                dateien[BETRIEBSART] = betriebsart_quelle(gesperrt)
            schichten = [schicht(dateien)]
        layers = [{"digest": _blob(tar, daten)} for daten in schichten]
        config = _blob(tar, b'{"architecture":"arm64","os":"linux"}')
        manifest = _blob(tar, json.dumps({"schemaVersion": 2, "config": {"digest": config}, "layers": layers},
                                         sort_keys=True).encode())
        eintraege_index = [{"digest": manifest}]
        if attestierung:
            nachweis = _blob(tar, json.dumps({"schemaVersion": 2, "config": {"digest": config}, "layers": [
                {"digest": _blob(tar, b'{"predicate":"nachweis"}')}]}, sort_keys=True).encode())
            eintraege_index.append({"digest": nachweis, "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                                    "platform": {"architecture": "unknown", "os": "unknown"}})
        index = json.dumps({"schemaVersion": 2, "manifests": eintraege_index}, sort_keys=True).encode()
        digest = "sha256:" + hashlib.sha256(index).hexdigest()
        if not blob_fehlt:
            info = tarfile.TarInfo("blobs/sha256/" + digest[7:])
            data = index + (b" " if blob_verfaelscht else b"")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        eintrag = {"mediaType": "application/vnd.oci.image.index.v1+json", "digest": digest, "size": len(index),
                   "annotations": {"org.opencontainers.image.created": "2026-10-26T12:00:00Z", **(annotations or {})}}
        top = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
               "manifests": [eintrag] * eintraege}
        _datei(tar, "index.json", index_json if index_json is not None else json.dumps(top).encode())
    return digest
