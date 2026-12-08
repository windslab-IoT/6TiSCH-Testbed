"""Hardware acceptance test for one gateway (run on the Raspberry Pi, agent stopped).

Uses exactly the code paths of the agent (sysfs discovery, OpenOCD command lines,
uhubctl, pyserial) against the real LaunchPads and reports PASS/FAIL per check.

    sudo systemctl stop tischlab-gateway
    sudo -u tischlab PYTHONPATH=/opt/tischlab/gateway /opt/tischlab/venv/bin/python \
         -m tischlab_gateway.selftest --board cc2650-launchpad \
         [--flash image.elf] [--power] [--hold] [--serial 10]
    sudo systemctl start tischlab-gateway

--list only lists the XDS110 probes and their serial devices.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

from .hardware import BOARD_PROFILES, OpenOCD, PowerSwitch, ProbeScanner

RESULTS: list[tuple[str, str, bool, str]] = []


def record(probe: str, check: str, ok: bool, info: str = "") -> None:
    RESULTS.append((probe, check, ok, info))
    print(f"  [{'PASS' if ok else 'FAIL'}] {probe:<10} {check:<22} {info}", flush=True)


def read_serial(tty: str, seconds: float) -> list[str]:
    import serial
    lines, buf = [], b""
    with serial.Serial(tty, 115200, timeout=0.2) as s:
        t0 = time.time()
        while time.time() - t0 < seconds:
            buf += s.read(4096)
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                lines.append(line.decode("utf-8", "replace").rstrip())
    return lines


async def run(a) -> int:
    scanner = ProbeScanner(a.sysfs_root, a.dev_root)
    probes = scanner.scan()
    print(f"XDS110 probes found: {len(probes)}")
    for p in probes.values():
        print(f"  {p.serial:<10} usb {p.usb_path:<10} hub {p.hub_location}:{p.hub_port}  tty {p.tty}  {p.product}")
    if a.list:
        return 0
    if len(set(probes)) != len(probes):
        print("duplicate serial numbers: give each XDS110 a unique serial (xdsdfu -n)")
    profile = BOARD_PROFILES[a.board]
    oo = OpenOCD(a.openocd, reset_method=a.reset_method)
    print(f"OpenOCD {oo.version_str} (probe selection: '{oo.serial_cmd}'), board {a.board}")
    record("-", "openocd >= 0.11", oo.version >= (0, 11, 0), oo.version_str)
    targets = [probes[s] for s in (a.probe or probes)]
    for p in targets:
        res, words = await oo.read_words(p.serial, profile, profile["eui64_addr"], 2, 40)
        record(p.serial, "jtag + eui64", res.ok, f"{words[1]:08x}{words[0]:08x}" if res.ok else res.error)
        if not res.ok:
            continue
        if a.flash:
            fmt = "elf" if open(a.flash, "rb").read(4) == b"\x7fELF" else (
                "ihex" if a.flash.endswith(".hex") else "bin")
            t0 = time.time()
            res = await oo.program(p.serial, profile, os.path.abspath(a.flash), fmt, verify=True,
                                   reset=True, erase_all=False, timeout=200)
            record(p.serial, "program+verify+reset", res.ok, f"{time.time() - t0:.1f} s" if res.ok else res.error)
            res = await oo.verify(p.serial, profile, os.path.abspath(a.flash), fmt, timeout=80)
            record(p.serial, "verify (running node)", res.ok, f"{res.duration:.1f} s" if res.ok else res.error)
        if a.serial and p.tty:
            r = await oo.reset(p.serial, profile, 40)
            record(p.serial, f"reset ({oo.reset_method})", r.ok, "" if r.ok else r.error)
            lines = await asyncio.get_running_loop().run_in_executor(None, read_serial, p.tty, a.serial)
            record(p.serial, "uart output after reset", bool(lines),
                   f"{len(lines)} lines, first: {lines[0][:60]!r}" if lines else "no output")
        if a.hold:
            r = await oo.start_hold(9000, p.serial, profile, "halt")
            record(p.serial, "halt session", r.ok, "" if r.ok else r.error)
            if r.ok:
                r = await oo.end_hold(9000, release=True)
                record(p.serial, "resume", r.ok and "running" in r.output, r.output.strip()[-40:])
            r = await oo.start_hold(9001, p.serial, profile, "reset_hold")
            record(p.serial, "reset hold (nRESET)", r.ok, "" if r.ok else r.error)
            if r.ok:
                r = await oo.end_hold(9001, release=True)
                record(p.serial, "reset release + run", r.ok and "running" in r.output, r.output.strip()[-40:])
        if a.power:
            ps = PowerSwitch(a.uhubctl, a.sudo)
            r = await ps.set(p.hub_location, p.hub_port, "off")
            t0 = time.time()
            gone = False
            while r.ok and time.time() - t0 < 8:
                if p.serial not in scanner.scan():
                    gone = True
                    break
                await asyncio.sleep(0.25)
            record(p.serial, "power off (VBUS cut)", r.ok and gone,
                   f"probe gone after {time.time() - t0:.1f} s" if gone else (r.error or "probe still visible"))
            r = await ps.set(p.hub_location, p.hub_port, "on")
            t0 = time.time()
            back = False
            while r.ok and time.time() - t0 < 20:
                if p.serial in scanner.scan():
                    back = True
                    break
                await asyncio.sleep(0.25)
            record(p.serial, "power on (re-enumerate)", r.ok and back,
                   f"back after {time.time() - t0:.1f} s" if back else (r.error or "probe did not return"))
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--board", default="cc2650-launchpad", choices=sorted(BOARD_PROFILES))
    ap.add_argument("--probe", action="append", help="limit to this XDS110 serial (repeatable)")
    ap.add_argument("--flash", help="image to program, verify and run on every probe")
    ap.add_argument("--serial", type=float, default=0, help="seconds of UART output to read after reset")
    ap.add_argument("--hold", action="store_true", help="test halt/resume and reset hold/release")
    ap.add_argument("--power", action="store_true", help="test uhubctl power off/on per port")
    ap.add_argument("--openocd", default="openocd")
    ap.add_argument("--uhubctl", default="uhubctl")
    ap.add_argument("--sudo", action="store_true", help="run uhubctl through sudo -n")
    ap.add_argument("--reset-method", default="vectreset", choices=["vectreset", "sysreset"])
    ap.add_argument("--sysfs-root", default="/sys", help=argparse.SUPPRESS)  # virtual lab testing
    ap.add_argument("--dev-root", default="/dev", help=argparse.SUPPRESS)
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
