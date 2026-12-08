#!/usr/bin/env python3
"""Stand-in for OpenOCD used with sim/virtual_lab.py.

Accepts the same command line the gateway agent builds for real OpenOCD
(-f board/ti_cc26x*_launchpad.cfg -c "adapter serial X" -c ... ), applies the
effect of each command to the probe's state file and prints the messages the
agent parses ("** Programming Started **", "verified N bytes", mdw dumps, ...).

Environment: TISCHLAB_VLAB (lab root), MOCK_OPENOCD_DELAY (seconds per flash,
default 1.0), MOCK_FAIL_SERIALS (comma list: flashing these probes fails).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import time

ROOT = os.environ.get("TISCHLAB_VLAB", "/tmp/tischlab-vlab")
DELAY = float(os.environ.get("MOCK_OPENOCD_DELAY", "1.0"))
FAIL = set(filter(None, os.environ.get("MOCK_FAIL_SERIALS", "").split(",")))


def say(msg: str) -> None:
    print(msg, flush=True)


def load(serial: str) -> dict | None:
    try:
        with open(os.path.join(ROOT, "state", f"{serial}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save(serial: str, st: dict) -> None:
    p = os.path.join(ROOT, "state", f"{serial}.json")
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, p)


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        sys.stderr.write("Open On-Chip Debugger 0.12.0 (mock for TiSCHLab virtual lab)\n")
        return 0
    cmds, cfg = [], ""
    i = 0
    while i < len(argv):
        if argv[i] == "-c":
            cmds.append(argv[i + 1])
            i += 2
        elif argv[i] in ("-f", "-s"):
            if argv[i] == "-f":
                cfg = argv[i + 1]
            i += 2
        else:
            i += 1
    say("Open On-Chip Debugger 0.12.0 (mock)")
    if not re.match(r"board/ti_cc26x[02]_launchpad\.cfg$", cfg):
        say(f"Error: Can't find {cfg}")
        return 1
    serial = None
    for c in cmds:
        m = re.match(r"(?:adapter|xds110) serial (\S+)$", c)
        if m:
            serial = m.group(1)
    tcl_port = None
    for c in cmds:
        m = re.match(r"tcl_port (\d+)$", c)
        if m:
            tcl_port = int(m.group(1))
    st = load(serial) if serial else None
    if st is None or st.get("power") != "on":
        say("Error: XDS110: failed to connect")
        return 1
    say(f"Info : XDS110: connected (serial {serial})")
    say("Info : XDS110: firmware version = 3.0.0.32")

    def boot() -> None:
        st["cpu"] = "running"
        st["boot"] = st.get("boot", 0) + 1

    for c in cmds:
        if c in ("init",) or c.startswith(("adapter serial", "xds110 serial", "gdb_port",
                                            "telnet_port", "tcl_port", "adapter speed", "sleep")):
            continue
        if c in ("reset halt", "reset init"):
            st["cpu"] = "halted"
        elif c == "reset run":
            boot()
        elif c == "halt":
            st["cpu"] = "halted"
        elif c == "adapter assert srst":
            st["cpu"] = "reset"
        elif c == "flash erase_sector 0 0 last":
            st.update(cpu="halted", fw_sha=None)
            say("Info : cc26xx: mass erase")
            time.sleep(DELAY * 0.3)
        elif c.startswith("catch {mmw"):
            boot()
        elif c.startswith("program "):
            m = re.match(r"program \{(.+?)\}(.*)$", c)
            path, opts = m.group(1), m.group(2).split()
            try:
                data = open(path, "rb").read()
            except OSError:
                say(f"Error: couldn't open {path}")
                return 1
            st["cpu"] = "halted"
            say("** Programming Started **")
            time.sleep(DELAY * 0.6)
            if serial in FAIL:
                say("Error: failed erasing sectors 0 to 31")
                say("** Programming Failed **")
                save(serial, st)
                return 1
            st["fw_sha"] = hashlib.sha256(data).hexdigest()
            say("** Programming Finished **")
            if "verify" in opts:
                say("** Verify Started **")
                time.sleep(DELAY * 0.3)
                say("** Verified OK **")
            if "reset" in opts:
                say("** Resetting Target **")
                boot()
            if "exit" in opts:
                save(serial, st)
                say("shutdown command invoked")
                return 0
        elif c.startswith("verify_image "):
            path = re.match(r"verify_image \{(.+?)\}", c).group(1)
            data = open(path, "rb").read()
            if hashlib.sha256(data).hexdigest() == st.get("fw_sha"):
                say(f"verified {len(data)} bytes in 0.120000s (1000 KiB/s)")
            else:
                say("checksum mismatch - attempting binary compare")
                say("diff 0 address 0x00000400. Was 0xff instead of 0x00")
                say("Error: checksum mismatch")
                return 1
        elif c.startswith("mdw 0x500012f0"):
            reg = json.load(open(os.path.join(ROOT, "registry.json")))[serial]
            eui = reg["eui64"]
            say(f"0x500012f0: {eui[8:]} {eui[:8]} ")
        elif c == "shutdown":
            save(serial, st)
            say("shutdown command invoked")
            return 0
        else:
            say(f"Info : mock ignores '{c}'")
    save(serial, st)
    if tcl_port:
        return tcl_server(serial, tcl_port)
    return 0


def tcl_server(serial: str, port: int) -> int:
    """Long-lived session (halt / reset hold) controlled through the Tcl RPC port."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(4)
    say(f"Info : Listening on port {port} for tcl connections")
    while True:
        conn, _ = srv.accept()
        buf = b""
        with conn:
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\x1a" in buf:
                    cmd, buf = buf.split(b"\x1a", 1)
                    cmd = cmd.decode().strip()
                    st = load(serial) or {}
                    reply = ""
                    if cmd == "[target current] curstate":
                        reply = {"halted": "halted", "reset": "reset"}.get(st.get("cpu"), "running")
                    elif cmd == "resume":
                        st["cpu"] = "running"
                    elif cmd == "adapter deassert srst":
                        st["cpu"] = "halted"
                    elif cmd == "reset run":
                        st["cpu"] = "running"
                        st["boot"] = st.get("boot", 0) + 1
                    elif cmd == "shutdown":
                        save(serial, st)
                        conn.sendall(b"\x1a")
                        return 0
                    save(serial, st)
                    conn.sendall(reply.encode() + b"\x1a")


if __name__ == "__main__":
    sys.exit(main())
