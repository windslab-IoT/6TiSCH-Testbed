#!/usr/bin/env python3
"""Virtual lab: emulates XDS110 LaunchPads for testing without hardware.

For every simulated gateway it creates a fake sysfs tree (USB 0451:bef3 devices
with CDC-ACM interfaces) and a pseudo-terminal per node, so the real gateway
agent code (sysfs scanner, pyserial reader, OpenOCD/uhubctl command builders)
runs unchanged. mock_openocd.py and mock_uhubctl.py change per-probe state files;
this process reacts to them (power, reset, halt, flash) and plays a simplified
6TiSCH data-collection firmware on each pty, including the "rpl-set-root 1"
shell command and packet delivery to the root.

    python3 sim/virtual_lab.py --root /tmp/vlab --gateways 8 --nodes 5
"""
from __future__ import annotations

import argparse
import json
import os
import random
import select
import shutil
import signal
import sys
import time
import tty

TICK = 0.05


def write_json(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class VNode:
    def __init__(self, lab: "Lab", gw: int, k: int, acm: int):
        self.lab, self.gw, self.k = lab, gw, k
        self.serial = f"L{gw:02d}{k:02d}SIM"
        self.usb_path = f"{gw}-1.{k}"
        self.hub_location, self.hub_port = f"{gw}-1", k
        self.fw_id = (gw << 8) | k            # Contiki-NG default node_id from the EUI-64
        self.eui64 = f"00124b000a00{gw:02x}{k:02x}"
        self.acm = acm
        self.gwdir = os.path.join(lab.root, f"gw{gw:02d}")
        self.state_path = os.path.join(lab.root, "state", f"{self.serial}.json")
        self.master: int | None = None
        self.present = False
        self.seen_boot = -1
        self.running = False
        self.is_root = False
        self.boot_t = 0.0
        self.join_after = 0.0
        self.next_tx = 0.0
        self.next_stat = 0.0
        self.seq = 0
        self.rxbuf = b""
        if not os.path.exists(self.state_path):
            write_json(self.state_path, {"power": "on", "cpu": "erased", "fw_sha": None, "boot": 0})

    # -- sysfs + pty -------------------------------------------------------------------
    @property
    def devdir(self) -> str:
        return os.path.join(self.gwdir, "sys", "bus", "usb", "devices", self.usb_path)

    def plug(self) -> None:
        master, slave = os.openpty()
        tty.setraw(slave)  # raw like a real CDC-ACM port opened by pyserial
        os.set_blocking(master, False)
        self.master = master
        slave_name = os.ttyname(slave)
        self._slave = slave  # keep open so the pty survives reopen cycles
        d = self.devdir
        os.makedirs(d, exist_ok=True)
        for name, value in (("idVendor", "0451"), ("idProduct", "bef3"), ("serial", self.serial),
                            ("product", "XDS110 (03.00.00.32) Embed with CMSIS-DAP")):
            with open(os.path.join(d, name), "w") as f:
                f.write(value + "\n")
        for intf, num, label, acm in ((":1.0", "00", "XDS110 Class Application/User UART", self.acm),
                                      (":1.3", "03", "XDS110 Class Auxiliary Data Port", self.acm + 1)):
            idir = os.path.join(d, self.usb_path + intf)
            os.makedirs(os.path.join(idir, "tty", f"ttyACM{acm}"), exist_ok=True)
            with open(os.path.join(idir, "bInterfaceNumber"), "w") as f:
                f.write(num + "\n")
            with open(os.path.join(idir, "interface"), "w") as f:
                f.write(label + "\n")
        link = os.path.join(self.gwdir, "dev", f"ttyACM{self.acm}")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(slave_name, link)
        self.present = True

    def unplug(self) -> None:
        shutil.rmtree(self.devdir, ignore_errors=True)
        link = os.path.join(self.gwdir, "dev", f"ttyACM{self.acm}")
        if os.path.lexists(link):
            os.unlink(link)
        for fd in (self.master, getattr(self, "_slave", None)):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.master = None
        self.present = False
        self.running = False

    # -- firmware emulation ---------------------------------------------------------------
    def out(self, text: str) -> None:
        if self.master is None:
            return
        try:
            os.write(self.master, (text + "\r\n").encode())
        except (BlockingIOError, OSError):
            pass  # nobody reading: drop, like a UART with no listener

    def boot(self, st: dict) -> None:
        now = time.time()
        self.running = True
        self.is_root = False
        self.boot_t = now
        self.seq = 0
        self.join_after = now + random.uniform(2, 6) * self.lab.scale
        self.next_tx = now + random.uniform(0.75, 1.25) * self.lab.send_interval
        self.next_stat = now + self.lab.stats_period
        name = (st.get("fw_sha") or "none")[:12]
        self.out("[INFO: Main      ] Starting Contiki-NG-release/v5.2")
        self.out("[INFO: Main      ] - MAC: TSCH")
        self.out(f"TB:BOOT fw=sim-{name} ver=sim board=\"TI CC2650 LaunchPad\" id={self.fw_id} "
                 f"lladdr={self.eui64} root_cfg=0 send_s={self.lab.send_interval:g} "
                 f"stats_s={self.lab.stats_period:g}")

    def joined(self, now: float) -> bool:
        root = self.lab.root_node()
        return root is not None and root is not self and now >= self.join_after \
            and now >= root.boot_t + 2 * self.lab.scale

    def tick(self, now: float) -> None:
        st = read_json(self.state_path)
        want_present = st.get("power", "on") == "on"
        if want_present and not self.present:
            self.plug()
            self.seen_boot = -1
        elif not want_present and self.present:
            self.unplug()
            return
        if not self.present:
            return
        cpu, boot = st.get("cpu"), st.get("boot", 0)
        should_run = cpu == "running" and st.get("fw_sha")
        if should_run and (boot != self.seen_boot or not self.running):
            self.seen_boot = boot
            self.boot(st)
        elif not should_run:
            self.running = False
            self.is_root = False
        self.read_shell()
        if not self.running:
            return
        if not self.is_root and now >= self.next_tx:
            self.next_tx = now + random.uniform(0.75, 1.25) * self.lab.send_interval
            if self.joined(now):
                self.seq += 1
                asn = int((now - self.lab.t_start) * 100)
                self.out(f"TB:TX seq={self.seq} asn=00{asn:08x} dst=0101")
                if random.random() > self.lab.loss:
                    self.lab.deliver(self, self.seq, asn, now)
            else:
                self.out(f"TB:NOROUTE seq={self.seq + 1} assoc=0")
        if now >= self.next_stat:
            self.next_stat = now + self.lab.stats_period
            j = 1 if (self.is_root or self.joined(now)) else 0
            self.out(f"TB:STAT id={self.fw_id} assoc={j} coord={int(self.is_root)} asn=0000000000 "
                     f"ts=- parent=- rank={256 if self.is_root else 512} reach={j} nbrs=3 "
                     f"tx_seq={self.seq} es=65536 cpu=1 lpm=1 deep=1 rx=1 tx=1 total=1")

    def read_shell(self) -> None:
        if self.master is None:
            return
        try:
            r, _, _ = select.select([self.master], [], [], 0)
            if not r:
                return
            data = os.read(self.master, 4096)
        except OSError:
            return
        self.rxbuf += data
        while b"\n" in self.rxbuf:
            line, self.rxbuf = self.rxbuf.split(b"\n", 1)
            cmd = line.decode(errors="replace").strip()
            if not self.running:
                continue
            if cmd == "rpl-set-root 1":
                self.is_root = True
                self.out("Setting as DAG root with prefix fd00::/64")
                self.out("TB:ROOT started=1 via=shell")
            elif cmd == "help":
                self.out("Available commands: help, reboot, rpl-set-root, tsch-status")
            elif cmd:
                self.out(f"Command not found. Type 'help' for a list of commands")


class Lab:
    def __init__(self, root: str, gateways: int, nodes: int, scale: float, send_interval: float,
                 stats_period: float, loss: float):
        self.root, self.scale = root, scale
        self.send_interval, self.stats_period, self.loss = send_interval, stats_period, loss
        self.t_start = time.time()
        self.pending: list = []
        os.makedirs(os.path.join(root, "state"), exist_ok=True)
        self.nodes: list[VNode] = []
        registry = {}
        for g in range(1, gateways + 1):
            gwdir = os.path.join(root, f"gw{g:02d}")
            for sub in ("sys/bus/usb/devices", "dev"):
                os.makedirs(os.path.join(gwdir, sub), exist_ok=True)
            for k in range(1, nodes + 1):
                n = VNode(self, g, k, acm=2 * (k - 1))
                self.nodes.append(n)
                registry[n.serial] = {"gateway": g, "usb_path": n.usb_path,
                                      "hub_location": n.hub_location, "hub_port": n.hub_port,
                                      "eui64": n.eui64, "fw_id": n.fw_id}
        write_json(os.path.join(root, "registry.json"), registry)

    def root_node(self) -> VNode | None:
        for n in self.nodes:
            if n.is_root and n.running:
                return n
        return None

    def deliver(self, src: VNode, seq: int, asn: int, now: float) -> None:
        hops = 1 + (src.k % 3)
        latency = random.uniform(0.02, 0.15) * hops
        self.pending.append((now + latency, src, seq, asn, hops))

    def tick(self) -> None:
        now = time.time()
        for n in self.nodes:
            n.tick(now)
        due = [p for p in self.pending if p[0] <= now]
        self.pending = [p for p in self.pending if p[0] > now]
        root = self.root_node()
        for t, src, seq, asn, hops in due:
            if root is not None:
                asn_rx = int((now - self.t_start) * 100)
                root.out(f"TB:RX src={src.fw_id} seq={seq} asn_tx=00{asn:08x} asn_rx=00{asn_rx:08x} "
                         f"lat_slots={asn_rx - asn} hops={hops} len=16")

    def run(self) -> None:
        print(f"virtual lab ready: {len(self.nodes)} nodes under {self.root}", flush=True)
        while True:
            self.tick()
            time.sleep(TICK)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="/tmp/tischlab-vlab")
    ap.add_argument("--gateways", type=int, default=8)
    ap.add_argument("--nodes", type=int, default=5)
    ap.add_argument("--scale", type=float, default=1.0, help="time scale for join delays")
    ap.add_argument("--send-interval", type=float, default=2.0)
    ap.add_argument("--stats-period", type=float, default=5.0)
    ap.add_argument("--loss", type=float, default=0.02, help="packet loss probability")
    ap.add_argument("--fresh", action="store_true", help="delete previous state first")
    a = ap.parse_args()
    if a.fresh and os.path.exists(a.root):
        shutil.rmtree(a.root)
    lab = Lab(a.root, a.gateways, a.nodes, a.scale, a.send_interval, a.stats_period, a.loss)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    lab.run()


if __name__ == "__main__":
    main()
