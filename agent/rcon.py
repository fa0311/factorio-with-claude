"""Minimal Factorio RCON client (Source RCON protocol, stdlib only).

  bin/rcon '/players online'              run a console command
  bin/rcon -l 'rcon.print(game.tick)'     run Lua (wrapped in /sc)
  bin/rcon -f lua/observe/resources.lua   run a Lua file
"""
import os
import socket
import struct
import sys

from .paths import SECRETS

HOST = os.environ.get("RCON_HOST", "127.0.0.1")
PORT = int(os.environ.get("RCON_PORT", "27015"))

_AUTH, _EXEC = 3, 2


def _send(sock, req_id, kind, body):
    payload = struct.pack("<ii", req_id, kind) + body.encode("utf-8") + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def _recv(sock):
    def read(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("RCON connection closed")
            buf += chunk
        return buf

    (size,) = struct.unpack("<i", read(4))
    data = read(size)
    req_id, kind = struct.unpack("<ii", data[:8])
    return req_id, kind, data[8:-2].decode("utf-8", "replace")


def run(command, timeout=30):
    """Send one console command and return the server's reply."""
    password = (SECRETS / "rcon-password").read_text().strip()
    with socket.create_connection((HOST, PORT), timeout=timeout) as sock:
        _send(sock, 1, _AUTH, password)
        req_id, _, _ = _recv(sock)
        if req_id == -1:
            raise PermissionError("RCON authentication failed")
        _send(sock, 2, _EXEC, command)
        return _recv(sock)[2]


def lua(code, timeout=30):
    """Run Lua on the server. Use rcon.print(...) in the code to return a value."""
    return run("/sc " + code, timeout=timeout)


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    if args[0] == "-l":
        out = lua(" ".join(args[1:]))
    elif args[0] == "-f":
        with open(args[1], encoding="utf-8") as f:
            out = lua(f.read())
    else:
        out = run(" ".join(args))
    if out:
        print(out.rstrip("\n"))
