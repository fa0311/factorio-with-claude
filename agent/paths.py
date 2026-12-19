"""Locations shared by the agent modules."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ROOT / "secrets"
RUNTIME = ROOT / "runtime"
OVERLAY = RUNTIME / "overlay"
LUA = ROOT / "lua"
