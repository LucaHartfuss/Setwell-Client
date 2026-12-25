#!/bin/sh
# RAUC-Hook `install-check` fuer System-Bundles, die auch Geraete mit gateway-v1.1.0 bis v1.1.2 annehmen muessen.
#
# Warum: Der Dienst smartheat-updater.service durfte in diesen Staenden nicht nach /run/systemd schreiben; das Argument
# `0 tryboot` fuer den Neustart in den neuen Slot (systemctl reboot) scheiterte deshalb nach gelungener Installation. Der Hook
# haengt /run/systemd im Mount-Namensraum des laufenden Updaters schreibbar ein (nur dort, nicht auf dem Host), das ist die
# Wirkung von ReadWritePaths=/run/systemd. Er laeuft in rauc.service (root), nachdem RAUC die Signatur des Bundles geprueft hat
# und bevor ein Slot beschrieben wird. Befristet: der Bau (rauc_bundle.py) nimmt ihn nur mit --hook-bestand auf, ab Version
# 1.3.0 gar nicht mehr; ein Test verlangt, die Datei dann zu loeschen.
#
# Ausgang: Exit 0 laesst die Installation zu, Exit 10 mit einer Zeile Grund auf stderr weist sie ab. Jeder Zweifel endet mit 10
# (verschwindet der Prozess genau beim Oeffnen, bricht die Shell selbst ab: auch das ist fuer RAUC ein Fehler).
# Ablauf:
#   1. einziges Argument `install-check`; compatible des Bundles gleich dem des Systems, nicht leer (der Hook ersetzt die
#      eingebaute Pruefung von RAUC);
#   2. nennt ReadWritePaths der Unit schon /run/systemd? (zaehlt erst mit dem Stand im Prozess, Schritt 4);
#   3. Updater-Prozess: MainPID groesser 1, sein Mount-Namensraum einmal geoeffnet (Deskriptor 3), danach MainPID unveraendert,
#      cgroup gehoert zur Unit, Namensraum ein anderer als der von PID 1; betreten wird nur ueber den Deskriptor;
#   4. dort schon schreibbar und von der Unit erlaubt: Exit 0 ohne Eingriff. Schreibbar ohne Recht der Unit: der Hook war schon
#      da und der Neustart scheiterte trotzdem, 10. Recht der Unit, aber nicht im laufenden Prozess: 10. Liegt das Argument
#      eines Neustarts noch da (reboot-param), ist einer gescheitert, auch vor einem Neustart des Dienstes: 10;
#   5. nur /run/systemd, nicht rekursiv, nosuid,nodev,noexec bleiben; danach erneut pruefen, sonst 10. Gelesen werden die
#      Einhaengeoptionen (mountinfo), es entsteht keine Probedatei.
# Kein Netz, keine Datei auf Datenpartition oder Slot, kein Neustart, kein eval. Das Journal erhaelt Ergebnis und Grund, nie
# die Umgebung. Die Pfade der Befehle stehen in den Zeilen darunter (die Tests ersetzen sie in einer Kopie).
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
SYSTEMCTL=/usr/bin/systemctl
NSENTER=/usr/bin/nsenter
MOUNT=/usr/bin/mount
TIMEOUT=/usr/bin/timeout
LOGGER=/usr/bin/logger
PROC=/proc
FRIST=10
UNIT=smartheat-updater.service
ZIEL=/run/systemd
REBOOT_PARAM=/run/systemd/reboot-param
umask 077
set -f

journal() {
  "$TIMEOUT" -k 2 "$FRIST" "$LOGGER" -t smartheat-rauc-hook -- "$1" >/dev/null 2>&1
  return 0
}

ablehnen() {
  echo "smartheat-rauc-hook: abgelehnt, $1" >&2
  journal "abgelehnt: $1"
  exit 10
}

# Ausgabe eines Befehls der Unit mit Frist; Fehler und Zeitablauf sind ein Fehler des Aufrufers.
systemctl_wert() {
  "$TIMEOUT" -k 2 "$FRIST" "$SYSTEMCTL" show "$UNIT" -p "$1" --value
}

# Ist $ZIEL im Namensraum des Updaters schreibbar? 0 ja, 1 nein, 2 nicht feststellbar. Massgeblich ist die oberste Einhaengung,
# die $ZIEL enthaelt (laengster Einhaengepunkt, bei Gleichstand die spaetere Zeile); schreibbar nur, wenn die Einhaengung und
# das Dateisystem darunter `rw` tragen.
beschreibbar() {
  { [ "$PROC/$pid/ns/mnt" -ef /proc/self/fd/3 ] && [ -r "$PROC/$pid/mountinfo" ]; } || return 2
  best=-1
  mo=''
  so=''
  while IFS=' ' read -r _id _parent _dev _wurzel mp opt rest; do
    if [ "$mp" != / ]; then
      case $ZIEL in
        "$mp" | "$mp"/*) ;;
        *) continue ;;
      esac
    fi
    [ "${#mp}" -ge "$best" ] || continue
    r=" $rest"
    case $r in
      *" - "*) ;;
      *) return 2 ;;
    esac
    r=${r#* - }
    # shellcheck disable=SC2086
    set -- $r
    [ "$#" -ge 3 ] || return 2
    best=${#mp}
    mo=$opt
    so=$3
  done <"$PROC/$pid/mountinfo"
  [ "$best" -ge 0 ] || return 2
  case ",$mo," in
    *,rw,*) ;;
    *) return 1 ;;
  esac
  case ",$so," in
    *,rw,*) return 0 ;;
  esac
  return 1
}

# 1. Argument und compatible
{ [ "$#" -eq 1 ] && [ "$1" = install-check ]; } || ablehnen "unerwartetes Argument"
{ [ -n "${RAUC_MF_COMPATIBLE:-}" ] && [ "${RAUC_MF_COMPATIBLE:-}" = "${RAUC_SYSTEM_COMPATIBLE:-}" ]; } \
  || ablehnen "compatible des Bundles passt nicht zum System"

# 2. Nennt die Unit das Recht? (ganze Woerter, Vorsilben - und + ohne Bedeutung hier)
unit_recht=0
rwp=$(systemctl_wert ReadWritePaths) || ablehnen "ReadWritePaths der Unit nicht lesbar"
# shellcheck disable=SC2086
for wort in $rwp; do
  while :; do
    case $wort in
      -* | +*) wort=${wort#?} ;;
      *) break ;;
    esac
  done
  [ "$wort" != "$ZIEL" ] || unit_recht=1
done

# 3. richtiger Prozess
pid=$(systemctl_wert MainPID) || ablehnen "MainPID der Unit nicht lesbar"
case $pid in
  '' | *[!0-9]*) ablehnen "MainPID der Unit unbrauchbar" ;;
esac
[ "$pid" -gt 1 ] || ablehnen "der Updater laeuft nicht"
[ -r "$PROC/$pid/ns/mnt" ] || ablehnen "Namensraum des Updaters nicht lesbar"
exec 3<"$PROC/$pid/ns/mnt"
pid_neu=$(systemctl_wert MainPID) || ablehnen "MainPID der Unit nicht lesbar"
[ "$pid_neu" = "$pid" ] || ablehnen "der Updater wurde waehrend der Pruefung ersetzt"
[ -r "$PROC/$pid/cgroup" ] || ablehnen "cgroup des Updaters nicht lesbar"
gruppe=0
while IFS= read -r zeile; do
  case $zeile in
    "0::"*"/$UNIT" | "0::"*"/$UNIT/"*) gruppe=1 ;;
  esac
done <"$PROC/$pid/cgroup"
[ "$gruppe" = 1 ] || ablehnen "der Prozess gehoert nicht zur cgroup des Updaters"
{ [ -e "$PROC/1/ns/mnt" ] && [ -e /proc/self/fd/3 ]; } || ablehnen "Namensraeume nicht lesbar"
if [ "$PROC/1/ns/mnt" -ef /proc/self/fd/3 ]; then
  ablehnen "der Updater teilt den Mount-Namensraum des Systems"
fi

# 4. Stand im laufenden Prozess; eingegriffen wird nur einmal je Prozess und nie nach einem gescheiterten Neustart
beschreibbar
stand=$?
case $stand$unit_recht in
  01)
    journal "ok: der Updater darf $ZIEL schon schreiben, kein Eingriff"
    exit 0
    ;;
  00) ablehnen "$ZIEL im Updater schon schreibbar, obwohl die Unit es nicht erlaubt" ;;
  10) ;;
  11) ablehnen "die Unit erlaubt $ZIEL, der laufende Updater ist aelter" ;;
  *) ablehnen "Einhaengungen des Updaters nicht lesbar" ;;
esac
[ ! -e "$REBOOT_PARAM" ] || ablehnen "ein frueherer Neustart mit Argument ist gescheitert ($REBOOT_PARAM)"

# 5. einhaengen und nachpruefen
"$TIMEOUT" -k 2 "$FRIST" "$NSENTER" --mount=/proc/self/fd/3 -- "$MOUNT" --bind "$ZIEL" "$ZIEL" >/dev/null 2>&1 \
  || ablehnen "Einhaengen von $ZIEL im Updater scheiterte"
"$TIMEOUT" -k 2 "$FRIST" "$NSENTER" --mount=/proc/self/fd/3 -- "$MOUNT" -o remount,bind,rw,nosuid,nodev,noexec "$ZIEL" >/dev/null 2>&1 \
  || ablehnen "Schreibbar-Einhaengen von $ZIEL im Updater scheiterte"
beschreibbar
stand=$?
[ "$stand" -eq 0 ] || ablehnen "$ZIEL bleibt im Updater nur lesbar"
journal "ok: $ZIEL im Mount-Namensraum des Updaters schreibbar eingehaengt"
exit 0
