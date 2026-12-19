#!/usr/bin/env python3
"""Minimal Factorio RCON client.

  ./rcon.py '/players'                 run a console command
  ./rcon.py -l 'rcon.print(game.tick)' run Lua (wrapped in /sc)
  ./rcon.py -f script.lua              run a Lua file
"""
import os
import socket
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("RCON_HOST", "127.0.0.1")
PORT = int(os.environ.get("RCON_PORT", "27015"))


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
    with open(os.path.join(HERE, ".rcon-password")) as f:
        password = f.read().strip()
    with socket.create_connection((HOST, PORT), timeout=timeout) as sock:
        _send(sock, 1, 3, password)
        req_id, _, _ = _recv(sock)
        if req_id == -1:
            raise PermissionError("RCON authentication failed")
        _send(sock, 2, 2, command)
        return _recv(sock)[2]


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    if args[0] == "-l":
        command = "/sc " + " ".join(args[1:])
    elif args[0] == "-f":
        with open(args[1]) as f:
            command = "/sc " + f.read()
    else:
        command = " ".join(args)
    out = run(command)
    if out:
        print(out.rstrip("\n"))


if __name__ == "__main__":
    main()
