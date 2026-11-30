#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Import shim for ztm-fleet-inbox-debug.py."""
from importlib.util import module_from_spec, spec_from_file_location
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = spec_from_file_location("ztm_fleet_inbox_debug", os.path.join(_HERE, "ztm-fleet-inbox-debug.py"))
_mod = module_from_spec(_spec)
sys.modules["ztm_fleet_inbox_debug"] = _mod
assert _spec.loader is not None
_spec.loader.exec_module(_mod)

for _name in dir(_mod):
    if not _name.startswith("_"):
        globals()[_name] = getattr(_mod, _name)
