#!/usr/bin/env python3
"""Import shim — module file is extreme-confirm.py (hyphen)."""
from importlib.util import module_from_spec, spec_from_file_location
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PATH = os.path.join(_HERE, "extreme-confirm.py")
_spec = spec_from_file_location("extreme_confirm", _PATH)
_mod = module_from_spec(_spec)
sys.modules["extreme_confirm"] = _mod
assert _spec.loader is not None
_spec.loader.exec_module(_mod)

for _name in dir(_mod):
    if not _name.startswith("_"):
        globals()[_name] = getattr(_mod, _name)
