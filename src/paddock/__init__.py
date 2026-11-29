"""Paddock core package."""
import os

# Paddock is a fork of browser-harness: its BH_*/BU_* settings keep working as PD_*.
for _old, _value in list(os.environ.items()):
    _new = "PD_" + _old[3:] if _old.startswith(("BH_", "BU_")) else None
    if _new and _new not in os.environ:
        os.environ[_new] = _value
