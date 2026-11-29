#!/bin/bash
# customize-Hook des Layers smartheat-gateway: WLAN ueber iwd (Heim-WLAN) und hostapd (Hotspot). rpi-image-gen v2.9.0
# bringt WLAN ueber zwei Layer mit: trixie-minbase verlangt den Layer iwd (Paket iwd, enable-units aktiviert
# iwd.service), rpi-device-base schreibt /etc/systemd/network/02-wlan0.network (DHCP auf wlan0). Dieser Hook
#   - aktiviert iwd.service offline im chroot (idempotent, unabhaengig vom Layer),
#   - schaltet hostapd.service aus: das Paket startet den Zugangspunkt nicht selbst, der WLAN-Dienst des Gateways
#     startet hostapd mit eigener Konfiguration,
#   - entfernt 02-wlan0.network: wlan0 gehoert iwd (EnableNetworkConfiguration=true in /etc/iwd/main.conf, Overlay des
#     Layers), systemd-networkd darf es nicht zusaetzlich konfigurieren.
# Kein Profil im Image: /var/lib/iwd liegt auf der Datenpartition (slot-shared.d) und ueberlebt Updates. Land DE setzt
# das Fragment 80-smartheat-regdom der Kernel-Kommandozeile; den Bluetooth-Chip schaltet 80-smartheat-funk ab.
# hooks/finalize10-bootfs-checks prueft die Boot-Dateien, rootfs_checks.sh den Rest.
# Aufruf (mmdebstrap): wlan_iwd.sh ROOTFS
set -euo pipefail
R="${1:?Root-Dateisystem fehlt}"
chroot "$R" systemctl enable iwd.service
chroot "$R" systemctl disable hostapd.service
rm -f "$R/etc/systemd/network/02-wlan0.network"
echo "WLAN: iwd aktiviert, hostapd aus, 02-wlan0.network entfernt"
