# Ausnahmen fuer vulture (scripts/check.sh, Schritt lint, K4), Whitelist-Format von vulture.
# vulture zaehlt jeden Namen hier als benutzt. Jede Zeile nennt den Grund; keine Zeile ohne Grund.

# --- Signalhandler: signal.signal ruft handler(signum, frame) ---
_.signum  # smartheat_host/led.py _terminate
_.frame  # smartheat_host/led.py _terminate

# --- urllib liest OpenerDirector.addheaders bei jeder Anfrage (auch nach einer Weiterleitung) ---
_.addheaders  # smartheat_host/updater.py checked_opener (eigener User-Agent)

# --- urllib ruft <schema>_open des Handlers fuer jede Anfrage (auch fuer ein Weiterleitungsziel) ---
_.https_open  # smartheat_host/updater.py _FetchHTTPSHandler
_.http_open  # smartheat_host/updater.py _FetchHTTPHandler (nur mit allow_http)
_.recv_into  # smartheat_host/updater.py _DeadlineSocket, DeadlineSSLSocket (Frist je Leseoperation): SocketIO ruft es

# --- WLAN-Zeitsteuerung (smartheat_host/wlan.py): der Host-Dienst mit Funk-Anbindung liest sie, er ist noch nicht gebaut ---
VERBINDUNG_MAX_S  # smartheat_host/wlan.py: Frist eines Verbindungsversuchs, gesetzt von der Funk-Anbindung
_.funk  # smartheat_host/wlan.py Entscheidung: Soll-Zustand des Funks (Hotspot, Client, aus), Leser ist der Dienst
_.profil_ersetzen  # smartheat_host/wlan.py Entscheidung: Profil erst nach Erfolg ersetzen, Leser ist der Dienst
_.verbindungsfehler  # smartheat_host/wlan.py Entscheidung: Grund fuer die Geraeteseite, Leser ist der Dienst
uebernommen_lesen  # smartheat_host/wlan.py: liest agent_state.json fuer den Dienst (Tests rufen es)

# --- Uebergabe an den Host (smartheat_host/wlan_uebergabe.py): der Dienst, der sie einsetzt, ist noch nicht gebaut ---
STANDARD_PFAD  # smartheat_host/wlan_uebergabe.py: Socket-Pfad im Betrieb, gesetzt vom Dienst
entscheidung_melden  # smartheat_host/wlan_uebergabe.py: der Dienst meldet je Takt die Entscheidung der Zeitsteuerung
uebernahme_fehler_abholen  # smartheat_host/wlan_uebergabe.py: der Dienst reicht das Ereignis an die Zeitsteuerung
UebergabeServer  # smartheat_host/wlan_uebergabe.py: Socket-Server, der Dienst bindet ihn ein
oeffnen  # smartheat_host/wlan_uebergabe.py UebergabeServer: der Dienst oeffnet den Socket beim Start
schliessen  # smartheat_host/wlan_uebergabe.py UebergabeServer: der Dienst schliesst ihn beim Ende
bedienen  # smartheat_host/wlan_uebergabe.py UebergabeServer: der Dienst bedient je Takt eine Verbindung

# --- Release-Werkzeug: gateway/release/build_bundle.py ist ein anderes vulture-Paket ---
SYSTEM_COMPATIBLE  # smartheat_host/bundles.py: Wert des Manifest-Felds system.compatible, gelesen von build_bundle.py
pmk  # smartheat_host/werk.py: PMK des Hotspots fuer die Werksdaten, gerufen von release/werk_erzeugen.py
