"""Schaltbare Firewall-Tabelle fuer den Hotspot (host/nftables-hotspot.conf): sie gilt nur, solange der WLAN-Dienst sie
geladen hat, und ein `drop` darin ist endgueltig (andere Tabellen koennen ihn nicht aufheben). Wie test_firewall.py ist das
Konfigurationstext: die Tests belegen "so konfiguriert"; ob die Regeln wirken (echtes nft, echtes Docker, Netz-Namespace),
prueft test_firewall_hotspot_docker.py.

Der Hotspot laeuft auf `wlan0`, derselben Schnittstelle, die sonst Client im Kunden-WLAN ist; darum gibt es keine festen
Regeln je Schnittstelle in nftables.conf, sondern diese eigene Tabelle."""
import ipaddress
import re
from pathlib import Path

import pytest
from test_firewall import _eingang, _ketten, _ohne_kommentare, _wirksame_datei

from smartheat_host import wlan

HOST = Path(__file__).resolve().parents[1]
HOTSPOT = HOST / "nftables-hotspot.conf"
INSTALL = HOST / "install.sh"

TABELLE = "smartheat_hotspot"
ADRESSE = "10.213.47.1"
MARKE = "0x5e11"
NETZ = "10.213.47.0/24"
# Ein Absender aus dem Hotspot-Netz kommt nur ueber wlan0 (oder lo, lokaler Verkehr des Hosts); ueber jede andere Schnittstelle
# (eth0, Docker-Bridge) ist es eine Faelschung. Nur bei geladener Tabelle, also nur bei offenem Hotspot.
ABSENDER_SPERRE = f'iifname != {{ "wlan0", "lo" }} ip saddr {NETZ} drop'
KETTEN = [(TABELLE, "prerouting"), (TABELLE, "forward"), (TABELLE, "input")]
# Prioritaeten: prerouting vor der raw-Kette der Haupttabelle (-300) und vor Conntrack (-200) und DNAT (-100);
# forward und input vor den Filterketten (0) von Docker und der Haupttabelle.
KOPF = {
    "prerouting": "type filter hook prerouting priority -310; policy accept",
    "forward": "type filter hook forward priority -10; policy accept",
    "input": "type filter hook input priority -10; policy accept",
}
REGELN = {
    "prerouting": [
        'iifname "wlan0" meta nfproto ipv6 drop',
        ABSENDER_SPERRE,
        f'iifname "wlan0" ip daddr {{ {ADRESSE}, 255.255.255.255 }} udp sport 68 udp dport 67 meta mark set {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} udp dport 53 meta mark set {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 53 meta mark set {MARKE} accept',
        # 443 geht bis zum Host (input), dort verweigert ihn eine schnelle Ablehnung; ein `reject` gibt es nicht in prerouting
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 443 accept',
        # Geraeteseite: die Marke laesst die Haupttabelle tcp 80 vor DNAT durch (sonst verwirft sie es, nftables.conf)
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 80 meta mark set {MARKE} accept',
        'iifname "wlan0" drop',
    ],
    "forward": [
        'iifname "wlan0" ct status dnat ct state new,established tcp dport 8080 accept',
        'oifname "wlan0" ct status dnat ct state established ct direction reply tcp sport 8080 accept',
        'iifname "wlan0" drop',
        'oifname "wlan0" drop',
    ],
    "input": [
        f'iifname "wlan0" udp sport 68 udp dport 67 meta mark {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} udp dport 53 meta mark {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 53 meta mark {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 443 reject with tcp reset',
        'iifname "wlan0" drop',
    ],
}


def _text() -> str:
    return HOTSPOT.read_text()


def _kette(text: str, name: str) -> list[str]:
    gefunden = [a for t, n, a in _ketten(text) if (t, n) == (TABELLE, name)]
    assert len(gefunden) == 1, f"genau eine Kette {name}"
    return gefunden[0]


def _zusicherung(text: str) -> None:
    assert [(t, n) for t, n, _ in _ketten(text)] == KETTEN, "Ketten der Datei"
    for name in KOPF:
        anweisungen = _kette(text, name)
        kopf, policy = KOPF[name].split("; ")
        assert [a for a in anweisungen if a.startswith("type ")] == [kopf], f"Kopf der Kette {name}"
        assert [a for a in anweisungen if a.startswith("policy ")] == [policy], f"Policy der Kette {name}"
        regeln = [a for a in anweisungen if not a.startswith(("type ", "policy "))]
        assert regeln == REGELN[name], f"Regeln der Kette {name}"


def _prioritaet(kopf: str) -> int:
    return int(re.search(r"priority (-?\d+)", kopf).group(1))


def test_the_file_is_one_idempotent_table_of_three_chains():
    """Anlegen, loeschen, neu anlegen (wie die Haupttabelle): wiederholtes Laden ist ein No-op; die Haupttabelle bleibt
    unberuehrt (kein `delete table inet smartheat`)."""
    text = _ohne_kommentare(_text())
    zeilen = [" ".join(z.split()) for z in text.splitlines() if z.strip()]
    assert zeilen[:3] == [f"table inet {TABELLE}", f"delete table inet {TABELLE}", f"table inet {TABELLE} {{"]
    assert not re.search(r"table\s+inet\s+smartheat\b", text)
    _zusicherung(_text())


@pytest.mark.parametrize("name", list(KOPF))
def test_each_chain_hooks_with_the_intended_priority(name):
    """Kopf je Kette: Hook, Prioritaet, Policy accept (nur die ausdruecklichen `drop` der Tabelle gelten, anderer Verkehr
    bleibt unberuehrt). Der Kopf steht im Test als Literal; die Prioritaeten liegen vor denen der Haupttabelle und von Docker."""
    kopf, policy = KOPF[name].split("; ")
    anweisungen = _kette(_text(), name)
    assert [a for a in anweisungen if a.startswith("type ")] == [kopf]
    assert [a for a in anweisungen if a.startswith("policy ")] == [policy] == ["policy accept"]


def test_priorities_decide_before_conntrack_dnat_the_main_table_and_docker():
    """prerouting -310: vor der raw-Kette der Haupttabelle (-300), vor Conntrack (-200) und DNAT (-100); forward und input
    -10: vor Docker (Filter 0, auch DOCKER-USER) und der Haupt-Eingangskette (0). Ein `drop` entscheidet endgueltig, die
    Reihenfolge sorgt nur dafuer, dass nichts zuvor verbucht oder umgeschrieben wird."""
    haupt = _wirksame_datei(mit_pilot_ssh=True)
    assert _prioritaet(_eingang(haupt)[0]) == 0
    raw_kopf = [a for t, n, a in _ketten(haupt) if (t, n) == ("smartheat", "prerouting")][0][0]
    assert raw_kopf.endswith("priority raw")  # raw = -300
    assert _prioritaet(KOPF["prerouting"]) < -300 < -200 < -100
    for name in ("forward", "input"):
        assert _prioritaet(KOPF[name]) < 0
    for name, soll in (("prerouting", -310), ("forward", -10), ("input", -10)):
        kopf = [a for a in _kette(_text(), name) if a.startswith("type ")][0]
        assert _prioritaet(kopf) == soll


def test_the_address_in_the_file_is_the_hotspot_address_of_the_service():
    """Eine Adresse, zwei Orte: die Konstante im WLAN-Dienst und die Regeln hier."""
    adresse = str(ipaddress.ip_interface(wlan.HOTSPOT_ADRESSE).ip)
    assert adresse == ADRESSE
    gefunden = set(re.findall(r"\b10\.\d+\.\d+\.\d+\b", _ohne_kommentare(_text())))
    assert gefunden == {adresse, NETZ.split("/")[0]}  # die Adresse und das Netz der Absender-Sperre


def test_only_the_wlan_interface_is_named():
    """Jede Schnittstellen-Bedingung nennt wlan0; Ausnahme ist allein die Absender-Sperre (andere Schnittstellen als wlan0 und
    lo mit Absender aus dem Hotspot-Netz). Sonst keine Quelladresse (im Hotspot faelschbar) und keine andere Schnittstelle."""
    text = _ohne_kommentare(_text())
    assert text.count("saddr") == 1 and text.count(ABSENDER_SPERRE) == 1
    rest = text.replace(ABSENDER_SPERRE, "")
    namen = re.findall(r'\b[io]ifname\s+(?:!=\s*)?("[^"]*"|\S+)', rest)
    assert namen and set(namen) == {'"wlan0"'}
    assert not re.search(r"\b(iif|oif|saddr)\b", rest)
    for name in KOPF:
        for regel in _kette(_text(), name):
            if not regel.startswith(("type ", "policy ")) and regel != ABSENDER_SPERRE:
                assert re.match(r'[io]ifname "wlan0" ', regel), f"Regel ohne Schnittstelle: {regel}"


def test_the_sender_block_sits_in_prerouting_right_after_the_ipv6_drop_and_before_every_accept():
    """Die Sperre entscheidet vor allen `accept`-Regeln der Tabelle und (Prioritaet -310) vor den `return`-Regeln der
    Haupttabelle (`fib daddr type local return`), die ein Paket an eine eigene Adresse sonst am Rest vorbeiliessen."""
    regeln = [a for a in _kette(_text(), "prerouting") if not a.startswith(("type ", "policy "))]
    assert regeln[:2] == ['iifname "wlan0" meta nfproto ipv6 drop', ABSENDER_SPERRE]
    assert not any("accept" in r for r in regeln[:2])
    assert not [r for n in ("forward", "input") for r in _kette(_text(), n) if "saddr" in r]
    haupt = _wirksame_datei(mit_pilot_ssh=True)
    assert "fib daddr type local return" in _ohne_kommentare(haupt)
    assert _prioritaet(KOPF["prerouting"]) < -300


@pytest.mark.parametrize("name", list(KOPF))
def test_each_chain_ends_with_a_catch_all_drop(name):
    """Jede Kette endet mit dem allgemeinen `drop` fuer wlan0; kein `accept` steht dahinter."""
    regeln = [a for a in _kette(_text(), name) if not a.startswith(("type ", "policy "))]
    if name == "forward":  # beide Richtungen: von und nach wlan0
        assert regeln[-2:] == ['iifname "wlan0" drop', 'oifname "wlan0" drop']
    else:
        assert regeln[-1] == 'iifname "wlan0" drop'


@pytest.mark.parametrize("anschluss", ["22", "1883", "8883", "8081", "8123"])
def test_no_accept_for_ssh_or_the_bus_from_the_hotspot(anschluss):
    """Gegenprobe: kein `accept` nennt diese Ports als Ziel (dport) in irgendeiner Kette; Pilot-SSH, MQTT und der
    Gesundheits-Port bleiben fuer den Hotspot zu."""
    text = _ohne_kommentare(_text())
    for zeile in text.splitlines():
        if "accept" in zeile:
            assert not re.search(rf"\bdport\s+(?:\{{[^}}]*)?\b{anschluss}\b", zeile), zeile


def test_accepts_from_the_hotspot_are_exactly_the_intended_ones():
    """Alle `accept`-Regeln der Tabelle als Menge: DHCP (zwei Ketten), DNS udp und tcp (zwei Ketten), tcp 443 (nur
    prerouting; in input folgt die Ablehnung) und tcp 80 an die Hotspot-Adresse, die DNAT-Verbindung zur Geraeteseite (8080)
    und deren Antworten. Sonst nichts."""
    alle = [r for n in KOPF for r in _kette(_text(), n) if r.endswith("accept") and not r.startswith("policy")]
    assert len(alle) == 10
    assert sum("udp dport 67" in r for r in alle) == 2
    assert sum("udp dport 53" in r for r in alle) == 2 and sum("tcp dport 53" in r for r in alle) == 2
    assert sum("tcp dport 443 accept" in r for r in alle) == 1
    assert sum("tcp dport 80 meta mark set" in r for r in alle) == 1
    assert sum("tcp dport 8080" in r for r in alle) == 1 and sum("tcp sport 8080" in r for r in alle) == 1
    assert not any("saddr" in r or "udp dport 68" in r for r in alle)


def test_tcp_443_to_the_hotspot_address_is_refused_at_once_by_the_host():
    """Browser versuchen https; ein Verwerfen ohne Antwort liesse sie warten. Die Ablehnung steht in `input` (in prerouting
    gibt es kein `reject`) und nur fuer die Hotspot-Adresse; die Eingangskette der Haupttabelle sieht den Verkehr nicht mehr."""
    regeln = [a for a in _kette(_text(), "input") if not a.startswith(("type ", "policy "))]
    assert f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 443 reject with tcp reset' in regeln
    assert regeln.index(f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 443 reject with tcp reset') < regeln.index('iifname "wlan0" drop')
    assert not [r for r in _kette(_text(), "forward") if "443" in r]
    assert not [r for r in _wirksame_datei(mit_pilot_ssh=True).splitlines() if "443" in r.split("#")[0]]


def _regel_trifft(regel: str, paket: dict) -> bool:
    """Trifft die Regel (nur ihre Bedingungen, ohne Verdikt) dieses Paket? Versteht genau die Bedingungen, die die Tabelle
    benutzt; eine unbekannte Bedingung laesst den Test scheitern statt still zu passen."""
    bedingung = re.split(r"\b(?:meta mark set|accept|drop|reject)\b", regel, maxsplit=1)[0].strip()
    rest = bedingung
    for muster, pruefung in (
        (r'iifname != \{ "([^"]+)", "([^"]+)" \}', lambda m: paket["iif"] not in m.groups()),
        (r'iifname "([^"]+)"', lambda m: paket["iif"] == m.group(1)),
        (r"ip saddr ([\d.]+/\d+)", lambda m: ipaddress.ip_address(paket["saddr"]) in ipaddress.ip_network(m.group(1))),
        (r"meta nfproto ipv6", lambda m: paket["familie"] == "ipv6"),
        (r"meta mark (0x\w+)", lambda m: paket.get("marke") == m.group(1)),
        (r"ip daddr \{ ([\d., ]+) \}", lambda m: paket["daddr"] in [a.strip() for a in m.group(1).split(",")]),
        (r"ip daddr ([\d.]+)", lambda m: paket["daddr"] == m.group(1)),
        (r"udp sport (\d+)", lambda m: paket["proto"] == "udp" and paket["sport"] == int(m.group(1))),
        (r"(udp|tcp) dport (\d+)", lambda m: paket["proto"] == m.group(1) and paket["dport"] == int(m.group(2))),
    ):
        treffer = re.search(muster, rest)
        if treffer:
            if not pruefung(treffer):
                return False
            rest = rest.replace(treffer.group(0), "", 1)
    assert not rest.strip(), f"unbekannte Bedingung in: {regel}"
    return True


def _verdikt(kette: str, paket: dict) -> str:
    for regel in _kette(_text(), kette):
        if regel.startswith(("type ", "policy ")):
            continue
        if _regel_trifft(regel, paket):
            return "accept" if regel.endswith("accept") else "drop" if regel.endswith("drop") else "reject"
    return "accept"  # Policy der Kette


def _paket(daddr: str, proto: str, dport: int, sport: int = 40000, iif: str = "wlan0", familie: str = "ipv4",
           saddr: str = "10.213.47.50") -> dict:
    return {"iif": iif, "daddr": daddr, "proto": proto, "dport": dport, "sport": sport, "familie": familie, "saddr": saddr}


STATION = "192.168.178.57"  # Adresse von wlan0 als Client im Kunden-WLAN


@pytest.mark.parametrize("proto, dport, sport", [("udp", 53, 40000), ("tcp", 53, 40000), ("udp", 67, 68), ("tcp", 80, 40000)])
def test_a_packet_to_the_station_address_on_wlan0_is_dropped_for_53_67_and_80(proto, dport, sport):
    """Auflage: wlan0 wechselt zwischen Hotspot und Client im Kunden-WLAN. Ist die Tabelle geladen, entscheidet sie allein
    nach der Zieladresse; ein Paket an die Station-Adresse (oder den Broadcast ausser DHCP) wird verworfen, ohne Marke."""
    paket = _paket(STATION, proto, dport, sport)
    assert _verdikt("prerouting", paket) == "drop"
    assert _verdikt("input", paket) == "drop"  # auch wenn prerouting es durchliesse: ohne Marke und Adresse nie offen


@pytest.mark.parametrize("proto, dport, sport", [("udp", 53, 40000), ("tcp", 53, 40000), ("tcp", 80, 40000), ("tcp", 443, 40000)])
def test_the_openings_work_only_for_the_hotspot_address(proto, dport, sport):
    ziel = _paket(ADRESSE, proto, dport, sport)
    assert _verdikt("prerouting", ziel) == "accept"
    for fremd in (STATION, "8.8.8.8", "255.255.255.255", "10.213.47.2"):
        assert _verdikt("prerouting", _paket(fremd, proto, dport, sport)) == "drop", fremd


@pytest.mark.parametrize("iif, daddr", [("eth0", "192.168.178.20"), ("eth0", "10.213.47.1"), ("br-0123456789ab", "172.30.1.1"),
                                        ("docker0", "172.17.0.1"), ("wlan1", "10.213.47.1")])
def test_a_hotspot_sender_on_any_other_interface_is_dropped_in_prerouting_even_to_an_own_address(iif, daddr):
    """Ein Absender aus 10.213.47.0/24 an eth0 oder einer Bridge (auch an deren eigene Adresse, die die Haupttabelle mit
    `fib daddr type local return` sonst durchliesse) wird verworfen, bevor jemand ihn fuer einen Hotspot-Client haelt."""
    for proto, dport in (("tcp", 22), ("tcp", 80), ("udp", 53), ("tcp", 8080)):
        assert _verdikt("prerouting", _paket(daddr, proto, dport, iif=iif)) == "drop", (proto, dport)


def test_a_hotspot_sender_on_wlan0_and_lo_is_not_touched_by_the_sender_block():
    """Ueber wlan0 trifft die Sperre nicht (die Regeln danach entscheiden wie zuvor), ebenso nicht ueber lo; ein Absender
    ausserhalb des Hotspot-Netzes ueber eth0 bleibt unberuehrt."""
    assert not _regel_trifft(ABSENDER_SPERRE, _paket(ADRESSE, "tcp", 80, iif="wlan0"))
    assert not _regel_trifft(ABSENDER_SPERRE, _paket(ADRESSE, "tcp", 80, iif="lo", saddr=ADRESSE))
    assert not _regel_trifft(ABSENDER_SPERRE, _paket("192.168.178.20", "tcp", 22, iif="eth0", saddr="192.168.178.57"))
    assert _verdikt("prerouting", _paket(ADRESSE, "tcp", 80, iif="wlan0")) == "accept"
    assert _verdikt("prerouting", _paket("192.168.178.20", "tcp", 22, iif="eth0", saddr="192.168.178.57")) == "accept"
    assert _verdikt("prerouting", _paket(ADRESSE, "tcp", 80, iif="lo", saddr=ADRESSE)) == "accept"


def test_https_from_the_hotspot_still_gets_the_reset():
    """Die Sperre aendert nichts am schnellen Rueckfall: 443 kommt aus wlan0 bis zum Host (prerouting accept) und wird in
    `input` mit Reset abgelehnt."""
    paket = _paket(ADRESSE, "tcp", 443)
    assert _verdikt("prerouting", paket) == "accept"
    assert _verdikt("input", paket) == "reject"


def test_dhcp_is_open_only_to_the_hotspot_address_and_the_broadcast_and_marks_only_those():
    assert _verdikt("prerouting", _paket(ADRESSE, "udp", 67, 68)) == "accept"
    assert _verdikt("prerouting", _paket("255.255.255.255", "udp", 67, 68)) == "accept"
    assert _verdikt("prerouting", _paket(STATION, "udp", 67, 68)) == "drop"
    marken = [r for r in _kette(_text(), "prerouting") if f"mark set {MARKE}" in r]
    assert len(marken) == 4  # DHCP, DNS udp und tcp, tcp 80 (Geraeteseite)
    for regel in marken:
        assert f"ip daddr {ADRESSE} " in regel or "{ 10.213.47.1, 255.255.255.255 } udp sport 68 udp dport 67" in regel


def test_the_main_table_opens_53_and_67_on_wlan0_only_with_the_mark_of_the_hotspot_table():
    """Ohne geladene Hotspot-Tabelle (Betrieb als Client) setzt niemand die Marke: die Regeln der Haupttabelle sind
    wirkungslos, 53 und 67 bleiben auf wlan0 zu (Policy drop)."""
    regeln = _eingang(_wirksame_datei(mit_pilot_ssh=True))[2]
    wlan = sorted(r for r in regeln if "wlan0" in r)
    assert wlan == sorted(f'iifname "wlan0" meta mark {MARKE} {p} dport {d} accept' for p, d in
                          (("udp", 67), ("udp", 53), ("tcp", 53)))
    assert not [r for r in regeln if re.search(r"dport (53|67)\b", r) and MARKE not in r]


def test_forward_lets_only_dnat_connections_to_the_device_page_through():
    """forward: von wlan0 nur `ct status dnat` auf 8080 (Geraeteseite im Container `runtime`, veroeffentlicht als Host-Port
    80), nach wlan0 nur Antworten genau dieser Verbindungen; ohne DNAT kein Weg zu Containern, Bus, Server oder Hausnetz."""
    regeln = _kette(_text(), "forward")[2:]
    assert regeln[0].startswith('iifname "wlan0" ct status dnat') and "tcp dport 8080" in regeln[0]
    assert regeln[1].startswith('oifname "wlan0" ct status dnat') and "ct direction reply" in regeln[1]
    assert "ct state new,established" in regeln[0] and "ct state established " in regeln[1]
    assert "related" not in " ".join(regeln)


def test_dhcp_reaches_the_host_only_by_mark_and_the_main_table_accepts_exactly_that():
    """Der DHCP-Dienst des Hotspots lauscht auf dem Host (udp 67): die Eingangskette der Haupttabelle hat Policy `drop`, ein
    `accept` hier genuegt dort nicht. Die Tabelle setzt darum an der DHCP-Anfrage (nur von wlan0, nur an die Hotspot-Adresse
    oder den Broadcast) eine Marke; nur diese Marke von wlan0 laesst die Haupttabelle durch. Ohne die geladene Tabelle
    setzt niemand die Marke, in der Haupttabelle ist die Regel wirkungslos."""
    haupt = _wirksame_datei(mit_pilot_ssh=False)
    regeln = _eingang(haupt)[2]
    marken = [r for r in regeln if "mark" in r]
    assert sorted(marken) == sorted([f'iifname "wlan0" meta mark {MARKE} udp dport {d} accept' for d in (67, 53)] + [
        f'iifname "wlan0" meta mark {MARKE} tcp dport 53 accept'])
    # Die Marke steht in der Hotspot-Tabelle nur an den Regeln fuer DHCP, DNS und die Geraeteseite (tcp 80) in prerouting
    setzt = [r for r in _kette(_text(), "prerouting") if f"mark set {MARKE}" in r]
    assert [("udp dport 67" in r, "udp dport 53" in r, "tcp dport 53" in r, "tcp dport 80" in r) for r in setzt] == [
        (True, False, False, False), (False, True, False, False), (False, False, True, False), (False, False, False, True)]
    assert "tcp" not in setzt[0]
    # Die Haupttabelle ist sonst unveraendert offen: kein weiterer Zugang fuer wlan0
    assert "wlan0" not in " ".join(r for r in regeln if r not in marken)


def test_ssh_from_the_hotspot_is_dropped_before_the_main_table_counts():
    """Mit `--pilot-ssh` oeffnet die Haupttabelle tcp 22 fuer jede Schnittstelle (Platzhalter). Die Hotspot-Tabelle hat in
    `input` eine kleinere Prioritaet (entscheidet zuerst) und verwirft alles von wlan0 ausser der DHCP-Anfrage."""
    haupt = _wirksame_datei(mit_pilot_ssh=True)
    assert "tcp dport 22 accept" in _eingang(haupt)[2]
    kopf = [a for a in _kette(_text(), "input") if a.startswith("type ")][0]
    assert _prioritaet(kopf) < _prioritaet(_eingang(haupt)[0])
    regeln = [a for a in _kette(_text(), "input") if not a.startswith(("type ", "policy "))]
    assert regeln[-1] == 'iifname "wlan0" drop'
    assert [r for r in regeln if "accept" in r] == REGELN["input"][:3]  # nur DHCP und DNS, kein tcp 22


_ABWEICHUNGEN = {
    "Policy drop": lambda t: t.replace("policy accept", "policy drop", 1),
    "Prioritaet nach der Haupttabelle": lambda t: t.replace("hook input priority -10", "hook input priority 10"),
    "Prioritaet nach DNAT": lambda t: t.replace("priority -310", "priority -90"),
    "Regel fuer 22": lambda t: t.replace('iifname "wlan0" drop\n  }\n  chain forward',
                                         'iifname "wlan0" tcp dport 22 accept\n    iifname "wlan0" drop\n  }\n  chain forward'),
    "tcp 80 an alle Adressen": lambda t: t.replace(f"ip daddr {ADRESSE} tcp dport 80", "tcp dport 80"),
    "catch-all fehlt": lambda t: t.replace('    iifname "wlan0" drop\n  }\n  chain forward', "  }\n  chain forward"),
    "DNAT-Bedingung fehlt": lambda t: t.replace("ct status dnat ct state new,established tcp dport 8080",
                                                "ct state new,established tcp dport 8080"),
    "Port 8081 in forward": lambda t: t.replace("tcp dport 8080 accept", "tcp dport { 8080, 8081 } accept"),
    "andere Schnittstelle": lambda t: t.replace('iifname "wlan0" udp sport 68', 'iifname "eth0" udp sport 68'),
    "andere Hotspot-Adresse": lambda t: t.replace(ADRESSE, "10.213.48.1"),
    "DNS an alle Adressen": lambda t: t.replace(f"ip daddr {ADRESSE} udp dport 53 meta mark set", "udp dport 53 meta mark set"),
    "443 ohne Ablehnung": lambda t: t.replace("tcp dport 443 reject with tcp reset", "tcp dport 443 drop"),
    "Absender-Sperre fehlt": lambda t: t.replace(f"    {ABSENDER_SPERRE}\n", ""),
    "Absender-Sperre ohne lo": lambda t: t.replace('{ "wlan0", "lo" }', '"wlan0"'),
    "Absender-Sperre nach den accept-Regeln": lambda t: t.replace(f"    {ABSENDER_SPERRE}\n", "").replace(
        'iifname "wlan0" drop\n  }\n  chain forward', f'{ABSENDER_SPERRE}\n    iifname "wlan0" drop\n  }}\n  chain forward', 1),
    "Absender-Sperre als accept": lambda t: t.replace(f"saddr {NETZ} drop", f"saddr {NETZ} accept"),
    "Quelladresse": lambda t: t.replace('iifname "wlan0" drop', 'ip saddr 10.213.47.0/24 accept\n    iifname "wlan0" drop', 1),
}


def test_the_intended_file_passes_the_assertion():
    _zusicherung(_text())


@pytest.mark.parametrize("name", list(_ABWEICHUNGEN))
def test_a_changed_rule_is_found(name):
    """Gegenprobe: dieselbe Zusicherung faellt bei jeder Kopie mit einer Abweichung (keine ist ein No-op)."""
    text = _text()
    kopie = _ABWEICHUNGEN[name](text)
    assert kopie != text
    with pytest.raises(AssertionError):
        _zusicherung(kopie)


def test_install_places_the_file_but_never_loads_it():
    """install.sh legt die Datei neben nftables.conf ab, ohne sie zu laden: der Firewall-Dienst liest nur die Haupttabelle;
    geladen und geloescht wird die Tabelle vom WLAN-Dienst. Eine geaenderte Datei loest kein Neuladen der Firewall aus."""
    skript = INSTALL.read_text()
    assert re.search(r'put /etc/smartheat/nftables-hotspot\.conf 0644 0:0 <"\$HERE/nftables-hotspot\.conf"', skript)
    zeile = [z for z in skript.splitlines() if "nftables-hotspot.conf" in z and "put " in z]
    assert len(zeile) == 1
    assert "@" not in zeile[0]  # kein Platzhalter: die Datei kommt unveraendert aufs Geraet
    dienst = (HOST / "systemd" / "smartheat-firewall.service").read_text()
    assert "nftables-hotspot" not in dienst
    assert "ExecStart=/usr/sbin/nft -f /etc/smartheat/nftables.conf" in dienst
