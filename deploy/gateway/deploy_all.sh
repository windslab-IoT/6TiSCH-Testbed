#!/usr/bin/env bash
# Run on the central node: register gateway01..gateway08 and install the agent on each
# Raspberry Pi over SSH (key-based login for user "pi" with passwordless sudo assumed).
#
#   deploy/gateway/deploy_all.sh [--count 8] [--user pi] [--host-pattern 'gateway%02d.local']
#                                [--ip-base 10.42.0.1] [--central https://10.42.0.1:8443]
#
# Each gateway N gets id gwNN, static address <ip-base><N> (e.g. 10.42.0.11) and a fresh token.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
COUNT=8; USER_=pi; PATTERN='gateway%02d.local'; IPBASE="10.42.0.1"; CENTRAL="https://10.42.0.1:8443"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --count) COUNT="$2"; shift 2 ;;
    --user) USER_="$2"; shift 2 ;;
    --host-pattern) PATTERN="$2"; shift 2 ;;
    --ip-base) IPBASE="$2"; shift 2 ;;
    --central) CENTRAL="$2"; shift 2 ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
MANAGE=(sudo -u tischlab env TISCHLAB_CONFIG=/etc/tischlab/central.ini PYTHONPATH=/opt/tischlab/central
        /opt/tischlab/venv/bin/python -m tischlab_central)
TARBALL="$(mktemp --suffix=.tar.gz)"
tar -C "$REPO" -czf "$TARBALL" gateway deploy
CA=/opt/tischlab/central.crt
for i in $(seq 1 "$COUNT"); do
  GID=$(printf 'gw%02d' "$i")
  # --host-pattern is a printf format by design (e.g. 'gateway%02d.local')
  # shellcheck disable=SC2059
  HOST=$(printf "$PATTERN" "$i")
  ADDR="${IPBASE}${i}/24"
  echo "=== $GID on $HOST ($ADDR)"
  if "${MANAGE[@]}" list | grep -q "^gateway $GID "; then
    TOKEN="$("${MANAGE[@]}" gateway-token "$GID")"
  else
    TOKEN="$("${MANAGE[@]}" add-gateway "$GID" "$(printf 'Gateway%02d' "$i")")"
  fi
  scp -q "$TARBALL" "$USER_@$HOST:/tmp/tischlab.tar.gz"
  scp -q "$CA" "$USER_@$HOST:/tmp/central.crt"
  # Variables expand here on purpose: the remote side gets the values.
  # shellcheck disable=SC2029
  ssh "$USER_@$HOST" "rm -rf /tmp/tischlab && mkdir /tmp/tischlab && tar -C /tmp/tischlab -xzf /tmp/tischlab.tar.gz && \
    sudo /tmp/tischlab/deploy/gateway/install_gateway.sh --id $GID --central $CENTRAL --token $TOKEN \
    --ca /tmp/central.crt --ip $ADDR --router ${IPBASE%.*}.1 --dns ${IPBASE%.*}.1"
done
rm -f "$TARBALL"
echo "All gateways installed. Reboot them once (radio overlays, static addresses): "
echo "  for i in \$(seq 1 $COUNT); do ssh $USER_@\$(printf '$PATTERN' \$i) sudo reboot; done"
