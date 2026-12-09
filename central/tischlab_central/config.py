"""Central node configuration (INI file + environment overrides)."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field

DEFAULT_CONFIG = "/etc/tischlab/central.ini"

# Board profiles known to the central node. The gateway holds the matching
# OpenOCD details; the central node only needs the chip family for firmware
# validation and a human-readable name.
BOARDS = {
    "cc2650-launchpad": {
        "name": "LAUNCHXL-CC2650 (CC2650, 128 KB flash)",
        "family": "cc26x0",
        "contiki": "TARGET=cc26x0-cc13x0 BOARD=launchpad/cc2650",
    },
    "cc26x2r1-launchpad": {
        "name": "LAUNCHXL-CC26X2R1 (CC2652R1, 352 KB flash)",
        "family": "cc26x2",
        "contiki": "TARGET=simplelink BOARD=launchpad/cc26x2r1",
    },
}


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8443
    tls_cert: str = ""
    tls_key: str = ""
    data_dir: str = field(default_factory=lambda: os.environ.get("TISCHLAB_DATA_DIR", "/var/lib/tischlab" if os.path.exists("/var/lib") else "/tmp/tischlab"))
    static_dir: str = field(default_factory=lambda: os.path.join(os.path.dirname(__file__), "static"))
    session_hours: float = 12.0
    # Lab code that lets people create their own (researcher) account; empty = self-registration off
    registration_code: str = ""
    # true = anyone who can reach the portal may create a researcher account (no code needed)
    registration_open: bool = False
    max_reservation_hours: float = 72.0
    max_firmware_mb: float = 32.0
    # What to do with nodes when a reservation ends: none | erase | power_off
    release_action: str = "none"
    # Lines kept in memory per node for the "recent log" view
    log_ring: int = 2000
    # Seconds; a gateway that sends nothing for this long is dropped
    gateway_idle_timeout: float = 45.0
    # Per-action timeouts (seconds)
    timeouts: dict = field(default_factory=lambda: {
        "flash": 240, "verify": 90, "erase": 120, "reset": 45, "halt": 45,
        "resume": 45, "reset_hold": 45, "reset_release": 45, "power_off": 45,
        "power_on": 60, "power_cycle": 90, "read_eui64": 45,
        "serial_write": 10, "sysinfo": 20,
    })
    admin_password: str = ""  # only used to seed the first admin account
    cookie_secure: bool = True

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "tischlab.sqlite3")

    def dir(self, *parts: str) -> str:
        """Return a directory under data_dir, creating it if needed."""
        p = os.path.join(self.data_dir, *parts)
        os.makedirs(p, exist_ok=True)
        return p


def load_settings(path: str | None = None) -> Settings:
    s = Settings()
    path = path or os.environ.get("TISCHLAB_CONFIG", DEFAULT_CONFIG)
    cp = configparser.ConfigParser()
    if path and os.path.exists(path):
        cp.read(path)
        sv = cp["server"] if cp.has_section("server") else {}
        s.host = sv.get("host", s.host)
        s.port = int(sv.get("port", s.port))
        s.tls_cert = sv.get("tls_cert", s.tls_cert)
        s.tls_key = sv.get("tls_key", s.tls_key)
        s.data_dir = sv.get("data_dir", s.data_dir)
        if cp.has_section("policy"):
            pv = cp["policy"]
            s.max_reservation_hours = float(pv.get("max_reservation_hours", s.max_reservation_hours))
            s.release_action = pv.get("release_action", s.release_action)
            s.max_firmware_mb = float(pv.get("max_firmware_mb", s.max_firmware_mb))
        if cp.has_section("security"):
            sec = cp["security"]
            s.session_hours = float(sec.get("session_hours", s.session_hours))
            s.registration_code = sec.get("registration_code", s.registration_code).strip()
            s.registration_open = sec.get("registration_open", "false").strip().lower() in ("1", "true", "yes", "on")
            s.cookie_secure = sec.get("cookie_secure", "auto") != "false"
        if cp.has_section("timeouts"):
            for k, v in cp["timeouts"].items():
                s.timeouts[k] = float(v)
    s.data_dir = os.environ.get("TISCHLAB_DATA_DIR", s.data_dir)
    s.port = int(os.environ.get("TISCHLAB_PORT", s.port))
    s.host = os.environ.get("TISCHLAB_HOST", s.host)
    s.admin_password = os.environ.get("TISCHLAB_ADMIN_PASSWORD", "")
    s.registration_code = os.environ.get("TISCHLAB_REGISTRATION_CODE", s.registration_code).strip()
    s.registration_open = os.environ.get("TISCHLAB_REGISTRATION_OPEN", "").lower() in ("1", "true", "yes", "on") or s.registration_open
    if not s.tls_cert:
        # Without TLS the session cookie cannot carry the Secure flag
        s.cookie_secure = False
    if s.release_action not in ("none", "erase", "power_off"):
        raise ValueError("policy.release_action must be none, erase or power_off")
    os.makedirs(s.data_dir, exist_ok=True)
    return s
