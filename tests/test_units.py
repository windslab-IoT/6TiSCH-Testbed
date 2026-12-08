"""Fast unit tests: firmware inspection, experiment specification, sysfs discovery,
serial framing and the analysis tool's helpers. No network, no hardware.

    pytest -q tests/test_units.py
"""
from __future__ import annotations

import os
import struct
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, d) for d in ("central", "gateway", "analysis")]
FW = os.path.join(REPO, "firmware", "prebuilt")

from tischlab_central.experiments import SpecError, expand_random_failures, parse_time  # noqa: E402
from tischlab_central.firmware import CCFG_SIZE, _parse_elf, inspect_image  # noqa: E402
from tischlab_gateway.hardware import ProbeScanner, split_usb_path  # noqa: E402
from tischlab_gateway.serialio import clean  # noqa: E402


def elf(name: str) -> bytes:
    return open(os.path.join(FW, name), "rb").read()


def to_bin(data: bytes) -> bytearray:
    img, _ = _parse_elf(data)
    buf = bytearray(b"\xff" * img.highest)
    for a, d in img.segs:
        buf[a:a + len(d)] = d
    return buf


@pytest.mark.parametrize("name,family,size", [
    ("tb-collect-node-cc2650.elf", "cc26x0", 0x20000),
    ("tb-collect-root-cc2650.elf", "cc26x0", 0x20000),
    ("tb-collect-node-cc26x2r1.elf", "cc26x2", 0x58000),
    ("tb-collect-root-cc26x2r1.elf", "cc26x2", 0x58000),
])
def test_prebuilt_images_pass_inspection(name, family, size):
    r = inspect_image(elf(name), name)
    assert r["format"] == "elf" and r["family"] == family and r["flash_size"] == size
    assert r["errors"] == [] and r["ccfg"]["cpu_dap_enabled"]
    assert r["vector_table"]["initial_sp"] == f"0x{0x20000000 + (0x5000 if family == 'cc26x0' else 0x14000):08X}"


def test_bin_and_hex_equivalent_to_elf():
    data = elf("tb-collect-node-cc2650.elf")
    b = to_bin(data)
    rb = inspect_image(bytes(b), "x.bin")
    assert rb["format"] == "bin" and rb["family"] == "cc26x0" and rb["errors"] == []
    img, _ = _parse_elf(data)
    lines = []
    for a, d in img.segs:
        for off in range(0, len(d), 16):
            addr, chunk = a + off, d[off:off + 16]
            if off == 0 or (addr & 0xFFFF) < 16:
                rec = bytes([2, 0, 0, 4, addr >> 24, (addr >> 16) & 0xFF])
                lines.append(":" + (rec + bytes([-sum(rec) & 0xFF])).hex())
            rec = bytes([len(chunk), (addr >> 8) & 0xFF, addr & 0xFF, 0]) + chunk
            lines.append(":" + (rec + bytes([-sum(rec) & 0xFF])).hex())
    lines.append(":00000001FF")
    rh = inspect_image("\n".join(lines).encode(), "x.hex")
    assert rh["format"] == "ihex" and rh["errors"] == [] and rh["ccfg"]["raw"] == rb["ccfg"]["raw"]


def test_jtag_disabled_image_is_rejected():
    b = to_bin(elf("tb-collect-node-cc26x2r1.elf"))
    off = 0x58000 - CCFG_SIZE + 15 * 4
    struct.pack_into("<I", b, off, struct.unpack_from("<I", b, off)[0] & ~0x00FF0000)
    r = inspect_image(bytes(b), "locked.bin")
    assert any("CPU_DAP_ENABLE" in e for e in r["errors"])


def test_invalid_image_valid_conf_is_rejected():
    b = to_bin(elf("tb-collect-node-cc2650.elf"))
    struct.pack_into("<I", b, 0x20000 - CCFG_SIZE + 17 * 4, 0xFFFFFFFF)
    r = inspect_image(bytes(b), "x.bin")
    assert any("IMAGE_VALID_CONF" in e for e in r["errors"])


def test_garbage_truncated_and_bad_hex():
    assert inspect_image(b"", "x")["errors"]
    assert "no CCFG" in " ".join(inspect_image(os.urandom(4096), "x.bin")["errors"])
    assert "checksum" in " ".join(inspect_image(b":0400000001020304FF\n:00000001FF\n", "x.hex")["errors"])


def test_random_failures_expansion_is_deterministic():
    ev = {"at": 100, "args": {"count": 3, "mode": "power", "duration": 30, "seed": 5, "window": [100, 200],
                              "exclude": [1]}}
    a = expand_random_failures(ev, list(range(1, 41)))
    b = expand_random_failures(ev, list(range(1, 41)))
    assert a == b and len(a) == 6
    assert {e["action"] for e in a} == {"power_off", "power_on"}
    assert all(1 not in e["nodes"] for e in a)
    with pytest.raises(SpecError):
        expand_random_failures({"at": 0, "args": {"count": 1}}, [1, 2])  # no seed


def test_parse_time():
    assert parse_time(None) is None and parse_time("asap") is None
    assert parse_time(1700000000) == 1700000000.0
    assert parse_time("2026-01-01T00:00:00Z") == 1767225600.0
    with pytest.raises(SpecError):
        parse_time("tomorrow")


def test_usb_path_split():
    assert split_usb_path("1-1.3") == ("1-1", 3)
    assert split_usb_path("3-2") == ("3", 2)
    assert split_usb_path("2-1.4.7") == ("2-1.4", 7)


def test_sysfs_discovery_prefers_application_uart(tmp_path):
    d = tmp_path / "sys/bus/usb/devices/1-1.2"
    d.mkdir(parents=True)
    for k, v in (("idVendor", "0451"), ("idProduct", "bef3"), ("serial", "L1100ABC"), ("product", "XDS110")):
        (d / k).write_text(v + "\n")
    for intf, num, label, tty in ((":1.3", "03", "XDS110 Class Auxiliary Data Port", "ttyACM1"),
                                  (":1.0", "00", "XDS110 Class Application/User UART", "ttyACM0")):
        i = d / ("1-1.2" + intf)
        (i / "tty" / tty).mkdir(parents=True)
        (i / "bInterfaceNumber").write_text(num)
        (i / "interface").write_text(label)
    probes = ProbeScanner(str(tmp_path / "sys"), "/dev").scan()
    p = probes["L1100ABC"]
    assert p.tty == "/dev/ttyACM0" and (p.hub_location, p.hub_port) == ("1-1", 2)


def test_serial_line_cleaning():
    assert clean(b"TB:TX seq=1\r") == "TB:TX seq=1"
    assert clean(b"a\x1b[0mb\x00") == "a?[0mb?"
    assert clean(b"\xff\xfeok") == "��ok"


def test_analysis_helpers():
    import analyze
    assert analyze.u32_delta(0xFFFFFFF0, 0x10) == 0x20
    assert analyze.pct([1, 2, 3, 4], 0.5) == 2.5
    recs = list(analyze.parse_records(["1.5\tTB:RX src=3 seq=7 lat_slots=12 hops=2",
                                       "2.0\t[INFO: App] hello", "x\tTB:TX seq=1"]))
    assert recs == [(1.5, "RX", {"src": "3", "seq": "7", "lat_slots": "12", "hops": "2"})]
