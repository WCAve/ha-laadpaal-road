"""Laad modules van de integratie zonder __init__.py (die Home Assistant vereist)."""

import importlib
import sys
import types
from pathlib import Path

_ROOT = Path(__file__).parents[1] / "custom_components" / "road_ev"


def load(name: str) -> types.ModuleType:
    """Importeer road_ev.<name>."""
    if "road_ev" not in sys.modules:
        package = types.ModuleType("road_ev")
        package.__path__ = [str(_ROOT)]
        sys.modules["road_ev"] = package
    return importlib.import_module(f"road_ev.{name}")
