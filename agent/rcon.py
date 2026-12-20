"""Minimal Factorio RCON client (Source RCON protocol, stdlib only).

  bin/rcon '/players online'              run a console command
  bin/rcon -l 'rcon.print(game.tick)'     run Lua (wrapped in /sc)
  bin/rcon -f lua/observe/resources.lua   run a Lua file

Every call has one deadline (`timeout` seconds) for the whole exchange: connect, login, send
and every read. A stuck read hung the director once (2026-12-19): a per-recv timeout alone
restarts with each byte that trickles in, and a reply that never comes blocked a pass for good.
On the deadline the call raises TimeoutError (an OSError, which the callers already handle).

Calls that take SLOW_MS or longer, and calls that fail, are logged to runtime/logs/rcon-slow.log:
time, tool (program/thread), caller, ms, first 100 characters of the command.

A command's time grows with its length, not only with the work it does (5 kB of Lua: 300 ms;
the same call through a loaded module: 20-50 ms). Code that runs often belongs in a module of
lua/modules, called with module_call (which sends the source inline when it is not loaded).
"""
import os
import socket
import struct
import sys
import threading
import time

from .paths import LUA, RUNTIME, SECRETS

HOST = os.environ.get("RCON_HOST", "127.0.0.1")
PORT = int(os.environ.get("RCON_PORT", "27015"))
SLOW_MS = float(os.environ.get("RCON_SLOW_MS", "250"))
SLOW_LOG = RUNTIME / "logs" / "rcon-slow.log"
SLOW_LOG_MAX = 5 * 1024 * 1024   # bytes; the log is rotated once to .1 beyond this
MAX_PACKET = 64 * 1024 * 1024    # a length field above this is a broken stream, not a reply

_AUTH, _EXEC = 3, 2
_log_lock = threading.Lock()


def _send(sock, req_id, kind, body):
    payload = struct.pack("<ii", req_id, kind) + body.encode("utf-8") + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def _recv(sock, deadline=None):
    """One packet. `deadline` (time.monotonic()) bounds the whole read, not each recv."""
    def read(n):
        buf = bytearray()
        while len(buf) < n:
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"RCON reply not complete in time ({len(buf)} of {n} bytes)")
                sock.settimeout(left)
            chunk = sock.recv(min(n - len(buf), 1 << 20))
            if not chunk:
                raise ConnectionError("RCON connection closed")
            buf += chunk
        return bytes(buf)

    (size,) = struct.unpack("<i", read(4))
    if size < 10 or size > MAX_PACKET:
        raise ConnectionError(f"RCON packet of {size} bytes: the stream is out of step")
    data = read(size)
    req_id, kind = struct.unpack("<ii", data[:8])
    return req_id, kind, data[8:-2].decode("utf-8", "replace")


def _caller():
    """module.function of the first frame outside this file and crew.py (who asked)."""
    f = sys._getframe(2)
    while f and os.path.basename(f.f_code.co_filename) in ("rcon.py", "crew.py"):
        f = f.f_back
    if not f:
        return "?"
    return f"{os.path.splitext(os.path.basename(f.f_code.co_filename))[0]}.{f.f_code.co_name}"


_last_error = {}


def _log_slow(command, ms, error=None):
    try:
        if error:   # a server that is down fails every call: one line per kind of error a minute
            now = time.monotonic()
            if now - _last_error.get(error, -1e9) < 60:
                return
            _last_error[error] = now
        tool = os.path.basename(sys.argv[0] or "?") or "?"
        thread = threading.current_thread().name
        if thread != "MainThread":
            tool += "/" + thread
        text = " ".join(command.split())
        if text.startswith("/sc "):
            text = text[4:]
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{tool}\t{_caller()}\t{ms:.0f} ms"
                + (f"\t{error}" if error else "") + f"\t{text[:100]}\n")
        with _log_lock:
            SLOW_LOG.parent.mkdir(parents=True, exist_ok=True)
            try:
                if SLOW_LOG.stat().st_size > SLOW_LOG_MAX:
                    os.replace(SLOW_LOG, SLOW_LOG.with_suffix(".log.1"))
            except FileNotFoundError:
                pass
            with SLOW_LOG.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass  # the log must never break a call


_local = threading.local()   # .sock, .next_id: one kept connection per thread


def _drop():
    sock = getattr(_local, "sock", None)
    _local.sock = None
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


def _usable(sock):
    """False when the kept connection was closed by the server or has unread bytes on it (a
    reply that came after its call gave up): such a socket is never used again."""
    try:
        sock.setblocking(False)
        try:
            return sock.recv(1, socket.MSG_PEEK) is None   # any data, or b"" (closed): not usable
        except (BlockingIOError, InterruptedError):
            return True
    except OSError:
        return False


def _connection(deadline, timeout):
    """This thread's connection, logged in. A new one is opened when there is none or the kept
    one is not usable. Until 2026-12-20 every call opened and authenticated its own connection
    (a million a day, each a line in the server log)."""
    sock = getattr(_local, "sock", None)
    if sock is not None:
        if getattr(_local, "addr", None) == (HOST, PORT) and _usable(sock):
            return sock
        _drop()
    password = (SECRETS / "rcon-password").read_text().strip()
    sock = socket.create_connection((HOST, PORT), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(max(0.001, deadline - time.monotonic()))
        _send(sock, 1, _AUTH, password)
        req_id, _, _ = _recv(sock, deadline)
        if req_id == -1:
            raise PermissionError("RCON authentication failed")
    except BaseException:
        sock.close()
        raise
    _local.sock, _local.next_id, _local.addr = sock, 2, (HOST, PORT)
    return sock


def run(command, timeout=30):
    """Send one console command and return the server's reply. `timeout` bounds the whole call.
    The command is sent once: after any failure the connection is dropped and the error raised
    (a command that may have run is never sent again here)."""
    began = time.monotonic()
    deadline = began + timeout
    error = None
    try:
        sock = _connection(deadline, timeout)
        try:
            req_id = _local.next_id
            _local.next_id = req_id + 1 if req_id < 2_000_000_000 else 2
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            _send(sock, req_id, _EXEC, command)
            got, _, body = _recv(sock, deadline)
            if got != req_id:
                raise ConnectionError(f"RCON reply {got} to request {req_id}: the stream is out of step")
            return body
        except BaseException:
            _drop()
            raise
    except socket.timeout as e:   # the same class as TimeoutError since 3.10; named for clarity
        error = f"timeout after {timeout} s"
        raise TimeoutError(f"RCON call took more than {timeout} s") from e
    except Exception as e:
        error = type(e).__name__
        raise
    finally:
        ms = (time.monotonic() - began) * 1000
        if error or ms >= SLOW_MS:
            _log_slow(command, ms, error)


def lua(code, timeout=30):
    """Run Lua on the server. Use rcon.print(...) in the code to return a value."""
    return run("/sc " + code, timeout=timeout)


MODULE_RETRY = 300   # seconds before a module found missing is asked again
_missing = {}        # module -> time.time() until which it counts as not loaded


def module_call(module, fn, module_args, header, inline_args, timeout=30):
    """Call `fn` of lua/modules/MODULE.lua, which must return text that starts with "ok".
    The time of a command grows with its length (5 kB of Lua took 300 ms to reach the game,
    2026-12-19), so the code lives in the loaded module and the call sends a few bytes. When the
    module is not loaded (bin/crew load MODULE), its source goes inline once per MODULE_RETRY:
    `header` is Lua that defines the names `inline_args` uses."""
    now = time.time()
    if now >= _missing.get(module, 0):
        out = lua(f'rcon.print(remote.call("claude", "call", "{module}", "{fn}", {module_args}))', timeout=timeout)
        if out.startswith("ok"):
            return out
        _missing[module] = now + MODULE_RETRY
    source = (LUA / "modules" / f"{module}.lua").read_text(encoding="utf-8")
    return lua(f"{header}local M = (function()\n{source}\nend)()\nrcon.print(M.{fn}({inline_args}))", timeout=timeout)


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
