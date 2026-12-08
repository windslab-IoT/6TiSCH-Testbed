"""Serial capture: one reader thread per node, line framing and local backup logs."""
from __future__ import annotations

import os
import threading
import time
from typing import Callable

import serial  # pyserial

MAX_LINE = 4096
PARTIAL_FLUSH_S = 1.0  # emit a line without newline after this idle time (shell prompts)


def clean(raw: bytes) -> str:
    text = raw.rstrip(b"\r").decode("utf-8", "replace")
    return "".join(c if c >= " " or c == "\t" else "?" for c in text)


class RotatingLog:
    """Size-rotated local copy of a node's serial output (survives central outages)."""

    def __init__(self, path: str, max_bytes: int = 20 * 2 ** 20, keep: int = 3):
        self.path, self.max_bytes, self.keep = path, max_bytes, keep
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")

    def write(self, ts: float, text: str) -> None:
        self.f.write(f"{ts:.6f}\t{text}\n")
        if self.f.tell() > self.max_bytes:
            self.f.close()
            for i in range(self.keep - 1, 0, -1):
                src = f"{self.path}.{i}"
                if os.path.exists(src):
                    os.replace(src, f"{self.path}.{i + 1}")
            os.replace(self.path, f"{self.path}.1")
            self.f = open(self.path, "a", encoding="utf-8")

    def flush(self) -> None:
        self.f.flush()

    def close(self) -> None:
        self.f.close()


class SerialReader(threading.Thread):
    """Reads a node UART and reports complete lines with their arrival time."""

    def __init__(self, node: int, path: str, baudrate: int,
                 on_lines: Callable[[int, list], None],
                 on_state: Callable[[int, bool, str | None], None],
                 backup: RotatingLog | None = None):
        super().__init__(name=f"serial-{node}", daemon=True)
        self.node, self.path, self.baudrate = node, path, baudrate
        self.on_lines, self.on_state, self.backup = on_lines, on_state, backup
        self.stop_evt = threading.Event()
        self.ser: serial.Serial | None = None
        self.write_lock = threading.Lock()

    def stop(self) -> None:
        self.stop_evt.set()

    def write_line(self, line: str) -> None:
        with self.write_lock:
            if not self.ser or not self.ser.is_open:
                raise IOError("serial port is not open")
            self.ser.write(line.encode("utf-8") + b"\n")
            self.ser.flush()

    def run(self) -> None:
        while not self.stop_evt.is_set():
            if not os.path.exists(self.path):
                self.stop_evt.wait(0.5)
                continue
            try:
                self.ser = serial.Serial(self.path, self.baudrate, timeout=0.1, exclusive=True)
            except (serial.SerialException, OSError) as e:
                self.on_state(self.node, False, str(e))
                self.stop_evt.wait(1.0)
                continue
            self.on_state(self.node, True, None)
            try:
                self._pump()
            except (serial.SerialException, OSError) as e:
                self.on_state(self.node, False, str(e))
            finally:
                with self.write_lock:
                    try:
                        self.ser.close()
                    except Exception:
                        pass
                    self.ser = None
                if self.backup:
                    self.backup.flush()
            self.stop_evt.wait(0.5)
        self.on_state(self.node, False, "stopped")

    def _pump(self) -> None:
        assert self.ser
        buf = b""
        first_ts = 0.0
        while not self.stop_evt.is_set():
            chunk = self.ser.read(4096)
            now = time.time()
            out = []
            if chunk:
                if not buf:
                    first_ts = now
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    out.append([self.node, round(first_ts, 6), clean(line)])
                    first_ts = now
                if len(buf) > MAX_LINE:
                    out.append([self.node, round(first_ts, 6), clean(buf)])
                    buf = b""
            elif buf and now - first_ts > PARTIAL_FLUSH_S:
                out.append([self.node, round(first_ts, 6), clean(buf)])
                buf = b""
            if out:
                if self.backup:
                    for _, ts, text in out:
                        self.backup.write(ts, text)
                    self.backup.flush()
                self.on_lines(self.node, out)
