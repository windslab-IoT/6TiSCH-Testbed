#!/usr/bin/env bash
# Install the TiSCHLab central node on Ubuntu 22.04/24.04 (x86_64).
#
#   sudo deploy/central/install_central.sh [--testbed-if enp3s0] [--testbed-ip 10.42.0.1/24]
#                                          [--campus-name central.lab.example.edu] [--nat] [--dhcp]
#
# Idempotent: re-running upgrades the code and keeps configuration, data and certificates.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
TB_IF=""; TB_IP="10.42.0.1/24"; CAMPUS_NAME="$(hostname -f 2>/dev/null || hostname)"; NAT=0; DHCP=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --testbed-if) TB_IF="$2"; shift 2 ;;
    --testbed-ip) TB_IP="$2"; shift 2 ;;
    --campus-name) CAMPUS_NAME="$2"; shift 2 ;;
    --nat) NAT=1; shift ;;
    --dhcp) DHCP=1; shift ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root (sudo)"; exit 1; }
TB_ADDR="${TB_IP%/*}"
step() { echo; echo "==> $*"; }

step "Packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip openssl chrony sqlite3 curl

step "System user and directories"
id tischlab >/dev/null 2>&1 || useradd --system --home /var/lib/tischlab --shell /usr/sbin/nologin tischlab
install -d -o root -g tischlab -m 0750 /etc/tischlab /etc/tischlab/tls
install -d -o tischlab -g tischlab -m 0750 /var/lib/tischlab
install -d -m 0755 /opt/tischlab

step "Code and Python environment"
rm -rf /opt/tischlab/central.new
cp -r "$REPO/central" /opt/tischlab/central.new
rm -rf /opt/tischlab/central && mv /opt/tischlab/central.new /opt/tischlab/central
cp -r "$REPO/cli" "$REPO/analysis" /opt/tischlab/ 2>/dev/null || true
[[ -d /opt/tischlab/venv ]] || python3 -m venv /opt/tischlab/venv
/opt/tischlab/venv/bin/pip install -q --upgrade pip
/opt/tischlab/venv/bin/pip install -q -r /opt/tischlab/central/requirements.txt

step "TLS certificate (self-signed; replace with your institution's certificate if you have one)"
if [[ ! -f /etc/tischlab/tls/central.crt ]]; then
  SAN="DNS:$(hostname),DNS:${CAMPUS_NAME},DNS:localhost,IP:127.0.0.1,IP:${TB_ADDR}"
  for ip in $(hostname -I 2>/dev/null); do [[ "$ip" == *:* ]] || SAN="$SAN,IP:$ip"; done
  openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=${CAMPUS_NAME}/O=TiSCHLab" \
    -addext "subjectAltName=${SAN}" -keyout /etc/tischlab/tls/central.key -out /etc/tischlab/tls/central.crt 2>/dev/null
  echo "    certificate SAN: $SAN"
fi
chown root:tischlab /etc/tischlab/tls/central.key /etc/tischlab/tls/central.crt
chmod 0640 /etc/tischlab/tls/central.key; chmod 0644 /etc/tischlab/tls/central.crt
cp /etc/tischlab/tls/central.crt /opt/tischlab/central.crt   # handed to the gateways

step "Configuration"
[[ -f /etc/tischlab/central.ini ]] || install -o root -g tischlab -m 0640 "$REPO/deploy/central/central.ini.example" /etc/tischlab/central.ini

step "Time server for the gateways (chrony)"
cat > /etc/chrony/conf.d/tischlab.conf <<EOF
# TiSCHLab: serve time to the gateways on the testbed network. 'local' keeps
# serving a common time base even when the campus NTP servers are unreachable.
allow ${TB_ADDR%.*}.0/24
local stratum 10
EOF
systemctl restart chrony

if [[ -n "$TB_IF" ]]; then
  step "Testbed network interface $TB_IF = $TB_IP"
  NET_ARGS=("$TB_IF" "$TB_IP"); [[ $NAT == 1 ]] && NET_ARGS+=(--nat); [[ $DHCP == 1 ]] && NET_ARGS+=(--dhcp)
  "$REPO/deploy/central/setup_testbed_network.sh" "${NET_ARGS[@]}"
fi

step "Service"
install -m 0644 "$REPO/deploy/central/tischlab-central.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now tischlab-central.service
sleep 3
systemctl --no-pager --lines=5 status tischlab-central.service || true
if command -v ufw >/dev/null && ufw status | grep -q active; then
  ufw allow 8443/tcp; ufw allow from "${TB_ADDR%.*}.0/24" to any port 123 proto udp
fi

echo
echo "TiSCHLab central node installed."
echo "  Web UI:   https://${CAMPUS_NAME}:8443/   (API docs: /api/docs)"
if [[ -f /var/lib/tischlab/initial-admin-password.txt ]]; then
  echo "  Admin:    user 'admin', password in /var/lib/tischlab/initial-admin-password.txt (change it at first login)"
fi
echo "  Gateways: register each with  sudo -u tischlab TISCHLAB_CONFIG=/etc/tischlab/central.ini \\"
echo "            PYTHONPATH=/opt/tischlab/central /opt/tischlab/venv/bin/python -m tischlab_central add-gateway gw01"
echo "            or use deploy/gateway/deploy_all.sh to install all eight Raspberry Pis over SSH."
