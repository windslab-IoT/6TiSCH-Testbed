# Reference firmware: tb-6tisch-collect

`tb-6tisch-collect` is a Contiki-NG 6TiSCH data-collection application for the testbed. It doubles as the
reference image for the hardware acceptance test. Every node runs TSCH and RPL Lite. Each non-root node
sends one UDP packet (port 5678) to the RPL root every `TB_SEND_INTERVAL` seconds, jittered by ±25 %.
The packet carries the TSCH Absolute Slot Number (ASN) at send time, so the root computes end-to-end
latency in timeslots on the network's own clock. No host clock is involved.

## Prebuilt images

Built with Contiki-NG `release/v5.2` and xPack GNU Arm Embedded GCC 10.3.1 (the compiler version of the
official `contiker/contiki-ng` Docker image), with the default options below. Each `.json` file records
the build and is meant to be uploaded as the image's metadata.

| Image | Board | Role | SHA-256 (prefix) | Flash (text + data) | RAM (data + bss) |
| --- | --- | --- | --- | --- | --- |
| `tb-collect-node-cc2650.elf` | LAUNCHXL-CC2650 | sender | `9303797110c7` | 97,745 of 131,072 bytes | 14,204 of 20,480 bytes |
| `tb-collect-root-cc2650.elf` | LAUNCHXL-CC2650 | RPL root | `4eef05ae87aa` | 97,789 of 131,072 bytes | 14,204 of 20,480 bytes |
| `tb-collect-node-cc26x2r1.elf` | LAUNCHXL-CC26X2R1 (CC2652R1) | sender | `06e432303c84` | 108,314 of 360,448 bytes | 16,056 of 81,920 bytes |
| `tb-collect-root-cc26x2r1.elf` | LAUNCHXL-CC26X2R1 (CC2652R1) | RPL root | `bafca41be3e9` | 108,354 of 360,448 bytes | 16,056 of 81,920 bytes |

Rebuilding from this tree with the same Contiki-NG release and compiler reproduces these files bit for
bit. The images contain no build paths. Outside a git checkout the version string is `dev`; inside one it
is the output of `git describe`. Set `TB_FW_VERSION=...` to pin it.

## Building

You need a Contiki-NG `release/v5.2` tree with its submodules (the TI driver libraries are submodules):

```bash
git clone --branch release/v5.2 --depth 1 --recurse-submodules --shallow-submodules \
    https://github.com/contiki-ng/contiki-ng.git
```

Then build either inside Contiki-NG's Docker image (no local toolchain) or natively with GCC 10.3:

```bash
firmware/build.sh --contiki ../contiki-ng --docker
PATH=/opt/xpack-arm-none-eabi-gcc-10.3.1-2.3/bin:$PATH firmware/build.sh --contiki ../contiki-ng
```

With `--docker` the script uses the image Contiki-NG's own CI uses for that tree,
`contiker/contiki-ng:<hash>`, where the hash comes from the tree's `tools/docker/print-dockerhash.sh`.
For `release/v5.2` that image has GNU Arm Embedded 10.3-2021.10. `--image contiker/contiki-ng:latest`
overrides the choice. The image's entrypoint maps its user to your UID and GID, so do not add
`docker run -u`. For the native build, the prebuilt images used xPack GNU Arm Embedded GCC 10.3.1-2.3,
the xPack build of the same Arm 10.3-2021.10 release
([xPack releases](https://xpack.github.io/arm-none-eabi-gcc/releases/)).

`build.sh` builds node and root images for both boards and writes them, each with its metadata JSON, to
`firmware/dist/`. Make options go after `--`:

```bash
firmware/build.sh --contiki ../contiki-ng -- TB_SEND_INTERVAL=10 MAKE_WITH_ORCHESTRA=1
```

To build one image by hand:

```bash
cd firmware/tb-6tisch-collect
make CONTIKI=/path/to/contiki-ng TARGET=cc26x0-cc13x0 BOARD=launchpad/cc2650 TB_ROOT=1   # CC2650
make CONTIKI=/path/to/contiki-ng TARGET=simplelink BOARD=launchpad/cc26x2r1              # CC2652R1
```

| Option | Default | Effect |
| --- | --- | --- |
| `TB_ROOT=1` | `0` | Build the RPL root image |
| `TB_DEPLOYMENT=1` | `0` | Compile in `tb-deployment.c` so `node_id` equals the testbed node number |
| `TB_SEND_INTERVAL=<s>` | `30` | Mean send interval |
| `TB_STATS_PERIOD=<s>` | `60` | Period of the `TB:STAT` record |
| `MAKE_WITH_ORCHESTRA=1` | `0` | Use the Orchestra scheduler instead of the 6TiSCH minimal schedule |
| `TB_FW_VERSION=<text>` | `git describe` or `dev` | Version string printed in `TB:BOOT` |

### Toolchain findings

These three apply to any Contiki-NG application you build for the testbed.

- **Use GCC 10.3.** Ubuntu 24.04's packaged `arm-none-eabi-gcc` 13.2 stops in Contiki-NG v5.2's
  `os/lib/random.c` because `PRIx64` is undefined with its newlib. GCC 10.3.1 from xPack and the Docker
  image both work.
- **CC2650 + TSCH + GCC 10.3 needs `tb-compat.c`.** Without it the link fails on `__exidx_start` and
  `_exit`. The 64-bit division helpers in libgcc, used by the TSCH radio code, reference the ARM
  exception personality routines, and those drag in the C++ unwinder. The stock
  `examples/6tisch/simple-node` fails the same way. Copy `tb-compat.c` (three empty routines) into your
  project and add it for `TARGET=cc26x0-cc13x0` only, as this Makefile does.
- **Use `TARGET=cc26x0-cc13x0` for the CC2650**, not `simplelink`. The `simplelink` platform is used for
  the CC2652R1.

## Root and node identity

- **Root:** flash the root image on one node, or send `rpl-set-root 1` to any node through the shell.
  The second way is a `serial_write` timeline step in an experiment, or **Send line…** on the node wall.
  The node prints `TB:ROOT started=1 via=shell` when the change takes effect.
- **Node numbers:** by default `node_id` comes from the last two bytes of the EUI-64. To make it equal
  the testbed node number, download the deployment file from the Nodes page (or
  `GET /api/nodes/deployment.c`). Save it as `tb-deployment.c` and build with `TB_DEPLOYMENT=1`. With a
  deployment mapping, node `TB_ROOT_ID` (default 1) also starts as root automatically.

## Log records

The application prints one machine-readable record per line, `TB:<TYPE> key=value ...`; every other line is
ordinary Contiki-NG output. `analysis/analyze.py` parses these records from an experiment bundle.

| Record | Printed by | Fields |
| --- | --- | --- |
| `TB:BOOT` | every node at start | `fw`, `ver`, `board`, `id` (node_id), `lladdr` (EUI-64), `root_cfg`, `send_s`, `stats_s` |
| `TB:ROOT` | a node that became RPL root | `started=1`, plus `via=shell` when set at run time |
| `TB:TX` | sender, per packet | `seq`, `asn` (hex), `dst` (last two bytes of the root address) |
| `TB:RX` | root, per packet | `src`, `seq`, `asn_tx`, `asn_rx`, `lat_slots`, `hops`, `len` |
| `TB:NOROUTE` | sender without a route | `seq`, `assoc` |
| `TB:STAT` | every node every `TB_STATS_PERIOD` s | `id`, `assoc`, `coord`, `asn`, `ts` (time source), `parent`, `rank`, `reach`, `nbrs`, `tx_seq`, `es` (Energest ticks per second); `cpu`, `lpm`, `deep`, `rx`, `tx`, `total` as 32-bit Energest tick counters |
| `TB:BADPKT` | receiver of a malformed packet | `len` or `magic` |

Latency is `lat_slots` × the slot length. On CC26xx the TSCH timeslot is 328 RTC ticks, 10.0098 ms rather
than the nominal 10 ms, so pass `--slot-ms 10.0098` to the analysis tool. The Energest counters wrap at
2^32 ticks, about 18 hours at the CC26xx's 65,536 ticks per second. The analysis tool uses differences
modulo 2^32, which stay correct while consecutive `TB:STAT` records are less than one wrap apart.

## Uploading

Upload the image with its metadata in the web UI (Firmware page; the JSON goes into the metadata field)
or with the CLI:

```bash
python3 cli/tbctl.py firmware upload firmware/dist/tb-collect-node-cc2650.elf \
        --name tb-collect-node-cc2650 --meta firmware/dist/tb-collect-node-cc2650.json
```

On upload the server checks the image. It decodes the CCFG area and refuses images that would disable the
debug port. It matches the image size and layout to the chip family. It warns about a CCFG IEEE-address
override, since that would give every node the same link-layer address.

## Writing your own firmware for the testbed

- Keep JTAG enabled; Contiki-NG's default CCFG does.
- Include the shell (`MODULES += $(CONTIKI_NG_SERVICES_DIR)/shell`) so experiments can control the node
  at run time.
- Print your own `TB:` records for anything you want to analyse. The serial link runs at 115200 baud,
  so keep stack logs at `WARN`.
- The LaunchPads' external SPI flash keeps its contents when the testbed reflashes or erases the MCU.
  Clear it in your firmware if a previous user may have written to it.
