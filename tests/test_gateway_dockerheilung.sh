#!/bin/bash
# Docker-Heilung nach Stromabbruch: Fehlerinjektion in einem privilegierten Container mit echtem containerd und dockerd
# (Debian 13, Docker CE und containerd.io in den Versionen aus gateway/image/docker-apt, daemon.json wie auf dem Geraet,
# ohne Netz im Lauf). Die Unit gateway/host/systemd/docker.service ist die Vorgabe: ExecStartPre und ExecStart werden aus
# ihr gelesen und ausgefuehrt, nicht abgeschrieben (nur -H fd:// wird durch einen Socket ersetzt, es gibt kein systemd).
#   a) kill -9 auf dockerd waehrend der ersten Initialisierung, SHG_DH_LAEUFE Durchlaeufe (Standard 20) mit zufaelligem
#      Zeitpunkt 0-3 s (gerade Laeufe 0-0,6 s, weil dockerd schon nach rund 0,5 s bereit ist; Zufall und Phase des Abbruchs
#      stehen im Log); danach Neustart wie die Unit. Ausgang je Lauf: stufe1_ok (ExecStartPre genuegt), stufe2_noetig
#      (Speicher beiseite wie firstboot heilen; ein Befund, nicht rot), tot (auch dann kein Start: rot).
#   b) Nachbildung des Schadens vom Geraet P-0003: eine BuildKit-Datenbank ab Byte 16384 genullt. Ohne ExecStartPre muss
#      dockerd scheitern (Gegenprobe: sonst ist die Nachbildung wertlos, rot), mit ExecStartPre muss er starten.
#   c) containerd-meta.db genullt: ExecStartPre hilft nicht (erwartet), Stufe 2 (beide Speicher beiseite, Image per
#      docker load aus dem Archiv) stellt das Image wieder her.
# Der echte Pruefkoerper von P-0003 bleibt Labor-Beleg und liegt nicht im Git.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
DEBIAN_IMAGE="debian:trixie@sha256:913f6706df59a68922d1dd08f78c2476560a8d367897200a6005b00e5f67c2d5"
TEST_IMAGE="shg-dockerheilung-test:local"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
# Testimage wie in test_gateway_firstboot.sh (gleiches Rezept, damit der Build-Cache greift): Docker CE aus dem Docker-Archiv
# mit den exakten Paketversionen aus gateway/image/docker-apt (FR-34). Braucht Netz zu download.docker.com (apt).
cp "$REPO/gateway/image/docker-apt/docker.asc" "$REPO/gateway/image/docker-apt/docker.sources" \
  "$REPO/gateway/image/docker-apt/version" "$WORK/"
printf 'FROM %s\n' "$DEBIAN_IMAGE" >"$WORK/Dockerfile"
cat >>"$WORK/Dockerfile" <<'DOCKERFILE'
COPY docker.asc /usr/share/keyrings/docker.asc
COPY docker.sources /tmp/docker.sources
COPY version /tmp/docker-version
RUN set -e; export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -qq; \
    apt-get install -y -qq --no-install-recommends ca-certificates skopeo python3 python3-cryptography >/dev/null; \
    sed 's/^X-IG-Signed-By:/Signed-By:/' /tmp/docker.sources >/etc/apt/sources.list.d/docker.sources; \
    apt-get update -qq; \
    v() { sed -n "s/^$1=//p" /tmp/docker-version; }; \
    apt-get install -y -qq --no-install-recommends "docker-ce=$(v docker-ce)" "docker-ce-cli=$(v docker-ce-cli)" \
      "containerd.io=$(v containerd.io)" "docker-compose-plugin=$(v docker-compose-plugin)" >/dev/null; \
    [ "$(dpkg-query -W -f='${Version}' docker-ce)" = "$(v docker-ce)" ]
DOCKERFILE
docker build -q -t "$TEST_IMAGE" "$WORK" >/dev/null || { echo "FAIL: Testimage"; exit 1; }
cp "$REPO/gateway/host/docker-daemon.json" "$WORK/daemon.json" || { echo "FAIL: daemon.json fehlt"; exit 1; }

cat >"$WORK/inner.sh" <<'INNER'
set -u
UNIT=/repo/gateway/host/systemd/docker.service
LAEUFE="${SHG_DH_LAEUFE:-20}"
FEHLER=0
BEFUND=0
rot() { echo "ROT: $*"; FEHLER=$((FEHLER + 1)); }
mkdir -p /etc/docker && cp /work/daemon.json /etc/docker/daemon.json
# Die Unit ist die Vorgabe: ExecStartPre-Zeilen und ExecStart daraus lesen. Ohne systemd gibt es keinen Socket fuer
# -H fd://, ohne Netz und Firewall bleiben iptables und Bruecke aus (wie in test_gateway_firstboot.sh).
mapfile -t PRE < <(sed -n 's/^ExecStartPre=//p' "$UNIT")
[ "${#PRE[@]}" -ge 1 ] || { echo "ROT: die Unit hat kein ExecStartPre"; exit 1; }
EXEC="$(sed -n 's/^ExecStart=//p' "$UNIT")"
[ -n "$EXEC" ] || { echo "ROT: die Unit hat kein ExecStart"; exit 1; }
EXEC="${EXEC//-H fd:\/\//-H unix:///var/run/docker.sock}"
EXEC="$EXEC --iptables=false --ip6tables=false --bridge=none"
echo "Unit ExecStartPre: ${PRE[*]}"
echo "Unit ExecStart:    $EXEC"
DPID=""; CPID=""
cstart() {
  rm -f /run/containerd/containerd.sock
  containerd >>/tmp/containerd.log 2>&1 & CPID=$!
  local i=0
  while [ $i -lt 40 ] && [ ! -S /run/containerd/containerd.sock ]; do sleep 0.25; i=$((i + 1)); done
}
cstop() {
  [ -n "$CPID" ] && kill "$CPID" 2>/dev/null && wait "$CPID" 2>/dev/null
  CPID=""; pkill -x containerd 2>/dev/null; return 0
}
# dstart <mit_pre 0|1>: wie die Unit (ExecStartPre, dann dockerd); 0, sobald docker info antwortet
dstart() {
  local l i=0
  if [ "$1" = 1 ]; then for l in "${PRE[@]}"; do bash -c "$l"; done; fi
  $EXEC >>/tmp/dockerd.log 2>&1 & DPID=$!
  while [ $i -lt 120 ]; do
    docker info >/dev/null 2>&1 && return 0
    kill -0 "$DPID" 2>/dev/null || return 1
    sleep 0.5; i=$((i + 1))
  done
  kill -9 "$DPID" 2>/dev/null; return 1
}
dstop() {
  [ -n "$DPID" ] && { kill "$DPID" 2>/dev/null; wait "$DPID" 2>/dev/null; }
  DPID=""; pkill -9 -x dockerd 2>/dev/null; return 0
}
alles_stop() { dstop; cstop; }
leeren() { find /var/lib/docker /var/lib/containerd -mindepth 1 -delete; rm -f /var/run/docker.pid; }
# Stufe 2 wie firstboot heilen: beide Speicher beiseite (Mountpunkte der Test-Volumes bleiben stehen)
beiseite() {
  local d="/aside/$1"
  mkdir -p "$d/docker" "$d/containerd"
  find /var/lib/docker -mindepth 1 -maxdepth 1 -exec mv -t "$d/docker" {} +
  find /var/lib/containerd -mindepth 1 -maxdepth 1 -exec mv -t "$d/containerd" {} +
  rm -f /var/run/docker.pid
}
nullen_ab() { # <datei> <byte>: ab Byte mit Nullen ueberschreiben, Groesse bleibt
  local f="$1" off="$2" size
  size="$(stat -c %s "$f")"
  if [ "$size" -le "$off" ]; then echo "  Datei $f nur $size Byte, kleiner als $off"; return 1; fi
  dd if=/dev/zero of="$f" bs=4096 seek=$((off / 4096)) count=$(((size - off + 4095) / 4096)) conv=notrunc 2>/dev/null
}

echo "== a) kill -9 auf dockerd waehrend der ersten Initialisierung ($LAEUFE Laeufe)"
n1=0; n2=0; ntot=0; nin=0
for lauf in $(seq "$LAEUFE"); do
  alles_stop; leeren; rm -rf /aside/*
  # dockerd ist nach rund 0,3 bis 1 s bereit: gerade Laeufe ziehen aus 0-600 ms (Initialisierung wirklich getroffen),
  # ungerade aus 0-3000 ms (auch laufender Betrieb und Schreiben nach der Initialisierung)
  if [ $((lauf % 2)) -eq 0 ]; then ms=$((RANDOM % 601)); else ms=$((RANDOM % 3001)); fi
  cstart
  : >/tmp/dockerd-a.log
  $EXEC >>/tmp/dockerd-a.log 2>&1 & DPID=$!
  sleep "$((ms / 1000)).$(printf %03d $((ms % 1000)))"
  kill -9 "$DPID" 2>/dev/null; wait "$DPID" 2>/dev/null; DPID=""
  # Phase beim Abbruch aus dem Log von dockerd (BuildKit-Initialisierung ist der Teil, der bei P-0003 zerbrach)
  if grep -q "Completed buildkit initialization" /tmp/dockerd-a.log; then phase=nach_buildkit
  elif grep -q "Initializing buildkit" /tmp/dockerd-a.log; then phase=in_buildkit; nin=$((nin + 1))
  else phase=vor_buildkit; fi
  if dstart 1; then ergebnis=stufe1_ok; n1=$((n1 + 1))
  else
    dstop; cstop; beiseite "a$lauf"; cstart
    if dstart 1; then ergebnis=stufe2_noetig; n2=$((n2 + 1)); else ergebnis=tot; ntot=$((ntot + 1)); fi
  fi
  printf '  lauf %02d: kill nach %4d ms, Phase %-13s -> %s\n' "$lauf" "$ms" "$phase" "$ergebnis"
done
alles_stop
echo "a) Ergebnis: stufe1_ok=$n1 stufe2_noetig=$n2 tot=$ntot (Abbruch mitten in der BuildKit-Initialisierung: $nin Laeufe)"
[ "$nin" -ge 1 ] || echo "HINWEIS: kein Abbruch traf die BuildKit-Initialisierung, Lauf wiederholen oder SHG_DH_LAEUFE erhoehen"
[ "$n2" -gt 0 ] && { BEFUND=1; echo "BEFUND: in $n2 Lauf/Laeufen genuegte ExecStartPre nicht, erst die Heilung (Stufe 2) startete Docker"; }
[ "$ntot" -gt 0 ] && rot "a) $ntot Lauf/Laeufe: Docker startet auch nach Stufe 2 nicht"

echo "== b) BuildKit-Datenbank genullt (Schaden von P-0003)"
alles_stop; leeren; cstart
if ! dstart 0; then rot "b) erster Start schon gescheitert"; tail -5 /tmp/dockerd.log
else
  dstop
  mapfile -t DBS < <(find /var/lib/docker/buildkit -name '*.db' | sort)
  if [ "${#DBS[@]}" -eq 0 ]; then rot "b) kein buildkit/*.db nach dem ersten Start, Pfad der Unit passt nicht zum Docker"
  else
    cp -a /var/lib/docker/buildkit /root/buildkit.sav
    wirksam=0
    for f in "${DBS[@]}"; do
      rm -rf /var/lib/docker/buildkit; cp -a /root/buildkit.sav /var/lib/docker/buildkit
      nullen_ab "$f" 16384 || { echo "  $f: uebersprungen"; continue; }
      if dstart 0; then echo "  $(basename "$f"): ohne ExecStartPre startet dockerd trotz Schaden (wirkungslos)"; dstop; continue; fi
      dstop
      wirksam=$((wirksam + 1))
      panik="$(grep -c 'assertion failed\|panic' /tmp/dockerd.log)"
      rm -rf /var/lib/docker/buildkit; cp -a /root/buildkit.sav /var/lib/docker/buildkit; nullen_ab "$f" 16384
      if dstart 1; then echo "  $(basename "$f"): ohne ExecStartPre tot (Panik-Zeilen im Log gesamt: $panik), mit ExecStartPre startet er"
      else rot "b) $(basename "$f"): auch mit ExecStartPre startet dockerd nicht"; tail -5 /tmp/dockerd.log; fi
      dstop
    done
    [ "$wirksam" -ge 1 ] || rot "b) Gegenprobe: ohne ExecStartPre startet dockerd bei keiner genullten buildkit-Datenbank nicht, die Nachbildung ist wertlos"
  fi
fi

echo "== c) containerd-meta.db genullt"
alles_stop; leeren; rm -rf /aside/*; cstart
if ! dstart 0; then rot "c) erster Start gescheitert"
else
  echo "  Speicher: $(docker info --format '{{.DriverStatus}}' 2>&1 | cut -c1-120)"
  echo hallo >/root/x
  tar -C /root -cf - x | docker import - shg-mini:test >/dev/null && docker save -o /root/mini.tar shg-mini:test \
    || rot "c) Testimage nicht erzeugt"
  alles_stop
  META=/var/lib/containerd/io.containerd.metadata.v1.bolt/meta.db
  if [ ! -f "$META" ]; then rot "c) $META fehlt"
  else
    head -c "$(stat -c %s "$META")" /dev/zero >"$META"
    cstart
    if dstart 1; then echo "BEFUND: c) Docker startet mit genullter meta.db schon nach Stufe 1"; BEFUND=1
    else echo "  Stufe 1 hilft nicht (erwartet)"; fi
    alles_stop; beiseite c; cstart
    if ! dstart 1; then rot "c) nach Stufe 2 startet Docker nicht"; tail -5 /tmp/dockerd.log
    elif docker load -i /root/mini.tar >/dev/null && docker image inspect shg-mini:test >/dev/null 2>&1; then
      echo "  Stufe 2: Docker laeuft, Image per docker load wieder da"
    else rot "c) nach Stufe 2 fehlt das Image"; fi
  fi
fi
alles_stop
echo
echo "Zusammenfassung: a) stufe1_ok=$n1 stufe2_noetig=$n2 tot=$ntot; Fehler=$FEHLER; Befunde=$BEFUND"
[ "$FEHLER" -eq 0 ]
INNER

START=$SECONDS
docker run --rm --privileged --network none --security-opt label=disable \
  -v /var/lib/docker -v /var/lib/containerd -v /aside \
  -v "$REPO:/repo:ro" -v "$WORK:/work:ro" -e SHG_DH_LAEUFE="${SHG_DH_LAEUFE:-20}" \
  "$TEST_IMAGE" bash /work/inner.sh
rc=$?
echo "Laufzeit: $((SECONDS - START)) s"
if [ "$rc" -eq 0 ]; then echo "PASS: Docker-Heilung (Fehlerinjektion)"; else echo "FAIL: Docker-Heilung (Fehlerinjektion)"; exit 1; fi
