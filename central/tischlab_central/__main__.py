"""Run the central node:  python -m tischlab_central [serve|manage ...]

  serve                      start the web server (default)
  add-user NAME ROLE         create a user (prompts for the password)
  passwd NAME                set a user's password
  add-gateway ID [NAME]      register a gateway and print its token
  gateway-token ID           rotate a gateway token and print it
  add-node ID GW SERIAL BOARD   assign an XDS110 probe to a node ID
  list                       show gateways and nodes
"""
from __future__ import annotations

import getpass
import logging
import sys
import time

from .auth import hash_password, new_token, token_hash
from .config import BOARDS, load_settings
from .db import DB


def serve() -> None:
    import uvicorn

    from .app import create_app

    s = load_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    kw = {}
    if s.tls_cert and s.tls_key:
        kw = {"ssl_certfile": s.tls_cert, "ssl_keyfile": s.tls_key}
    uvicorn.run(create_app(s), host=s.host, port=s.port, proxy_headers=False,
                ws_max_size=16 * 2 ** 20, log_level="info", **kw)


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "serve"
    if cmd == "serve":
        serve()
        return 0
    s = load_settings()
    db = DB(s.db_path)
    if cmd == "add-user" and len(argv) == 3:
        name, role = argv[1], argv[2]
        if role not in ("admin", "researcher"):
            print("role must be admin or researcher")
            return 2
        pw = getpass.getpass(f"password for {name}: ")
        db.x("INSERT INTO users(username, pw_hash, role, created_at) VALUES (?,?,?,?)",
             name, hash_password(pw), role, time.time())
        print(f"user {name} created")
    elif cmd == "passwd" and len(argv) == 2:
        pw = getpass.getpass(f"new password for {argv[1]}: ")
        db.x("UPDATE users SET pw_hash=? WHERE username=?", hash_password(pw), argv[1])
        print("password updated")
    elif cmd in ("add-gateway", "gateway-token") and len(argv) >= 2:
        gid = argv[1]
        tok = new_token("tlg")
        if cmd == "add-gateway":
            db.x("INSERT INTO gateways(id, name, token_hash, created_at) VALUES (?,?,?,?)",
                 gid, argv[2] if len(argv) > 2 else gid, token_hash(tok), time.time())
        else:
            db.x("UPDATE gateways SET token_hash=? WHERE id=?", token_hash(tok), gid)
        print(tok)
    elif cmd == "add-node" and len(argv) == 5:
        nid, gw, serial, board = int(argv[1]), argv[2], argv[3], argv[4]
        if board not in BOARDS:
            print(f"board must be one of {sorted(BOARDS)}")
            return 2
        db.x("INSERT INTO nodes(id, gateway_id, probe_serial, board) VALUES (?,?,?,?)",
             nid, gw, serial, board)
        print(f"node {nid} -> {gw}/{serial} ({board}); restart the gateway agent or use the web UI")
    elif cmd == "list":
        for g in db.q("SELECT id, name, last_seen FROM gateways ORDER BY id"):
            print(f"gateway {g['id']:<8} {g['name']}")
        for n in db.q("SELECT id, gateway_id, probe_serial, board, eui64 FROM nodes ORDER BY id"):
            print(f"node {n['id']:>3} {n['gateway_id']:<8} {n['probe_serial']:<10} {n['board']:<20} "
                  f"{n['eui64']}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
