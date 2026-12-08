#!/usr/bin/env bash
# Install the TiSCHLab gateway agent on a Raspberry Pi 5 (Raspberry Pi OS Bookworm 64-bit).
#
#   sudo deploy/gateway/install_gateway.sh --id gw01 --central https://10.42.0.1:8443 \
#        --token tlg_... --ca central.crt [--ip 10.42.0.11/24 --router 10.42.0.1 --dns 10.42.0.1]
#        [--keep-radios] [--usb-max-current]
#
# Idempotent. Disables the Pi's own Wi-Fi and Bluetooth by default: both are 2.4 GHz
# radios next to the 802.15.4 nodes (management runs over Ethernet).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
ID=""; CENTRAL=""; TOKEN=""; CA=""; IP=""; ROUTER=""; DNS=""; RADIOS_OFF=1; USB_MAX=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --id) ID="$2"; shift 2 ;;
    --central) CENTRAL="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --ca) CA="$2"; shift 2 ;;
    --ip) IP="$2"; shift 2 ;;
    --router) ROUTER="$2"; shift 2 ;;
    --dns) DNS="$2"; shift 2 ;;
    --keep-radios) RADIOS_OFF=0; shift ;;
    --usb-max-current) USB_MAX=1; shift ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root (sudo)"; exit 1; }
[[ -n "$ID" && -n "$CENTRAL" && -n "$TOKEN" ]] || { echo "--id, --central and --token are required"; exit 2; }
CENTRAL_HOST="$(echo "$CENTRAL" | sed -E 's#^[a-z]+://([^:/]+).*#\1#')"
step() { echo; echo "==> $*"; }

step "Packages (OpenOCD with TI XDS110 + CC26xx support, uhubctl, chrony)"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openocd uhubctl python3 python3-venv chrony usbutils
OOCD_VER="$(openocd --version 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)"
echo "    OpenOCD $OOCD_VER"
for f in board/ti_cc26x0_launchpad.cfg board/ti_cc26x2_launchpad.cfg interface/xds110.cfg; do
  [[ -f /usr/share/openocd/scripts/$f ]] || { echo "OpenOCD lacks $f (need >= 0.11)"; exit 1; }
done

step "System user"
id tischlab >/dev/null 2>&1 || useradd --system --home /var/lib/tischlab --shell /usr/sbin/nologin tischlab
usermod -aG dialout,plugdev tischlab
install -d -o root -g tischlab -m 0750 /etc/tischlab
install -d -o tischlab -g tischlab -m 0750 /var/cache/tischlab /var/log/tischlab /var/log/tischlab/serial /var/lib/tischlab

step "Code and Python environment"
rm -rf /opt/tischlab/gateway.new; install -d /opt/tischlab
cp -r "$REPO/gateway" /opt/tischlab/gateway.new
rm -rf /opt/tischlab/gateway && mv /opt/tischlab/gateway.new /opt/tischlab/gateway
[[ -d /opt/tischlab/venv ]] || python3 -m venv /opt/tischlab/venv
/opt/tischlab/venv/bin/pip install -q --upgrade pip
/opt/tischlab/venv/bin/pip install -q -r /opt/tischlab/gateway/requirements.txt

step "Configuration /etc/tischlab/gateway.ini"
if [[ -n "$CA" ]]; then install -m 0644 "$CA" /etc/tischlab/central.crt; fi
sed -e "s#^id = .*#id = $ID#" -e "s#^central_url = .*#central_url = $CENTRAL#" \
    -e "s#^token = .*#token = $TOKEN#" "$REPO/deploy/gateway/gateway.ini.example" > /etc/tischlab/gateway.ini
chown root:tischlab /etc/tischlab/gateway.ini; chmod 0640 /etc/tischlab/gateway.ini

step "udev rules (XDS110 access, stable tty names, uhubctl port power)"
install -D -m 0644 "$REPO/deploy/gateway/60-tischlab.rules" /etc/udev/rules.d/60-tischlab.rules
udevadm control --reload
udevadm trigger --attr-match=subsystem=usb || true
udevadm trigger --subsystem-match=tty || true

step "Clock: follow the central node only (common time base for all logs)"
install -d /etc/chrony/sources.d
echo "server $CENTRAL_HOST iburst prefer minpoll 4 maxpoll 6" > /etc/chrony/sources.d/tischlab.sources
sed -i -E 's/^(pool |server )/# disabled by TiSCHLab: \1/' /etc/chrony/chrony.conf
grep -q '^sourcedir /etc/chrony/sources.d' /etc/chrony/chrony.conf || echo 'sourcedir /etc/chrony/sources.d' >> /etc/chrony/chrony.conf
grep -q '^makestep' /etc/chrony/chrony.conf || echo 'makestep 1 3' >> /etc/chrony/chrony.conf
systemctl restart chrony

if [[ -n "$IP" ]]; then
  step "Static address $IP on eth0"
  CON="$(nmcli -t -f NAME,DEVICE con show | awk -F: '$2=="eth0"{print $1; exit}')"
  CON="${CON:-Wired connection 1}"
  nmcli con mod "$CON" ipv4.method manual ipv4.addresses "$IP" ${ROUTER:+ipv4.gateway "$ROUTER"} ${DNS:+ipv4.dns "$DNS"}
  echo "    applied to NetworkManager connection '$CON' (takes effect after reboot or 'nmcli con up')"
fi

CFG=/boot/firmware/config.txt; [[ -f $CFG ]] || CFG=/boot/config.txt
if [[ $RADIOS_OFF == 1 ]]; then
  step "Disable on-board Wi-Fi and Bluetooth (2.4 GHz coexistence)"
  grep -q '^dtoverlay=disable-wifi' "$CFG" || echo 'dtoverlay=disable-wifi' >> "$CFG"
  grep -q '^dtoverlay=disable-bt' "$CFG" || echo 'dtoverlay=disable-bt' >> "$CFG"
  rfkill block wifi bluetooth 2>/dev/null || true
fi
if [[ $USB_MAX == 1 ]]; then
  grep -q '^usb_max_current_enable=1' "$CFG" || echo 'usb_max_current_enable=1' >> "$CFG"
fi

step "Service"
install -m 0644 "$REPO/deploy/gateway/tischlab-gateway.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable tischlab-gateway.service
systemctl restart tischlab-gateway.service
sleep 3
systemctl --no-pager --lines=8 status tischlab-gateway.service || true
echo
echo "Gateway $ID installed. Probes seen now:"
PYTHONPATH=/opt/tischlab/gateway /opt/tischlab/venv/bin/python -m tischlab_gateway.selftest --list || true
echo "Reboot once to apply the radio overlays${IP:+ and the static address}."
