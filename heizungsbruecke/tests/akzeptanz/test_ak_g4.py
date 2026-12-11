"""Ende des Comfort-Boosts: spaetestens nach 4 h und beim dritten unlesbaren Raumwert in Folge. Die Grenzen stehen
hier woertlich, nie aus dem Produktcode."""
import pytest
from beobachtung import COMFORT_BOOST, REGELWERTE, SATZ, boost_anlage, boost_starts, stand

VIER_STUNDEN = 4 * 3600
#: 1,5 K unter Soll 22: der Comfort-Boost laeuft weiter (Ankunft erst ab 21,5), die Abweichung bleibt aber unter der
#: Schwelle des Kaelteschutzes (2 K), der den Boost sonst nach drei Stunden ablost
KALT = 20.5


@pytest.mark.akzeptanz("AK-G4-01")
@pytest.mark.parametrize("wanduhr_zurueck", [False, True], ids=["wanduhr-stetig", "wanduhr-springt-zurueck"])
def test_ak_g4_01_boost_endet_nach_vier_stunden(welt, wanduhr_zurueck):
    anlage = boost_anlage(welt)
    beginn = boost_starts(anlage)[0]
    anlage.vergehen(3600 - (anlage.uhr() - beginn), REGELWERTE, fuehler=KALT)
    if wanduhr_zurueck:  # die Systemzeit wird um eine halbe Stunde zurueckgestellt: die Wanduhr zeigt nur 30 min
        anlage.wanduhr_zurueck(1800)
    anlage.vergehen(VIER_STUNDEN - 60 - (anlage.uhr() - beginn), REGELWERTE, fuehler=KALT)  # 3 h 59 min
    assert stand(anlage) == COMFORT_BOOST
    anlage.vergehen(59, REGELWERTE, fuehler=KALT, takt=1)  # bis eine Sekunde vor 4 h, jede Sekunde ein Check
    assert anlage.uhr() - beginn == VIER_STUNDEN - 1
    anlage.vergehen(1, REGELWERTE, fuehler=KALT, takt=1)  # der Check bei 3 h 59 min 59 s
    assert stand(anlage) == COMFORT_BOOST
    anlage.vergehen(1, REGELWERTE, fuehler=KALT, takt=1)  # der Check bei 4 h
    assert stand(anlage) == REGELWERTE
    assert len(boost_starts(anlage)) == 1  # kein neuer Boost: der Wunsch wurde nicht erneut erhoeht


@pytest.mark.akzeptanz("AK-G4-02")
def test_ak_g4_02_boost_endet_beim_dritten_unlesbaren_raumwert(welt):
    anlage = boost_anlage(welt)
    anlage.raum_unlesbar()  # erster Fehlwert
    anlage.runde(2)
    anlage.server_antwortet(REGELWERTE)
    anlage.raum(19.0)  # dazwischen ein lesbarer Wert: die Zaehlung beginnt neu
    anlage.runde(2)
    for _ in range(2):  # zwei Fehlwerte in Folge: der Boost bleibt
        anlage.raum_unlesbar()
        anlage.runde(2)
        anlage.server_antwortet(REGELWERTE)
        assert stand(anlage) == COMFORT_BOOST
    anlage.raum_unlesbar()  # der dritte in Folge
    anlage.runde(2)
    assert stand(anlage) == REGELWERTE
    assert len(boost_starts(anlage)) == 1


@pytest.mark.akzeptanz("AK-G4-05")
def test_ak_g4_05_kaelteschutz_loest_den_boost_nach_vier_stunden_ab(welt):
    anlage = boost_anlage(welt)  # der Raum steht bei 19,0: 3 K unter Soll 22
    beginn = boost_starts(anlage)[0]
    anlage.vergehen(VIER_STUNDEN + 300 - (anlage.uhr() - beginn), REGELWERTE, fuehler=19.0)
    assert stand(anlage) == COMFORT_BOOST  # der Comfort-Boost ist abgelaufen, der Kaelteschutz haelt die Boost-Werte
    assert len(boost_starts(anlage)) == 1  # ohne neuen Boost-Start
    anlage.raum(21.5)  # Soll - 0,5 erreicht: der Kaelteschutz endet, die Regelwerte gelten
    anlage.runde(2)
    assert stand(anlage) == REGELWERTE


def _stille_runden(anlage, sekunden: int) -> None:
    """Die Zeit vergeht in Minutenrunden, ohne dass HA etwas meldet: kein Zustandswechsel, keine Server-Antwort."""
    for _ in range(int(sekunden // 60)):
        anlage.runde(60)


@pytest.mark.akzeptanz("AK-G4-06")
def test_ak_g4_06_boost_endet_ohne_ha_ereignis_durch_den_watchdog(welt):
    from anlagen import RAUMFUEHLER

    anlage = welt(SATZ, "Heizkoerper")
    anlage.ha.states[RAUMFUEHLER] = 21.0  # 1 K unter dem kuenftigen Soll 22: unter der Schwelle des Kaelteschutzes
    anlage.starten()
    anlage.server_antwortet({"curve": 0.8, "room_setpoint": 21.0, "heat_limit": 15.0})
    anlage.runde(2)
    anlage.wunsch(22.0)
    anlage.runde(2)
    anlage.server_antwortet(REGELWERTE)
    anlage.runde(2)
    assert stand(anlage) == COMFORT_BOOST
    assert anlage.trigger[-1].connected  # HA ist verbunden: ohne Ereignis kaeme nur der Takt des Watchdogs
    beginn = boost_starts(anlage)[0]
    _stille_runden(anlage, VIER_STUNDEN - 300 - (anlage.uhr() - beginn))  # 3 h 55 min nichts von HA
    assert stand(anlage) == COMFORT_BOOST  # die Hoechstdauer ist noch nicht erreicht
    _stille_runden(anlage, 600 + 60)  # ueber die 4 h hinaus, weiter ohne Ereignis
    assert stand(anlage) == REGELWERTE  # der Watchdog hat den Boost beendet, das Soll faellt auf die Regelwerte zurueck
    _stille_runden(anlage, 2 * 3600)  # danach bleibt es still: kein zweiter Boost von allein
    assert stand(anlage) == REGELWERTE
    assert len(boost_starts(anlage)) == 1
