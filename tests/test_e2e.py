"""End-to-end test of the complete system on the virtual lab (no hardware needed).

Starts the central server with TLS, eight gateway agents and 40 emulated
LaunchPads, then exercises every user-facing feature through the REST API and
the WebSocket, exactly as the web UI and tbctl do.

    pip install -r central/requirements.txt -r gateway/requirements.txt pytest websockets
    pytest -v tests/test_e2e.py        # about 2-3 minutes
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import ssl
import struct
import sys
import time
import uuid
import zipfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "sim"))
sys.path.insert(0, os.path.join(REPO, "analysis"))
from demo_lab import Api, DemoLab  # noqa: E402

FW_DIR = os.environ.get("TISCHLAB_TEST_FW", os.path.join(REPO, "firmware", "prebuilt"))
sys.path.insert(0, os.path.join(REPO, "central"))
FAILING_PROBE = "L0405SIM"   # gw04 port 5 -> node 20: mock OpenOCD fails to program it
S: dict = {}


def wait_for(fn, timeout=30.0, step=0.25, what="condition"):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = fn()
        if last:
            return last
        time.sleep(step)
    raise AssertionError(f"timed out waiting for {what}; last={last!r}")


def multipart(path: str, fields: dict, data: bytes | None = None) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{os.path.basename(path)}"'
               f'\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    out.append(data if data is not None else open(path, "rb").read())
    out.append(f"\r\n--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


def elf_image(name: str, fmt: str) -> bytes:
    """Convert a prebuilt ELF to Intel HEX or a 0xFF-filled binary (like objcopy)."""
    from tischlab_central.firmware import _parse_elf
    img, _ = _parse_elf(open(os.path.join(FW_DIR, name), "rb").read())
    if fmt == "bin":
        buf = bytearray(b"\xff" * img.highest)
        for a, d in img.segs:
            buf[a:a + len(d)] = d
        return bytes(buf)
    lines, base = [], None
    for a, d in img.segs:
        for off in range(0, len(d), 16):
            addr = a + off
            if addr >> 16 != base:
                base = addr >> 16
                rec = bytes([2, 0, 0, 4, base >> 8, base & 0xFF])
                lines.append(":" + (rec + bytes([-sum(rec) & 0xFF])).hex().upper())
            chunk = d[off:off + 16]
            rec = bytes([len(chunk), (addr >> 8) & 0xFF, addr & 0xFF, 0]) + chunk
            lines.append(":" + (rec + bytes([-sum(rec) & 0xFF])).hex().upper())
    lines.append(":00000001FF")
    return ("\n".join(lines) + "\n").encode()


def upload(api: Api, path: str, name: str, data: bytes | None = None, expect=(200,), **fields):
    body, ctype = multipart(path, dict(name=name, **fields), data)
    return api.req("POST", "/api/firmware", raw=body, ctype=ctype, expect=expect)


@pytest.fixture(scope="module", autouse=True)
def lab():
    for f in ("tb-collect-node-cc2650.elf", "tb-collect-root-cc2650.elf", "tb-collect-node-cc26x2r1.elf"):
        if not os.path.exists(os.path.join(FW_DIR, f)):
            pytest.skip(f"test firmware {f} missing in {FW_DIR} (run firmware/build.sh)")
    lab = DemoLab("/tmp/tischlab-e2e", gateways=8, nodes=5, port=18443, tls=True,
                  fail_serials=FAILING_PROBE, flash_delay=0.6, send_interval=1.0)
    lab.start()
    S["lab"] = lab
    S["admin"] = lab.api
    yield lab
    lab.stop()


def user_api(name: str) -> Api:
    api = Api(S["lab"].url, S["lab"].cafile)
    api.login(name, f"{name}-password")
    return api


# ----------------------------------------------------------------------------- tests
def test_01_inventory_and_identification():
    lab, admin = S["lab"], S["admin"]
    nodes = lab.assign_nodes()
    assert [n["id"] for n in nodes] == list(range(1, 41))
    wait_for(lambda: sum(n["live"].get("serial_open", False) for n in admin.req("GET", "/api/nodes")) == 40,
             what="40 serial ports open")
    gws = admin.req("GET", "/api/gateways")
    assert len(gws) == 8 and all(g["online"] for g in gws)
    assert all(g["info"].get("openocd") == "0.12.0" for g in gws)
    res = admin.req("POST", "/api/nodes/actions", {"action": "read_eui64", "nodes": list(range(1, 41))})
    assert all(r["ok"] for r in res["results"]), res
    euis = {r["node"]: r["data"]["eui64"] for r in res["results"]}
    assert euis[1] == "00124b000a000101" and euis[40] == "00124b000a000805"
    dep_c = admin.req("GET", "/api/nodes/deployment.c")
    text = dep_c.decode() if isinstance(dep_c, bytes) else dep_c
    assert text.count("0x00,0x12,0x4b") == 40 and "tb_deployment[]" in text


def test_02_firmware_upload_and_safety_checks():
    admin = S["admin"]
    f1 = upload(admin, os.path.join(FW_DIR, "tb-collect-node-cc2650.elf"), "tb-node-cc2650",
                public="true", meta=open(os.path.join(FW_DIR, "tb-collect-node-cc2650.json")).read())
    assert f1["family"] == "cc26x0" and f1["format"] == "elf" and f1["errors"] == []
    f2 = upload(admin, "tb-collect-root-cc2650.hex", "tb-root-cc2650", public="true",
                data=elf_image("tb-collect-root-cc2650.elf", "hex"))
    assert f2["family"] == "cc26x0" and f2["format"] == "ihex"
    f3 = upload(admin, os.path.join(FW_DIR, "tb-collect-node-cc26x2r1.elf"), "tb-node-cc26x2r1",
                public="true")
    assert f3["family"] == "cc26x2"
    S["fw"] = {"cc2650": f1["id"], "cc2650_root": f2["id"], "cc26x2": f3["id"]}
    # CCFG with the CPU debug port disabled must be rejected
    img = bytearray(elf_image("tb-collect-node-cc2650.elf", "bin"))
    assert len(img) == 0x20000
    fb = upload(admin, "tb-node-cc2650.bin", "bin-variant", data=bytes(img))
    assert fb["family"] == "cc26x0" and fb["format"] == "bin"
    off = 0x20000 - 0x58 + 15 * 4                    # CCFG_TAP_DAP_0
    word = struct.unpack_from("<I", img, off)[0] & ~0x00FF0000
    struct.pack_into("<I", img, off, word)
    r = upload(admin, "locked.bin", "locked", data=bytes(img), expect=(422,))
    assert "CPU_DAP_ENABLE" in json.dumps(r)
    # A truncated binary has no CCFG and must be rejected
    r = upload(admin, "short.bin", "short", data=bytes(img[:4096]), expect=(422,))
    assert "CCFG" in json.dumps(r)


def test_03_users_and_reservations():
    admin = S["admin"]
    for name in ("alice", "bob"):
        admin.req("POST", "/api/users", {"username": name, "password": f"{name}-password",
                                         "role": "researcher", "full_name": name.title()})
    alice, bob = user_api("alice"), user_api("bob")
    S["alice"], S["bob"] = alice, bob
    r = alice.req("POST", "/api/reservations", {"nodes": list(range(1, 21)), "duration_minutes": 60,
                                                "purpose": "e2e alice"})
    assert r["nodes"] == list(range(1, 21))
    err = bob.req("POST", "/api/reservations", {"nodes": [20, 21], "duration_minutes": 30},
                  expect=(400,))
    assert "overlaps" in err["detail"]
    bob.req("POST", "/api/reservations", {"nodes": list(range(21, 41)), "duration_minutes": 60})
    nodes = alice.req("GET", "/api/nodes")
    assert sum(n["mine"] for n in nodes) == 20


def test_04_access_control():
    alice, bob, lab = S["alice"], S["bob"], S["lab"]
    err = bob.req("POST", "/api/nodes/actions", {"action": "reset", "nodes": [1]}, expect=(403,))
    assert "no active reservation" in err["detail"]
    alice.req("GET", "/api/nodes/25/logs", expect=(403,))
    anon = Api(lab.url, lab.cafile)
    anon.req("GET", "/api/nodes", expect=(401,))
    # Cookie-authenticated POST without the X-Requested-With header is refused (CSRF)
    import http.cookiejar
    import urllib.request
    ctx = ssl.create_default_context(cafile=lab.cafile)
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),
                                     urllib.request.HTTPCookieProcessor(jar))
    op.open(urllib.request.Request(lab.url + "/api/auth/login", method="POST",
                                   data=json.dumps({"username": "alice", "password": "alice-password"}).encode(),
                                   headers={"Content-Type": "application/json"}))
    try:
        op.open(urllib.request.Request(lab.url + "/api/reservations", method="POST",
                                       data=b'{"nodes":[1],"duration_minutes":5}',
                                       headers={"Content-Type": "application/json"}))
        raise AssertionError("CSRF guard missing")
    except urllib.error.HTTPError as e:
        assert e.code == 403


def test_05_parallel_flash_with_failure_reporting():
    alice = S["alice"]
    fw = S["fw"]["cc2650"]
    t0 = time.time()
    dep = alice.req("POST", "/api/deployments", {"assignments": {str(n): fw for n in range(1, 21)}})
    d = wait_for(lambda: (lambda x: x if x["status"] != "running" else None)(
        alice.req("GET", f"/api/deployments/{dep['id']}")), timeout=60, what="deployment")
    elapsed = time.time() - t0
    assert d["status"] == "partial", d["status"]
    failed = [int(n) for n, r in d["results"].items() if not r["ok"]]
    assert failed == [20], failed
    assert "programming failed" in d["results"]["20"]["error"]
    # 20 nodes on 4 gateways flash in parallel: far below 20 sequential flashes
    assert elapsed < 20 * 0.9, elapsed
    nodes = {n["id"]: n for n in alice.req("GET", "/api/nodes")}
    assert nodes[1]["current_fw_id"] == fw and nodes[20]["current_fw_id"] is None


def test_06_verify_and_board_mismatch():
    alice, fw = S["alice"], S["fw"]
    r = alice.req("POST", "/api/nodes/actions", {"action": "verify", "nodes": [1, 2],
                                                 "args": {"firmware_id": fw["cc2650"]}})
    assert all(x["ok"] and x["data"]["match"] for x in r["results"])
    r = alice.req("POST", "/api/nodes/actions", {"action": "verify", "nodes": [3],
                                                 "args": {"firmware_id": fw["cc2650_root"]}})
    assert not r["results"][0]["ok"] and "verification failed" in r["results"][0]["error"]
    r = alice.req("POST", "/api/nodes/actions", {"action": "flash", "nodes": [4],
                                                 "args": {"firmware_id": fw["cc26x2"]}})
    assert not r["results"][0]["ok"] and "targets cc26x2" in r["results"][0]["error"]


def test_07_reset_halt_hold_power():
    alice = S["alice"]

    def act(action, nodes):
        r = alice.req("POST", "/api/nodes/actions", {"action": action, "nodes": nodes})
        assert all(x["ok"] for x in r["results"]), r
        return r

    def live(n):
        return {x["id"]: x for x in alice.req("GET", "/api/nodes")}[n]["live"]

    act("reset", [5, 6])
    act("halt", [5])
    assert live(5)["cpu"] == "halted"
    act("resume", [5])
    assert live(5)["cpu"] == "running"
    act("reset_hold", [6])
    assert live(6)["cpu"] == "reset"
    act("reset_release", [6])
    r = alice.req("POST", "/api/nodes/actions", {"action": "resume", "nodes": [6]})
    assert not r["results"][0]["ok"] and "not in a halt state" in r["results"][0]["error"]
    act("power_off", [7])
    wait_for(lambda: live(7)["present"] is False and live(7)["power"] == "off", what="node 7 off")
    r = alice.req("POST", "/api/nodes/actions", {"action": "reset", "nodes": [7]})
    assert not r["results"][0]["ok"] and "not present" in r["results"][0]["error"]
    act("power_on", [7])
    wait_for(lambda: live(7)["serial_open"], what="node 7 serial back")
    act("power_cycle", [8])
    wait_for(lambda: live(8)["present"] and live(8)["serial_open"], what="node 8 back")


def test_08_live_logs_and_shell():
    from websockets.sync.client import connect
    lab, alice = S["lab"], S["alice"]
    ctx = ssl.create_default_context(cafile=lab.cafile)
    url = lab.url.replace("https", "wss") + f"/api/ws?token={alice.token}"
    with connect(url, ssl=ctx, open_timeout=10) as ws:
        ws.send(json.dumps({"op": "subscribe_logs", "nodes": [1, 2, 3, 25]}))
        sub = None
        t0 = time.time()
        while time.time() - t0 < 10:
            ev = json.loads(ws.recv(timeout=10))
            if ev["type"] == "subscribed":
                sub = ev
                break
        assert sub["nodes"] == [1, 2, 3] and sub["denied"] == [25]
        alice.req("POST", "/api/nodes/actions", {"action": "serial_write", "nodes": [1],
                                                 "args": {"line": "rpl-set-root 1"}})
        seen_root = seen_rx = False
        t0 = time.time()
        while time.time() - t0 < 25 and not (seen_root and seen_rx):
            ev = json.loads(ws.recv(timeout=25))
            if ev["type"] == "log" and ev["node"] == 1:
                text = " ".join(l[1] for l in ev["lines"])
                seen_root |= "TB:ROOT started=1" in text
                seen_rx |= "TB:RX" in text
        assert seen_root and seen_rx
    recent = alice.req("GET", "/api/nodes/1/logs?n=50")
    assert any("TB:" in t for _, t in recent)
    # leave the shared radio space quiet for the next user
    r = alice.req("POST", "/api/nodes/actions", {"action": "erase", "nodes": list(range(1, 21))})
    assert all(x["ok"] for x in r["results"])


def test_09_experiment_with_failure_timeline_and_bundle():
    bob, fw = S["bob"], S["fw"]
    spec = {
        "name": "e2e tsch failure recovery", "description": "virtual lab",
        "nodes": list(range(21, 41)), "duration": 24,
        "firmware": {"default": fw["cc2650"], "per_node": {str(n): fw["cc26x2"] for n in range(31, 41)}},
        "options": {"verify": True, "start_mode": "reset", "stop_action": "erase"},
        "timeline": [
            {"at": 1, "action": "serial_write", "nodes": [21], "args": {"line": "rpl-set-root 1"}},
            {"at": 7, "action": "power_off", "nodes": [25]},
            {"at": 13, "action": "power_on", "nodes": [25]},
            {"at": 5, "action": "random_failures",
             "args": {"count": 2, "mode": "halt", "duration": 4, "seed": 7,
                      "nodes": list(range(26, 31)), "window": [5, 8]}},
            {"at": 16, "action": "mark", "args": {"label": "steady state"}},
        ]}
    exp = bob.req("POST", "/api/experiments", spec)
    eid = exp["id"]
    S["exp"] = eid
    halts = [e for e in exp["spec"]["timeline"] if e["action"] == "halt"]
    assert len(halts) == 2 and all(26 <= e["nodes"][0] <= 30 for e in halts)
    e = wait_for(lambda: (lambda x: x if x["status"] in ("completed", "failed", "cancelled") else None)(
        bob.req("GET", f"/api/experiments/{eid}")), timeout=150, step=1, what="experiment end")
    assert e["status"] == "completed", e.get("error")
    assert e["result"]["flash"]["ok"] == 20
    assert all(e["log_lines"][str(n)] > 5 for n in range(21, 41) if n != 25)
    events = bob.req("GET", f"/api/experiments/{eid}/events")
    acts = [(x["action"], x["node"]) for x in events if x["kind"] == "result" and x["ok"]]
    assert ("power_off", 25) in acts and ("power_on", 25) in acts
    assert sum(1 for a, _ in acts if a == "resume") == 2
    assert sum(1 for x in events if x["kind"] == "stop" and x["ok"]) == 20
    data = bob.req("GET", f"/api/experiments/{eid}/bundle.zip")
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    root = f"experiment-{eid:05d}/"
    sums = z.read(root + "SHA256SUMS").decode().split("\n")
    for line in filter(None, sums):
        h, path = line.split("  ", 1)
        assert hashlib.sha256(z.read(root + path)).hexdigest() == h, path
    man = json.loads(z.read(root + "manifest.json"))
    assert {f["sha256"][:12] for f in man["firmware"]} == {
        n.split("/")[-1][:12] for n in names if "/firmware/" in n}
    assert all(g.get("agent_version") for g in man["result"]["gateways"].values())
    path = "/tmp/tischlab-e2e/bundle.zip"
    open(path, "wb").write(data)
    S["bundle"] = path


def test_10_analysis_of_bundle():
    import analyze
    res = analyze.analyse(analyze.Bundle(S["bundle"]), slot_ms=10, window=4)
    assert res["roots"] == [21]
    assert res["network"]["sent"] > 100
    assert 0.5 < res["network"]["pdr"] <= 1.0
    rec = {(r["node"], r["failure"]) for r in res["recovery"]}
    assert (25, "power_off") in rec and sum(1 for r in res["recovery"] if r["failure"] == "halt") == 2
    p25 = next(r for r in res["recovery"] if r["node"] == 25)
    assert p25["time_to_first_delivered_s"] is not None


def test_11_clone_and_cancel():
    bob = S["bob"]
    eid = S["exp"]
    c = bob.req("POST", f"/api/experiments/{eid}/clone", {"start": time.time() + 3600})
    clone = bob.req("GET", f"/api/experiments/{c['id']}")
    assert clone["status"] == "scheduled" and clone["parent_id"] == eid
    orig = bob.req("GET", f"/api/experiments/{eid}")
    assert clone["spec"]["timeline"] == orig["spec"]["timeline"]  # same expanded failures
    assert bob.req("POST", f"/api/experiments/{c['id']}/cancel")["status"] == "cancelled"
    late = {"name": "late recovery", "nodes": [21, 22], "duration": 30,
            "timeline": [{"at": 5, "action": "random_failures",
                          "args": {"count": 1, "seed": 1, "window": [5, 20], "duration": 15}}]}
    err = bob.req("POST", "/api/experiments", late, expect=(400,))
    assert "after the experiment ends" in err["detail"]
    run = bob.req("POST", "/api/experiments", {"name": "cancel me", "nodes": [21, 22],
                                               "duration": 60, "options": {"start_mode": "none"}})
    wait_for(lambda: bob.req("GET", f"/api/experiments/{run['id']}")["status"] == "running",
             timeout=30, what="running")
    bob.req("POST", f"/api/experiments/{run['id']}/cancel")
    wait_for(lambda: bob.req("GET", f"/api/experiments/{run['id']}")["status"] == "cancelled",
             timeout=30, what="cancelled")


def test_12_gateway_outage_and_reconnect():
    lab, admin = S["lab"], S["admin"]
    lab.stop_gateway("gw08")
    wait_for(lambda: not {g["id"]: g for g in admin.req("GET", "/api/gateways")}["gw08"]["online"],
             what="gw08 offline")
    r = admin.req("POST", "/api/nodes/actions", {"action": "reset", "nodes": [36]})
    assert not r["results"][0]["ok"] and "offline" in r["results"][0]["error"]
    lab.start_gateway("gw08")
    wait_for(lambda: {g["id"]: g for g in admin.req("GET", "/api/gateways")}["gw08"]["online"],
             timeout=40, what="gw08 back")
    wait_for(lambda: {n["id"]: n for n in admin.req("GET", "/api/nodes")}[36]["live"].get("present"),
             what="node 36 present")
