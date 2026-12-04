"""Kleiner Modbus-TCP-Simulator als Pruefkoerper (nur Standardbibliothek).

Lauscht auf 127.0.0.1 (Port 0, freier Port), bedient im Hintergrund und antwortet auf Lesezugriffe (Funktionscode 3 und 4)
aus einer Tabelle {(unit_id, funktion, register): wert}. Anfragen werden streng geparst; ein unbekanntes Register ergibt die
Ausnahme 0x02, ein anderer Funktionscode die Ausnahme 0x01, eine unbrauchbare Anfrage (Protokoll-ID, Laenge) beendet die
Verbindung. Der Simulator zaehlt die Anfragen und protokolliert die empfangenen Funktionscodes, damit ein Test belegen
kann, dass nie ein Schreibcode ankam.

Mit `max_verbindungen` bedient der Simulator nur so viele Verbindungen zugleich (die Waermepumpe eine) und schliesst jede
weitere ohne Antwort. Fehler sind je Anfrage schaltbar (`fehler(art, wert, anzahl=...)`): Ausnahmecode, Verbindungsabbruch ohne Antwort,
abgeschnittene oder um ein Register zu kurze Antwort, falsche Transaktions- oder Unit-ID, gestueckeltes Senden,
Verzoegerung. Gedacht als In-Prozess-Pruefkoerper fuer die Leser-Tests auf demselben Host (Loopback, freier Port). Fuer
Labor- oder E2E-Laeufe waere ein waehlbarer Host und Port sowie ein Start als eigener Prozess noetig; beides gibt es
bisher nicht. Die Registerbelegung eines Geraets gehoert nicht hierher, sie kommt als Tabelle vom Aufrufer."""
import contextlib
import socket
import socketserver
import struct
import threading
import time

__all__ = ["FEHLERARTEN", "ModbusSimulator"]

FEHLERARTEN = frozenset({
    "ausnahme",       # wert = Ausnahmecode (Standard 2) statt der Werte
    "abbruch",        # Verbindung ohne Antwort schliessen
    "abgeschnitten",  # Kopf und halbe Daten senden, dann schliessen
    "kurz",           # stimmige Antwort mit einem Register zu wenig (bei einem Register: keines)
    "transaktion",    # falsche Transaktions-ID
    "unit",           # falsche Unit-ID
    "stuecke",        # richtige Antwort in Stuecken von wert Byte (Standard 1), 20 ms Pause dazwischen
    "verzoegerung",   # wert Sekunden warten, dann richtig antworten
})
_KOPF = struct.Struct(">HHHB")
_ANFRAGE_DATEN = struct.Struct(">HH")
_LESEN = (3, 4)
_MAX_REGISTER = 125
_ABWEISEN_NACH_S = 0.3


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ModbusSimulator:
    def __init__(self, tabelle: dict[tuple[int, int, int], int], *, max_verbindungen: int | None = None) -> None:
        """max_verbindungen: so viele Verbindungen zugleich bedient der Simulator (eine Waermepumpe nur eine); jede
        weitere wird ohne Antwort geschlossen und in `abgewiesen` gezaehlt. Ohne Angabe gibt es keine Grenze."""
        if max_verbindungen is not None and (
                isinstance(max_verbindungen, bool) or not isinstance(max_verbindungen, int) or max_verbindungen < 1):
            raise ValueError("max_verbindungen muss eine ganze Zahl ab 1 sein")
        self.tabelle = dict(tabelle)
        self.max_verbindungen = max_verbindungen
        self.abgewiesen = 0
        self.anfragen = 0
        self.funktionscodes: list[int] = []
        self._fehler: tuple[str, float | int | None, int | None] | None = None
        self._lock = threading.Lock()
        self._stopp = threading.Event()
        self._verbindungen: set[socket.socket] = set()
        self._handler: set[threading.Thread] = set()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # Steuerung -------------------------------------------------------------------------------------------------
    def fehler(self, art: str, wert: float | int | None = None, *, anzahl: int | None = None) -> None:
        """Schaltet einen Fehler ein; er gilt fuer die naechsten `anzahl` Anfragen, ohne Angabe bis zum Zuruecksetzen."""
        if art not in FEHLERARTEN:
            raise ValueError(f"unbekannte Fehlerart: {art}")
        if art == "ausnahme" and wert is not None and not (isinstance(wert, int) and 1 <= wert <= 255):
            raise ValueError("Ausnahmecode muss 1 bis 255 sein")
        if art == "stuecke" and wert is not None and not (isinstance(wert, int) and wert >= 1):
            raise ValueError("Stueckgroesse muss mindestens 1 sein")
        if art == "verzoegerung" and not (isinstance(wert, int | float) and wert >= 0):
            raise ValueError("Verzoegerung braucht Sekunden >= 0")
        with self._lock:
            self._fehler = (art, wert, anzahl)

    def fehler_zuruecksetzen(self) -> None:
        with self._lock:
            self._fehler = None

    def handler_threads(self) -> list[threading.Thread]:
        """Threads der gerade bedienten Verbindungen (zum Nachweis, dass nach dem Stoppen keiner haengt)."""
        with self._lock:
            return list(self._handler)

    @property
    def laeuft(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # Lebenslauf ------------------------------------------------------------------------------------------------
    def __enter__(self) -> "ModbusSimulator":
        sim = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sim._bedienen(self.request)

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stopp.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        with self._lock:
            offene = list(self._verbindungen)
            handler = list(self._handler)
        for conn in offene:
            _schliessen(conn)
        for thread in [*handler, self._thread]:
            if thread is not None:
                thread.join(timeout=2)
        haengend = [t for t in [*handler, self._thread] if t is not None and t.is_alive()]
        if haengend:
            raise RuntimeError(f"{len(haengend)} Thread(s) des Simulators haengen nach dem Stoppen")

    # Bedienung -------------------------------------------------------------------------------------------------
    def _genau(self, conn: socket.socket, n: int) -> bytes | None:
        puffer = b""
        while len(puffer) < n:
            if self._stopp.is_set():
                return None
            try:
                teil = conn.recv(n - len(puffer))
            except TimeoutError:
                continue
            except OSError:
                return None
            if not teil:
                return None
            puffer += teil
        return puffer

    def _naechster_fehler(self) -> tuple[str, float | int | None] | None:
        with self._lock:
            if self._fehler is None:
                return None
            art, wert, rest = self._fehler
            if rest is not None:
                self._fehler = (art, wert, rest - 1) if rest > 1 else None
            return art, wert

    def _platz_belegen(self, conn: socket.socket) -> bool:
        """Meldet die Verbindung an. Bei erreichter Grenze gibt der Simulator einer eben geschlossenen Verbindung kurz
        Zeit, ihren Platz zu raeumen (aufeinanderfolgende Verbindungen eines Lesers duerfen nicht am Handler-Ende
        scheitern); bleibt der Platz belegt, ist die Verbindung abgewiesen."""
        ende = time.monotonic() + _ABWEISEN_NACH_S
        while True:
            with self._lock:
                if self.max_verbindungen is None or len(self._verbindungen) < self.max_verbindungen:
                    self._verbindungen.add(conn)
                    return True
                if self._stopp.is_set() or time.monotonic() >= ende:
                    self.abgewiesen += 1
                    return False
            self._stopp.wait(0.01)

    def _bedienen(self, conn: socket.socket) -> None:
        with self._lock:
            self._handler.add(threading.current_thread())
        if not self._platz_belegen(conn):
            _schliessen(conn)
            with self._lock:
                self._handler.discard(threading.current_thread())
            return
        conn.settimeout(0.2)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # gestueckelte Antworten kommen wirklich getrennt an
        try:
            while True:
                kopf = self._genau(conn, _KOPF.size)
                if kopf is None:
                    return
                tid, protokoll, laenge, unit = _KOPF.unpack(kopf)
                if protokoll != 0 or not 2 <= laenge <= 254:
                    return
                pdu = self._genau(conn, laenge - 1)
                if pdu is None:
                    return
                with self._lock:
                    self.anfragen += 1
                    self.funktionscodes.append(pdu[0])
                if not self._antworten(conn, tid, unit, pdu):
                    return
        finally:
            _schliessen(conn)
            with self._lock:
                self._verbindungen.discard(conn)
                self._handler.discard(threading.current_thread())

    def _lesewerte(self, unit: int, fc: int, pdu: bytes) -> list[int] | int:
        """Werte der Anfrage oder der Ausnahmecode."""
        if len(pdu) != 5:
            return 3
        start, anzahl = _ANFRAGE_DATEN.unpack(pdu[1:])
        if not 1 <= anzahl <= _MAX_REGISTER:
            return 3
        if start + anzahl > 65536:
            return 2
        werte = [self.tabelle.get((unit, fc, r)) for r in range(start, start + anzahl)]
        if any(w is None for w in werte):
            return 2
        return werte  # type: ignore[return-value]

    def _antworten(self, conn: socket.socket, tid: int, unit: int, pdu: bytes) -> bool:
        """False: Verbindung beenden."""
        fc = pdu[0]
        ergebnis = self._lesewerte(unit, fc, pdu) if fc in _LESEN else 1
        fehler = self._naechster_fehler()
        art, wert = fehler if fehler else (None, None)
        if art == "abbruch":
            return False
        if art == "verzoegerung" and self._stopp.wait(float(wert or 0)):
            return False
        if art == "ausnahme":
            ergebnis = int(wert if wert is not None else 2)
        if isinstance(ergebnis, int):
            antwort_pdu = bytes([fc | 0x80, ergebnis])
        else:
            if art == "kurz":
                ergebnis = ergebnis[:-1]
            daten = struct.pack(f">{len(ergebnis)}H", *ergebnis)
            antwort_pdu = bytes([fc, len(daten)]) + daten
        if art == "transaktion":
            tid = (tid + 1) & 0xFFFF
        if art == "unit":
            unit = (unit + 1) & 0xFF
        antwort = _KOPF.pack(tid, 0, len(antwort_pdu) + 1, unit) + antwort_pdu
        try:
            if art == "abgeschnitten":
                conn.sendall(antwort[:_KOPF.size + 1 + (len(antwort_pdu) - 1) // 2])
                return False
            if art == "stuecke":
                groesse = max(1, int(wert or 1))
                for i in range(0, len(antwort), groesse):
                    conn.sendall(antwort[i:i + groesse])
                    if self._stopp.wait(0.02):
                        return False
                return True
            conn.sendall(antwort)
        except OSError:
            return False
        return True


def _schliessen(conn: socket.socket) -> None:
    with contextlib.suppress(OSError):
        conn.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        conn.close()
