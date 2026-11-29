#!/bin/bash
# Laeuft IM privilegierten Debian-Container (test_firewall_hotspot_docker.py): echtes dockerd, echtes nft, ein Netz-Namespace
# als "Handy" am Hotspot (veth wlan0 <-> phone0) und einer als "Hausnetz" (veth haus0 <-> haus1). Alles bleibt in der
# Netz-Umgebung dieses Containers; auf dem Host aendert sich nichts. Ergebnis je Pruefung: eine Zeile
# "ERGEBNIS <name> ok|fail" (die Namen kennt der Python-Test); ohne Zeile gilt die Pruefung als nicht gelaufen.
# Einrichtungsfehler: "SETUP ..." und Exit 3.
set -u
SRC=/src/gateway/host
HOTSPOT_IP=10.213.47.1
HAUS_IP=192.168.77.2

setup_fail() { echo "SETUP $1"; exit 3; }
ergebnis() { echo "ERGEBNIS $1 $2"; }
# erwartet_ja NAME BEFEHL...: ok, wenn der Befehl gelingt; erwartet_nein: ok, wenn er scheitert
erwartet_ja() { local n=$1; shift; if "$@"; then ergebnis "$n" ok; else ergebnis "$n" fail; fi; }
erwartet_nein() { local n=$1; shift; if "$@"; then ergebnis "$n" fail; else ergebnis "$n" ok; fi; }

DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null || setup_fail "apt-get update"
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends docker.io docker-cli iptables nftables iproute2 \
  procps ca-certificates python3 busybox-static >/dev/null || setup_fail "apt-get install"

# Pruef-Programm im Handy- und Hausnetz-Namespace (Python statt nc: gleiches Verhalten auf jeder Plattform)
cat >/tmp/probe.py <<'PYEOF'
import ipaddress, socket, sys
modus = sys.argv[1]
if modus == "tcp":  # tcp HOST PORT: Verbindung und Antwort mit "HTTP/"
    s = socket.create_connection((sys.argv[2], int(sys.argv[3])), timeout=3)
    s.sendall(b"GET / HTTP/1.0\r\n\r\n")
    sys.exit(0 if s.recv(16).startswith(b"HTTP/") else 1)
if modus == "quelle":  # quelle HOST PORT ERWARTET: die Seite (CGI) nennt die Quelladresse, die sie sieht
    s = socket.create_connection((sys.argv[2], int(sys.argv[3])), timeout=3)
    s.sendall(b"GET /cgi-bin/ip HTTP/1.0\r\n\r\n")
    antwort = b""
    while (teil := s.recv(4096)):
        antwort += teil
    gesehen = antwort.strip().splitlines()[-1].decode() if antwort.strip() else ""
    print(f"INFO quelle gesehen={gesehen!r}", flush=True)
    # busybox nennt eine IPv4-Adresse auf dem Dual-Stack-Socket als "[::ffff:a.b.c.d]"; die Geraeteseite bildet sie
    # ebenso auf IPv4 ab (diagnose.py)
    adresse = ipaddress.ip_address(gesehen.strip("[]")) if gesehen else None
    if isinstance(adresse, ipaddress.IPv6Address) and adresse.ipv4_mapped is not None:
        adresse = adresse.ipv4_mapped
    sys.exit(0 if str(adresse) == sys.argv[4] else 1)
if modus == "udp":  # udp QUELLPORT ZIEL PORT: ein Datagramm (auch an Broadcast)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", int(sys.argv[2])))
    s.sendto(b"probe", (sys.argv[3], int(sys.argv[4])))
if modus == "lausche":  # lausche PORT DATEI: schreibt jedes Datagramm als Zeile in DATEI
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("", int(sys.argv[2])))
    while True:
        daten, von = s.recvfrom(64)
        with open(sys.argv[3], "a") as f:
            f.write(f"{von[1]}\n")
PYEOF

# Docker: Pool wie auf dem Geraet (nftables.conf nimmt ihn aus), vfs weil Overlay auf Overlay nicht geht
mkdir -p /etc/docker
cat >/etc/docker/daemon.json <<'EOF'
{"storage-driver": "vfs", "default-address-pools": [{"base": "172.30.0.0/16", "size": 24}]}
EOF
dockerd >/tmp/dockerd.log 2>&1 &
for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 1; done
docker info >/dev/null 2>&1 || { tail -20 /tmp/dockerd.log; setup_fail "dockerd startet nicht"; }
mkdir -p /tmp/bb/bin/cgi-bin && cp /bin/busybox /tmp/bb/bin/busybox || setup_fail "busybox-static"
# CGI der "Geraeteseite": nennt die Quelladresse, die der Container sieht (HS-7 haengt daran, dass es die des Handys ist)
printf '#!/bin/busybox sh\necho "Content-Type: text/plain"\necho\necho "$REMOTE_ADDR"\n' >/tmp/bb/bin/cgi-bin/ip \
  && chmod 755 /tmp/bb/bin/cgi-bin/ip || setup_fail "cgi ip"
tar -C /tmp/bb -c . | docker import - hsbb >/dev/null || setup_fail "docker import"
# "runtime": Geraeteseite auf 8080, veroeffentlicht wie in der Compose-Datei als 0.0.0.0:80:8080.
# "bus": ein Dienst auf 1883, im schlimmsten Fall ebenfalls auf allen Adressen des Hosts veroeffentlicht.
# Beide in einem eigenen Netz aus dem Pool 172.30.0.0/16, wie die Compose-Netze auf dem Geraet.
docker network create hsnet >/dev/null || setup_fail "docker network"
docker run -d --name runtime --network hsnet -p 0.0.0.0:80:8080 hsbb /bin/busybox httpd -f -p 8080 -h /bin >/dev/null \
  || setup_fail "runtime"
docker run -d --name bus --network hsnet -p 0.0.0.0:1883:1883 hsbb /bin/busybox httpd -f -p 1883 -h /bin >/dev/null \
  || setup_fail "bus"
RUNTIME_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' runtime)"
[ -n "$RUNTIME_IP" ] || setup_fail "Adresse von runtime"
BUS_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' bus)"
[ -n "$BUS_IP" ] || setup_fail "Adresse von bus"

# Netze: wlan0 (Host-Seite, Hotspot-Adresse) <-> phone0 im Namespace phone; haus0 <-> haus1 im Namespace haus
ip netns add phone && ip netns add haus || setup_fail "netns"
ip link add wlan0 type veth peer name phone0 && ip link set phone0 netns phone || setup_fail "veth wlan0"
ip addr add $HOTSPOT_IP/24 dev wlan0 && ip link set wlan0 up || setup_fail "wlan0"
ip -n phone addr add 10.213.47.50/24 dev phone0 && ip -n phone link set phone0 up && ip -n phone link set lo up \
  && ip -n phone route add default via $HOTSPOT_IP || setup_fail "phone0"
# IPv6 am Hotspot: eine ULA-Adresse je Seite (nodad: sofort nutzbar); die Tabelle muss IPv6 von wlan0 ganz verwerfen
HOTSPOT_IP6=fd00:213:47::1
ip addr add $HOTSPOT_IP6/64 dev wlan0 nodad && ip -n phone addr add fd00:213:47::50/64 dev phone0 nodad \
  || setup_fail "IPv6 wlan0/phone0"
ip link add haus0 type veth peer name haus1 && ip link set haus1 netns haus || setup_fail "veth haus0"
ip addr add 192.168.77.1/24 dev haus0 && ip link set haus0 up || setup_fail "haus0"
ip -n haus addr add $HAUS_IP/24 dev haus1 && ip -n haus link set haus1 up && ip -n haus link set lo up \
  && ip -n haus route add default via 192.168.77.1 || setup_fail "haus1"
sysctl -qw net.ipv4.ip_forward=1 || setup_fail "ip_forward"
# Dienste ausserhalb von Docker: ein "SSH" auf dem Host (Port 22), ein Dienst im Hausnetz, DHCP- und DNS-Lauscher am Host
# --bind :: lauscht in http.server auf IPv4 und IPv6 (DualStackServer)
(python3 -m http.server 22 --bind :: >/dev/null 2>&1 &)
(ip netns exec haus python3 -m http.server 9000 --bind $HAUS_IP >/dev/null 2>&1 &)
rm -f /tmp/udp67.log /tmp/udp53.log
(python3 /tmp/probe.py lausche 67 /tmp/udp67.log >/dev/null 2>&1 &)
(python3 /tmp/probe.py lausche 53 /tmp/udp53.log >/dev/null 2>&1 &)
# Warten, bis jeder Dienst lauscht (ein festes sleep war unter Last zu kurz: Kontrolle "haus" falsch rot)
lauscht() {  # [netns] ss-Optionen Port
  local ns=() ; [ "$1" = haus ] && { ns=(ip netns exec haus); shift; }
  for _ in $(seq 1 30); do [ -n "$("${ns[@]}" ss -H "$1" "sport = :$2")" ] && return 0; sleep 1; done
  return 1
}
lauscht -ltn 22 && lauscht haus -ltn 9000 && lauscht -lun 67 && lauscht -lun 53 || setup_fail "Dienste lauschen nicht"

phone() { ip netns exec phone "$@"; }
tcp_von_phone() { phone timeout 6 python3 /tmp/probe.py tcp "$1" "$2" >/dev/null 2>&1; }
udp_angekommen() {  # $1 = Datei, $2 = Quellport
  grep -qx "$2" "$1" 2>/dev/null
}
udp_senden() {  # Quellport, Ziel, Port
  phone timeout 6 python3 /tmp/probe.py udp "$1" "$2" "$3" >/dev/null 2>&1
  sleep 1
}

# Kontrollen ohne Hotspot-Tabelle (Haupttabelle mit Pilot-SSH): die Pruefung ist ueberhaupt empfindlich
sed -e 's|@PILOT_SSH@|tcp dport 22 accept|' $SRC/nftables.conf >/tmp/nftables-haupt.conf
nft -f /tmp/nftables-haupt.conf || setup_fail "Haupttabelle laedt nicht"
erwartet_ja kontrolle_tcp22_ohne_hotspot_tabelle_offen tcp_von_phone $HOTSPOT_IP 22
erwartet_ja kontrolle_haus_ohne_tabelle_erreichbar tcp_von_phone $HAUS_IP 9000
erwartet_ja kontrolle_tcp80_ohne_hotspot_tabelle tcp_von_phone $HOTSPOT_IP 80
erwartet_ja kontrolle_ipv6_tcp22_ohne_tabelle_offen tcp_von_phone $HOTSPOT_IP6 22

# Hotspot-Tabelle laden, zweimal (idempotent)
nft -f $SRC/nftables-hotspot.conf && nft -f $SRC/nftables-hotspot.conf && ergebnis tabelle_zweimal_ladbar ok \
  || ergebnis tabelle_zweimal_ladbar fail

erwartet_ja tcp80_antwortet tcp_von_phone $HOTSPOT_IP 80
# Die Seite sieht die echte Adresse des Handys (kein Proxy, kein Masquerade davor), sonst gaebe es nie die WLAN-Wahl
erwartet_ja quelladresse_des_handys phone timeout 6 python3 /tmp/probe.py quelle $HOTSPOT_IP 80 10.213.47.50
# DHCP: an die Hotspot-Adresse und an den Broadcast, Quellport 68; ein anderer Quellport kommt nicht an
udp_senden 68 $HOTSPOT_IP 67
udp_senden 68 255.255.255.255 67
erwartet_ja udp67_kommt_an udp_angekommen /tmp/udp67.log 68
udp_senden 40000 $HOTSPOT_IP 67
erwartet_nein udp67_anderer_quellport_nicht udp_angekommen /tmp/udp67.log 40000
udp_senden 68 $HOTSPOT_IP 53
erwartet_ja udp53_kommt_an udp_angekommen /tmp/udp53.log 68
# DNS-Clients nehmen beliebige Quellports
udp_senden 40001 $HOTSPOT_IP 53
erwartet_ja udp53_anderer_quellport_kommt_an udp_angekommen /tmp/udp53.log 40001
erwartet_nein tcp22_nicht tcp_von_phone $HOTSPOT_IP 22
erwartet_nein mqtt_nicht tcp_von_phone $HOTSPOT_IP 1883
erwartet_nein container_direkt_nicht tcp_von_phone "$RUNTIME_IP" 8080
erwartet_nein bus_direkt_nicht tcp_von_phone "$BUS_IP" 1883
erwartet_nein ipv6_tcp22_nicht tcp_von_phone $HOTSPOT_IP6 22
erwartet_nein haus_nicht tcp_von_phone $HAUS_IP 9000
erwartet_nein tcp8080_an_hotspot_adresse_nicht tcp_von_phone $HOTSPOT_IP 8080
# Der Rest des Geraets bleibt unberuehrt: vom Hausnetz aus kommt tcp 22 (Pilot-SSH) und tcp 80 weiter an
erwartet_ja haus_tcp22_bleibt_offen ip netns exec haus timeout 6 python3 /tmp/probe.py tcp 192.168.77.1 22
erwartet_ja haus_tcp80_bleibt_offen ip netns exec haus timeout 6 python3 /tmp/probe.py tcp 192.168.77.1 80

# Tabelle loeschen: der Hotspot-Zustand ist weg (SSH wieder wie in der Haupttabelle)
erwartet_ja tabelle_loeschbar nft delete table inet smartheat_hotspot
erwartet_ja nach_loeschen_tcp22_wie_zuvor tcp_von_phone $HOTSPOT_IP 22
erwartet_ja nach_loeschen_haus_wie_zuvor tcp_von_phone $HAUS_IP 9000
erwartet_ja nach_loeschen_ipv6_wie_zuvor tcp_von_phone $HOTSPOT_IP6 22
echo "FERTIG"
