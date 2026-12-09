"""Units, die mit Docker stoppen und nach jedem Neustart von Docker (Heilung, Neuanlauf) wieder gestartet werden muessen."""

#: Units mit `Requires=docker.service` (ein Test gleicht die Liste mit den Units ab): systemd stoppt sie mit Docker.
DOCKER_ABHAENGIGE = ("smartheat-firstboot.service", "smartheat-updater.service", "smartheat-zigbee.service")
