#!/usr/bin/env python3
"""Stand-in for uhubctl used with sim/virtual_lab.py (per-port power switching)."""
from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.environ.get("TISCHLAB_VLAB", "/tmp/tischlab-vlab")


def main() -> int:
    a = sys.argv[1:]
    if a[:1] == ["-v"]:
        print("2.5.0-mock")
        return 0
    opt = {}
    i = 0
    while i < len(a):
        if a[i] in ("-l", "-p", "-a", "-r", "-d"):
            opt[a[i]] = a[i + 1]
            i += 2
        else:
            i += 1
    reg = json.load(open(os.path.join(ROOT, "registry.json")))
    target = [s for s, r in reg.items()
              if r["hub_location"] == opt.get("-l") and str(r["hub_port"]) == opt.get("-p")]
    if not target:
        print("No compatible devices detected!")
        return 1
    serial = target[0]
    p = os.path.join(ROOT, "state", f"{serial}.json")
    st = json.load(open(p))
    action = opt.get("-a", "")
    print(f"Current status for hub {opt['-l']} [0451:mock USB2.0 Hub, USB 2.00, 7 ports, ppps]")

    def setp(v: str) -> None:
        st["power"] = v
        if v == "on":
            st["cpu"] = "running" if st.get("fw_sha") else "erased"
            st["boot"] = st.get("boot", 0) + 1
        tmp = f"{p}.{os.getpid()}.tmp"
        json.dump(st, open(tmp, "w"))
        os.replace(tmp, p)
        print(f"Sent power {v} request\nNew status for hub {opt['-l']}\n"
              f"  Port {opt['-p']}: {'0100 power' if v == 'on' else '0000 off'}")

    if action in ("off", "0"):
        setp("off")
    elif action in ("on", "1"):
        setp("on")
    elif action in ("cycle", "2"):
        setp("off")
        time.sleep(float(opt.get("-d", "2")) / 4)
        setp("on")
    else:
        print(f"  Port {opt.get('-p')}: {'0100 power' if st['power'] == 'on' else '0000 off'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
