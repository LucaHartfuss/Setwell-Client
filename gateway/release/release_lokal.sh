#!/usr/bin/env bash
# Gateway-Release am Betreiberrechner (Nutzer-Entscheidung FR-24: eigene Ablage am Server, nicht GitHub): baut das
# Image-Archiv, das Werks-Image und das Bundle aus dem signierten Tag, prueft es per Neubau, signiert das Manifest und das
# RAUC-System-Bundle mit dem Release-Schluessel (Hardware-Token oder Test-Kette) und laedt das Bundle per scp in die Ablage.
#
# Aufruf:  release_lokal.sh VERSION --art ART --schluessel PEM|pkcs11:URI --zertifikat DATEI --device-api-url URL --portal-base-url URL
#                           [--roots DATEI] [--aus DIR] [--ohne-system] [--hook-bestand | --ohne-hook] [--ohne-cache]
#                           [--probe | --labor [--anker DATEI] [--labor-ssh DATEI.pub]]
#   VERSION       x.y.z, ohne "v"; der Tag heisst gateway-vVERSION.
#   --art ART     sicherheit | funktion | treiberfix (Pflicht): Art der Aenderung, steht im signierten Manifest. Bei
#                 `sicherheit` verweigert verify_bundle.py, wenn der Changelog der Version einen Eintrag unter „Funktion“ hat.
#                 Den Ablauf des Manifests (12 Monate, nie nach dem Zertifikat) setzt signieren.py.
#   --schluessel  PEM-Datei (Test-Kette) oder pkcs11:-URI des Release-Schluessels (signieren.py; die PIN gehoert nicht in
#                 die URI, siehe signieren.py).
#   --zertifikat  das Release-Zertifikat (PEM, von ca.py ausstellen).
#   --roots       Schluesselbund, gegen den die Signatur sofort geprueft wird (Standard: gateway/host/release-roots.pem, der
#                 Schluesselbund im Geraete-Image). Auch das System-Bundle wird gegen ihn geprueft. Das Skript kopiert ihn
#                 einmal in einen privaten Temp-Ordner (0700 unter $TMPDIR, am Ende geloescht); Pruefung, Signatur, System-Bundle
#                 und Werks-Image nehmen genau diese Kopie, und sie geht bei einem System-Bau immer als --release-roots an
#                 make_image.sh (auch beim Standard-Schluesselbund).
#   --device-api-url, --portal-base-url
#                 Adressen im Werks-Image (eigener DNS-Name per https, gateway/image/own_url.sh); Pflicht, solange das
#                 System gebaut wird.
#   --ohne-system Nur das Container-Bundle, ohne Werks-Image und System-Bundle (das Manifest nennt dann kein `system`,
#                 min_updater_version bleibt 0.8.0): fuer Releases, in denen sich das System nicht geaendert hat.
#   --hook-bestand | --ohne-hook
#                 Pflicht fuer ein System-Bundle unter Version 1.3.0, genau eine von beiden: mit oder ohne den Hook, der
#                 Geraete mit gateway-v1.1.0 bis v1.1.2 den Neustart in den neuen Slot erlaubt (rauc_hook_bestand.sh). Ohne ihn
#                 bleiben diese Geraete im alten System. Ab 1.3.0 gibt es --hook-bestand nicht mehr.
#   --ohne-cache  Liest und schreibt den Cache nicht (siehe unten); alles wird neu gebaut.
#   --aus DIR    Arbeitsordner (Standard: $HOME/setwell-release/<VERSION>, dort sucht tools/bespielen.py das Werks-Image;
#                 bei --probe ein neuer Ordner unter $TMPDIR, der am Ende geloescht wird). Der Ordner bleibt, ausser bei
#                 --probe oder einem Fehler (dann wird ein vom Skript angelegter Ordner geloescht, ein vorhandener behaelt
#                 seinen Inhalt).
#                 Darin liegen image.oci.tar (Ausgabe von buildx) und <VERSION>/ (das Bundle samt manifest.json.sig). Mit
#                 System kommen dazu: image/ (Werks-Image smartheat-gateway-<VERSION>.img.zst, Slot-Images, SBOM des Systems,
#                 je mit .sha256; rund 8 GB), werk-bundle/ (das Bundle ohne System, aus dem das Image entsteht) und
#                 system.raucb. Ein Ordner mit genug Platz (rund 15 GB) angeben, $TMPDIR ist oft ein kleines tmpfs.
#   --probe       Probelauf fuer Labor und CI: kein Tag-, Baum- und Umgebungs-Check, kein Upload, keine Ausgabe der Werte,
#                 immer ohne System (die CI baut kein Image).
#                 Nur mit einer Wegwerf-Kette: ein pkcs11:-Schluessel und der Standard-Schluesselbund
#                 (gateway/host/release-roots.pem) sind im Probelauf verboten, sonst signierte --probe ohne Tag- und
#                 Baum-Check mit dem echten Token.
#   --labor       Labor-Bau: baut wie das echte Release (auch Werks-Image und System-Bundle, ausser mit --ohne-system),
#                 aber ohne Tag-, Baum- und Umgebungs-Check, ohne Upload und ohne Ausgabe der Werte auf stdout; am Ende
#                 steht auf stderr, wo die Ergebnisse liegen. Der Arbeitsordner bleibt (ausser bei einem Fehler). Nur mit
#                 Test-Roots: --roots ist Pflicht, ein pkcs11:-Schluessel ist verboten, und jede Root des Schluesselbunds
#                 muss "(Test)" im Namen tragen und darf nicht in gateway/host/release-roots.sha256 des Checkouts stehen
#                 (roots_pruefen.py, vor jedem Bau). Mit System gelten die Adressen und gateway/VERSION wie beim Release.
#                 --aus ist Pflicht, und der letzte Teil des Pfads muss mit labor- beginnen (bespielen.py erkennt
#                 Labor-Images am Ordnernamen). Schliesst sich mit --probe aus.
#   --anker DATEI Nur mit --labor (sonst Exit 2): Anker-Datei (oeffentliche ECDSA-P-256-Schluessel, aktiv und Reserve) fuer
#                 ein Labor-Image, das gegen den Labor-Server bootstrappt; dessen Testkette signiert die Bootstrap-Antworten,
#                 das Geraet prueft sie gegen heizungsbruecke/src/smartheat_device/anker.pem. Das Skript kopiert die Datei
#                 einmal in einen privaten Temp-Ordner und prueft die Kopie (anker_pruefen.py: hoechstens 16 KiB, nur
#                 PUBLIC-KEY-Bloecke, kein privater Teil, nur P-256, mindestens zwei verschiedene Schluessel, keiner aus der
#                 anker.pem des Checkouts), vor jedem Bau. Gebaut wird dann aus einem Wegwerf-Kontext unter <aus>/anker-kontext
#                 (Kopie des Arbeitsbaums ohne .git, darin anker.pem durch die Kopie ersetzt; nach dem Bau und bei jedem Fehler
#                 entfernt). Der Checkout bleibt unveraendert, Geraetecode und Dockerfile auch. Mit --ohne-system erlaubt.
#   --labor-ssh DATEI.pub
#                 Nur mit --labor und mit System (sonst Exit 2): baut den SSH-Zugang eines Labor-Geraets in den System-Slot.
#                 Zwischen make_image.sh und rauc_bundle.py ruft das Skript tools/labor/labor_ssh.py des Kern-Repos mit
#                 --slot-datei <aus>/image/system-<VERSION>.ext4 --schluessel DATEI.pub auf; das Werkzeug arbeitet die Datei
#                 nach (authorized_keys, sshd-Drop-in, Firewall-Regel fuer eth0, Zigbee-Attrappe `/dev/zigbee`, neue .sha256), das System-Bundle enthaelt sie dann so. Das
#                 Werkzeug liegt standardmaessig unter <Repo>/../tools/labor/labor_ssh.py (SHG_LABOR_SSH_PY ueberschreibt den
#                 Pfad); fehlt es oder die Schluesseldatei, bricht das Skript vor dem Bau ab, ein Werkzeugfehler bricht ohne
#                 Bundle ab. Ohne die Option wird das Werkzeug nie aufgerufen, der Bau bleibt unveraendert; das Werks-Image
#                 (img.zst) bekommt den Zugang nicht, nur die Slot-Datei und damit das Bundle fuer ein laufendes Labor-Geraet.
# Ohne --probe und --labor:
#   - $SHG_BUNDLE_ZIEL (scp-Ziel user@host:/pfad) und $SHG_BUNDLE_BASIS (https-Basis-URL der Ablage) muessen gesetzt sein,
#   - der Arbeitsbaum ist sauber (auch ohne unversionierte Dateien) und HEAD ist der Commit des Tags gateway-vVERSION,
#     dessen SSH-Signatur `git verify-tag` gegen .github/allowed_signers aus origin/main bestaetigt (frisch geholt, wie
#     scripts/ci/tag_pruefen.sh; nie aus dem Checkout des Tags und nicht aus gpg.ssh.allowedSignersFile des Betreibers:
#     wer einen Tag setzt, kann die Liste in dessen Commit aendern),
#   - jede Root des Schluesselbunds (Standard wie eigenes --roots) steht mit ihrem Fingerabdruck in
#     gateway/host/release-roots.sha256 aus demselben frisch geholten origin/main und ist keine Test-Root ("(Test)" im Namen)
#     (roots_pruefen.py, vor jedem Bau). Der Schluesselbund muss dabei die strenge Form haben (nur Bloecke
#     "BEGIN CERTIFICATE"/"END CERTIFICATE" und Leerzeilen, kein anderer Text, keine andere Blockart wie TRUSTED CERTIFICATE,
#     die RAUC zusaetzlich liest). Die Liste kommt aus origin/main, das nur der Release-Workflow bewegt: Das Bundle laesst
#     sich erst nach CI-Gate und Fast-Forward von main bauen, ein Root-Tausch muss diesen Weg gehen. Das Skript und die
#     Werkzeuge selbst kommen aus dem Checkout des Tags; gegen einen boesartigen Tag-Commit schuetzt die Tag-Signatur des
#     Besitzers samt Gate (wie bei allowed_signers), nicht die Herkunft der Liste.
# Ablauf: Image bauen (docker buildx, nur linux/arm64, OCI-Archiv mit SBOM, Zeitstempel aus dem Commit), CycloneDX-SBOM
# (SG-16) des Archivs per gepinntem syft-Container nach <aus>/gateway-<VERSION>.cdx.json (neben dem Bundle, nicht darin),
# build_bundle.py, verify_bundle.py (Neubau aus diesem Stand), signieren.py (Signatur und sofortige Pruefung mit dem Code
# des Geraets). Mit System (GPC5, GPC6) dazwischen: aus dem Bundle ohne System baut gateway/image/make_image.sh das
# Werks-Image (arm64-Docker-Host oder QEMU-binfmt noetig, es bricht sonst laut ab), rauc_bundle.py baut aus den Slot-Images das
# System-Bundle (gleiche Version wie das Release, geprueft im Image) und signiert es mit demselben Zertifikat und
# Schluessel wie das Manifest, danach entsteht das Bundle mit dem Feld `system` (min_updater_version 0.9.0). Hochgeladen
# wird nur das Bundle (scp -r <aus>/<VERSION> nach $SHG_BUNDLE_ZIEL/): docker-compose.yml, mosquitto.conf, manifest.json,
# manifest.json.sig, gateway-image.oci.tar und system.raucb; Werks-Image und SBOMs bleiben in <aus>/. Der Schwachstellenscan
# des Systems (Image, Debian-Pakete) ist Restpunkt AP-05a-Systemscan und laeuft vor der Freigabe an Kunden (SHG1-5).
# Stdout tragen nur die vier Werte fuer `accounts_admin bundle add`
# (version, manifest_url = $SHG_BUNDLE_BASIS/<VERSION>/manifest.json, sha256 des Manifests, signaturdatei); alles andere
# geht nach stderr. Ein vorhandener Ordner <VERSION> in der Ablage wird von scp ueberschrieben: neue Versionen nur mit neuer
# Nummer (der Server haelt den SHA-256 des Manifests, ein veraendertes Bundle lehnt das Geraet ab).
# Passphrase: Bei einer PEM-Datei prueft das Skript sie nach den billigen Pruefungen und vor jedem Bau (openssl pkey,
# Abfrage durch openssl auf /dev/tty, bis zu dreimal, danach Abbruch vor dem Bau). Die Signierschritte (signieren.py, rauc_bundle.py) laufen bei einem Fehler bis
# zu dreimal, ohne den Bau davor zu wiederholen; openssl fragt dann erneut. Bei pkcs11: keine Probe, ein Versuch je Schritt
# (falsche PINs koennen das Token sperren). Das Skript speichert die Passphrase nie.
# Cache: Das Image-Archiv (rund 10 min Bau) und das CycloneDX-SBOM werden unter $SHG_RELEASE_CACHE (Standard
# $HOME/setwell-release/cache, Modus 0700, ausserhalb des Repos: im Repo Fehler) abgelegt, je Schritt hoechstens 5 Eintraege.
# Schluessel (release_cache.py key): Commit, Diff, Inhalt unversionierter Dateien, jede Datei des Build-Kontexts auf der
# Platte unter den COPY-Quellen des Dockerfiles (auch git-ignorierte, mit Dateimodus; ausser was Dockerfile.dockerignore
# ausschliesst), Zeitstempel, Version von buildx und Docker-Server, Builder (Name, Treiber, BuildKit-Version), BUILDX_BUILDER,
# DOCKER_HOST, DOCKER_CONTEXT samt aktivem Docker-Kontext (`docker context show`), SBOM-Generator, Plattform und bei --anker die Anker-Datei; beim SBOM Inhalt des Archivs und syft-Image. Nach
# dem Bau wird der Schluessel neu berechnet: hat sich der Kontext waehrend des Baus geaendert, wird nichts abgelegt (WARNUNG).
# Ein Treffer verlangt Schluessel, Groesse und SHA-256 des Eintrags (Abweichung: Eintrag geloescht, neu gebaut) und wird mit
# "aus Cache: ..." gemeldet. Die Pruefsumme schuetzt vor Beschaedigung, nicht vor jemandem mit Schreibrecht auf den Cache:
# der Cache-Ordner muss dem Benutzer gehoeren und fuer andere unbeschreibbar sein, sonst bleibt der Cache aus. Ein echter
# Release (weder --probe noch --labor) bricht ab, wenn git-ignorierte Dateien unter den COPY-Quellen liegen, die die
# Dockerfile.dockerignore (Whitelist) nicht ausschliesst; die Meldung nennt den Befehl `git clean -fdX`. Nie im Cache:
# Manifest, Signatur, Bundle, System-Bundle, Werks-Image, Schluessel und Passphrase; Tag-, Roots- und Baum-Pruefung,
# verify_bundle.py und die Signatur laufen bei einem Treffer unveraendert.
# Umgebung: PYTHON (Standard python3, braucht cryptography und PyYAML: gateway/release/requirements.txt).
set -euo pipefail
umask 022

usage() {
  echo "Aufruf: $0 VERSION --art sicherheit|funktion|treiberfix --schluessel PEM|pkcs11:URI --zertifikat DATEI --device-api-url URL --portal-base-url URL" \
       "[--roots DATEI] [--aus DIR] [--ohne-system] [--hook-bestand | --ohne-hook] [--ohne-cache] [--probe | --labor [--anker DATEI] [--labor-ssh DATEI.pub]]" >&2
  exit 2
}
fehler() { echo "FEHLER: $*" >&2; exit 1; }

[ $# -ge 1 ] || usage
version="$1"; shift
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "FEHLER: Version muss x.y.z sein: $version" >&2; exit 2; }
schluessel=""; zertifikat=""; roots=""; aus=""; probe=0; labor=0; ohne_system=0; api_url=""; portal_url=""; art=""; anker=""; ohne_cache=0; labor_ssh=""
hook_bestand=0; ohne_hook=0
while [ $# -gt 0 ]; do
  case "$1" in
    --art) [ $# -ge 2 ] || usage; art="$2"; shift 2 ;;
    --schluessel) [ $# -ge 2 ] || usage; schluessel="$2"; shift 2 ;;
    --zertifikat) [ $# -ge 2 ] || usage; zertifikat="$2"; shift 2 ;;
    --roots) [ $# -ge 2 ] || usage; roots="$2"; shift 2 ;;
    --aus) [ $# -ge 2 ] || usage; aus="$2"; shift 2 ;;
    --anker) [ $# -ge 2 ] && [ -n "$2" ] || usage; anker="$2"; shift 2 ;;
    --labor-ssh) [ $# -ge 2 ] && [ -n "$2" ] || usage; labor_ssh="$2"; shift 2 ;;
    --probe) probe=1; shift ;;
    --labor) labor=1; shift ;;
    --ohne-system) ohne_system=1; shift ;;
    --ohne-cache) ohne_cache=1; shift ;;
    --hook-bestand) hook_bestand=1; shift ;;
    --ohne-hook) ohne_hook=1; shift ;;
    --device-api-url) [ $# -ge 2 ] || usage; api_url="$2"; shift 2 ;;
    --portal-base-url) [ $# -ge 2 ] || usage; portal_url="$2"; shift 2 ;;
    *) usage ;;
  esac
done
[ -n "$schluessel" ] && [ -n "$zertifikat" ] || usage
case "$art" in sicherheit|funktion|treiberfix) ;; *) usage ;; esac
[ "$probe" = 0 ] || [ "$labor" = 0 ] || usage
[ -z "$anker" ] || [ "$labor" = 1 ] || { echo "FEHLER: --anker gilt nur zusammen mit --labor" >&2; exit 2; }
[ -z "$labor_ssh" ] || [ "$labor" = 1 ] || { echo "FEHLER: --labor-ssh gilt nur zusammen mit --labor" >&2; exit 2; }
[ -z "$labor_ssh" ] || [ "$ohne_system" = 0 ] || { echo "FEHLER: --labor-ssh wirkt im System-Slot und braucht das System (nicht mit --ohne-system)" >&2; exit 2; }
# Hook fuer Bestandsgeraete: die Angabe ist Pflicht, damit ihn niemand vergisst oder ungewollt mitnimmt. rauc_bundle.py prueft
# dasselbe und danach das fertige Bundle; hier faellt es vor Passphrase und Bau auf.
hook_args=()
[ "$hook_bestand" = 0 ] || hook_args+=(--hook-bestand)
[ "$ohne_hook" = 0 ] || hook_args+=(--ohne-hook)
if [ "$probe" = 1 ] || [ "$ohne_system" = 1 ]; then
  [ "${#hook_args[@]}" = 0 ] || { echo "FEHLER: --hook-bestand und --ohne-hook gelten nur mit System-Bundle" >&2; exit 2; }
elif [ "$(printf '%s\n' 1.3.0 "$version" | sort -V | head -n1)" = 1.3.0 ]; then
  [ "$hook_bestand" = 0 ] || { echo "FEHLER: --hook-bestand gibt es ab Version 1.3.0 nicht mehr" >&2; exit 2; }
else
  [ "${#hook_args[@]}" = 1 ] \
    || { echo "FEHLER: ein System-Bundle unter 1.3.0 braucht genau eine der Angaben --hook-bestand oder --ohne-hook" >&2; exit 2; }
fi
# Das Werkzeug zum Bespielen erkennt Labor-Images am Ordnernamen labor-...; ein Labor-Bau in einem anderen Ordner
# liesse sich ohne Warnung als Werks-Image auf ein Werksgeraet schreiben.
if [ "$labor" = 1 ]; then
  aus_name="${aus%"${aus##*[!/]}"}"; aus_name="${aus_name##*/}"
  [[ "$aus_name" == labor-* ]] || fehler "--labor braucht einen Ausgabeordner, dessen Name mit labor- beginnt (--aus .../labor-NAME): bespielen.py erkennt Labor-Images daran"
fi
# syft (CycloneDX-SBOM): Image per Digest gepinnt, laeuft ohne Netz und liest das Archiv nur lesend. Erneuern: Tag holen
# (`docker pull anchore/syft:vX.Y.Z`), Digest aus `docker inspect --format '{{index .RepoDigests 0}}'` eintragen; die CI
# (release.yml, Job image) nutzt denselben Digest.
SYFT_IMAGE="anchore/syft:v1.55.0@sha256:4cc92b64ca74ffca4c94d4c8fcc01f217731375300be14d0b6eeb2e82eaa110a"
# SBOM-Generator von buildx (SPDX-Attestierung im Archiv): ohne Angabe zieht buildkit ungepinnt
# docker/buildkit-syft-scanner:stable-1 (Probebau 1.1.0, 2026-12-03). Per Digest gepinnt; Erneuern: Index-Digest des Tags
# (`docker buildx imagetools inspect docker/buildkit-syft-scanner:<v>`) eintragen; release.yml nutzt denselben.
SBOM_GENERATOR="docker/buildkit-syft-scanner:1.13.0@sha256:a190379321cf51fba8c284a1834555b55e7bf58d577d574db23370461defc430"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
roots_gegeben="$roots"
roots="${roots:-$repo/gateway/host/release-roots.pem}"
py() { "${PYTHON:-python3}" "$@"; }
tag="gateway-v$version"

# Cache fuer OCI-Archiv und CycloneDX-SBOM (release_cache.py): ausserhalb des Repos, sonst wuerde er Teil des Schluessels und
# des Build-Kontexts. Schluessel, Groesse und Pruefsumme eines Eintrags werden beim Holen geprueft; abgelegt wird nur, was
# das Skript selbst gebaut und geprueft hat.
cache_an=1; [ "$ohne_cache" = 0 ] || cache_an=0
cache=""
if [ "$cache_an" = 1 ]; then
  cache="${SHG_RELEASE_CACHE:-${HOME:+$HOME/setwell-release/cache}}"
  [ -n "$cache" ] || fehler "Cache-Ort unbekannt: HOME oder SHG_RELEASE_CACHE setzen (oder --ohne-cache)"
  cache="$(realpath -m -- "$cache")"
  repo_echt="$(cd "$repo" && pwd -P)"
  if [ "$cache" = "$repo_echt" ] || [[ "$cache" == "$repo_echt"/* ]]; then
    fehler "Cache-Ort $cache liegt im Repo: einen Ordner ausserhalb waehlen (SHG_RELEASE_CACHE) oder --ohne-cache"
  fi
fi
# $1 = Schritt, $2 = Schluessel, $3 = Zieldatei: Treffer (Exit 0) nur bei passendem Schluessel und Pruefsumme.
cache_hole() {
  [ "$cache_an" = 1 ] || return 1
  py "$here/release_cache.py" hole "$cache" "$1" "$2" "$3" >&2
}
# $1 = Schritt, $2 = Schluessel, $3 = Quelldatei; ein Fehler beim Ablegen bricht den Release nicht ab.
cache_ablegen() {
  [ "$cache_an" = 1 ] || return 0
  py "$here/release_cache.py" ablegen "$cache" "$1" "$2" "$3" >&2 || echo "WARNUNG: $1 nicht im Cache abgelegt ($cache)" >&2
}

# Alles pruefen, bevor etwas gebaut oder angelegt wird.
[[ "$schluessel" == pkcs11:* ]] || [ -f "$schluessel" ] || fehler "Schluesseldatei fehlt"
# Ein Signierschritt (Passphrase oder PIN wird erst dort gebraucht) bis zu dreimal; wiederholt wird nur dieser Schritt, nie
# der Bau davor. Bei pkcs11 nur ein Versuch: falsche PINs wuerden das Token sperren. $1 = Name, Rest = Befehl.
signierschritt() {
  local name="$1" versuch hoechstens=3
  shift
  [[ "$schluessel" != pkcs11:* ]] || hoechstens=1
  for ((versuch = 1; versuch <= hoechstens; versuch++)); do
    if "$@"; then return 0; fi
    if [ "$versuch" -lt "$hoechstens" ]; then
      echo "$name gescheitert (Versuch $versuch von $hoechstens), neuer Versuch fuer diesen Schritt." >&2
    fi
  done
  return 1
}
[ -f "$zertifikat" ] || fehler "Zertifikat fehlt: $zertifikat"
[ -f "$roots" ] || fehler "Schluesselbund fehlt: $roots"
# Der Schluesselbund wird einmal in einen privaten Ordner kopiert; ab hier pruefen und verwenden alle (roots_pruefen.py,
# signieren.py, rauc_bundle.py, make_image.sh) genau diese Kopie, nie die Originaldatei, die sich dazwischen aendern koennte.
# Ob es der Standard-Schluesselbund ist, entscheidet das Original.
roots_original="$roots"
roots_ordner=""
roots_abraeumen() { if [ -n "$roots_ordner" ]; then rm -rf "${roots_ordner:?}"; fi; }
# Dasselbe fuer die Kopie der Anker-Datei (--anker, nur Labor-Bau).
anker_original="$anker"
anker_ordner=""
anker_abraeumen() { if [ -n "$anker_ordner" ]; then rm -rf "${anker_ordner:?}"; fi; }
temp_abraeumen() { roots_abraeumen; anker_abraeumen; }
trap temp_abraeumen EXIT
roots_ordner="$(mktemp -d "${TMPDIR:-/tmp}/setwell-roots.XXXXXX")"
cp -- "$roots" "$roots_ordner/release-roots.pem" || fehler "Schluesselbund nicht zu kopieren: $roots_original"
roots="$roots_ordner/release-roots.pem"
if [ "$probe" = 1 ]; then
  [[ "$schluessel" != pkcs11:* ]] || fehler "--probe signiert nie mit einem pkcs11:-Schluessel (echtes Token, ohne Tag- und Baum-Check)"
  [ "$(realpath -- "$roots_original")" != "$(realpath -- "$repo/gateway/host/release-roots.pem")" ] \
    || fehler "--probe braucht --roots einer Wegwerf-Kette, nicht den Standard-Schluesselbund (gateway/host/release-roots.pem)"
fi
if [ "$labor" = 1 ]; then
  [ -n "$roots_gegeben" ] || fehler "--labor braucht --roots (die Test-Kette); der Standard-Schluesselbund ist nie erlaubt"
  [[ "$schluessel" != pkcs11:* ]] || fehler "--labor signiert nie mit einem pkcs11:-Schluessel (echtes Token, ohne Tag- und Baum-Check)"
  # Nur Test-Roots, und keine aus der gepinnten Liste (die des Checkouts genuegt: sie darf hier nur nichts verraten).
  py "$here/roots_pruefen.py" labor --liste "$repo/gateway/host/release-roots.sha256" "$roots" >&2 \
    || fehler "Schluesselbund $roots_original ist fuer den Labor-Bau nicht erlaubt (nur Test-Roots, nicht aus gateway/host/release-roots.sha256)"
  if [ -n "$anker" ]; then
    # Wie beim Schluesselbund: einmal kopieren (hoechstens eine Stelle ueber der Grenze, damit eine riesige Datei nicht
    # kopiert wird), die Kopie pruefen, ab da nur sie verwenden.
    [ -f "$anker" ] || fehler "Anker-Datei fehlt: $anker_original"
    anker_ordner="$(mktemp -d "${TMPDIR:-/tmp}/setwell-anker.XXXXXX")"
    head -c 16385 -- "$anker" >"$anker_ordner/anker.pem" || fehler "Anker-Datei nicht zu kopieren: $anker_original"
    anker="$anker_ordner/anker.pem"
    py "$here/anker_pruefen.py" labor "$anker" --paket "$repo/heizungsbruecke/src/smartheat_device/anker.pem" >&2 \
      || fehler "Anker-Datei $anker_original ist fuer den Labor-Bau nicht erlaubt (nur oeffentliche P-256-Schluessel, mindestens zwei, keiner aus anker.pem des Pakets)"
  fi
  if [ -n "$labor_ssh" ]; then
    # Das Werkzeug liegt im Kern-Repo (im Dev-Layout neben diesem Repo); vor dem Bau pruefen, nicht erst danach.
    labor_ssh_py="${SHG_LABOR_SSH_PY:-$repo/../tools/labor/labor_ssh.py}"
    [ -f "$labor_ssh_py" ] || fehler "Werkzeug fuer --labor-ssh fehlt ($labor_ssh_py); Pfad per SHG_LABOR_SSH_PY angeben"
    [ -f "$labor_ssh" ] || fehler "Schluesseldatei fuer --labor-ssh fehlt: $labor_ssh"
  fi
fi
# Mit System (Standard) braucht es das Werkzeug des Werks-Images; der Probelauf der CI baut kein Image.
system=1
if [ "$probe" = 1 ] || [ "$ohne_system" = 1 ]; then system=0; fi
if [ "$system" = 1 ]; then
  make_image="$repo/gateway/image/make_image.sh"
  [ -f "$make_image" ] || fehler "make_image.sh fehlt ($make_image); ohne Werks-Image und System-Bundle: --ohne-system"
  # shellcheck source=../image/own_url.sh
  . "$repo/gateway/image/own_url.sh"
  shg_require_own_url --device-api-url "$api_url"
  shg_require_own_url --portal-base-url "$portal_url"
  # make_image.sh benennt die Slot-Images nach gateway/VERSION, und das Host-Paket im Image meldet diese Version: sie
  # muss die des Release sein (rauc_bundle.py liest sie danach noch einmal im gebauten Image).
  [ "$(cat "$repo/gateway/VERSION")" = "$version" ] \
    || fehler "gateway/VERSION ($(cat "$repo/gateway/VERSION")) ist nicht die Release-Version $version (Tag $tag auschecken)"
fi
if [ "$probe" = 0 ] && [ "$labor" = 0 ]; then
  [ -n "${SHG_BUNDLE_ZIEL:-}" ] && [ -n "${SHG_BUNDLE_BASIS:-}" ] \
    || fehler "SHG_BUNDLE_ZIEL (scp-Ziel user@host:/pfad) und SHG_BUNDLE_BASIS (https-Basis-URL) muessen gesetzt sein (Runbook Gateway-Release)"
  [[ "$SHG_BUNDLE_ZIEL" =~ ^[A-Za-z0-9._][A-Za-z0-9._-]*@[A-Za-z0-9._][A-Za-z0-9._-]*:/[A-Za-z0-9._/+-]*$ ]] \
    || fehler "SHG_BUNDLE_ZIEL muss user@host:/pfad sein (nur Buchstaben, Ziffern und . _ - / +, user und host ohne fuehrenden Strich)"
  [[ "$SHG_BUNDLE_BASIS" =~ ^https://[A-Za-z0-9._-]+(:[0-9]+)?(/[A-Za-z0-9._~/+-]*)?$ ]] \
    || fehler "SHG_BUNDLE_BASIS muss eine https-URL sein (nur Buchstaben, Ziffern und . _ ~ - / +)"
  [ -z "$(git -C "$repo" status --porcelain)" ] || fehler "Arbeitsbaum ist nicht sauber (auch unversionierte Dateien zaehlen)"
  # Schluesselliste aus origin/main, wie scripts/ci/tag_pruefen.sh: nicht aus dem Checkout des Tags (dort aenderbar) und
  # nicht aus der Git-Konfiguration des Betreibers (-c uebersteuert gpg.ssh.allowedSignersFile).
  git -C "$repo" fetch --force --quiet origin "+refs/heads/main:refs/remotes/origin/main" \
    || fehler "origin/main nicht zu holen (Schluesselliste .github/allowed_signers)"
  liste="$(mktemp "${TMPDIR:-/tmp}/allowed_signers.XXXXXX")"
  git -C "$repo" show origin/main:.github/allowed_signers >"$liste" 2>/dev/null \
    || { rm -f "$liste"; fehler ".github/allowed_signers fehlt auf origin/main"; }
  if ! grep -qv '^[[:space:]]*\(#\|$\)' "$liste" || grep -v '^[[:space:]]*\(#\|$\)' "$liste" | grep -q 'SMARTHEAT-PLATZHALTER'; then
    rm -f "$liste"; fehler ".github/allowed_signers auf origin/main ist leer oder der Platzhalter: Signierschluessel eintragen (H-1)"
  fi
  git -C "$repo" -c "gpg.ssh.allowedSignersFile=$liste" verify-tag "$tag" >&2 \
    || { rm -f "$liste"; fehler "Tag $tag fehlt oder seine SSH-Signatur ist von keinem Schluessel aus .github/allowed_signers (origin/main)"; }
  rm -f "$liste"
  # Gepinnte Liste der Release-Roots aus demselben frischen origin/main (nie aus dem Checkout): jede Root des Schluesselbunds
  # muss mit ihrem Fingerabdruck darin stehen und darf keine Test-Root sein. Vor jedem Bau, auch fuer ein eigenes --roots.
  roots_liste="$(mktemp "${TMPDIR:-/tmp}/release-roots.XXXXXX")"
  git -C "$repo" show origin/main:gateway/host/release-roots.sha256 >"$roots_liste" 2>/dev/null \
    || { rm -f "$roots_liste"; fehler "gateway/host/release-roots.sha256 fehlt auf origin/main (gepinnte Liste der Release-Roots)"; }
  py "$here/roots_pruefen.py" produktion --liste "$roots_liste" "$roots" >&2 \
    || { rm -f "$roots_liste"; fehler "Schluesselbund $roots_original passt nicht zur Liste der Release-Roots auf origin/main"; }
  rm -f "$roots_liste"
  [ "$(git -C "$repo" rev-parse "$tag^{commit}")" = "$(git -C "$repo" rev-parse HEAD)" ] \
    || fehler "HEAD ist nicht der Commit von $tag (erst den Tag auschecken)"
  # Git-ignorierte Dateien unter den COPY-Quellen landeten im signierten Image, ohne dass `git status` sie zeigt.
  py "$here/release_cache.py" pruefen --repo "$repo" --dockerfile "$repo/gateway/Dockerfile" >&2 \
    || fehler "Git-ignorierte Dateien im Build-Kontext (Liste und Aufraeumbefehl oben): erst aufraeumen, dann Release"
fi
# Bei einer PEM-Datei: die Passphrase gleich pruefen, nicht erst beim Signieren nach dem langen Bau, aber erst nach den
# billigen Pruefungen (wer die Passphrase tippt, soll nicht danach an einer Vorbedingung scheitern) und vor Ausgabepfaden
# und Bau. openssl fragt selbst auf /dev/tty (dort auch beim Signieren); sein stderr bleibt sichtbar (Abfrage und
# Fehlermeldungen). Das Skript sieht die Passphrase nie, speichert sie nirgends und schreibt den Schluessel nie
# entschluesselt auf die Platte (`pkey -noout` gibt nichts aus). Bei pkcs11: keine Probe (die PIN fragt das Token beim
# Signieren; wiederholte falsche PINs sperren es).
if [[ "$schluessel" != pkcs11:* ]]; then
  passphrase_ok=0
  for versuch in 1 2 3; do
    if openssl pkey -noout -in "$schluessel" >/dev/null; then passphrase_ok=1; break; fi
    [ "$versuch" -eq 3 ] || echo "Passphrase falsch oder Schluessel nicht lesbar (Versuch $versuch von 3), noch einmal." >&2
  done
  [ "$passphrase_ok" = 1 ] || fehler "Passphrase des Schluessels dreimal falsch (oder Schluessel nicht lesbar): Abbruch vor dem Bau"
fi

eigener_ordner=0
if [ -z "$aus" ]; then
  if [ "$probe" = 1 ]; then
    aus="$(mktemp -d "${TMPDIR:-/tmp}/setwell-release.XXXXXX")"
    eigener_ordner=1
  else
    # Echter Release: dort sucht tools/bespielen.py die Werks-Images. Ein schon vorhandener Ordner bleibt bei einem Fehler
    # stehen (nur die eigenen Ergebnisse werden geloescht), ein vom Skript angelegter wird ganz entfernt.
    [ -n "${HOME:-}" ] || fehler "HOME ist nicht gesetzt: ohne --aus baut das Skript nach \$HOME/setwell-release/$version"
    aus="$HOME/setwell-release/$version"
    [ -e "$aus" ] || eigener_ordner=1
  fi
fi
aus_war_da=1; [ -e "$aus" ] || aus_war_da=0
aus="$(mkdir -p "$aus" && cd "$aus" && pwd -P)"
bundle="$aus/$version"
archiv="$aus/image.oci.tar"
sbom="$aus/gateway-$version.cdx.json"
werk_bundle="$aus/werk-bundle"      # das Bundle ohne System, aus dem das Werks-Image entsteht
image_aus="$aus/image"              # Ausgabe von make_image.sh: Werks-Image, Slot-Images, SBOM des Systems
buehne="$aus/rauc-buehne"           # Arbeitsordner von rauc_bundle.py (er loescht ihn selbst)
system_bundle="$aus/system.raucb"
kontext="$aus/anker-kontext"        # Wegwerf-Build-Kontext mit der Labor-Anker-Datei (nur mit --anker)
pruef_pfade=("$bundle" "$archiv" "$sbom" "$werk_bundle" "$image_aus" "$buehne" "$system_bundle")
[ -z "$anker" ] || pruef_pfade+=("$kontext")
for pfad in "${pruef_pfade[@]}"; do
  [ ! -e "$pfad" ] || fehler "$pfad existiert schon, nichts ueberschrieben"
done
abraeumen() {
  local rc=$?
  temp_abraeumen
  if [ -n "$anker_original" ]; then rm -rf "${kontext:?}"; fi
  if [ "$eigener_ordner" = 1 ] && { [ "$probe" = 1 ] || [ "$rc" -ne 0 ]; }; then
    rm -rf "${aus:?}"
  elif [ "$rc" -ne 0 ]; then
    rm -rf "${bundle:?}" "${archiv:?}" "${sbom:?}" "${werk_bundle:?}" "${image_aus:?}" "${buehne:?}" "${system_bundle:?}"
  fi
}
trap abraeumen EXIT

epoche="$(git -C "$repo" log -1 --format=%ct HEAD)"
bau_kontext="$repo"
if [ -n "$anker" ]; then
  # Labor-Anker: nicht aus dem Checkout bauen, sondern aus einer Kopie des Arbeitsbaums (ohne .git, mit nicht Committetem),
  # in der nur anker.pem ersetzt ist. Der Kontext verschwindet gleich nach dem Bau, bei einem Fehler im Trap.
  # Liegt der Ausgabeordner im Repo, kopierte die Kopie sich selbst (und waere Teil des Build-Kontexts des Checkouts).
  repo_echt="$(cd "$repo" && pwd -P)"
  if [ "$aus" = "$repo_echt" ] || [[ "$aus" == "$repo_echt"/* ]]; then
    [ "$aus_war_da" = 1 ] || eigener_ordner=1   # einen selbst angelegten Ausgabeordner raeumt der Trap wieder weg
    fehler "--aus ($aus) liegt im Repo: --anker kopiert den Arbeitsbaum dorthin; einen Ordner ausserhalb des Repos waehlen"
  fi
  mkdir -- "$kontext"
  tar -C "$repo" --exclude=.git -cf - . | tar -C "$kontext" -xf - || fehler "Build-Kontext nicht kopiert"
  mkdir -p -- "$kontext/heizungsbruecke/src/smartheat_device"
  cp --remove-destination -- "$anker" "$kontext/heizungsbruecke/src/smartheat_device/anker.pem" || fehler "Anker-Datei nicht in den Build-Kontext kopiert"
  bau_kontext="$kontext"
fi
# Cache (release_cache.py): Schluessel des Archivs aus Commit, Diff, unversionierten Dateien, Zeitstempel, Werkzeug-Versionen,
# SBOM-Generator, Plattform und Anker-Datei; ein Treffer ersetzt nur den Bau, alles danach laeuft neu.
cache_schluessel_archiv=""
if [ "$cache_an" = 1 ]; then
  buildx_version="$(docker buildx version)" && [ -n "$buildx_version" ] || fehler "docker buildx version nicht lesbar (Cache-Schluessel)"
  docker_version="$(docker version --format '{{.Server.Version}}')" && [ -n "$docker_version" ] \
    || fehler "docker version nicht lesbar (Cache-Schluessel)"
  # Builder und BuildKit (Name, Treiber, Version; ohne die wechselnden Zeilen wie "Last Activity"), Builder-Wahl und Docker-Host
  # gehoeren zum Schluessel: derselbe Quelltext baut mit einem anderen Builder ein anderes Archiv.
  buildx_auskunft="$(docker buildx inspect --bootstrap | grep -E '^(Name|Driver|BuildKit version):')" && [ -n "$buildx_auskunft" ] \
    || fehler "docker buildx inspect nicht lesbar (Cache-Schluessel)"
  docker_kontext="$(docker context show)" && [ -n "$docker_kontext" ] || fehler "docker context show nicht lesbar (Cache-Schluessel)"
  schluessel_args=(--repo "$repo" --dockerfile "$repo/gateway/Dockerfile" --extra "epoche=$epoche" --extra "buildx=$buildx_version"
                   --extra "docker=$docker_version" --extra "buildx-builder=${BUILDX_BUILDER-}" --extra "docker-host=${DOCKER_HOST-}"
                   --extra "docker-context=${DOCKER_CONTEXT-}" --extra "docker-context-aktiv=$docker_kontext"
                   --extra "builder=$buildx_auskunft" --extra "sbom-generator=$SBOM_GENERATOR" --extra "plattform=linux/arm64")
  [ -z "$anker" ] || schluessel_args+=(--datei "$anker")
  cache_schluessel_archiv="$(py "$here/release_cache.py" key "${schluessel_args[@]}")" || fehler "Cache-Schluessel des Archivs nicht berechnet"
fi
if ! cache_hole oci-archiv "$cache_schluessel_archiv" "$archiv"; then
  docker buildx build --platform linux/arm64 --attest "type=sbom,generator=$SBOM_GENERATOR" -f "$bau_kontext/gateway/Dockerfile" \
    --build-arg "SOURCE_DATE_EPOCH=$epoche" --output "type=oci,dest=$archiv,rewrite-timestamp=true" "$bau_kontext" >&2
  # Der Schluessel gilt nur, wenn der Kontext nach dem Bau noch derselbe ist (ein Bau, der Dateien im Repo veraendert, haette
  # sonst einen Eintrag unter dem Schluessel des Zustands davor).
  if [ "$cache_an" = 1 ]; then
    cache_schluessel_nach_bau="$(py "$here/release_cache.py" key "${schluessel_args[@]}")" || cache_schluessel_nach_bau=""
    if [ "$cache_schluessel_nach_bau" = "$cache_schluessel_archiv" ]; then
      cache_ablegen oci-archiv "$cache_schluessel_archiv" "$archiv"
    else
      echo "WARNUNG: oci-archiv nicht im Cache abgelegt: der Build-Kontext hat sich waehrend des Baus geaendert" >&2
    fi
  fi
fi
if [ -n "$anker" ]; then rm -rf "${kontext:?}"; fi
# CycloneDX-SBOM des Image-Archivs (SG-16; --attest type=sbom oben liefert SPDX als Attestierung im Archiv). Schluessel:
# Inhalt des Archivs und syft-Image; die Form des Ergebnisses wird auch bei einem Treffer geprueft.
cache_schluessel_sbom=""
if [ "$cache_an" = 1 ]; then
  cache_schluessel_sbom="$(py "$here/release_cache.py" key --extra "syft=$SYFT_IMAGE" --datei "$archiv")" \
    || fehler "Cache-Schluessel des SBOM nicht berechnet"
fi
if ! cache_hole sbom "$cache_schluessel_sbom" "$sbom"; then
  docker run --rm --network none --security-opt label=disable -e SYFT_CHECK_FOR_APP_UPDATE=false \
    -v "$archiv:/image.oci.tar:ro" "$SYFT_IMAGE" scan oci-archive:/image.oci.tar -o cyclonedx-json >"$sbom" \
    || fehler "syft: CycloneDX-SBOM nicht erzeugt"
  grep -q '"bomFormat": *"CycloneDX"' "$sbom" || fehler "syft: $sbom ist kein CycloneDX-Dokument"
  cache_ablegen sbom "$cache_schluessel_sbom" "$sbom"
fi
grep -q '"bomFormat": *"CycloneDX"' "$sbom" || fehler "syft: $sbom ist kein CycloneDX-Dokument"
# Bundle bauen, gegen den Tag pruefen, signieren: $1 = Ordner, weitere Argumente fuer build_bundle.py (--system DATEI).
bundle_bauen() {
  local ordner="$1"; shift
  py "$here/build_bundle.py" --compose "$repo/gateway/compose/docker-compose.yml" \
    --mosquitto-conf "$repo/gateway/compose/mosquitto.conf" --archive "$archiv" --version "$version" --art "$art" --out "$ordner" "$@" >/dev/null
  # Der Neubau legt eine Kopie des System-Bundles an: nicht in $TMPDIR (oft ein kleines tmpfs), sondern im Arbeitsordner.
  TMPDIR="$aus" py "$here/verify_bundle.py" "$ordner" "$version" >&2
  signierschritt "signieren.py" py "$here/signieren.py" "$ordner" --zertifikat "$zertifikat" --schluessel "$schluessel" \
    --roots "$roots" >&2 || fehler "signieren.py: Manifest nicht signiert"
}
# rauc_bundle.py raeumt Ziel und Buehne bei jedem Fehler selbst weg; jeder Versuch beginnt daher mit freiem --arbeit und
# --out. Liegt vor einem Versuch doch etwas dort, scheitert das Skript laut, statt zu loeschen.
system_bundle_bauen() {
  local pfad
  for pfad in "$buehne" "$system_bundle"; do
    [ ! -e "$pfad" ] || fehler "$pfad existiert schon vor dem Bau des System-Bundles, nichts geloescht"
  done
  py "$here/rauc_bundle.py" --version "$version" --system "$image_aus/system-$version.ext4" \
    --boot "$image_aus/boot-$version.vfat" --zertifikat "$zertifikat" --schluessel "$schluessel" --roots "$roots" \
    --arbeit "$buehne" --out "$system_bundle" "${hook_args[@]}" >&2
}
if [ "$system" = 1 ]; then
  # Das Werks-Image traegt das Bundle ohne System (es ist das erste Bundle des Geraets); das System-Bundle bindet das
  # Manifest erst danach (sonst haengte das Manifest vom Image ab, das Image vom Manifest).
  bundle_bauen "$werk_bundle"
  image_args=(--bundle "$werk_bundle" --out "$image_aus" --device-api-url "$api_url" --portal-base-url "$portal_url")
  # Das Image bekommt immer genau die gepruefte Kopie, gegen die hier signiert wird (auch beim Standard-Schluesselbund);
  # make_image.sh prueft ihre Form ein zweites Mal.
  image_args+=(--release-roots "$roots")
  bash "$make_image" "${image_args[@]}" >&2 || fehler "make_image.sh gescheitert (Werks-Image nicht gebaut)"
  if [ -n "$labor_ssh" ]; then
    # Nur Labor-Bau: SSH-Zugang in die Kopie des System-Slots, bevor rauc_bundle.py ihn ins System-Bundle packt.
    py "$labor_ssh_py" --slot-datei "$image_aus/system-$version.ext4" --schluessel "$labor_ssh" >&2 \
      || fehler "labor_ssh.py: SSH-Zugang nicht in den System-Slot eingebaut (kein System-Bundle)"
  fi
  signierschritt "rauc_bundle.py" system_bundle_bauen || fehler "rauc_bundle.py: System-Bundle nicht gebaut"
  bundle_bauen "$bundle" --system "$system_bundle"
else
  bundle_bauen "$bundle"
fi

if [ "$probe" = 1 ]; then
  echo "Probelauf: gebaut, geprueft und signiert, nichts hochgeladen." >&2
  exit 0
fi
if [ "$labor" = 1 ]; then
  echo "Labor-Bau: gebaut, geprueft und signiert, nichts hochgeladen. Ergebnisse in $aus (Bundle: $bundle/, SBOM: $sbom)" >&2
  if [ "$system" = 1 ]; then
    echo "Werks-Image und System-Bundle: $image_aus/ und $system_bundle" >&2
  fi
  exit 0
fi
scp -r -- "$bundle" "${SHG_BUNDLE_ZIEL%/}/" >&2
echo "Hochgeladen: ${SHG_BUNDLE_ZIEL%/}/$version/ (Arbeitsordner: $aus; SBOM, nicht hochgeladen: $sbom)" >&2
if [ "$system" = 1 ]; then
  echo "Werks-Image und SBOM des Systems, nicht hochgeladen: $image_aus/" >&2
fi
printf 'version=%s\n' "$version"
printf 'manifest_url=%s/%s/manifest.json\n' "${SHG_BUNDLE_BASIS%/}" "$version"
printf 'sha256=%s\n' "$(sha256sum "$bundle/manifest.json" | cut -d' ' -f1)"
printf 'signaturdatei=%s\n' "$bundle/manifest.json.sig"
