#!/usr/bin/env python3
"""Import shim for cursor-hook-io.py."""
from importlib.util import module_from_spec, spec_from_file_location
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = spec_from_file_location("cursor_hook_io", os.path.join(_HERE, "cursor-hook-io.py"))
_mod = module_from_spec(_spec)
sys.modules["cursor_hook_io"] = _mod
assert _spec.loader is not None
_spec.loader.exec_module(_mod)

for _name in dir(_mod):
    if not _name.startswith("_"):
        globals()[_name] = getattr(_mod, _name)
