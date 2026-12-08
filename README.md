# WiNDS LAB

TiSCHLab turns a lab bench of TI LaunchPads into a remotely operated 6TiSCH testbed, following the
architecture of [FIT IoT-LAB](https://www.iot-lab.info/): one Ubuntu PC is the central node, eight
Raspberry Pi 5 boards are gateways, and each gateway drives five CC2650 or CC2652 LaunchPads through a
powered USB hub with per-port power switching.

![Node wall: 40 LaunchPads as a gateway × hub-port grid with live state, owner and firmware](docs/img/node-wall.png)

Researchers work from a web UI, a REST API or the `tbctl` command-line client. They can:

- reserve nodes in a shared calendar;
- upload Contiki-NG images (ELF, Intel HEX or BIN). Images that would lock the debug port or target the
  wrong chip are rejected;
- flash all nodes or a selection in parallel, with a different image per node or board type and
  read-back verification (on by default);
- verify, erase, reset, halt and resume nodes, hold a node in reset, switch its USB power and read its EUI-64;
- watch every node's serial output live and send lines to the Contiki-NG shell;
- schedule experiments that flash, start all nodes at one synchronised t0, inject failures at planned
  or seeded random times, stop and archive. The archive is a checksummed bundle holding the manifest,
  event log, serial logs and the exact firmware images.

**Documentation:** [`docs/GUIDE.md`](docs/GUIDE.md) covers the design, bill of materials, installation,
usage, Contiki-NG integration, testing, verification status and troubleshooting.

## Repository layout

| Path | Contents |
| --- | --- |
| `central/` | Central server (FastAPI + SQLite): web UI, REST API, users and tokens, reservations, experiment scheduler, log store, bundles |
| `gateway/` | Gateway agent for the Raspberry Pi: XDS110 discovery, OpenOCD, uhubctl, serial capture; hardware self-test |
| `firmware/` | Reference 6TiSCH application `tb-6tisch-collect`, build script, prebuilt images ([`firmware/README.md`](firmware/README.md)) |
| `deploy/` | Installers, systemd units, udev rules, network setup, XDS110 provisioning |
| `cli/tbctl.py` | Command-line client (Python standard library only) |
| `analysis/analyze.py` | PDR, latency, join and recovery times, radio duty cycle from a bundle |
| `examples/` | Example experiment specification |
| `sim/` | Hardware emulator (virtual sysfs, pseudo-terminals, mock OpenOCD and uhubctl) and a one-command demo lab |
| `tests/` | 12 end-to-end and 14 unit tests |
| `docs/` | Full guide and diagrams |

## Try it without hardware

The demo lab runs the real central server and eight real gateway agents on one Linux computer, against
40 emulated LaunchPads.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r central/requirements.txt -r gateway/requirements.txt
python3 sim/demo_lab.py --port 8080
```

Open <http://127.0.0.1:8080> and sign in as `admin` / `admin-demo-pw`. Upload the images from
`firmware/prebuilt/`, create a researcher account under Administration, and try the node wall, live logs
and experiments.

## Run the tests

```bash
pip install pytest
python3 -m pytest tests/
```

All 26 tests pass on Python 3.10, 3.11 and 3.13 in about a minute. The end-to-end tests start the
central server with TLS, eight gateway agents and 40 emulated LaunchPads, then exercise every function:
flashing with injected failures, access control, power and reset control, live logs, a failure-injection
experiment, bundle checksums, analysis and gateway reconnection.

## Install on the testbed

The guide has the full procedure. In short:

1. **Central node** (Ubuntu 22.04 or 24.04, with a second network interface facing the testbed switch):

   ```bash
   sudo deploy/central/install_central.sh --testbed-if <interface> --campus-name <host name> --dhcp --nat
   ```

   Then open `https://<host name>:8443/` and sign in as `admin` with the password in
   `/var/lib/tischlab/initial-admin-password.txt`.
2. **Gateways**: image eight microSD cards with Raspberry Pi OS Lite 64-bit (Bookworm), hostnames
   `gateway01` to `gateway08`, user `pi`, SSH key login. From the central node:

   ```bash
   deploy/gateway/deploy_all.sh --count 8 --user pi --host-pattern 'gateway%02d.local'
   ```

3. **LaunchPads**: update each XDS110's firmware and make the probe serials unique
   (`deploy/provisioning/xds110_update.sh`). Plug node N into gateway ⌈N/5⌉, hub port ((N − 1) mod 5) + 1,
   and assign it under Administration → Unassigned probes.
4. **Acceptance**: run the hardware self-test on every gateway, then the one-hour testbed acceptance run
   (guide, Testing procedures).

Extra equipment: eight powered USB hubs with per-port power switching, one 5-port gigabit switch and one
USB gigabit Ethernet adapter (guide, Hardware design).

## Run an experiment from the command line

```bash
python3 cli/tbctl.py config --url https://<host name>:8443 --token tla_... --ca-file central.crt
python3 cli/tbctl.py firmware upload firmware/prebuilt/tb-collect-node-cc2650.elf \
        --name tb-collect-node-cc2650 --meta firmware/prebuilt/tb-collect-node-cc2650.json
python3 cli/tbctl.py firmware list            # note the image IDs
# edit the firmware IDs (and start time) in examples/failure-recovery.json, then:
python3 cli/tbctl.py submit examples/failure-recovery.json --wait --download
python3 analysis/analyze.py experiment-00001.zip --slot-ms 10.0098
```

API tokens are created in the web UI under Account. The REST API is documented interactively at
`https://<host name>:8443/api/docs`. In the web UI the finished run looks like this, with its data bundle
one click away:

![Finished experiment: run details, serial lines per node, and the timeline with planned and executed times of each step](docs/img/experiment.png)

## What is verified, and what needs the hardware

Verified in software:

- the central server, web UI, scheduler, data bundles, analysis tool and CLI, through the test suite;
- the gateway agent, against emulated hardware with the command syntax of OpenOCD 0.12.0 and uhubctl 2.5.0;
- both installers, run on Ubuntu 24.04 with systemd and udev stubbed;
- the reference firmware: it builds for both boards with Contiki-NG v5.2 and GCC 10.3.1, and rebuilding
  reproduces `firmware/prebuilt/` bit for bit.

Needs the physical testbed (hardware self-test and acceptance run in the guide):

- JTAG flashing, verification and reset through the XDS110, including five parallel OpenOCD sessions per Pi;
- halt and reset-hold behaviour;
- VBUS switching on the chosen hub model;
- the gateway installer on a Raspberry Pi 5;
- TSCH interoperability between CC2650 and CC2652 nodes.

## License

BSD 3-Clause, see [`LICENSE`](LICENSE). Contiki-NG is distributed under the same license.
