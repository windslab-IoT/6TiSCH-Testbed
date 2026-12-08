#!/usr/bin/env bash
# Give the central node a static address on the (private) testbed Ethernet and,
# optionally, share its campus connection with the gateways (NAT) so they can
# install packages. Works with NetworkManager (Ubuntu Desktop) or netplan +
# systemd-networkd (Ubuntu Server).
#
#   sudo deploy/central/setup_testbed_network.sh enp3s0 10.42.0.1/24 [--nat] [--dhcp]
#
# --dhcp hands out addresses 10.42.0.100-199 so freshly imaged Raspberry Pis are
# reachable (ssh pi@gateway01.local) before their installer gives them a fixed one.
set -euo pipefail
IF="$1"; IP="$2"; shift 2
NAT=0; DHCP=0
for opt in "$@"; do
  case "$opt" in --nat) NAT=1 ;; --dhcp) DHCP=1 ;; *) echo "unknown option $opt"; exit 2 ;; esac
done
[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }
ip link show "$IF" >/dev/null || { echo "no interface $IF"; exit 1; }
NET="${IP%.*}.0/24"

if command -v nmcli >/dev/null && systemctl is-active -q NetworkManager; then
  nmcli -t -f NAME con show | grep -qx tischlab-testbed && nmcli con delete tischlab-testbed >/dev/null
  nmcli con add type ethernet ifname "$IF" con-name tischlab-testbed ipv4.method manual \
    ipv4.addresses "$IP" ipv4.never-default yes ipv6.method disabled connection.autoconnect yes >/dev/null
  nmcli con up tischlab-testbed >/dev/null
  echo "NetworkManager connection tischlab-testbed: $IF = $IP"
else
  cat > /etc/netplan/60-tischlab.yaml <<EOF
network:
  version: 2
  ethernets:
    $IF:
      dhcp4: false
      addresses: [$IP]
EOF
  chmod 600 /etc/netplan/60-tischlab.yaml
  netplan apply
  echo "netplan: $IF = $IP"
fi

if [[ $DHCP == 1 ]]; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq dnsmasq avahi-daemon libnss-mdns >/dev/null
  PFX="${IP%.*}"
  {
    echo "# TiSCHLab testbed LAN: DHCP for new gateways (installers later set fixed addresses)"
    echo "interface=$IF"
    echo "bind-interfaces"
    echo "dhcp-range=${PFX}.100,${PFX}.199,12h"
    echo "dhcp-option=option:router,${IP%/*}"
    echo "dhcp-option=option:dns-server,${IP%/*}"
  } > /etc/dnsmasq.d/tischlab.conf
  systemctl restart dnsmasq
  echo "dnsmasq: DHCP ${PFX}.100-199 on $IF"
fi

if [[ $NAT == 1 ]]; then
  apt-get install -y -qq nftables >/dev/null
  echo "net.ipv4.ip_forward=1" > /etc/sysctl.d/60-tischlab-forward.conf
  sysctl -q -p /etc/sysctl.d/60-tischlab-forward.conf
  cat > /etc/nftables.d-tischlab.nft <<EOF
table ip tischlab_nat {
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr $NET oifname != "$IF" masquerade
  }
}
EOF
  grep -q nftables.d-tischlab /etc/nftables.conf || echo 'include "/etc/nftables.d-tischlab.nft"' >> /etc/nftables.conf
  systemctl enable --now nftables >/dev/null
  nft -f /etc/nftables.conf
  echo "NAT enabled for $NET (gateways use ${IP%/*} as default gateway)"
fi
