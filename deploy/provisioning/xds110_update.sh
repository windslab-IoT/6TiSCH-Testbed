#!/usr/bin/env bash
# One-time LaunchPad preparation on the central PC (x86_64, TI tools are not built for ARM):
# update the XDS110 debugger firmware and make sure every probe has a unique serial number.
# OpenOCD's XDS110 driver recommends firmware >= 2.3.0.11; TI's xdsdfu tool performs the update.
#
#   deploy/provisioning/xds110_update.sh --xdsdfu <dir>/ccs_base/common/uscif/xds110/xdsdfu \
#                                        --firmware <dir>/ccs_base/common/uscif/xds110/firmware_3.0.0.xx.bin
#   (the directory comes from TI UniFlash, Code Composer Studio or the TI Emulators package)
#
# Connect ONE LaunchPad at a time when changing serial numbers (TI's instruction).
set -euo pipefail
XDSDFU=""; FW=""; SUFFIX=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --xdsdfu) XDSDFU="$2"; shift 2 ;;
    --firmware) FW="$2"; shift 2 ;;
    --set-suffix) SUFFIX="$2"; shift 2 ;;   # keeps TI's prefix, changes the last digits (xdsdfu -n)
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
[[ -x "$XDSDFU" ]] || { echo "give --xdsdfu path"; exit 2; }
echo "== Probes before:"
"$XDSDFU" -e
if [[ -n "$FW" ]]; then
  echo "== Updating firmware with $FW"
  "$XDSDFU" -m
  sleep 2
  "$XDSDFU" -f "$FW" -r
  sleep 4
fi
if [[ -n "$SUFFIX" ]]; then
  echo "== Setting serial-number suffix $SUFFIX (only one probe may be connected)"
  "$XDSDFU" -n "$SUFFIX" -r
  sleep 4
fi
echo "== Probes after:"
"$XDSDFU" -e
echo "Label the board with its serial number, then plug it into its gateway hub."
