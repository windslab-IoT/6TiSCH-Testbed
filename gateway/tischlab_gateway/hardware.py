"""Hardware access on a Raspberry Pi gateway.

* ProbeScanner  - finds TI XDS110 probes (USB 0451:bef3/bef4) through sysfs and
                  maps each to its "Application/User UART" tty and hub port.
* OpenOCD       - one-shot OpenOCD runs (program, verify, reset, erase, read
                  memory) and long-lived "hold" sessions (halt, reset hold)
                  that are released through OpenOCD's Tcl RPC port.
* PowerSwitch   - per-port VBUS switching with uhubctl.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass, field

XDS110_VID = "0451"
XDS110_PIDS = ("bef3", "bef4")

# Board profiles. OpenOCD configuration files ship with OpenOCD >= 0.11
# (board/ti_cc26x0_launchpad.cfg, board/ti_cc26x2_launchpad.cfg).
# eui64_addr: FCFG1 MAC_15_4_0 (FCFG1_BASE 0x50001000 + 0x2F0) on both families.
# sysreset: AON_SYSCTL/AON_PMCTL RESETCTL.SYSRESET (bit 31), as TI driverlib
#           SysCtrlSystemReset() does; only used with reset_method = sysreset.
BOARD_PROFILES: dict[str, dict] = {
    "cc2650-launchpad": {
        "openocd_cfg": "board/ti_cc26x0_launchpad.cfg",
        "family": "cc26x0",
        "eui64_addr": 0x500012F0,
        "sysreset": "mmw 0x40090004 0x80000000 0",
    },
    "cc26x2r1-launchpad": {
        "openocd_cfg": "board/ti_cc26x2_launchpad.cfg",
        "family": "cc26x2",
        "eui64_addr": 0x500012F0,
        "sysreset": "mmw 0x40090028 0x80000000 0",
    },
}


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


@dataclass
class Probe:
    serial: str
    usb_path: str
    tty: str | None
    hub_location: str
    hub_port: int | None
    product: str = ""

    def as_dict(self) -> dict:
        return {"serial": self.serial, "usb_path": self.usb_path, "tty": self.tty,
                "hub_location": self.hub_location, "hub_port": self.hub_port,
                "product": self.product}


def split_usb_path(name: str) -> tuple[str, int | None]:
    """'1-1.3' -> ('1-1', 3); '3-2' (root hub port) -> ('3', 2)."""
    if "." in name:
        loc, port = name.rsplit(".", 1)
    elif "-" in name:
        loc, port = name.split("-", 1)
    else:
        return name, None
    try:
        return loc, int(port)
    except ValueError:
        return loc, None


class ProbeScanner:
    def __init__(self, sysfs_root: str = "/sys", dev_root: str = "/dev"):
        self.base = os.path.join(sysfs_root, "bus", "usb", "devices")
        self.dev_root = dev_root

    def scan(self) -> dict[str, Probe]:
        found: dict[str, Probe] = {}
        try:
            names = os.listdir(self.base)
        except OSError:
            return found
        for name in names:
            if ":" in name or name.startswith("usb"):
                continue
            d = os.path.join(self.base, name)
            if _read(os.path.join(d, "idVendor")) != XDS110_VID or \
                    _read(os.path.join(d, "idProduct")) not in XDS110_PIDS:
                continue
            serial = _read(os.path.join(d, "serial"))
            if not serial:
                continue
            best = None
            try:
                entries = os.listdir(d)
            except OSError:
                continue
            for iname in entries:
                if not iname.startswith(name + ":"):
                    continue
                idir = os.path.join(d, iname)
                try:
                    ttys = sorted(os.listdir(os.path.join(idir, "tty")))
                except OSError:
                    continue
                if not ttys:
                    continue
                label = _read(os.path.join(idir, "interface"))
                try:
                    num = int(_read(os.path.join(idir, "bInterfaceNumber")) or "ff", 16)
                except ValueError:
                    num = 255
                # Prefer the interface TI labels as the application UART; else the
                # lowest-numbered CDC interface (if00 on XDS110 LaunchPads).
                score = 0 if ("Application" in label or "User UART" in label) else 1
                cand = (score, num, ttys[0])
                best = cand if best is None or cand < best else best
            loc, port = split_usb_path(name)
            found[serial] = Probe(serial=serial, usb_path=name,
                                  tty=os.path.join(self.dev_root, best[2]) if best else None,
                                  hub_location=loc, hub_port=port,
                                  product=_read(os.path.join(d, "product")))
        return found


# ----------------------------------------------------------------------------- OpenOCD
@dataclass
class RunResult:
    ok: bool
    rc: int
    output: str
    duration: float
    error: str | None = None


@dataclass
class HoldSession:
    kind: str
    proc: asyncio.subprocess.Process
    port: int
    started: float = field(default_factory=time.time)
    output: list = field(default_factory=list)


OPENOCD_ERRORS = [
    (re.compile(r"XDS110: failed to (connect|open)|No XDS110 found|unable to open", re.I),
     "XDS110 probe not found or busy (unplugged, unpowered, or used by another program)"),
    (re.compile(r"Error connecting DP|JTAG scan chain interrogation failed|"
                r"all ones|IR capture error", re.I),
     "JTAG connection to the CC26xx failed (check RESET/TMS/TCK/TDO/TDI jumpers; the image "
     "may have disabled JTAG in CCFG)"),
    (re.compile(r"Verify Failed|checksum mismatch|verify_image.*failed|diff \d+ address", re.I),
     "verification failed: flash contents differ from the image"),
    (re.compile(r"Programming Failed|failed erasing sectors|flash write failed", re.I),
     "flash programming failed"),
    (re.compile(r"couldn't open|Couldn't open", re.I), "OpenOCD could not open the image file"),
]


def explain(output: str) -> str:
    for rx, msg in OPENOCD_ERRORS:
        if rx.search(output):
            return msg
    tail = [line for line in output.strip().splitlines() if "Error" in line]
    return tail[-1].strip() if tail else "OpenOCD failed (see gateway log)"


class OpenOCD:
    def __init__(self, binary: str = "openocd", adapter_speed: int | None = None,
                 reset_method: str = "vectreset", extra_search: str = ""):
        self.binary = binary
        self.adapter_speed = adapter_speed
        self.reset_method = reset_method
        self.extra_search = extra_search
        self.version = self._version()
        self.serial_cmd = "adapter serial" if self.version >= (0, 12, 0) else "xds110 serial"
        self.holds: dict[int, HoldSession] = {}

    def _version(self) -> tuple[int, int, int]:
        import subprocess
        try:
            out = subprocess.run([self.binary, "--version"], capture_output=True, text=True,
                                 timeout=10)
            m = re.search(r"Open On-Chip Debugger (\d+)\.(\d+)\.(\d+)", out.stdout + out.stderr)
            if m:
                return tuple(int(x) for x in m.groups())  # type: ignore[return-value]
        except (OSError, subprocess.SubprocessError):
            pass
        return (0, 0, 0)

    @property
    def version_str(self) -> str:
        return ".".join(map(str, self.version))

    def base_args(self, serial: str, profile: dict, tcl_port: int | None = None) -> list[str]:
        args = [self.binary]
        if self.extra_search:
            args += ["-s", self.extra_search]
        args += ["-f", profile["openocd_cfg"], "-c", f"{self.serial_cmd} {serial}"]
        if self.adapter_speed:
            args += ["-c", f"adapter speed {self.adapter_speed}"]
        args += ["-c", "gdb_port disabled", "-c", "telnet_port disabled",
                 "-c", f"tcl_port {tcl_port}" if tcl_port else "tcl_port disabled"]
        return args

    def reset_cmds(self, profile: dict) -> list[str]:
        if self.reset_method == "sysreset":
            # Full system reset via RESETCTL.SYSRESET; the debug link drops with it.
            return [f"catch {{{profile['sysreset']}}}", "sleep 50"]
        return ["reset run"]

    async def run(self, serial: str, profile: dict, cmds: list[str], timeout: float,
                  on_line=None) -> RunResult:
        args = self.base_args(serial, profile)
        for c in cmds:
            args += ["-c", c]
        t0 = time.time()
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL)
        lines: list[str] = []

        async def pump():
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip()
                lines.append(line)
                if on_line:
                    on_line(line)

        try:
            await asyncio.wait_for(asyncio.gather(pump(), proc.wait()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            out = "\n".join(lines)
            return RunResult(False, -9, out, time.time() - t0, f"OpenOCD timed out after {timeout:.0f} s")
        out = "\n".join(lines)
        ok = proc.returncode == 0
        return RunResult(ok, proc.returncode or 0, out, time.time() - t0,
                         None if ok else explain(out))

    # -- operations ------------------------------------------------------------------
    @staticmethod
    def _image_arg(path: str, fmt: str) -> str:
        return f"{{{path}}} 0x00000000" if fmt == "bin" else f"{{{path}}}"

    async def program(self, serial: str, profile: dict, path: str, fmt: str, verify: bool,
                      reset: bool, erase_all: bool, timeout: float, on_line=None) -> RunResult:
        cmds = []
        if erase_all:
            cmds += ["init", "reset halt", "flash erase_sector 0 0 last"]
        img = f"{{{path}}}"
        opts = " ".join(x for x in ("verify" if verify else "",
                                     "reset" if reset and self.reset_method == "vectreset" else "",
                                     "exit") if x)
        cmds.append(f"program {img} {opts}" + (" 0x00000000" if fmt == "bin" else ""))
        res = await self.run(serial, profile, cmds, timeout, on_line)
        if res.ok and reset and self.reset_method != "vectreset":
            r2 = await self.reset(serial, profile, 30)
            res.output += "\n" + r2.output
            res.ok, res.error = r2.ok, r2.error
        return res

    async def verify(self, serial: str, profile: dict, path: str, fmt: str, timeout: float) -> RunResult:
        img = self._image_arg(path, fmt) + (" bin" if fmt == "bin" else "")
        res = await self.run(serial, profile, ["init", f"verify_image {img}", "shutdown"], timeout)
        if res.ok and not re.search(r"verified \d+ bytes", res.output):
            res.ok, res.error = False, "verify_image did not report success"
        return res

    async def reset(self, serial: str, profile: dict, timeout: float) -> RunResult:
        return await self.run(serial, profile, ["init", *self.reset_cmds(profile), "shutdown"],
                              timeout)

    async def erase(self, serial: str, profile: dict, timeout: float) -> RunResult:
        return await self.run(serial, profile, ["init", "reset halt", "flash erase_sector 0 0 last",
                                                "shutdown"], timeout)

    async def read_words(self, serial: str, profile: dict, addr: int, count: int,
                         timeout: float) -> tuple[RunResult, list[int]]:
        res = await self.run(serial, profile, ["init", f"mdw 0x{addr:08x} {count}", "shutdown"],
                             timeout)
        words: list[int] = []
        m = re.search(rf"0x{addr:08x}:\s*((?:[0-9a-fA-F]{{8}}\s*){{{count}}})", res.output)
        if m:
            words = [int(w, 16) for w in m.group(1).split()]
        elif res.ok:
            res.ok, res.error = False, "could not parse OpenOCD memory dump"
        return res, words

    # -- hold sessions (halt / reset hold) ---------------------------------------------------
    @staticmethod
    def _free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    async def tcl(self, port: int, cmd: str, timeout: float = 10.0) -> str:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
        try:
            writer.write(cmd.encode() + b"\x1a")
            await writer.drain()
            data = await asyncio.wait_for(reader.readuntil(b"\x1a"), timeout)
            return data[:-1].decode("utf-8", "replace")
        finally:
            writer.close()

    async def start_hold(self, node: int, serial: str, profile: dict, kind: str,
                         timeout: float = 20.0) -> RunResult:
        port = self._free_port()
        first = "halt" if kind == "halt" else "adapter assert srst"
        args = self.base_args(serial, profile, tcl_port=port) + ["-c", "init", "-c", first]
        t0 = time.time()
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL)
        sess = HoldSession(kind, proc, port)

        async def pump():
            assert proc.stdout
            async for raw in proc.stdout:
                sess.output.append(raw.decode("utf-8", "replace").rstrip())
                del sess.output[:-200]

        asyncio.ensure_future(pump())
        deadline = t0 + timeout
        while time.time() < deadline:
            if proc.returncode is not None:
                out = "\n".join(sess.output)
                return RunResult(False, proc.returncode, out, time.time() - t0, explain(out))
            try:
                state = (await self.tcl(port, "[target current] curstate", 3)).strip()
                if kind == "reset_hold" or state == "halted":
                    self.holds[node] = sess
                    return RunResult(True, 0, "\n".join(sess.output), time.time() - t0)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                pass
            await asyncio.sleep(0.2)
        proc.kill()
        await proc.wait()
        return RunResult(False, -9, "\n".join(sess.output), time.time() - t0,
                         f"{kind} session did not come up within {timeout:.0f} s")

    async def end_hold(self, node: int, release: bool, profile: dict | None = None) -> RunResult:
        sess = self.holds.pop(node, None)
        t0 = time.time()
        if not sess:
            return RunResult(False, 1, "", 0.0, "no active halt/reset-hold session for this node")
        out = ""
        ok = True
        if sess.proc.returncode is None:
            if release:
                try:
                    if sess.kind == "halt":
                        out = await self.tcl(sess.port, "resume")
                    else:
                        out = await self.tcl(sess.port, "adapter deassert srst")
                        out += await self.tcl(sess.port, "reset run")
                    out += await self.tcl(sess.port, "[target current] curstate")
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
                    ok = False
                    out += f"\n{e!r}"
            try:
                await self.tcl(sess.port, "shutdown", 3)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                pass  # OpenOCD may close the socket before answering
        try:
            await asyncio.wait_for(sess.proc.wait(), 5)
        except asyncio.TimeoutError:
            sess.proc.kill()
            await sess.proc.wait()
        return RunResult(ok, 0 if ok else 1, out, time.time() - t0,
                         None if ok else "release command failed")


# --------------------------------------------------------------------------- uhubctl
class PowerSwitch:
    def __init__(self, binary: str = "uhubctl", use_sudo: bool = False, repeat: int = 1):
        self.binary = binary
        self.use_sudo = use_sudo
        self.repeat = repeat
        self.available = shutil.which(binary) is not None or os.path.exists(binary)

    async def set(self, location: str, port: int, action: str, timeout: float = 30) -> RunResult:
        if not location or port is None:
            return RunResult(False, 1, "", 0.0, "hub location/port of this node is unknown "
                             "(the probe must have been seen once)")
        args = ([ "sudo", "-n"] if self.use_sudo else []) + [
            self.binary, "-l", location, "-p", str(port), "-a", action]
        if action == "off" and self.repeat > 1:
            args += ["-r", str(self.repeat)]
        t0 = time.time()
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT)
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except FileNotFoundError:
            return RunResult(False, 127, "", 0.0, "uhubctl is not installed")
        except asyncio.TimeoutError:
            proc.kill()
            return RunResult(False, -9, "", time.time() - t0, "uhubctl timed out")
        out = out_b.decode("utf-8", "replace")
        ok = proc.returncode == 0 and "No compatible" not in out
        err = None if ok else ("hub does not support per-port power switching (see uhubctl "
                               "compatibility list)" if "No compatible" in out
                               else out.strip().splitlines()[-1] if out.strip() else "uhubctl failed")
        return RunResult(ok, proc.returncode or 0, out, time.time() - t0, err)

    def version(self) -> str:
        import subprocess
        try:
            return subprocess.run([self.binary, "-v"], capture_output=True, text=True,
                                  timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return "unavailable"
