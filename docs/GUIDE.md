# 6TiSCH Remote Testbed — Design, Implementation & Deployment Guide

Version 1.0.0 · 25 November 2026 · offline copy of the shared guide; paths are relative to the repository root

## Summary

TiSCHLab is a complete, tested control system for your 40-node 6TiSCH testbed. The Ubuntu PC is the central node, the eight Raspberry Pi 5 boards are Gateway01–Gateway08, and each gateway runs five LaunchPads. Every software function passed 26 automated tests against an emulated 40-node lab. The parts that touch the physical boards are built on documented interfaces but still need the hardware acceptance test in Testing procedures. Those parts are JTAG programming through the on-board XDS110 debugger, USB power switching and radio behaviour.

| Deliverable | Location in the repository | Status |
| --- | --- | --- |
| Central server: web UI, REST API, authentication, reservations, scheduler, log store, data bundles | `central/` | Verified in software: 12 end-to-end and 14 unit tests pass on Python 3.10, 3.11 and 3.13 |
| Gateway agent: probe discovery, OpenOCD flashing and verification, reset, halt, reset hold, USB power, serial capture | `gateway/` | Verified against emulated hardware and real OpenOCD 0.12.0 / uhubctl 2.5.0 command syntax; needs the hardware acceptance test |
| Web interface | `central/tischlab_central/static/` | Verified in headless Chrome: every page renders with no script errors |
| Reference 6TiSCH firmware (TSCH + RPL data collection, ASN-based latency) | `firmware/` | Builds without warnings for the CC2650 and CC2652R1 LaunchPads (Contiki-NG v5.2, GCC 10.3). Radio behaviour needs hardware |
| Installers, systemd units, udev rules, time sync | `deploy/` | Central installer run on Ubuntu 24.04; gateway installer run on Ubuntu (systemd and udev stubbed). Needs one run on a Raspberry Pi |
| Analysis tool (PDR, latency, recovery time, duty cycle) and `tbctl` CLI | `analysis/`, `cli/` | Verified on emulated experiment bundles |
| Hardware emulator (virtual sysfs, pseudo-terminals, mock OpenOCD/uhubctl) | `sim/` | Used by the tests; also runs a full demo lab on a laptop |

You need to add eight powered USB hubs with per-port power switching, one 5-port gigabit switch and a USB gigabit Ethernet adapter for the central PC. Those cost roughly US$305–515 in total, mostly for the hubs; see Hardware design.

This guide ships with the code as `docs/GUIDE.md` in `tischlab-1.0.0.tar.gz`; the repository's `README.md` is the short version.

## What this design takes from FIT IoT-LAB

The lab testbed keeps IoT-LAB's core idea: every experimental node sits behind a Linux gateway that reprograms it, resets it, controls its power and forwards its serial output to central servers. Researchers reach all of it through one web portal, a REST API and command-line tools ([Adjih et al., WF-IoT 2015](https://doi.org/10.1109/WF-IoT.2015.7389098); [IoT-LAB API docs](https://www.iot-lab.info/docs/tools/api/)).

| IoT-LAB concept | IoT-LAB implementation (paper / site) | This lab's implementation |
| --- | --- | --- |
| Open Node (ON) | Node the user reprograms with bare-metal access; its serial port goes to the gateway | CC2650 / CC2652 LaunchPad (CC26xx radio MCU) |
| Gateway (GW) | Small Linux computer on the ON serial port and the Ethernet backbone; runs a REST management interface and an OpenOCD GDB server | Raspberry Pi 5 running the gateway agent: XDS110 probe access through OpenOCD, serial capture, USB power switching |
| Control Node (CN) | Switches ON power, resets it, measures consumption, sniffs radio | Split: reset/halt/reset-hold through the LaunchPad's on-board XDS110 debugger; power through a per-port-switching USB hub. Energy monitoring and sniffing are left as extensions |
| Reservation and scheduling | OAR batch scheduler; nodes reserved for a duration, experiment starts as soon as possible or at a set date | Built-in reservation calendar with conflict checks; experiment scheduler that flashes, starts, runs a fault timeline and archives |
| Access tools | Web portal, REST API (HTTP Basic auth), CLI tools, serial access over TCP/SSH/WebSocket | Web portal, REST API with OpenAPI docs (session or API token), `tbctl` CLI, live serial over WebSocket |
| Infrastructure | Master site with authentication and REST front-end; sites linked by VPN | One central Ubuntu node; gateways on a private Ethernet segment behind it |

Two things are deliberately different. First, IoT-LAB built custom control-node hardware, while this lab reuses the XDS110 debugger already on every LaunchPad and adds only commodity USB hubs. Second, IoT-LAB synchronises GPS-equipped nodes to about ±10 ns; here the gateways share one clock through chrony over Ethernet, which aligns log timestamps to the millisecond level, not the nanosecond level.

## System architecture

The central node is the only machine researchers talk to; the gateways connect to it, and each gateway owns five LaunchPads through one powered hub.

![System architecture · central node, testbed LAN, gateway, USB hub, LaunchPads](img/architecture.png)

Commands flow down the gateway WebSocket and serial output, node state and results flow back up it. Firmware files are fetched over HTTPS from the central node and checked against their SHA-256 before flashing.

## Hardware design

Each gateway is one Raspberry Pi 5 with one externally powered 7-port USB hub that can switch power per port. Five LaunchPads hang off that hub on their own micro-USB cables. The Pi's Ethernet goes to the testbed switch. One USB cable per LaunchPad carries power, the XDS110 JTAG link and the node UART at 115200 baud. Keep all LaunchPad jumpers in place (RESET, TMS, TCK, TDO, TDI, TXD, RXD), as the Zephyr board guide requires for XDS110 flashing and console use ([Zephyr CC26x2R1 LaunchPad](https://docs.zephyrproject.org/latest/boards/ti/cc26x2r1_launchxl/doc/index.html)).

### Why a per-port-switching hub is required

- **Power control of single nodes.** The Pi 5's own four USB ports share one power switch, so turning one off turns all four off ([uhubctl README](https://github.com/mvp/uhubctl)). Node-failure experiments need a hub with per-port power switching that really cuts VBUS. uhubctl warns that some hubs do not.
- **Power budget.** The Pi 5 limits all four USB ports together to 600 mA, or 1.6 A with a 5 V 5 A PD supply ([Raspberry Pi 27W PSU brief](https://datasheets.raspberrypi.com/power-supply/27w-usb-c-power-supply-product-brief.pdf)). A hub with its own power adapter takes the LaunchPads off that budget entirely.
- **Recommended models** from uhubctl's compatibility list: Plugable USB3-HUB7BC (7 ports, 60 W adapter, [US$49.95](https://plugable.com/products/usb3-hub7bc/drivers)) or D-Link DUB-H7 revision D/E (USB 2.0, 7 ports). D-Link's current DUB-H7 is [revision F](https://www.dlink.com/ro/ro/products/dub-h7-7-port-usb-2-0-hub), which uhubctl does not list. **Buy one hub first and run the power test before ordering eight.**

### Radio hygiene (2.4 GHz)

- Plug the hub into the Pi's black USB 2.0 port. SuperSpeed USB 3.0 devices and cables radiate broadband noise in the 2.4–2.5 GHz band, which reduces receiver sensitivity nearby ([Intel white paper](https://www.intel.com/content/www/us/en/content-details/841692/usb-3-0-radio-frequency-interference-impact-on-2-4-ghz-wireless-devices-white-paper.html)). A USB 3.0 hub on a USB 2.0 port runs in USB 2.0 mode. Keep LaunchPad antennas away from the Pi and any USB 3.0 cable.
- The gateway installer switches off each Pi's own Wi-Fi and Bluetooth (`dtoverlay=disable-wifi`, `dtoverlay=disable-bt`). Management runs over Ethernet.
- Campus Wi-Fi shares the band. IoT-LAB measured Wi-Fi beacons blocking nearby 802.15.4 reception in its Grenoble site. Log the access points near each gateway as part of the experiment metadata.
- To get multi-hop topologies, spread the eight gateways over several rooms or a corridor; each Ethernet run can be 100 m. Enter every node's x/y/z position in the inventory; positions are written into each experiment's manifest.

### Network

The testbed LAN has nine devices: eight Pis and the central PC's testbed interface. The TP-Link 8-port switch is one port short, so cascade a 5-port switch or replace the switch with a 16-port model. Give the central PC a second network interface so the testbed LAN stays private and the campus network only reaches the web UI. Address plan used by the installers: central node 10.42.0.1/24, Gateway01–08 at 10.42.0.11–10.42.0.18. The central node also serves time (chrony) and can share its campus connection (NAT) so the Pis can install packages.

### Bill of materials (items you do not have yet)

Prices are approximate street prices found on retailer pages in November 2026, in US dollars; check local suppliers in India before ordering.

| Item | Qty | Purpose | Example | Unit price (US$) | Subtotal (US$) |
| --- | --- | --- | --- | --- | --- |
| Powered 7-port USB hub with per-port power switching | 8 | Node power control, USB power budget | Plugable USB3-HUB7BC; D-Link DUB-H7 rev D/E | 30–50 | 240–400 |
| 5-port gigabit switch | 1 | Ninth LAN port | TP-Link TL-SG105 ([\~20](https://www.cdw.com/product/tp-link-tl-sg105-5-port-gigabit-unmanaged-ethernet-network-switch/3187939)) | 20 | 20 |
| USB 3.0 gigabit Ethernet adapter | 1 | Separate testbed NIC on the central PC | TP-Link UE300 ([\~13–17](https://www.cdwg.com/product/tp-link-usb-3.0-to-ethernet-lan-network-adapter-ue300-10-100-1000-gigabit/4349842?pfm=srh)) | 15 | 15 |
| Cat6 patch cables, lengths to suit the rooms | 10 | Gateways and uplinks | any | 3–8 | 30–80 |
| USB-A to micro-B cables, 0.5–1 m | 40 | One per node | Use the cable shipped with each LaunchPad kit | 0 | 0 |
| Raspberry Pi 27 W USB-C PD supply (optional) | 8 | Only if the Pis lack a 5 V 5 A supply | Official 27 W PSU | 12 | 96 |
| USB power meter (optional) | 1 | Confirms that a hub port really cuts power | any USB tester | 10 | 10 |

Required items: about US$305–515, dominated by the hubs. Label every LaunchPad with its node number and XDS110 serial, and fix the boards in place: a node that moves between runs changes the radio topology and breaks reproducibility.

## Software architecture

The central node is one Python service. It serves the web UI and REST API, runs the scheduler and keeps the database. Each gateway runs an agent that keeps one outgoing WebSocket open to the central node. Commands go down that connection and serial lines and status come back up it, so the central node never needs the gateways' addresses. Gateways also work behind NAT or firewalls.

| Component | Technology | Responsibilities |
| --- | --- | --- |
| Central server (`tischlab_central`) | Python 3.10+, FastAPI, Uvicorn with TLS, SQLite (WAL) | Users and API tokens, node inventory, firmware library with safety checks, reservations, deployments, experiment scheduler and runner, log routing, data bundles, OpenAPI documentation at `/api/docs` |
| Web UI | Plain JavaScript, no build step, no external resources | Node wall, inventory, firmware upload, live logs, reservations, experiment editor, administration |
| Gateway agent (`tischlab_gateway`) | Python 3.10+, asyncio, aiohttp, pyserial | Discovers XDS110 probes in sysfs, runs OpenOCD and uhubctl, reads each node UART, caches firmware by SHA-256, reconnects with backoff, buffers up to 200,000 log lines during outages |
| `tbctl` | Python standard library | Scriptable access to the API for automated campaigns |
| Analysis (`analyze.py`) | Python standard library (matplotlib optional) | PDR, latency, hop count, join time, recovery time, radio duty cycle |

### Gateway protocol

All messages are JSON text frames on `wss://central:8443/api/gateway/ws`. The gateway authenticates with its ID and a bearer token. The central node stores only a SHA-256 hash of that token.

| Direction | Message | Content |
| --- | --- | --- |
| Gateway → central | `hello` | Agent, OpenOCD, uhubctl, kernel and Python versions |
| Gateway → central | `probes` | Every XDS110 seen: serial, USB path, tty, hub location and port |
| Gateway → central | `node_state` | Present, serial open, power, CPU state, busy action, last error |
| Gateway → central | `serial` | Batches of `[node, unix_time, line]`, sent every 100 ms |
| Gateway → central | `progress`, `result` | Flash stages and percentage; final result of a command |
| Central → gateway | `config` | Node table for this gateway: node ID, probe serial, board, hub port |
| Central → gateway | `cmd` | `{id, action, node, args}`; firmware is fetched over HTTPS and checked against its SHA-256 |
| Both | `ping`, `pong` | Liveness; a gateway that stays silent for 45 s is marked offline |

### Data model

SQLite tables: users, tokens, gateways, nodes, firmware, reservations, experiments, deployments, events (audit log) and settings. Serial logs are plain files, one per node, written into the folder of the experiment or reservation that owns the node at that moment. Lines from unreserved nodes stay only in a 2,000-line memory buffer per node.

### Security

- Passwords are stored as scrypt hashes; sessions and API tokens are random 256-bit values stored hashed.
- Session cookies are HttpOnly and SameSite=Strict. Cookie-authenticated writes must carry a custom header (CSRF guard). Failed logins are rate-limited per address.
- Researchers can act only on nodes they hold an active reservation for; administrators can act on every node. Live logs follow the same rule.
- The UI is served with a strict Content-Security-Policy (no inline scripts) and all text from nodes is escaped before display.
- The gateway service runs as an unprivileged `tischlab` user in the `dialout` and `plugdev` groups; udev rules grant exactly the USB access it needs.

## Programming toolchain

The testbed programs nodes over JTAG through each LaunchPad's on-board XDS110 debugger, using OpenOCD on the Raspberry Pi. The serial bootloader is not used: Contiki-NG states that uploading over serial works only for CC26x0/CC13x0, and LaunchPads enter it only when BTN-1 is held during reset ([Contiki-NG simplelink platform](https://github.com/contiki-ng/contiki-ng/wiki/Platform-simplelink)). TI's UniFlash and its command-line engine do not run on Arm hosts ([TI E2E answer](https://e2e.ti.com/support/microcontrollers/arm-based-microcontrollers-group/arm-based-microcontrollers/f/arm-based-microcontrollers-forum/1006794/uniflash-unable-to-install-uniflash-on-jetson-nx)), so OpenOCD is the programming tool that runs on the Pi.

### What was verified, and how

- **OpenOCD 0.12.0 (Debian/Raspberry Pi OS and Ubuntu 24.04 package)** ships `board/ti_cc26x0_launchpad.cfg` and `board/ti_cc26x2_launchpad.cfg`. Both use the XDS110 driver and the `cc26xx` flash driver, which supports CC13xx and CC26xx and sizes the flash automatically ([OpenOCD flash commands](https://openocd.org/doc/html/Flash-Commands.html)). The command lines the agent builds were parsed by this OpenOCD version without errors.
- **Several boards on one Pi:** each probe is selected by its serial number with `adapter serial <serial>` ([OpenOCD adapter configuration](https://openocd.org/doc/html/Debug-Adapter-Configuration.html)). The agent switches to `xds110 serial` on OpenOCD 0.11. Every XDS110 needs a unique serial number ([TI XDS110 guide](https://software-dl.ti.com/ccs/esd/documents/xdsdebugprobes/emu_xds110.html)).
- **XDS110 firmware:** OpenOCD's driver recommends firmware 2.3.0.11 or newer (source, `xds110.c`). Update it once on the central PC with TI's `xdsdfu` (see Node provisioning).
- **Independent evidence:** Zephyr flashes the CC26x2R1 LaunchPad with OpenOCD by default, and RIOT supports OpenOCD on the CC2650 LaunchPad ([RIOT](https://doc.riot-os.org/boards/cc2650-launchpad)).

### Node actions and the commands behind them

| Action | Implementation | Validation status |
| --- | --- | --- |
| Flash | `program <image> verify reset exit` (ELF, Intel HEX, or BIN at 0x0); optional mass erase first | Command verified; needs hardware run |
| Verify | `verify_image <image>` while the node runs; OpenOCD falls back to reading memory when the target is not halted (source, `target.c`) | Same |
| Reset | `reset run`: a Cortex-M VECTRESET, as configured in OpenOCD's TI target file. Alternative `reset_method = sysreset` writes RESETCTL.SYSRESET (TI driverlib address) for a full chip reset | Confirm the radio restarts cleanly after VECTRESET; else switch to sysreset or power cycle |
| Halt / resume | A long-lived OpenOCD session holds the CPU halted; release goes through OpenOCD's Tcl port | Needs hardware run |
| Reset hold / release | `adapter assert srst` drives the LaunchPad RESET line; release deasserts and runs `reset run` | Experimental: the XDS110 driver toggles TCK after reset to trigger the CC26xx halt-in-boot, so release needs testing |
| Power off / on / cycle | \`uhubctl -l \<hub> -p \<port> -a off | on |
| Erase | `flash erase_sector 0 0 last` (the driver turns this into a mass erase) | Needs hardware run |
| Read EUI-64 | `mdw 0x500012F0 2` (FCFG1 MAC\_15\_4, same location on CC26x0 and CC26x2); bytes reversed exactly as Contiki-NG's `ieee-addr.c` does | Address verified in TI driverlib |
| Send line | Writes to the node UART, e.g. Contiki-NG shell commands | Verified end to end in the emulator |

### Firmware safety checks

Every upload is parsed (ELF, Intel HEX or raw BIN) and its Customer Configuration (CCFG) block is decoded from the last 88 bytes of flash. That position also identifies the chip: 0x1FFA8 for the 128 KB CC2650, 0x57FA8 for the 352 KB CC2652R1. Images are refused when `CCFG_TAP_DAP_0.CPU_DAP_ENABLE` is not 0xC5: the boot ROM would close the debug port and the node could no longer be reprogrammed remotely. Images are also refused when `IMAGE_VALID_CONF` would stop the boot ROM from starting them. A firmware image is accepted only for boards of its chip family. Register offsets come from TI driverlib `hw_ccfg.h` for both families.

## Installing the central node

The installer turns a fresh Ubuntu 22.04 or 24.04 LTS PC (x86\_64) into the central node in one run. It was executed on Ubuntu 24.04 during development; only the systemd and network steps were stubbed there.

1. Copy the repository archive to the PC and unpack it:

   ```bash
   tar xzf tischlab-1.0.0.tar.gz && cd tischlab
   ```
2. Find the interface that will face the testbed switch (the second NIC or the USB adapter):

   ```bash
   ip -br link
   ```
3. Run the installer. `--dhcp` lets freshly imaged Pis get an address; `--nat` lets them reach the package mirrors through the PC:

   ```bash
   sudo deploy/central/install_central.sh --testbed-if enx00e04c680001 \
        --campus-name tischlab.cse.example.ac.in --dhcp --nat
   ```

   It installs Python, chrony and OpenSSL; creates the `tischlab` system user, `/opt/tischlab`, `/etc/tischlab` and `/var/lib/tischlab`. It also creates a self-signed TLS certificate valid for the campus name and 10.42.0.1, configures chrony to serve time to 10.42.0.0/24, and starts `tischlab-central.service`.
4. Open `https://<campus-name>:8443/`, sign in as `admin` with the password from `/var/lib/tischlab/initial-admin-password.txt`, and change it under Account.
5. Check the service:

   ```bash
   systemctl status tischlab-central
   journalctl -u tischlab-central -f
   ```
6. Optional: replace the self-signed certificate with one from your institution. Set `tls_cert` and `tls_key` in `/etc/tischlab/central.ini`, keep the old certificate on the gateways or re-run their installer, then `sudo systemctl restart tischlab-central`.
7. Back up nightly. Everything that matters is in `/var/lib/tischlab`:

   ```bash
   sqlite3 /var/lib/tischlab/tischlab.sqlite3 ".backup /backup/tischlab-$(date +%F).sqlite3"
   rsync -a /var/lib/tischlab/{experiments,firmware,reservations} /backup/tischlab/
   ```

Settings live in `/etc/tischlab/central.ini`: maximum reservation length (default 72 h), the action applied to nodes when a reservation ends (`none`, `erase` or `power_off`), firmware size limit and per-action timeouts. Restart the service after editing it.

## Installing the eight gateways

All eight Raspberry Pis are installed from the central node over SSH with one script. Each gateway gets ID gwNN, a fresh token and a fixed address 10.42.0.1N.

1. Image each microSD card with **Raspberry Pi OS Lite (64-bit, Bookworm)** using Raspberry Pi Imager. In its customisation dialog set the hostname to `gateway01` … `gateway08`, user `pi`, and enable SSH with the central node's public key (`ssh-keygen` on the central PC first if needed).
2. Connect each Pi's Ethernet port to the testbed switch and power it up. With `--dhcp` on the central node it gets a temporary address and answers as `gatewayNN.local`.
3. From the repository on the central node, install all of them:

   ```bash
   deploy/gateway/deploy_all.sh --count 8 --user pi --host-pattern 'gateway%02d.local'
   ```

   For each Pi this registers the gateway (`python -m tischlab_central add-gateway gwNN`), copies the code and the central node's certificate, and runs `deploy/gateway/install_gateway.sh`. That script:
   - installs OpenOCD (0.12.0 on Bookworm), uhubctl, chrony and a Python virtual environment;
   - checks that OpenOCD has the TI LaunchPad configurations;
   - creates the `tischlab` user in `dialout` and `plugdev`;
   - installs `/etc/udev/rules.d/60-tischlab.rules` (XDS110 access, `/dev/tischlab/xds-<serial>` names, uhubctl port power without root);
   - points chrony at the central node only, so all gateways share one time base;
   - disables the Pi's Wi-Fi and Bluetooth in `/boot/firmware/config.txt`;
   - sets the fixed address with NetworkManager and starts `tischlab-gateway.service`.
4. Reboot every gateway once so the radio overlays and fixed addresses take effect:

   ```bash
   for i in $(seq 1 8); do ssh pi@gateway0$i.local sudo reboot; done
   ```
5. In the web UI, Administration → Gateways should list gw01–gw08 as online with their OpenOCD and uhubctl versions. On the central node, `chronyc clients` lists the eight Pis; on a gateway, `chronyc tracking` shows its offset.

To install a single gateway by hand, copy the repository to it and run:

```bash
sudo deploy/gateway/install_gateway.sh --id gw03 --central https://10.42.0.1:8443 \
     --token tlg_... --ca central.crt --ip 10.42.0.13/24 --router 10.42.0.1 --dns 10.42.0.1
```

The gateway configuration is `/etc/tischlab/gateway.ini`. The settings you may need are `reset_method` (`vectreset` or `sysreset`), `uhubctl_sudo` and `uhubctl_repeat` for awkward hubs, and `max_parallel_ops`, which caps simultaneous OpenOCD runs (default 5).

## Node provisioning

Every LaunchPad is prepared once on the central PC, then plugged into its gateway and registered in the inventory. Plan the layout first: node N goes to gateway ⌈N/5⌉, hub port ((N − 1) mod 5) + 1, so nodes 1–5 are on gw01 and nodes 36–40 on gw08.

1. **Update the XDS110 firmware (central PC, one board at a time).** Install TI UniFlash or Code Composer Studio for Linux x86\_64. TI's `xdsdfu` tool is installed under `<install_dir>/ccs_base/common/uscif/xds110/` ([Zephyr guide](https://docs.zephyrproject.org/latest/boards/ti/cc26x2r1_launchxl/doc/index.html)). Then run:

   ```bash
   deploy/provisioning/xds110_update.sh --xdsdfu <dir>/xdsdfu --firmware <dir>/firmware_3.0.0.xx.bin
   ```

   The script lists the probe (`xdsdfu -e`), enters update mode (`-m`) and flashes the firmware (`-f … -r`), as in TI's procedure ([TI XDS110 guide](https://software-dl.ti.com/ccs/esd/documents/xdsdebugprobes/emu_xds110.html)).
2. **Make serial numbers unique.** OpenOCD tells boards apart only by the XDS110 serial (8 printable characters). If `xdsdfu -e` shows a serial already used by another board, give this one a new suffix with `--set-suffix 0042`. That uses `xdsdfu -n`, which keeps TI's prefix.
3. **Label** the board with its node number and serial, and plug it into the planned hub port.
4. **Register it.** Within seconds it appears under Administration → Unassigned probes, with gateway, serial, hub port and serial device. Choose Assign, enter the node number, board type (`cc2650-launchpad` or `cc26x2r1-launchpad`) and x/y/z position. From a shell you can instead run `python -m tischlab_central add-node 7 gw02 L1100ABC cc2650-launchpad`.
5. **Read the EUI-64 addresses.** On the node wall select all nodes and choose EUI-64. The addresses are stored in the inventory.
6. **Download the Contiki-NG deployment file** (Nodes → Download Contiki-NG deployment file). It maps testbed node numbers to EUI-64s, so `node_id` in your firmware equals the node number on the wall.
7. **First flash:** new boards ship with TI demo firmware. Contiki-NG recommends erasing new hardware over JTAG first, so tick “Erase the whole flash first” in the first deployment.
8. Run the hardware acceptance test on each gateway (see Testing procedures) before opening the testbed to researchers.

Only the two board types above have profiles out of the box. Newer LP-CC2652R7 or LP-CC2652RB LaunchPads also carry an XDS110 and will probably work with OpenOCD's `ti_cc26x2` configuration (not verified). Contiki-NG v5.2, however, has no board definition for them, and the firmware checker classifies the 704 KB CC2652R7 as its own family. Supporting them needs a Contiki-NG board port and one new entry in each board table.

## Using the testbed

A researcher reserves nodes, uploads firmware, flashes and watches the nodes interactively, then turns the setup into an experiment that runs unattended and produces a data bundle. Everything in the web UI is also available through the REST API and `tbctl`.

![Node wall in the emulated lab: 40 LaunchPads as a gateway × hub-port grid, with state, owner and firmware per node, four nodes selected and the action bar at the bottom](img/node-wall.png)

| Page | What you do there |
| --- | --- |
| Node wall | See all 40 nodes as a gateway × hub-port grid with live state, owner and firmware. Select nodes and flash, verify, erase, reset, halt or resume them, hold reset, switch power, send a shell line, read EUI-64s or reserve them. Flash progress shows inside each cell. |
| Nodes | Inventory table: board, probe serial, EUI-64, position, firmware and flash time. Administrators edit positions or put a node into maintenance. Download the Contiki-NG deployment file here. |
| Firmware | Upload ELF, Intel HEX or BIN images by drag and drop; see the decoded CCFG check; share images with everyone or keep them private. |
| Live logs | Stream the serial output of your nodes, colour-coded per node; filter by text or regular expression; pause; load the last 200 lines; send a line to the selected nodes. |
| Reservations | Check which nodes are free for a time window, book them, release them early, download a reservation's logs. |
| Experiments | Build an experiment (nodes, firmware per board type, per-node overrides, start, duration, timeline), follow it live, stop it, repeat it, download its bundle. |
| Administration | Register gateways (the token is shown once), assign new probes to node numbers, manage users, read the audit log. |
| Account | Change your password and create API tokens for scripts. |

### A typical session

1. Reserve nodes 1–20 for three hours (Node wall → select → Reserve, or Reservations).
2. Upload your Contiki-NG image (Firmware). An image built for the wrong chip, or one that would lock the debug port, is refused with the reason.
3. Flash it (Node wall → Flash…). Each board type gets its own image; all nodes on all gateways are programmed in parallel and verified.
4. Open Live logs, start the root with `rpl-set-root 1` if your firmware does not do it itself, and watch the network form.
5. When the setup works, create an experiment so the run is timed, repeatable and archived.

### Experiment specification

The editor writes this JSON for you; you can also load or paste it (`tbctl submit spec.json --wait --download`).

```json
{
  "name": "Minimal schedule, 29 senders, root failure at 10 min",
  "nodes": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
            21, 22, 23, 24, 25, 26, 27, 28, 29, 30],
  "duration": 1800,
  "start": "2026-12-01T22:00:00+05:30",
  "firmware": {"default": 7, "per_node": {"1": 8}},
  "options": {"verify": true, "start_mode": "reset", "stop_action": "erase"},
  "timeline": [
    {"at": 600, "action": "power_off", "nodes": [1]},
    {"at": 720, "action": "power_on", "nodes": [1]},
    {"at": 900, "action": "random_failures",
     "args": {"count": 5, "mode": "power", "duration": 120, "seed": 2026,
              "window": [900, 1200], "exclude": [1]}},
    {"at": 1500, "action": "mark", "args": {"label": "recovered"}}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `firmware` | `default` image for all nodes, `per_node` overrides (here a root image on node 1). Omit it to keep the firmware already on the nodes. |
| `start_mode` | How all nodes start together at t0: `reset` (default), `power_cycle` or `none`. Images are flashed without reset first, so no node runs before t0. |
| `stop_action` | Applied to every node at the end: `none`, `erase`, `power_off`, `halt` or `reset_hold`. |
| Timeline actions | `serial_write` (`args.line`), `reset`, `power_off`, `power_on`, `power_cycle`, `halt`, `resume`, `reset_hold`, `reset_release`, `flash` (`args.firmware_id`), `erase`, `mark` and `random_failures`. `at` is seconds after t0. |
| `random_failures` | Picks `count` nodes with the given `seed` and fails each at a random time inside `window`. Modes: `power`, `halt`, `reset_hold` (each recovers after `duration`) or `reset`. It is expanded into explicit steps when you submit, so a repeat replays exactly the same failures. The window end plus duration must fit inside the experiment duration, so every failed node recovers before the run ends; the server rejects the specification otherwise. |

If you already hold a reservation that covers the nodes for start + 5 minutes + duration, the experiment runs inside it. Otherwise it books the nodes itself and releases them when it ends.

The experiment page lists every timeline step with its planned and executed time and the result per node. Once the run ends, it offers the data bundle for download.

![A finished experiment in the emulated lab: run details, serial lines captured per node, and the timeline with a shell command, two seeded random power failures with their recoveries, and a marker](img/experiment.png)

### Command line and REST API

```bash
tbctl config --url https://tischlab.cse.example.ac.in:8443 --token tla_... --ca-file central.crt
tbctl reserve --nodes 1-20 --minutes 180 --purpose "Orchestra vs minimal"
tbctl firmware upload dist/tb-collect-node-cc2650.elf --name node-cc2650 --meta dist/tb-collect-node-cc2650.json
tbctl flash --nodes 1-20 --firmware 7
tbctl action serial_write --nodes 1 --line "rpl-set-root 1"
tbctl submit experiment.json --wait --download
```

The complete REST API is documented interactively at `https://<central>:8443/api/docs`. Scripts authenticate with an API token (`Authorization: Bearer tla_…`) created under Account.

## Contiki-NG integration

The repository includes `tb-6tisch-collect`, a reference 6TiSCH application. Every node joins the TSCH network, follows RPL and sends one UDP packet to the root every 30 s (±25 % jitter). The packet carries its send-time Absolute Slot Number (ASN), so the root measures end-to-end latency in timeslots on the TSCH clock itself. Both board types build without warnings against Contiki-NG **release/v5.2** (August 2026) with GCC 10.3.1, the compiler of the official Contiki-NG Docker image.

| Board | Contiki-NG build | Flash used (reference app) | RAM used |
| --- | --- | --- | --- |
| LAUNCHXL-CC2650 | `TARGET=cc26x0-cc13x0 BOARD=launchpad/cc2650` | 97.7 KB of 128 KB | 14.2 KB of 20 KB |
| LAUNCHXL-CC26X2R1 (CC2652R1) | `TARGET=simplelink BOARD=launchpad/cc26x2r1` | 108.3 KB of 352 KB | 16.1 KB of 80 KB |

### Building

Clone Contiki-NG with its submodules, which hold the TI driver libraries:

```bash
git clone --branch release/v5.2 --depth 1 --recurse-submodules --shallow-submodules \
    https://github.com/contiki-ng/contiki-ng.git ~/contiki-ng
```

With `--docker`, `build.sh` runs `contiker/contiki-ng:<hash>`, the image tag that the tree's own `tools/docker/print-dockerhash.sh` prints and Contiki-NG's CI uses; for release/v5.2 it contains GNU Arm Embedded 10.3-2021.10. `firmware/README.md` in the repository has the details.

```bash
# inside the Docker image Contiki-NG's CI uses for this release (GCC 10.3)
firmware/build.sh --contiki ~/contiki-ng --docker
# or natively with GCC 10.3 on PATH; extra make options after --
firmware/build.sh --contiki ~/contiki-ng -- MAKE_WITH_ORCHESTRA=1 TB_SEND_INTERVAL=10
```

`build.sh` produces node and root images for both boards in `firmware/dist/`, each with a JSON file recording the Contiki-NG version, compiler, make arguments and SHA-256. Upload that JSON as the image's metadata so the experiment manifest carries it.

Three build findings matter for your own applications:

- **Use GCC 10.3.** Ubuntu 24.04's packaged `arm-none-eabi-gcc` 13.2 stops in Contiki-NG v5.2's `os/lib/random.c` (`PRIx64` undefined with its newlib). The xPack 10.3.1 build and the Docker image work.
- **CC2650 + TSCH + GCC 10.3:** the link fails on `__exidx_start`/`_exit` because 64-bit division in the TSCH radio code pulls in the C++ unwinder. The stock `examples/6tisch/simple-node` fails the same way. Copy `firmware/tb-6tisch-collect/tb-compat.c` (three empty personality routines) into your project; the Makefile adds it for `cc26x0-cc13x0` only.
- **Use the cc26x0-cc13x0 platform for CC2650.** Contiki-NG marks some applications as too large for the CC2650 under `simplelink`. TSCH is supported on simplelink since Contiki-NG 4.6 and tested on CC2650 and CC2652R1 LaunchPads ([Contiki-NG wiki](https://github.com/contiki-ng/contiki-ng/wiki/Platform-simplelink)).

**Mixed CC2650/CC2652 networks are not yet validated.** Both platforms use 10 ms timeslots with the same drift compensation, but different receive guard times (1800 µs and 3000 µs in the platform headers). Test interoperability before you mix board types in one experiment, or run each board type as its own network.

### Log records

Lines that start with `TB:` are machine records of `key=value` pairs; everything else is ordinary Contiki-NG output.

| Record | Printed by | Fields |
| --- | --- | --- |
| `TB:BOOT` | Every node at start | `fw`, `ver`, `board`, `id` (Contiki-NG node\_id), `lladdr` (EUI-64), `root_cfg` |
| `TB:ROOT` | A node that became RPL root | `started=1`, `via=shell` when set at run time |
| `TB:TX` | Sender, per packet | `seq`, `asn` (hex), `dst` |
| `TB:RX` | Root, per packet | `src`, `seq`, `asn_tx`, `asn_rx`, `lat_slots`, `hops`, `len` |
| `TB:NOROUTE` | Sender without a route | `seq`, `assoc` |
| `TB:STAT` | Every node every 60 s | `assoc`, `coord`, `asn`, `ts` (time source), `parent`, `rank`, `reach`, `nbrs`, `tx_seq`; energest `cpu`, `lpm`, `deep`, `rx`, `tx`, `total` as 32-bit ticks with `es` ticks per second |

Latency = `lat_slots` × slot length. The CC26xx timeslot is 328 RTC ticks, 10.0098 ms instead of the nominal 10 ms (Contiki-NG `cc13xx-cc26xx-def.h`); pass `--slot-ms 10.0098` to the analysis tool for exact values.

### Root and node identity

- **Root:** build with `TB_ROOT=1`, or send `rpl-set-root 1` through the shell (a timeline `serial_write` step). RPL then makes that node the TSCH coordinator.
- **Node numbers:** build with `TB_DEPLOYMENT=1` and the `tb-deployment.c` file from the Nodes page. Contiki-NG's deployment module then sets `node_id` to the testbed node number.

### Writing your own firmware for the testbed

- Keep JTAG enabled (Contiki-NG's default CCFG). Do not set a CCFG IEEE address override; the checker warns because every node would share one link-layer address.
- Include the shell module (`MODULES += os/services/shell`) so the timeline can control the node at run time.
- Print your own `TB:` records for anything you want to analyse. The serial link runs at 115200 baud, so keep stack logs at WARN.
- The LaunchPads' external SPI flash (1 MB on the CC2650 LaunchPad, per [TI](https://ti.com/tool/LAUNCHXL-CC2650)) keeps its content when the testbed reflashes or erases the MCU. Clear it in your firmware if a previous user may have written to it.

## Reproducibility and data management

Every experiment ends as a self-contained bundle that a reviewer can check and re-run: what ran, where, when, with which bytes, and what each node printed. Download it from the experiment page or with `tbctl download <id>`.

| File in the bundle | Content |
| --- | --- |
| `manifest.json` | Experiment record and owner; normalized specification; node inventory snapshot (gateway, probe serial, board, EUI-64, position); firmware names, sizes and SHA-256; gateway agent, OpenOCD, uhubctl, kernel and Python versions; each gateway's chrony offset at the start; flash results and log line counts |
| `spec.json` | The specification to submit again for a repeat |
| `events.jsonl` | One JSON object per line: phases, per-node flash/start/stop results, every timeline step with planned time, actual time relative to t0, and per-node outcome. This is the ground truth for failure-injection analysis. |
| `logs/node-NNN.log` | Every serial line with its gateway receive time: `<unix_time>\t<text>` |
| `firmware/` | The exact images that were flashed, named by SHA-256 prefix |
| `SHA256SUMS` | Checksums of every file (`sha256sum -c SHA256SUMS`) |

![Experiment lifecycle · 5 states, error path](img/experiment-lifecycle.png)

Images are flashed without reset, so t0 is the first moment any node runs the new firmware. Stop now (or Cancel) jumps from Running straight to Stopping, so a cancelled run is archived as well.

### Time base

- **t0** is the moment the central node issues the synchronised start (reset or power cycle) to all nodes in parallel. Images are flashed earlier without reset, so no node runs before t0. Timeline steps are scheduled relative to t0.
- **Log timestamps** are taken on the gateways when the first byte of a line arrives. All gateways follow the central node's chrony server only; their offsets at experiment start are stored in the manifest. USB polling and UART transfer add delay on top, so use these times for event ordering at the millisecond scale, not for radio timing.
- **Radio timing** comes from the nodes themselves: the TSCH ASN in `TB:TX`/`TB:RX` records is shared by all associated nodes and does not depend on host clocks.

### Repeatability

- Repeat (UI) or `POST /api/experiments/<id>/clone` schedules the same nodes, firmware bytes and expanded timeline. Random failures are drawn once, from the seed, at the original submission.
- Firmware is stored by SHA-256 and deleted images stay on disk, so old experiments can always be repeated.
- Report in your paper: the bundle checksum, Contiki-NG version and compiler from the firmware metadata, the node layout (positions in the manifest), and the number of repeated runs.

### Analysis

```bash
python3 analysis/analyze.py tischlab-experiment-00012.zip --window 10 --slot-ms 10.0098
```

The tool writes `summary.json`, `nodes.csv` (sent, received, PDR, latency mean/median/p95, hops, first transmission, first association, radio duty cycle), `packets.csv`, `pdr_timeline.csv` and `recovery.csv`. The recovery file holds, for each injected failure, the time from recovery until the node's next delivered packet. With matplotlib installed it also draws the PDR timeline with failure markers and the latency CDF. Packets sent in the last 5 s (`--guard`) are left out, because they may still be in flight when the nodes stop.

On the emulated lab, a 24 s run with 19 senders, one power failure and two random halts gave PDR 0.975 over 278 packets. The recovery column reported 5.6–6.9 s from recovery to the first delivered packet. These numbers only show the pipeline working; they say nothing about real radio performance.

## Testing procedures

Testing happens at three levels: automated software tests that need no hardware, a per-gateway hardware acceptance test, and a whole-testbed acceptance run. Do all three before researchers use the system, and repeat the hardware tests after changing hubs, cables or OpenOCD versions.

### 1. Automated software tests (any Linux PC, about one minute)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r central/requirements.txt -r gateway/requirements.txt pytest websockets
pytest -v tests/
```

26 tests pass on Python 3.10, 3.11 and 3.13. The 12 end-to-end tests start the central server with TLS, eight gateway agents and 40 emulated LaunchPads (`sim/`). They cover:

- Inventory and EUI-64 identification, and firmware upload in all three formats with the safety checks.
- Users and reservation conflicts, access control and the CSRF guard.
- Parallel flashing of 20 nodes, including correct reporting of an injected programming failure.
- Verify and board-mismatch rejection; reset, halt, reset hold and power control.
- Live logs over WebSocket and the shell; a 20-node experiment with a power failure and two random halts.
- Bundle checksums, analysis, repeat and cancel, and a gateway outage with reconnection.

The 14 unit tests cover the firmware checker on the real Contiki-NG images, deterministic failure expansion, sysfs discovery, serial framing and the analysis helpers. To explore the UI with emulated hardware, run `python3 sim/demo_lab.py --port 8080` and sign in as `admin` / `admin-demo-pw`.

### 2. Hardware acceptance test (each gateway, about 5 minutes)

Stop the agent, run the self-test with the reference image, then start the agent again. The self-test uses the agent's own discovery, OpenOCD, uhubctl and serial code against the real boards:

```bash
sudo systemctl stop tischlab-gateway
sudo -u tischlab PYTHONPATH=/opt/tischlab/gateway /opt/tischlab/venv/bin/python \
     -m tischlab_gateway.selftest --board cc2650-launchpad \
     --flash /path/to/tb-collect-node-cc2650.elf --serial 10 --hold --power
sudo systemctl start tischlab-gateway
```

- [ ] Five probes listed, each with a distinct serial and its hub port 1–5
- [ ] `jtag + eui64` passes for every board and prints an EUI-64 starting 00124b
- [ ] `program+verify+reset` passes; note the time per board
- [ ] `verify (running node)` passes without stopping the node
- [ ] `uart output after reset` shows Contiki-NG start-up lines and a `TB:BOOT` record
- [ ] `halt session` and `resume` pass, and the node's output stops while halted
- [ ] `reset hold` and `reset release + run` pass (experimental feature; record the result)
- [ ] `power off (VBUS cut)` passes within 8 s and the LaunchPad's LEDs go dark (confirm with a USB power meter)
- [ ] `power on (re-enumerate)` passes within 20 s

### 3. Testbed acceptance run (whole system, about 1 hour)

- [ ] Administration lists 8 gateways online and 40 assigned probes; EUI-64 read for all 40 nodes
- [ ] One deployment flashes all 40 nodes (CC2650 and CC2652 images) with verification; record the total time
- [ ] 30-minute experiment, root on node 1 and 39 senders: every node reports `assoc=1` in `TB:STAT` and its PDR appears in `nodes.csv`
- [ ] After a Reset action, nodes print `TB:BOOT` and rejoin TSCH. If they do not, set `reset_method = sysreset`, or use `start_mode: power_cycle`, and repeat
- [ ] Failure-injection experiment (three power failures of 2 min): the events and recovery times appear in `recovery.csv`
- [ ] Two researcher accounts: each can act only on its own reserved nodes (403 otherwise)
- [ ] Unplug one gateway's Ethernet for 2 minutes during a run: the gateway shows offline, then reconnects and delivers the buffered log lines
- [ ] `chronyc tracking` on each gateway shows the central node as reference; the offsets appear in the bundle manifest

## Verification status

Everything that can be checked without the physical LaunchPads, hubs and Raspberry Pis was checked. Seven items depend on hardware behaviour and are listed with the fallback to use if the acceptance test fails.

| Area | Verified here | Evidence | Needs hardware validation | Fallback if it fails |
| --- | --- | --- | --- | --- |
| REST API, authentication, reservations, access control | Yes | 12 end-to-end tests with TLS | – | – |
| Web interface | Yes | Headless Chrome on every page, no script errors | – | – |
| Firmware checks (ELF/HEX/BIN, CCFG, chip family) | Yes | Real Contiki-NG v5.2 images, deliberately broken images | – | – |
| Scheduler, timeline, random failures, bundles, repeat, cancel | Yes | Emulated 20-node experiments | – | – |
| Reference firmware compiles for both boards | Yes | Contiki-NG v5.2, GCC 10.3.1, no warnings | Network formation, PDR, latency | – |
| Probe discovery and serial capture | Emulated | Fake sysfs plus pseudo-terminals through the real pyserial code | That XDS110 interface 00 is the application UART on your boards | Select the tty by interface number in the udev symlink |
| OpenOCD command lines | Syntax | Parsed by OpenOCD 0.12.0 with both TI board files | Flash, verify and EUI-64 read on CC2650 and CC2652R1 | Lower `adapter_speed`; update XDS110 firmware |
| Reset with `reset run` (VECTRESET) | No | – | Radio restarts and TSCH rejoins after reset | `reset_method = sysreset`, or power cycle |
| Halt and resume via the Tcl port | Emulated | Mock OpenOCD | CPU stays halted while the session is held | Use power off/on for silent-node failures |
| Reset hold / release (nRESET) | Emulated | Mock OpenOCD | Release after the XDS110 halt-in-boot toggling | Use halt or power instead (marked experimental) |
| Per-port power switching | Emulated | Mock uhubctl; real uhubctl 2.5.0 command syntax | Chosen hub really cuts VBUS; re-enumeration time | Another hub from uhubctl's list; `uhubctl_repeat` |
| Five parallel OpenOCD sessions per Pi | No | – | Throughput and stability with 5 XDS110 | `max_parallel_ops = 2` or 3 |
| Gateway installer on Raspberry Pi OS (arm64) | Partly | Ran on Ubuntu 24.04 x86\_64 with systemd and udev stubbed | One run on a Pi 5 | Steps are plain apt/systemd and can be run by hand |
| Python versions | Yes | 3.10 (Ubuntu 22.04), 3.11 (Pi OS Bookworm), 3.13 | – | – |

The gateway agent never relies on an unverified feature silently: every action reports success only after OpenOCD returns success. Power actions are reported as successful only after the probe has actually left or rejoined USB.

## Troubleshooting

Start with the logs: `journalctl -u tischlab-gateway -f` on a gateway, `journalctl -u tischlab-central -f` on the central node, and Administration → Audit log in the UI. Each failed node action carries an explanation that the agent derives from the OpenOCD or uhubctl output.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Gateway stays offline | Agent stopped; wrong token (“invalid gateway credentials” in the central log); certificate not trusted; clock far off | `systemctl status tischlab-gateway`; rotate the token under Administration and update `gateway.ini`; copy `/opt/tischlab/central.crt` to `/etc/tischlab/central.crt`; check `chronyc tracking` |
| LaunchPad not listed | Cable, hub power or hub overcurrent | \`lsusb |
| Two boards act as one, or the wrong board is flashed | Two XDS110 share a serial number | Give one a new suffix with `xds110_update.sh --set-suffix` (TI `xdsdfu -n`) |
| “XDS110 probe not found or busy” | Probe powered off or unplugged, or another program (a stray OpenOCD, a researcher's debugger) holds it | `pgrep -a openocd` on the gateway; power the port on; unplug and replug |
| “JTAG connection to the CC26xx failed” | LaunchPad jumpers removed, or an image flashed outside the testbed disabled JTAG | Refit RESET/TMS/TCK/TDO/TDI jumpers. Recovery on a CC2650: Contiki-NG images enable the ROM bootloader on DIO13 (BTN-1), so hold BTN-1 during reset and use Contiki-NG's `cc2538-bsl` from a PC |
| Flash succeeds but the node prints nothing | TXD/RXD jumpers missing, firmware crashes at start, wrong baud rate | Live logs → Load recent lines; check jumpers; power cycle; the testbed expects 115200 baud |
| Nodes do not rejoin after Reset | Core-only reset (VECTRESET) leaves the radio in a bad state | Set `reset_method = sysreset` in `gateway.ini`, or use `power_cycle`; repeat the acceptance test |
| “hub does not support per-port power switching” | Hub without switching, or no permission | Run `sudo uhubctl` to see what it reports; check the udev rule and the `plugdev` group, or set `uhubctl_sudo = true` with a sudoers entry |
| “probe still visible” after power off | Hub switches data but not VBUS (uhubctl's warning) | Set `uhubctl_repeat = 3`; otherwise replace the hub |
| Firmware refused: “CPU\_DAP\_ENABLE” | Project config disables JTAG in CCFG | Remove `CCFG_CONF_JTAG_INTERFACE_DISABLE` (or similar) from `project-conf.h` |
| Firmware refused: “no CCFG block” | Partial binary or wrong chip | Upload the ELF produced by Contiki-NG |
| Experiment fails with “flashing failed on node(s) …” | One board failed to program | Read `events.jsonl` for the reason; untick “Abort if any node fails” to run with the rest |
| Submission refused: “overlaps existing reservation(s)” | Another booking on those nodes | Reservations → Check availability; pick other nodes or times |
| Experiment marked failed after a central restart | Runs do not survive a restart of the central service | Use Repeat; it replays the same specification |
| Periodic PDR dips on some channels | Campus Wi-Fi on overlapping channels | Survey the channels; restrict the TSCH hopping sequence (`TSCH_CONF_DEFAULT_HOPPING_SEQUENCE`) |
| Browser certificate warning | Self-signed certificate | Import `/opt/tischlab/central.crt` on lab PCs, or install an institutional certificate |

Logs from unreserved nodes are kept only in memory (2,000 lines per node), by design. Each gateway keeps a rotating local copy of every node's output in `/var/log/tischlab/serial/` (20 MB per file, four files per node).

## Scaling and extensions

The design grows by adding gateways; nothing in the central node is tied to 8 × 5.

- **More nodes per gateway:** a 7-port hub takes up to 7 LaunchPads per Pi with no code change. Node numbers, ports and gateways are data in the inventory, and the node wall draws whatever grid exists.
- **More gateways:** register, install, plug in. Each gateway is one WebSocket on the central node; for hundreds of gateways or many concurrent users, move SQLite to PostgreSQL and put a message broker (for example MQTT) between the hub and the gateways.
- **Other boards:** add one entry to the gateway's `BOARD_PROFILES` (OpenOCD config, EUI-64 address, reset register) and to the central node's `BOARDS` table. TI's sub-GHz LaunchPads (CC1312R1, CC1352R1) use the same XDS110 and have OpenOCD configs (`ti_cc13x2_launchpad.cfg`), though they are untested here. Boards with other debuggers need their own OpenOCD interface file.
- **Energy measurement, as IoT-LAB's control node does:** insert a current sensor such as an INA226 in place of each LaunchPad's 3V3 jumper and read it from the Pi over I2C. That needs a small HAT and an agent extension.
- **Packet capture:** Contiki-NG includes the `sensniff` tool. Dedicate a LaunchPad as a sniffer on one channel; TSCH hopping limits what a single-channel sniffer sees.
- **Controlled topologies:** lower the transmit power in firmware (`RADIO_PARAM_TXPOWER`) and spread the gateways across rooms to get multi-hop networks inside one building.
- **Remote access from outside campus:** publish only port 8443 of the central node through the institution's reverse proxy or VPN; gateways never need to be reachable.

## Sources

Pages and source files opened while designing and verifying this system:

- [Adjih et al., FIT IoT-LAB: A Large Scale Open Experimental IoT Testbed, IEEE WF-IoT 2015](https://doi.org/10.1109/WF-IoT.2015.7389098) (the paper this design follows)
- [FIT IoT-LAB website](https://www.iot-lab.info/) and [REST API documentation](https://www.iot-lab.info/docs/tools/api/)
- [OpenOCD: Debug adapter configuration (xds110, adapter serial)](https://openocd.org/doc/html/Debug-Adapter-Configuration.html) and [Flash commands (cc26xx, program, verify\_image)](https://openocd.org/doc/html/Flash-Commands.html)
- [OpenOCD v0.12.0 source](https://github.com/openocd-org/openocd/tree/v0.12.0): `src/jtag/drivers/xds110.c`, `src/flash/nor/cc26xx.c`, `src/flash/startup.tcl`, `src/target/target.c`, `tcl/board/ti_cc26x*_launchpad.cfg`
- [TI XDS110 debug probe guide (xdsdfu, serial numbers, multiple probes)](https://software-dl.ti.com/ccs/esd/documents/xdsdebugprobes/emu_xds110.html)
- [TI E2E: UniFlash is not available on Arm hosts](https://e2e.ti.com/support/microcontrollers/arm-based-microcontrollers-group/arm-based-microcontrollers/f/arm-based-microcontrollers-forum/1006794/uniflash-unable-to-install-uniflash-on-jetson-nx)
- [TI LAUNCHXL-CC26X2R1](https://www.ti.com/tool/LAUNCHXL-CC26X2R1) and [LAUNCHXL-CC2650](https://ti.com/tool/LAUNCHXL-CC2650) product pages
- [Zephyr: CC26x2R1 LaunchPad (OpenOCD flashing, XDS110 firmware, jumpers)](https://docs.zephyrproject.org/latest/boards/ti/cc26x2r1_launchxl/doc/index.html)
- [RIOT: CC2650 LaunchPad (OpenOCD support)](https://doc.riot-os.org/boards/cc2650-launchpad)
- [Contiki-NG wiki: simplelink platform (boards, TSCH support, flashing)](https://github.com/contiki-ng/contiki-ng/wiki/Platform-simplelink)
- [Contiki-NG release/v5.2 source](https://github.com/contiki-ng/contiki-ng/tree/release/v5.2): `os/services/deployment`, `os/services/shell/shell-commands.c`, `os/net/mac/tsch`, `arch/cpu/cc26x0-cc13x0` and `arch/cpu/simplelink-cc13xx-cc26xx` (including TI driverlib `hw_ccfg.h`, `hw_fcfg1.h`, `hw_memmap.h`), `tools/docker/Dockerfile`
- [uhubctl README (Raspberry Pi 5, compatible hubs, udev rules)](https://github.com/mvp/uhubctl)
- [Raspberry Pi 27W USB-C power supply product brief](https://datasheets.raspberrypi.com/power-supply/27w-usb-c-power-supply-product-brief.pdf) and [USB power delivery white paper](https://pip-assets.raspberrypi.com/categories/685-app-notes-guides-whitepapers/documents/RP-009856-WP-1-USB%20Power%20delivery%20on%20Raspberry%20Pi%205.pdf)
- [Raspberry Pi device-tree overlays README (disable-wifi, disable-bt)](https://raw.githubusercontent.com/raspberrypi/linux/rpi-6.12.y/arch/arm/boot/dts/overlays/README)
- [Intel: USB 3.0 radio frequency interference impact on 2.4 GHz wireless devices](https://www.intel.com/content/www/us/en/content-details/841692/usb-3-0-radio-frequency-interference-impact-on-2-4-ghz-wireless-devices-white-paper.html)
- Hub and network prices: [Plugable USB3-HUB7BC](https://plugable.com/products/usb3-hub7bc/drivers), [D-Link DUB-H7](https://www.dlink.com/ro/ro/products/dub-h7-7-port-usb-2-0-hub), [D-Link DUB-H7 at RS](https://uk.rs-online.com/web/p/usb-hubs/2837434?gb=s), [TP-Link TL-SG105](https://www.cdw.com/product/tp-link-tl-sg105-5-port-gigabit-unmanaged-ethernet-network-switch/3187939), [TP-Link UE300](https://www.cdwg.com/product/tp-link-usb-3.0-to-ethernet-lan-network-adapter-ue300-10-100-1000-gigabit/4349842?pfm=srh)
