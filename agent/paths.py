"""Locations shared by the agent modules, and the one way to write a file others read."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ROOT / "secrets"
RUNTIME = ROOT / "runtime"
OVERLAY = RUNTIME / "overlay"
LUA = ROOT / "lua"


def write_atomic(path, text):
    """Write a file other processes read (plans, config) so they never see half of it: a temporary
    file in the same directory, then one rename. The name does not end in .json: plans/ is globbed."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return path
