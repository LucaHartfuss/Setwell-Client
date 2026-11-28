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
        f'iifname "wlan0" ip daddr {{ {ADRESSE}, 255.255.255.255 }} udp sport 68 udp dport 67 meta mark set {MARKE} accept',
        f'iifname "wlan0" ip daddr {ADRESSE} tcp dport 80 accept',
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
    assert gefunden == {adresse}


def test_only_the_wlan_interface_is_named():
    """Jede Schnittstellen-Bedingung nennt wlan0; keine Quelladresse (im Hotspot faelschbar) und keine andere Schnittstelle."""
    text = _ohne_kommentare(_text())
    namen = re.findall(r'\b[io]ifname\s+(?:!=\s*)?("[^"]*"|\S+)', text)
    assert namen and set(namen) == {'"wlan0"'}
    assert not re.search(r"\b(iif|oif|saddr)\b", text)
    for name in KOPF:
        for regel in _kette(_text(), name):
            if not regel.startswith(("type ", "policy ")):
                assert re.match(r'[io]ifname "wlan0" ', regel), f"Regel ohne Schnittstelle: {regel}"


@pytest.mark.parametrize("name", list(KOPF))
def test_each_chain_ends_with_a_catch_all_drop(name):
    """Jede Kette endet mit dem allgemeinen `drop` fuer wlan0; kein `accept` steht dahinter."""
    regeln = [a for a in _kette(_text(), name) if not a.startswith(("type ", "policy "))]
    if name == "forward":  # beide Richtungen: von und nach wlan0
        assert regeln[-2:] == ['iifname "wlan0" drop', 'oifname "wlan0" drop']
    else:
        assert regeln[-1] == 'iifname "wlan0" drop'


@pytest.mark.parametrize("anschluss", ["22", "53", "443", "1883", "8883", "8081", "8123"])
def test_no_accept_for_ssh_dns_tls_or_the_bus_from_the_hotspot(anschluss):
    """Gegenprobe: kein `accept` nennt diese Ports als Ziel (dport) in irgendeiner Kette; Pilot-SSH, DNS, TLS, MQTT und der
    Gesundheits-Port bleiben fuer den Hotspot zu."""
    text = _ohne_kommentare(_text())
    for zeile in text.splitlines():
        if "accept" in zeile:
            assert not re.search(rf"\bdport\s+(?:\{{[^}}]*)?\b{anschluss}\b", zeile), zeile


def test_accepts_from_the_hotspot_are_exactly_the_intended_ones():
    """Alle `accept`-Regeln der Tabelle als Menge: DHCP (zwei Ketten), tcp 80 an die Hotspot-Adresse, die DNAT-Verbindung
    zur Geraeteseite (8080) und deren Antworten. Sonst nichts."""
    alle = [r for n in KOPF for r in _kette(_text(), n) if r.endswith("accept") and not r.startswith("policy")]
    assert len(alle) == 5
    assert sum("udp dport 67" in r for r in alle) == 2
    assert sum("tcp dport 80 accept" in r for r in alle) == 1
    assert sum("tcp dport 8080" in r for r in alle) == 1 and sum("tcp sport 8080" in r for r in alle) == 1
    assert not any("saddr" in r or "udp dport 68" in r for r in alle)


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
    assert marken == [f'iifname "wlan0" meta mark {MARKE} udp dport 67 accept']
    # Die Marke steht in der Hotspot-Tabelle nur an der DHCP-Regel in prerouting
    setzt = [r for r in _kette(_text(), "prerouting") if f"mark set {MARKE}" in r]
    assert len(setzt) == 1 and "udp dport 67" in setzt[0] and "tcp" not in setzt[0]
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
    assert [r for r in regeln if "accept" in r] == [REGELN["input"][0]]  # nur DHCP, kein tcp 22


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
