"""Compatibility entry point for the documented `nova_ai` command."""
from runpy import run_path
from pathlib import Path

run_path(str(Path(__file__).with_name("NOVA AI.py")), run_name="__main__")
