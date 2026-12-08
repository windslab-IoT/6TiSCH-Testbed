# WiNDS LAB

## Website : <https://tischlab-central.onrender.com/deploy>

Remote testbed management for TI LaunchPads over 6TiSCH networks. Reserve nodes, flash firmware, monitor serial output, and run scheduled experiments via web UI, REST API, or CLI.

![Node wall: 40 LaunchPads as a gateway × hub-port grid with live state, owner and firmware](https://raw.githubusercontent.com/windslab-IoT/6TiSCH-Testbed/main/docs/img/node-wall.png)

## Quick Start

**Try without hardware:**
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r central/requirements.txt -r gateway/requirements.txt
python3 sim/demo_lab.py --port 8080
```
Open http://127.0.0.1:8080 | Login: `admin` / `admin-demo-pw`

**Run tests:**
```bash
pip install pytest && python3 -m pytest tests/
```

**Deploy on hardware:**
See [`docs/GUIDE.md`](docs/GUIDE.md) for installation on Ubuntu + Raspberry Pi.

## Features

- Reserve nodes in shared calendar
- Upload & flash Contiki-NG images (ELF, HEX, BIN)
- Monitor live serial output & send shell commands
- Parallel flashing with per-node firmware variants
- Schedule experiments with failure injection
- Archive experiment data with logs & manifests

## Directory Layout

| Path | Purpose |
|------|---------|
| `central/` | FastAPI server, web UI, REST API |
| `gateway/` | Raspberry Pi agent (OpenOCD, serial capture) |
| `firmware/` | Reference 6TiSCH app & prebuilt images |
| `cli/` | Command-line client |
| `sim/` | Hardware emulator for testing |
| `tests/` | 26 end-to-end & unit tests |
| `docs/` | Design, installation, troubleshooting |

## License

BSD 3-Clause. See [`LICENSE`](LICENSE).
