"""Firmware image inspection for TI CC13xx/CC26xx (ELF, Intel HEX, raw BIN).

The inspector rebuilds the flash contents of an uploaded image, finds the
Customer Configuration (CCFG) block in the last 88 bytes of flash, identifies
the chip family from its position and decodes the fields that decide whether
the image is safe to deploy on a remotely managed node:

* CCFG_TAP_DAP_0.CPU_DAP_ENABLE must be 0xC5, otherwise the boot ROM closes the
  CPU debug port and the testbed could no longer reprogram or reset the node
  over JTAG.
* IMAGE_VALID_CONF must point at a valid vector table, otherwise the boot ROM
  will not start the application.

Register offsets and bit fields follow TI driverlib inc/hw_ccfg.h for CC26x0
(cc26xxware) and CC13x2/CC26x2 (SimpleLink SDK), as shipped with Contiki-NG.
"""
from __future__ import annotations

import hashlib
import struct

CCFG_SIZE = 0x58
CCFG_FIELDS = [
    "EXT_LF_CLK", "MODE_CONF_1", "SIZE_AND_DIS_FLAGS", "MODE_CONF", "VOLT_LOAD_0",
    "VOLT_LOAD_1", "RTC_OFFSET", "FREQ_OFFSET", "IEEE_MAC_0", "IEEE_MAC_1",
    "IEEE_BLE_0", "IEEE_BLE_1", "BL_CONFIG", "ERASE_CONF", "CCFG_TI_OPTIONS",
    "CCFG_TAP_DAP_0", "CCFG_TAP_DAP_1", "IMAGE_VALID_CONF", "CCFG_PROT_31_0",
    "CCFG_PROT_63_32", "CCFG_PROT_95_64", "CCFG_PROT_127_96",
]
assert len(CCFG_FIELDS) * 4 == CCFG_SIZE

# flash size -> (family, SRAM size, description)
FLASH_LAYOUTS = {
    0x20000: ("cc26x0", 0x5000, "CC26x0 / CC13x0 / CC2640R2, 128 KB flash"),
    0x58000: ("cc26x2", 0x14000, "CC26x2 / CC13x2, 352 KB flash"),
    0xB0000: ("cc26x2x7", 0x24000, "CC26x2x7 / CC13x2x7, 704 KB flash"),
}
SRAM_BASE = 0x20000000
ENABLED = 0xC5


class ImageError(ValueError):
    pass


class MemImage:
    """Sparse memory image built from (address, bytes) segments.

    Later segments win where segments overlap, as when programming flash."""

    def __init__(self) -> None:
        self.segs: list[tuple[int, bytearray]] = []

    def add(self, addr: int, data: bytes) -> None:
        if not data:
            return
        if self.segs:
            last_addr, last = self.segs[-1]
            if last_addr + len(last) == addr:  # contiguous (typical for HEX records)
                last.extend(data)
                return
        self.segs.append((addr, bytearray(data)))

    def read(self, addr: int, n: int) -> bytes | None:
        buf, covered = bytearray(n), bytearray(n)
        for a, d in self.segs:
            lo, hi = max(a, addr), min(a + len(d), addr + n)
            if lo < hi:
                buf[lo - addr:hi - addr] = d[lo - a:hi - a]
                covered[lo - addr:hi - addr] = b"\x01" * (hi - lo)
        return bytes(buf) if all(covered) else None

    @property
    def lowest(self) -> int:
        return min(a for a, _ in self.segs) if self.segs else 0

    @property
    def highest(self) -> int:
        return max(a + len(d) for a, d in self.segs) if self.segs else 0

    def __len__(self) -> int:
        """Number of distinct bytes covered."""
        total, cur_lo, cur_hi = 0, None, None
        for a, d in sorted(self.segs, key=lambda s: s[0]):
            lo, hi = a, a + len(d)
            if cur_hi is None or lo > cur_hi:
                if cur_hi is not None:
                    total += cur_hi - cur_lo
                cur_lo, cur_hi = lo, hi
            else:
                cur_hi = max(cur_hi, hi)
        if cur_hi is not None:
            total += cur_hi - cur_lo
        return total


def _parse_elf(data: bytes) -> tuple[MemImage, int]:
    if len(data) < 52 or data[4] != 1 or data[5] != 1:
        raise ImageError("only 32-bit little-endian ELF files are supported")
    e_machine = struct.unpack_from("<H", data, 18)[0]
    if e_machine != 40:
        raise ImageError(f"ELF machine {e_machine} is not ARM (40)")
    e_entry, e_phoff = struct.unpack_from("<II", data, 24)
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 42)
    img = MemImage()
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, p_offset, _vaddr, p_paddr, p_filesz = struct.unpack_from("<IIIII", data, off)
        if p_type != 1 or p_filesz == 0:  # PT_LOAD with file contents only
            continue
        if p_offset + p_filesz > len(data):
            raise ImageError("truncated ELF program segment")
        img.add(p_paddr, data[p_offset:p_offset + p_filesz])
    return img, e_entry


def _parse_ihex(text: str) -> MemImage:
    img = MemImage()
    base = 0
    seen_eof = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ImageError(f"Intel HEX line {lineno}: missing ':'")
        try:
            rec = bytes.fromhex(line[1:])
        except ValueError:
            raise ImageError(f"Intel HEX line {lineno}: invalid hex digits") from None
        if len(rec) < 5 or len(rec) != rec[0] + 5:
            raise ImageError(f"Intel HEX line {lineno}: bad record length")
        if sum(rec) & 0xFF:
            raise ImageError(f"Intel HEX line {lineno}: checksum error")
        count, addr, rtype = rec[0], (rec[1] << 8) | rec[2], rec[3]
        payload = rec[4:4 + count]
        if rtype == 0:
            img.add(base + addr, payload)
        elif rtype == 1:
            seen_eof = True
            break
        elif rtype == 2:
            base = ((payload[0] << 8) | payload[1]) << 4
        elif rtype == 4:
            base = ((payload[0] << 8) | payload[1]) << 16
        elif rtype in (3, 5):
            pass  # start address records
        else:
            raise ImageError(f"Intel HEX line {lineno}: unknown record type {rtype}")
    if not seen_eof:
        raise ImageError("Intel HEX file has no end-of-file record")
    return img


def detect_format(data: bytes, filename: str = "") -> str:
    if data[:4] == b"\x7fELF":
        return "elf"
    head = data[:64].lstrip()
    if head[:1] == b":" and all(c in b"0123456789abcdefABCDEF:\r\n" for c in head[:64]):
        return "ihex"
    if filename.lower().endswith((".hex", ".ihex")):
        return "ihex"
    return "bin"


def decode_ccfg(words: dict[str, int], flash_size: int, family: str) -> tuple[dict, list, list]:
    errors: list[str] = []
    warnings: list[str] = []
    cpu_dap = (words["CCFG_TAP_DAP_0"] >> 16) & 0xFF
    bl = words["BL_CONFIG"]
    erase = words["ERASE_CONF"]
    image_valid = words["IMAGE_VALID_CONF"]
    prot = [words[k] for k in ("CCFG_PROT_31_0", "CCFG_PROT_63_32", "CCFG_PROT_95_64",
                               "CCFG_PROT_127_96")]
    decoded = {
        "cpu_dap_enabled": cpu_dap == ENABLED,
        "cpu_dap_enable_value": f"0x{cpu_dap:02X}",
        "rom_bootloader_enabled": ((bl >> 24) & 0xFF) == ENABLED,
        "bootloader_backdoor_enabled": (bl & 0xFF) == ENABLED,
        "bootloader_backdoor_pin": (bl >> 8) & 0xFF,
        "bootloader_backdoor_level": (bl >> 16) & 1,
        "chip_erase_enabled": bool(erase & 0x100),
        "bank_erase_enabled": bool(erase & 0x1),
        "ti_failure_analysis_enabled": (words["CCFG_TI_OPTIONS"] & 0xFF) == ENABLED,
        "image_valid_conf": f"0x{image_valid:08X}",
        "secondary_ieee_address": None,
        "write_protected_sectors": [],
        "raw": {k: f"0x{v:08X}" for k, v in words.items()},
    }
    if cpu_dap != ENABLED:
        errors.append(
            f"CCFG_TAP_DAP_0.CPU_DAP_ENABLE is 0x{cpu_dap:02X}, not 0xC5: the boot ROM would "
            "close the CPU debug port, so the testbed could not reprogram or reset this node "
            "over JTAG.")
    if family == "cc26x0":
        if image_valid != 0:
            errors.append(f"IMAGE_VALID_CONF is 0x{image_valid:08X}; CC26x0 boot ROM starts the "
                          "flash image only when it is 0x00000000.")
    else:
        if image_valid >= flash_size or image_valid & 0x3:
            errors.append(f"IMAGE_VALID_CONF 0x{image_valid:08X} is not a valid flash vector "
                          "table address; the boot ROM would not start the application.")
    if not decoded["chip_erase_enabled"]:
        warnings.append("ERASE_CONF disables chip erase; mass erase of this node will fail.")
    mac0, mac1 = words["IEEE_MAC_0"], words["IEEE_MAC_1"]
    if (mac0, mac1) != (0xFFFFFFFF, 0xFFFFFFFF):
        decoded["secondary_ieee_address"] = f"{mac1:08x}{mac0:08x}"
        warnings.append("CCFG sets a secondary IEEE address: every node flashed with this image "
                        "gets the same link-layer address unless the firmware overrides it.")
    sector = 0x1000 if family == "cc26x0" else 0x2000
    for word_idx, w in enumerate(prot):
        for bit in range(32):
            if not (w >> bit) & 1:
                s = word_idx * 32 + bit
                if s * sector < flash_size:
                    decoded["write_protected_sectors"].append(s)
    if decoded["write_protected_sectors"]:
        warnings.append("CCFG write-protects flash sectors "
                        f"{decoded['write_protected_sectors'][:8]}...; later reprogramming of "
                        "those sectors fails until a chip erase.")
    return decoded, errors, warnings


def inspect_image(data: bytes, filename: str = "") -> dict:
    """Return a JSON-serialisable report. Never raises for bad content."""
    report: dict = {
        "file_size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "format": None, "family": None, "flash_size": None, "layout": None,
        "flash_bytes": 0, "lowest": None, "highest": None, "entry": None,
        "vector_table": None, "ccfg": None, "errors": [], "warnings": [],
    }
    if not data:
        report["errors"].append("empty file")
        return report
    fmt = detect_format(data, filename)
    report["format"] = fmt
    entry = None
    try:
        if fmt == "elf":
            img, entry = _parse_elf(data)
        elif fmt == "ihex":
            img = _parse_ihex(data.decode("ascii", errors="strict"))
        else:
            img = MemImage()
            img.add(0, data)
    except (ImageError, UnicodeDecodeError, struct.error) as e:
        report["errors"].append(f"cannot parse {fmt} image: {e}")
        return report
    if len(img) == 0:
        report["errors"].append("image contains no loadable data")
        return report
    report.update(lowest=f"0x{img.lowest:08X}", highest=f"0x{img.highest:08X}",
                  flash_bytes=len(img), entry=f"0x{entry:08X}" if entry is not None else None)

    # Identify the layout by the CCFG block position (end of flash).
    candidates = [size for size in FLASH_LAYOUTS
                  if img.read(size - CCFG_SIZE, CCFG_SIZE) is not None]
    if not candidates:
        report["errors"].append(
            "no CCFG block found in the last 88 bytes of a 128/352/704 KB flash: the image "
            "lacks the .ccfg section (or is a partial .bin) and would not boot on a "
            "CC13xx/CC26xx device.")
        return report
    size = max(candidates)
    family, sram, label = FLASH_LAYOUTS[size]
    report.update(family=family, flash_size=size, layout=label)
    if img.highest > size or img.lowest < 0:
        report["errors"].append(f"image data ends at 0x{img.highest:X}, beyond the "
                                f"0x{size:X}-byte flash")
    raw = img.read(size - CCFG_SIZE, CCFG_SIZE)
    words = dict(zip(CCFG_FIELDS, struct.unpack("<22I", raw)))
    decoded, errs, warns = decode_ccfg(words, size, family)
    report["ccfg"] = decoded
    report["errors"] += errs
    report["warnings"] += warns

    # Vector table sanity (initial stack pointer and reset handler)
    vt_addr = int(decoded["image_valid_conf"], 16) if family != "cc26x0" else 0
    vt = img.read(vt_addr, 8)
    if vt is None:
        report["errors"].append(f"no vector table at 0x{vt_addr:08X}")
    else:
        sp, reset = struct.unpack("<II", vt)
        report["vector_table"] = {"address": f"0x{vt_addr:08X}", "initial_sp": f"0x{sp:08X}",
                                  "reset_handler": f"0x{reset:08X}"}
        if not (SRAM_BASE < sp <= SRAM_BASE + sram):
            report["warnings"].append(
                f"initial stack pointer 0x{sp:08X} is outside the {sram // 1024} KB SRAM of "
                f"{family}; check the target the image was built for.")
        if not (reset & 1) or (reset & ~1) >= size:
            report["errors"].append(f"reset handler 0x{reset:08X} is not a Thumb address in flash")
    return report


def compatible(report: dict, board_family: str) -> bool:
    return not report.get("errors") and report.get("family") == board_family
